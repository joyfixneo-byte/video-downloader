"""
Мини-сайт для скачивания видео по ссылке.
Бэкенд: FastAPI + yt-dlp. Отдаёт фронтенд и REST API.

Запуск (локально):  uvicorn app:app --host 0.0.0.0 --port 8000
"""
import os
import ctypes
import errno
import math
import re
import html
import hashlib
import json
import time
import uuid
import shutil
import socket
import tempfile
import ipaddress
import mimetypes
import threading
from contextlib import contextmanager
import traceback
import subprocess
import http.cookiejar
import importlib.metadata
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, quote, unquote_plus, urlencode

from fastapi import FastAPI, HTTPException, Request, Depends
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp

# --- Настройки -------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", BASE_DIR / "downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Папка-витрина для готовых файлов: SMB-шара на хосте (SRV-HOST), которую по
# локальной сети видит телевизор/Apple TV в VLC. Если переменная задана —
# на сайте появляется кнопка «В библиотеку», по которой готовый файл копируется
# сюда плоским списком с человекочитаемым именем. Для торрентов файлы из
# раздачи публикуются туда же автоматически по мере докачки каждого файла
# (см. _publish_newly_done) — кнопка остаётся для обычных yt-dlp-загрузок
# и как ручной повтор. Пусто — раздел библиотеки скрыт.
# ⚠️ Задавать ТОЛЬКО после того, как шара примонтирована и проверена на запись,
# иначе копия ляжет на локальный диск VM и забьёт его.
SHARE_DIR = os.environ.get("SHARE_DIR", "").strip()
SHARE_PATH = Path(SHARE_DIR) if SHARE_DIR else None
INSTANCE_ID = os.environ.get("INSTANCE_ID", socket.gethostname()).lower()
if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,62}", INSTANCE_ID):
    raise ValueError("INSTANCE_ID: требуется 1–63 символа a-z, 0-9, _, ., -; первый — буква или цифра")
STAGING_DIR = SHARE_PATH / ".staging" / INSTANCE_ID if SHARE_PATH else None

# Необязательный пароль. Если переменная окружения DOWNLOADER_PASSWORD задана,
# то фронтенд должен присылать её в заголовке X-Access-Password.
ACCESS_PASSWORD = os.environ.get("DOWNLOADER_PASSWORD", "").strip()
# shortcut: лимит на процесс и отдельно на каждый инстанс; общее состояние потребует общей БД.
_AUTH_FAILURE_COUNT = 0
_AUTH_RETRY_AT = 0.0
_AUTH_LAST_FAILURE_AT = 0.0
_AUTH_MAX_DELAY_SECONDS = 300
_AUTH_RESET_AFTER_SECONDS = 1800

# Через сколько часов после скачивания удалять файлы (по умолчанию 3 часа).
RETENTION_SECONDS = int(float(os.environ.get("RETENTION_HOURS", "3")) * 3600)
CLEANUP_INTERVAL = 600  # как часто проверять папку, секунд (10 минут)

# --- Лимиты безопасности (чтобы чужой не уронил сервер) --------------------
# Потолок одновременных/ожидающих задач: больше — отклоняем с 429, чтобы поток
# запросов не плодил бесконечно потоки и не съел память.
JOB_CEILING = int(os.environ.get("JOB_CEILING", "25"))        # скачивания
TJOB_CEILING = int(os.environ.get("TJOB_CEILING", "15"))      # транскрибации
# Сколько распознаваний Whisper крутить одновременно. Whisper грузит CPU,
# поэтому по умолчанию строго одно — остальные ждут в очереди.
MAX_ACTIVE_TRANSCRIBE = int(os.environ.get("MAX_ACTIVE_TRANSCRIBE", "1"))
# Не распознаём слишком длинные ролики (Whisper на CPU считал бы их вечно).
WHISPER_MAX_MINUTES = float(os.environ.get("WHISPER_MAX_MINUTES", "90"))
# Лимит размера одного файла, ГБ (0 = без лимита). Имеет смысл задать, если
# сайт открыт без пароля, чтобы не забили диск.
DOWNLOAD_MAX_GB = float(os.environ.get("DOWNLOAD_MAX_GB", "0"))

app = FastAPI(title="Video Downloader")

# Хранилище задач скачивания в памяти процесса.
# job_id -> dict(state, percent, speed, eta, title, filename, error)
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


class _Cancelled(Exception):
    """Бросается из progress-хука, когда пользователь нажал «Остановить»."""


# --- Автоудаление старых файлов -------------------------------------------

def _cleanup_loop():
    """Раз в CLEANUP_INTERVAL удаляет папки задач старше RETENTION_SECONDS.

    Возраст считаем по самому свежему файлу в папке — то есть отсчёт идёт
    от момента, когда скачивание завершилось. Файл, который ещё качается
    (mtime обновляется), под удаление не попадёт.

    Папки торрент-задач (помечены файлом .torrent_job) не трогаем вообще —
    их удаляют только вручную кнопкой «Удалить». Маркер на диске, а не в
    JOBS, потому что JOBS — память процесса и теряется при перезапуске.
    """
    while True:
        try:
            now = time.time()
            for d in _iter_job_dirs(include_transcripts=True):
                    # Торренты: если библиотека (SMB) есть — они туда уезжают
                    # и удаляются сами (_drain_torrent_to_library), а всё, что
                    # осталось на сервере, — это НЕ уехавшее в библиотеку, его
                    # автоматически не трогаем. Если библиотеки нет — постоянного
                    # хранилища тоже нет, поэтому чистим их по общему retention,
                    # чтобы диск VM не забивался.
                    if (d / ".preserved").exists() or ((d / ".torrent_job").exists() and SHARE_PATH is not None):
                        continue
                    files = [p for p in d.iterdir() if p.is_file()]
                    newest = (max(p.stat().st_mtime for p in files)
                              if files else d.stat().st_mtime)
                    if now - newest > RETENTION_SECONDS:
                        shutil.rmtree(d, ignore_errors=True)
                        with JOBS_LOCK:
                            job = JOBS.get(d.name)
                            if job:
                                job.update(state="expired", filename=None)
        except Exception:
            traceback.print_exc()
        time.sleep(CLEANUP_INTERVAL)


# --- Защита паролем --------------------------------------------------------

async def check_password(request: Request):
    global _AUTH_FAILURE_COUNT, _AUTH_RETRY_AT, _AUTH_LAST_FAILURE_AT
    if not ACCESS_PASSWORD:
        return  # пароль не настроен — пускаем всех
    sent = request.headers.get("x-access-password", "")
    if sent == ACCESS_PASSWORD:
        _AUTH_FAILURE_COUNT = 0
        _AUTH_RETRY_AT = _AUTH_LAST_FAILURE_AT = 0.0
        return

    now = time.monotonic()
    if now < _AUTH_RETRY_AT:
        retry_after = math.ceil(_AUTH_RETRY_AT - now)
        raise HTTPException(429, "Слишком много неверных попыток. Повторите позже.",
                            headers={"Retry-After": str(retry_after)})
    if now - _AUTH_LAST_FAILURE_AT >= _AUTH_RESET_AFTER_SECONDS:
        _AUTH_FAILURE_COUNT = 0
    _AUTH_FAILURE_COUNT += 1
    _AUTH_LAST_FAILURE_AT = now
    delay = min(_AUTH_MAX_DELAY_SECONDS, 2 ** min(_AUTH_FAILURE_COUNT - 1, 9))
    _AUTH_RETRY_AT = now + delay
    raise HTTPException(status_code=401, detail="Неверный пароль")


# --- Вспомогательное -------------------------------------------------------

def safe_name(name: str) -> str:
    """Убираем из имени файла символы, опасные для файловой системы."""
    name = re.sub(r'[\\/:*?"<>|]', "_", name or "video")
    return name.strip()[:150] or "video"


def _is_temp(p: Path) -> bool:
    """Временный/недокачанный файл yt-dlp, либо служебный кэш remux для
    плеера (см. _play_cache_path) — не показываем как готовый файл раздачи
    и не отдаём на скачивание/публикацию в библиотеку (иначе размер
    «прыгает», а в браузере вместо файла открывается мусор)."""
    n = p.name.lower()
    return (n.endswith((".part", ".ytdl", ".tmp", ".temp", ".download", ".aria2"))
            or ".part-frag" in n
            or (n.startswith(".") and n.endswith(".play.mp4")))


def _written_bytes(p: Path) -> int:
    """Сколько байт файла РЕАЛЬНО записано на диск.

    У качающегося aria2-файла `st_size` врёт: с `--file-allocation=none`
    куски пишутся вразнобой, и как только записан последний кусок, размер
    файла сразу становится полным, а середина остаётся дырами (sparse) и
    читается нулями. Именно так в SMB-библиотеку уезжали «готовые» файлы на
    8 ГБ, целиком состоящие из нулей (проверка `st_size == expected_size`
    их пропускала, а ffprobe потом не находил даже заголовка). Считаем по
    фактически занятым блокам: у докачанного файла blocks*512 >= size, у
    дырявого — заметно меньше.

    ponytail: `st_blocks` есть только на Unix (на Windows возвращаем
    st_size — торренты крутятся только на Linux-VM), а ФС со сжатием
    (btrfs compress) может занизить блоки: тогда файл просто не считается
    готовым и остаётся на сервере — безопасная сторона ошибки. Точный ответ
    дал бы только aria2 RPC (aria2.tellStatus → completedLength) — апгрейд,
    если понадобится."""
    st = p.stat()
    blocks = getattr(st, "st_blocks", None)
    if blocks is None:
        return st.st_size
    return min(blocks * 512, st.st_size)


def _file_done(p: Path, expected_size: int = None) -> bool:
    """Конкретный файл раздачи полностью докачан.

    С известным ожидаемым размером (из .torrent-метаданных, см.
    _torrent_expected_sizes) сравниваем напрямую с ним — надёжно для любой
    раздачи. Без него — запасная эвристика по соседнему `<файл>.aria2`
    (годится только для одиночного файла).

    ⚠️ Раньше эвристика по .aria2 была единственной проверкой везде. Для
    многофайловой BT-раздачи aria2 ведёт ОДИН служебный `<имя-раздачи>.aria2`
    на весь торрент (лежит рядом с папкой раздачи, не по файлу на каждую
    серию) — так что проверка соседнего файла никогда не находила «свой»
    .aria2 и считала готовым любой файл, едва он появился на диске, даже
    если реально докачано только несколько мегабайт (не хватило пиров на
    конкретную серию — торрент завершается, файл остаётся обрезанным). Из-за
    этого обрезанные файлы уходили в SMB-библиотеку как «готовые».

    ⚠️ И размер сверяем не по `st_size`, а по реально записанным байтам
    (см. _written_bytes) — иначе sparse-файл aria2 «готов» уже через минуту
    после старта раздачи."""
    if not p.is_file() or _is_temp(p):
        return False
    written = _written_bytes(p)
    if expected_size is not None:
        return written >= expected_size
    return written > 0 and not p.with_name(p.name + ".aria2").exists()


def _torrent_expected_sizes(job_dir: Path) -> dict:
    """path (как в _torrent_file_list) -> ожидаемый размер файла из
    сохранённых .torrent-метаданных задачи. Пусто, если метаданных нет
    (старая раздача без .meta.torrent, добавленная до этой проверки)."""
    meta = job_dir / ".meta.torrent"
    if not meta.is_file():
        return {}
    try:
        return {f["path"]: f["size"] for f in _torrent_file_list(meta)}
    except Exception:
        return {}


# Служебные файлы в папке торрент-задачи: маркер задачи, список выбранных
# индексов, отметка «докачать остальное», карта уехавшего в библиотеку. Один
# список на весь модуль — иначе очередной маркер (как непустой .published)
# сойдёт за «готовый файл раздачи» там, где его забыли перечислить, и станет
# результатом задачи.
SERVICE_FILES = {".torrent_job", ".selected", ".auto_rest", ".published", ".paused", ".paused_files", ".preserved", ".verified", ".verified.previous", ".managed"}


def _published_map(job_dir: Path) -> dict:
    """rel-путь файла раздачи -> имя, под которым он лежит в SMB-витрине.

    Живёт на диске (.published), а не в JOBS: раздача переживает рестарт
    сервиса, а после отправки файлов в библиотеку это единственный след
    того, что они вообще были скачаны (см. _drain_torrent_to_library)."""
    f = job_dir / ".published"
    if not f.is_file():
        return {}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _add_published(job_dir: Path, rel: str, lib_name: str):
    """Дописывает один файл в карту опубликованного (см. _published_map)."""
    data = _published_map(job_dir)
    data[rel] = lib_name
    pending = job_dir / ".published.part"
    pending.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    pending.replace(job_dir / ".published")


def _published_indices(job_dir: Path) -> set:
    """1-based индексы файлов раздачи, уже уехавших в библиотеку."""
    published = _published_map(job_dir)
    meta = job_dir / ".meta.torrent"
    if not published or not meta.is_file():
        return set()
    try:
        files = _torrent_file_list(meta)
    except Exception:
        return set()
    names = {k for k in published if Path(k).name == k}
    return {f["index"] for f in files
            if f["path"] in published or Path(f["path"]).name in names}


def _drop_selected(job_dir: Path, indices: set):
    """Убирает индексы из .selected: файл уехал в библиотеку и удалён с
    сервера, в текущей закачке он больше не участвует. Без этого
    «Возобновить» и авторезюм при старте сервиса считают его недокачанным и
    тянут заново поверх библиотеки. Если выбора не было вовсе (качали весь
    торрент) — записываем явный список «всё, кроме уехавшего»."""
    if not indices:
        return
    sel = _selected_indices(job_dir)
    if sel is None:
        try:
            sel = {f["index"] for f in _torrent_file_list(job_dir / ".meta.torrent")}
        except Exception:
            return
    pending = job_dir / ".selected.part"
    pending.write_text(",".join(str(i) for i in sorted(sel - indices)))
    pending.replace(job_dir / ".selected")


def _real_job_files(job_dir: Path) -> list[Path]:
    """Все настоящие готовые файлы задачи на диске: без временных/ещё
    качающихся (см. _file_done) и служебных (маркер задачи, список выбранных
    файлов, сохранённые .torrent-метаданные) — и независимо от вложенности
    (aria2 кладёт многофайловые торренты в подпапку с именем раздачи)."""
    if not job_dir.exists() or not job_dir.is_dir():
        return []
    if (job_dir / ".torrent_job").is_file():
        return [job_dir / row["path"] for row in _torrent_status_files(job_dir)
                if row["done"] and row["state"] == "done"]
    sizes = _torrent_expected_sizes(job_dir)
    out = []
    for p in job_dir.rglob("*"):
        try:
            _checked_work_path(p, job_dir)
        except HTTPException:
            continue
        if p.suffix.lower() == ".torrent" or p.name in SERVICE_FILES:
            continue
        rel = str(p.relative_to(job_dir)).replace("\\", "/")
        expected = sizes.get(rel, sizes.get(p.name))
        if _file_done(p, expected):
            out.append(p)
    return out


def _result_file(job_dir: Path):
    """Готовый файл задачи на диске: самый большой среди настоящих (см.
    _real_job_files) — представитель задачи для карточки/скачивания одним
    файлом. Раньше смотрели только верхний уровень папки без фильтра служебных
    файлов — если реальное видео ещё в подпапке (например, сервис
    перезапустили посреди докачки), результатом становился пустой
    файл-маркер. None — если готового файла ещё/уже нет."""
    files = _real_job_files(job_dir)
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def _resolve_ready_file(job_dir: Path, path: str = "") -> Path:
    """Резолвит готовый файл задачи — либо конкретный файл многофайловой
    раздачи (path, с защитой от выхода за пределы папки задачи), либо
    главный результат задачи. Общая логика для /api/file и /api/play —
    проверка path traversal должна жить в одном месте."""
    if path:
        base = job_dir.resolve()
        target = (job_dir / path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise HTTPException(400, "Некорректный путь")
        _checked_work_path(job_dir / path, job_dir)
        rel = str(target.relative_to(base)).replace("\\", "/")
        sizes = _torrent_expected_sizes(job_dir)
        expected = sizes.get(rel, sizes.get(target.name))
        if (job_dir / ".torrent_job").is_file():
            if not any(row["path"] == rel and row["state"] == "done" and row["done"]
                       for row in _torrent_status_files(job_dir)):
                raise HTTPException(409, "Готовность файла не подтверждена")
        elif not _file_done(target, expected):
            raise HTTPException(409, "Файл ещё скачивается — дождитесь завершения")
        return target
    result = _result_file(job_dir)
    if not result:
        raise HTTPException(404, "Файл не найден")
    return result


def check_url_safe(url: str):
    """Защита от SSRF: разрешаем только http/https на публичные адреса.
    Блокируем localhost, приватные/служебные сети и облачные метаданные
    (169.254.169.254 и т.п.), чтобы через ссылку нельзя было ходить во
    внутреннюю сеть сервера."""
    url = (url or "").strip()
    if len(url) > 2000:
        raise HTTPException(400, "Слишком длинная ссылка")
    try:
        p = urlparse(url)
    except Exception:
        raise HTTPException(400, "Некорректная ссылка")
    if p.scheme not in ("http", "https"):
        raise HTTPException(400, "Поддерживаются только http/https ссылки")
    host = p.hostname
    if not host:
        raise HTTPException(400, "В ссылке не указан адрес сайта")
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        raise HTTPException(400, "Не удалось определить адрес сайта")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise HTTPException(400, "Этот адрес недоступен для скачивания")


def _rename_no_replace(source: Path, target: Path):
    """Атомарный rename без перезаписи, в том числе между клиентами SMB."""
    if os.name == "nt":
        os.rename(source, target)
        return
    renameat2 = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOTSUP, "Безопасная публикация требует Linux renameat2")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                         ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    # AT_FDCWD = -100; RENAME_NOREPLACE = 1 (CIFS поддерживает с Linux 3.17).
    if renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1):
        code = ctypes.get_errno()
        raise OSError(code, "Не удалось безопасно опубликовать файл: " + os.strerror(code),
                      str(target))


def _publish_to_share(result: Path) -> str:
    """Публикует файл в корень SMB-библиотеки без перезаписи существующего.

    Вызывается для обычных загрузок и после проверки торрент-файлов; legacy-
    файлы могут быть добавлены через /api/library/add. Возвращает имя файла.
    Ошибки пробрасываем вызывающему коду, чтобы показать их или залогировать.
    Готовый файл из staging находится на том же mount, поэтому переименовываем
    его без второй постоянной копии. Старые файлы из DOWNLOAD_DIR копируются.
    В обоих случаях ТВ не увидит незавершённую запись. При совпадении имени
    сохраняем оба файла, даже если содержимое одинаковое."""
    SHARE_PATH.mkdir(parents=True, exist_ok=True)
    target = SHARE_PATH / result.name
    source = result
    tmp = None
    try:
        if not (STAGING_DIR and result.resolve().is_relative_to(STAGING_DIR.resolve())):
            with tempfile.NamedTemporaryFile(dir=SHARE_PATH, prefix=".publish-",
                                             suffix=".part", delete=False) as f:
                tmp = Path(f.name)
            shutil.copyfile(result, tmp)
            source = tmp
        while True:
            try:
                _rename_no_replace(source, target)
                return target.name
            except FileExistsError:
                target = SHARE_PATH / f"{result.stem} ({uuid.uuid4().hex[:6]}){result.suffix}"
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _checked_work_path(path: Path, root: Path) -> Path:
    """Не следуем ссылкам в рабочих папках, включая сам staging инстанса."""
    relative = path.relative_to(root)
    current = root
    for part in (None, *relative.parts):
        if part is not None:
            current = current / part
        if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
            raise HTTPException(400, "Ссылки в рабочих папках не поддерживаются")
    return path


def _job_dir(job_id: str) -> Path:
    """Только staging текущего инстанса или его локальная legacy-папка."""
    if not re.fullmatch(r"[a-zA-Z0-9]+", job_id):
        raise HTTPException(400, "Некорректный ID задачи")
    staged = STAGING_DIR / job_id if STAGING_DIR else None
    legacy = DOWNLOAD_DIR / job_id
    if staged and (staged.exists() or not legacy.exists()):
        return _checked_work_path(staged, SHARE_PATH)
    return _checked_work_path(legacy, DOWNLOAD_DIR)


def _iter_job_dirs(include_transcripts=False):
    """Общий обход для списка, авто-resume и cleanup; чужой staging не читаем."""
    for root in ([STAGING_DIR] if STAGING_DIR else []) + [DOWNLOAD_DIR]:
        try:
            _checked_work_path(root, SHARE_PATH if root == STAGING_DIR else DOWNLOAD_DIR)
        except HTTPException:
            continue
        if not root.is_dir():
            continue
        for d in root.iterdir():
            try:
                if (include_transcripts and root == DOWNLOAD_DIR
                        and re.fullmatch(r"t_[a-zA-Z0-9]+", d.name)):
                    candidate = _checked_work_path(d, DOWNLOAD_DIR)
                else:
                    candidate = _job_dir(d.name)
                if candidate == d and d.is_dir():
                    yield d
            except HTTPException:
                continue


def _require_library():
    if not SHARE_PATH:
        raise HTTPException(503, "SMB-библиотека не настроена. Укажите SHARE_DIR на смонтированную шару.")
    try:
        SHARE_PATH.mkdir(parents=True, exist_ok=True)
        if os.name != "nt" and not os.path.ismount(SHARE_PATH):
            raise OSError("путь SHARE_DIR не является точкой монтирования SMB")
        if not os.access(SHARE_PATH, os.W_OK):
            raise OSError("нет прав на запись")
    except OSError as exc:
        raise HTTPException(507, f"SMB-библиотека недоступна для записи: {exc}")


def _count_active(jobs: dict, lock, states) -> int:
    """Сколько задач сейчас в работе/очереди (для потолка одновременных задач)."""
    with lock:
        return sum(1 for j in jobs.values() if j.get("state") in states)


DISK_MIN_FREE_MB = int(os.environ.get("DISK_MIN_FREE_MB", "1024"))


def _gb(n: int) -> str:
    """Байты человеку: «3.4 ГБ»."""
    return f"{n / 1024 ** 3:.1f} ГБ"


def _disk_free() -> tuple[int, int]:
    """(свободно, всего) байт на диске с рабочей папкой. (0, 0) — не узнать."""
    try:
        u = shutil.disk_usage(SHARE_PATH or DOWNLOAD_DIR)
    except OSError:
        return 0, 0
    return u.free, u.total


def _require_disk_space(need_bytes: int = 0):
    """Понятная ошибка вместо «непонятного» 500, когда на диске не хватит
    места. Зовём перед стартом любой загрузки.

    need_bytes — известный заранее объём (сумма выбранных файлов раздачи из
    .torrent-метаданных). Сверх него всегда держим запас DISK_MIN_FREE_MB:
    диск, забитый под ноль, роняет и сам сервис (логи, временные файлы).
    Без need_bytes (голый magnet, yt-dlp — размер заранее не известен)
    проверяем только запас, как раньше."""
    free, _ = _disk_free()
    if not free:
        return
    reserve = DISK_MIN_FREE_MB * 1024 * 1024
    if free < need_bytes + reserve:
        if need_bytes:
            raise HTTPException(
                507, f"Не хватит места: нужно {_gb(need_bytes)} плюс запас "
                f"{DISK_MIN_FREE_MB} МБ, а свободно {_gb(free)}. Удалите "
                "ненужное в карточке «Библиотека SMB» "
                "(либо снимите часть файлов с раздачи) и повторите.")
        raise HTTPException(
            507, f"На диске сервера почти нет места (свободно {_gb(free)}). "
            "Удалите ненужные файлы в карточке «Библиотека SMB» и повторите.")


def _publish_verified_selection(job_dir: Path, rows: list[dict]):
    """После проверки переносит готовые серии независимо от неполных."""
    if not rows:
        raise RuntimeError("Не удалось прочитать список файлов раздачи")
    for row in rows:
        if row["selected"] and row["done"] and not row["paused"]:
            if row["lib"] and _safe_share_file(row["lib"]).is_file():
                continue
            path = _checked_work_path(job_dir / row["path"], job_dir)
            _publish_torrent_file(job_dir, path)
    _drop_selected(job_dir, {r["index"] for r in rows if r["done"] and r["lib"]})


def _torrent_ready_files(job_dir: Path) -> list[Path]:
    """Проверяет весь выбранный набор до первого перемещения в библиотеку."""
    files = _torrent_file_list(job_dir / ".meta.torrent")
    selected = _selected_indices(job_dir)
    published = _published_map(job_dir)
    if not files or (selected is not None and selected - {f["index"] for f in files}):
        raise RuntimeError("Некорректный список выбранных файлов раздачи")
    statuses = {row["index"]: row for row in _torrent_status_files(job_dir)}
    ready = []
    for f in files:
        if selected is not None and f["index"] not in selected:
            continue
        lib = published.get(f["path"])
        if lib and statuses[f["index"]]["state"] == "library":
            continue
        path = job_dir / f["path"]
        if not path.resolve().is_relative_to(job_dir.resolve()):
            raise RuntimeError("Некорректный путь файла раздачи")
        _checked_work_path(path, job_dir)
        # Старые завершённые задачи могли хранить главный файл в корне.
        if not path.exists() and sum(Path(x["path"]).name == path.name for x in files) == 1:
            path = job_dir / path.name
        if not path.resolve().is_relative_to(job_dir.resolve()):
            raise RuntimeError("Некорректный путь файла раздачи")
        _checked_work_path(path, job_dir)
        if not statuses[f["index"]]["done"]:
            raise RuntimeError("Файл раздачи не докачан: " + f["path"])
        ready.append(path)
    if not ready and not any(SHARE_PATH and (SHARE_PATH / name).is_file()
                             for name in published.values()):
        raise RuntimeError("Нет готовых выбранных файлов раздачи")
    return ready


def _publish_torrent_file(job_dir: Path, path: Path) -> str:
    """Публикация с картой и выбором для ручного повтора и авто-докачки."""
    rel = path.relative_to(job_dir).as_posix()
    for f in _torrent_file_list(job_dir / ".meta.torrent"):
        if f["path"] == rel or (path.parent == job_dir and Path(f["path"]).name == path.name):
            rel = f["path"]
            break
    name = _publish_to_share(path)
    try:
        _add_published(job_dir, rel, name)
    except Exception:
        # Если карта не записалась, возвращаем перемещённый файл для повтора.
        if not path.exists():
            _rename_no_replace(SHARE_PATH / name, path)
        else:
            (SHARE_PATH / name).unlink()
        raise
    _drop_selected(job_dir, _published_indices(job_dir))
    path.unlink(missing_ok=True)  # legacy-публикация копирует вместо rename
    _play_cache_path(path).unlink(missing_ok=True)
    return name


def _drain_torrent_to_library(job_id: str, job_dir: Path) -> bool:
    """Публикует готовые файлы атомарным rename из staging в корень SMB.
    При ошибке публикации файлы остаются в staging, чтобы их не потерять.

    ⚠️ Саму папку задачи НЕ удаляем (раньше сносили целиком через rmtree).
    В ней остаются .meta.torrent, .selected и .published — «скелет» раздачи,
    по которому потом можно докачать любые другие файлы (см.
    /api/torrent/{job_id}/add-files). Из-за прежнего rmtree многофайловая
    раздача после первой же докачки исчезала вместе с метаданными, и
    докачать оставшиеся серии было нечем. Скелет живёт до ручного «Удалить
    раздачу» (/api/delete) — автоочистка торрент-папки не трогает."""
    if not SHARE_PATH:
        return False
    try:
        for f in _torrent_ready_files(job_dir):
            _publish_torrent_file(job_dir, f)
        _drop_selected(job_dir, _published_indices(job_dir))
    except Exception:
        traceback.print_exc()
        return False
    # Опустевшие подпапки раздачи (aria2 кладёт файлы в папку с именем
    # торрента) — снизу вверх, непустые rmdir просто откажется удалять.
    for d in sorted((x for x in job_dir.rglob("*") if x.is_dir()),
                    key=lambda x: -len(x.parts)):
        try:
            d.rmdir()
        except OSError:
            pass
    return True


def _magnet_name(magnet: str) -> str:
    """Человеческое имя раздачи из параметра dn= magnet-ссылки (если есть)."""
    m = re.search(r"[?&]dn=([^&]+)", magnet or "")
    return unquote_plus(m.group(1)) if m else ""


def _torrent_root_name(torrent_path) -> str:
    """Имя раздачи (info.name) из .torrent-файла — человеческий заголовок."""
    try:
        info, _ = _bdecode(Path(torrent_path).read_bytes())
        return info[b"info"][b"name"].decode("utf-8", "replace")
    except Exception:
        return ""


def build_format(quality: str) -> dict:
    """Возвращает кусок ydl_opts под выбранное качество."""
    if quality == "audio":
        return {
            "format": "bestaudio/best",
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                 "preferredquality": "192"}
            ],
        }
    if quality == "best":
        fmt = "bestvideo+bestaudio/best"
    else:
        # quality = "1080" / "720" / "480" ...
        h = int(quality)
        fmt = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
    return {"format": fmt, "merge_output_format": "mp4"}


def friendly_error(e) -> str:
    """Переводит технические ошибки yt-dlp в понятное сообщение по-русски."""
    msg = str(e)
    low = msg.lower()
    if "unsupported url" in low:
        return "Этот сайт или ссылка пока не поддерживаются."
    if "403" in low and "forbidden" in low:
        return ("Сайт отказался отдавать видеофайл (403). Обычно это значит, "
                "что yt-dlp на сервере устарел — YouTube меняет защиту ссылок "
                "почти каждую неделю. Обновите его: vdup (он теперь сам "
                "обновляет yt-dlp) и попробуйте ещё раз.")
    if "timed out" in low or "timeout" in low or "read operation" in low:
        return ("Сайт не ответил вовремя. Возможно, он недоступен с этого "
                "сервера или перегружен — проверьте ссылку или попробуйте позже.")
    if "video unavailable" in low:
        return "Видео недоступно — удалено или закрыто владельцем."
    if "private" in low:
        return "Видео приватное, доступ к нему закрыт."
    if "age" in low and ("confirm" in low or "restrict" in low or "sign" in low):
        return "Сайт требует подтверждение возраста или вход — скачать не получится."
    if "sign in" in low or "log in" in low or "login required" in low:
        return "Сайт требует вход в аккаунт — скачать без авторизации нельзя."
    if "drm" in low:
        return "Видео защищено DRM — такое скачать невозможно."
    if "no video" in low or "no media" in low:
        return "На этой странице не найдено видео."
    if ("name or service not known" in low or "failed to resolve" in low
            or "connection" in low or "network is unreachable" in low):
        return ("Не удалось соединиться с сайтом. Проверьте ссылку "
                "или попробуйте позже.")
    # Запасной вариант — коротко показываем суть.
    return "Не удалось обработать ссылку: " + msg[:200]


def _extract_with_timeout(url: str, opts: dict, timeout: int):
    """Запускает yt-dlp в отдельном потоке с жёстким таймаутом,
    чтобы запрос не висел бесконечно."""
    box: dict = {}

    def run():
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                box["data"] = ydl.extract_info(url, download=False)
        except Exception as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("Сайт слишком долго не отвечает")
    if "error" in box:
        raise box["error"]
    return box.get("data")


# --- API-модели ------------------------------------------------------------

class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    quality: str = "best"


# --- /api/info: разбор ссылки ---------------------------------------------

@app.post("/api/info", dependencies=[Depends(check_password)])
def info(req: InfoRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(400, "Пустая ссылка")
    check_url_safe(url)

    # extract_flat — быстро узнаём, плейлист это или одно видео,
    # не скачивая ничего и не разбирая каждый элемент целиком.
    # socket_timeout + ограничение повторов, чтобы запрос не висел вечно.
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 1,
        "extractor_retries": 1,
        "noprogress": True,
    }
    try:
        data = _extract_with_timeout(url, opts, timeout=60)
    except Exception as e:
        raise HTTPException(400, friendly_error(e))
    if not data:
        raise HTTPException(400, "На этой странице не найдено видео.")

    if data.get("_type") == "playlist" and data.get("entries"):
        entries = []
        for i, e in enumerate(data["entries"]):
            if not e:
                continue
            entries.append({
                "index": i,
                "title": e.get("title") or f"Серия {i + 1}",
                "url": e.get("url") or e.get("webpage_url") or e.get("id"),
            })
        return {
            "type": "playlist",
            "title": data.get("title") or "Плейлист",
            "count": len(entries),
            "entries": entries,
        }

    return {
        "type": "video",
        "title": data.get("title") or "Видео",
        "url": data.get("webpage_url") or url,
        "thumbnail": data.get("thumbnail"),
        "duration": data.get("duration"),
    }


# --- Фоновое скачивание ----------------------------------------------------

def _run_download(job_id: str, url: str, quality: str):
    try:
        _require_library()
    except HTTPException as e:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(state="error", error=e.detail)
        return
    job_dir = _job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)

    def hook(d):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                return
            cancel = job.get("cancel")
            if not cancel:
                if d["status"] == "downloading":
                    total = (d.get("total_bytes")
                             or d.get("total_bytes_estimate") or 0)
                    done = d.get("downloaded_bytes") or 0
                    job["state"] = "downloading"
                    job["percent"] = round(done / total * 100, 1) if total else None
                    job["downloaded"] = done
                    job["speed"] = d.get("speed")
                    job["eta"] = d.get("eta")
                    job["total"] = total or None
                elif d["status"] == "finished":
                    # видео скачано, дальше может идти склейка/конвертация
                    job["state"] = "processing"
                    job["percent"] = 100
        # Прерываем загрузку вне блокировки, чтобы yt-dlp поймал исключение.
        if cancel:
            raise _Cancelled()

    opts = {
        "outtmpl": str(job_dir / "%(title)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,  # качаем именно это видео, а не весь плейлист
        "progress_hooks": [hook],
        "restrictfilenames": False,
        "socket_timeout": 30,
        "retries": 3,
    }
    opts.update(build_format(quality))
    if DOWNLOAD_MAX_GB > 0:
        opts["max_filesize"] = int(DOWNLOAD_MAX_GB * 1024 ** 3)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)

        # Отмену могли нажать на этапе склейки, когда хук уже не вызывается.
        with JOBS_LOCK:
            cancelled = JOBS.get(job_id, {}).get("cancel")
        if cancelled:
            shutil.rmtree(job_dir, ignore_errors=True)
            with JOBS_LOCK:
                JOBS[job_id].update(state="cancelled", filename=None)
            return

        result = _result_file(job_dir)
        if not result:
            raise RuntimeError("Файл не найден после скачивания")
        library_name = _publish_to_share(result) if SHARE_PATH else None
        if library_name:
            result = SHARE_PATH / library_name
            _add_published(job_dir, "__video__", library_name)
        with JOBS_LOCK:
            JOBS[job_id].update(
                state="done", percent=100,
                filename=result.name, size=result.stat().st_size,
                library_name=library_name)
    except Exception as e:
        # Если это была отмена пользователем — чистим частичные файлы.
        with JOBS_LOCK:
            cancelled = JOBS.get(job_id, {}).get("cancel")
        if cancelled or isinstance(e, _Cancelled):
            shutil.rmtree(job_dir, ignore_errors=True)
            with JOBS_LOCK:
                JOBS[job_id].update(state="cancelled", filename=None)
        else:
            traceback.print_exc()
            with JOBS_LOCK:
                JOBS[job_id].update(state="error", error=friendly_error(e))


@app.post("/api/download", dependencies=[Depends(check_password)])
def download(req: DownloadRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(400, "Пустая ссылка")
    check_url_safe(url)
    _require_library()
    _require_disk_space()
    if _count_active(JOBS, JOBS_LOCK,
                     ("queued", "downloading", "processing")) >= JOB_CEILING:
        raise HTTPException(429, "Сейчас слишком много загрузок — попробуйте позже.")
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "state": "queued", "percent": None, "speed": None,
            "eta": None, "title": None, "filename": None, "error": None,
            "cancel": False, "downloaded": None, "total": None, "size": None,
        }
    t = threading.Thread(
        target=_run_download, args=(job_id, url, req.quality), daemon=True)
    t.start()
    return {"job_id": job_id}


@app.get("/api/status/{job_id}", dependencies=[Depends(check_password)])
def status(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Задача не найдена")
        return dict(job, job_id=job_id)


@app.get("/api/jobs", dependencies=[Depends(check_password)])
def list_jobs():
    """Активные задачи (в очереди/качаются/обрабатываются/на паузе) — фронт
    зовёт при загрузке страницы, чтобы вернуть карточки с прогрессом после
    F5: сама загрузка идёт в фоне на сервере и переживает перезагрузку
    вкладки. Паузу включаем сюда же, иначе карточка пропадала бы с F5."""
    out = []
    with JOBS_LOCK:
        for jid, job in JOBS.items():
            if job.get("state") in ("queued", "downloading", "processing", "paused"):
                out.append({"job_id": jid, "state": job.get("state"),
                            "title": job.get("title"), "type": job.get("type"),
                            "percent": job.get("percent")})
    return {"jobs": out}


@app.get("/api/torrents", dependencies=[Depends(check_password)])
def list_torrents():
    with JOBS_LOCK:
        jobs = {jid: dict(job) for jid, job in JOBS.items()
                if job.get("type") == "torrent" and job.get("state") not in ("deleted", "expired")}
    directories = {d.name: d for d in _iter_job_dirs() if (d / ".torrent_job").is_file()}
    torrents = []
    for jid in jobs.keys() | directories.keys():
        job = jobs.get(jid, {})
        directory = directories.get(jid)
        state, percent = job.get("state"), job.get("percent")
        title = job.get("title")
        if directory:
            if not title and (directory / ".meta.torrent").is_file():
                title = _torrent_root_name(directory / ".meta.torrent")
            if state not in ("queued", "downloading", "processing", "checking"):
                try:
                    rows = _torrent_status_files(directory)
                    selected = [f for f in rows if f.get("selected") or f.get("paused") or f.get("lib")]
                    total = sum(f.get("size") or 0 for f in selected)
                    done = sum((f.get("size") or 0) if f.get("done") else (f.get("downloaded") or 0) for f in selected)
                    unknown = (not rows or any(f["state"] == "unknown" for f in selected)
                               or (not (directory / ".managed").exists() and not (directory / ".paused").exists()
                                   and any(not f["done"] for f in selected)))
                    percent = min(100, int(done * 100 / total)) if total and not unknown else None
                    state = "unknown" if unknown else ("paused" if (directory / ".paused").exists() or any(f.get("paused") for f in rows) else ("done" if selected and all(f.get("done") for f in selected) else "error" if state == "error" else "interrupted"))
                except (OSError, ValueError):
                    state = "interrupted"
        torrents.append({"job_id": jid, "title": title or "Торрент", "state": state or "interrupted",
                         "percent": percent, "speed": job.get("speed"), "eta": job.get("eta"), "error": job.get("error")})
    return {"torrents": torrents}


@app.post("/api/cancel/{job_id}", dependencies=[Depends(check_password)])
def cancel(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Задача не найдена")
        if job.get("state") in ("done", "error", "cancelled", "deleted", "expired"):
            return {"ok": True, "state": job["state"]}
        job["cancel"] = True
    return {"ok": True}


@app.post("/api/delete/{job_id}", dependencies=[Depends(check_password)])
def delete_file(job_id: str):
    # job_id приходит из адреса — оставляем только буквы/цифры,
    # чтобы нельзя было выйти за пределы папки загрузок.
    safe = job_id
    target = _job_dir(safe)
    if (target / ".torrent_job").exists():
        raise HTTPException(409, "Удаляйте раздачу на вкладке «Торренты»")
    with JOBS_LOCK:
        if JOBS.get(safe, {}).get("state") == "checking":
            raise HTTPException(409, "Дождитесь окончания проверки")
    if target.exists() and target.is_dir():
        shutil.rmtree(target, ignore_errors=True)
    with JOBS_LOCK:
        job = JOBS.get(safe)
        if job:
            job.update(state="deleted", filename=None, size=None)
    return {"ok": True}


@app.get("/api/files", dependencies=[Depends(check_password)])
def list_files():
    """Список файлов, реально лежащих на сервере (читаем с диска,
    чтобы видеть их даже после перезапуска сервиса)."""
    items = []
    now = time.time()
    for d in _iter_job_dirs():
            # Задачу, которая ещё качается/склеивается, не показываем как
            # готовый файл — иначе её размер «прыгает» при обновлении и она
            # скачивается битой.
            with JOBS_LOCK:
                job = JOBS.get(d.name)
                state = job.get("state") if job else None
            # На паузе задача уже показана карточкой из /api/jobs — не дублируем
            # её здесь ещё раз как «прервана».
            if state in ("queued", "downloading", "processing", "paused", "checking"):
                continue
            result = _result_file(d)
            is_torrent = (d / ".torrent_job").exists()
            # Прервана крашем/рестартом: раздача, среди выбранных файлов
            # которой есть недокачанный, а сама задача сейчас не активна.
            # Раньше такая задача просто пропадала из списка (result=None,
            # continue) — теперь показываем с прогрессом и кнопкой «Возобновить».
            interrupted = False
            progress = None
            status = _torrent_status_files(d) if is_torrent else []
            if is_torrent:
                selected_rows = [f for f in status if f["selected"]]
                if selected_rows and not all(f["done"] for f in selected_rows):
                    interrupted = True
                    total = sum(f["size"] for f in selected_rows)
                    done = sum(f["downloaded"] or 0 for f in selected_rows)
                    progress = {
                        "percent": int(done * 100 / total) if total and all(f["downloaded"] is not None for f in selected_rows) else None,
                        "done_files": sum(1 for f in selected_rows if f["done"]),
                        "total_files": len(selected_rows),
                    }
            # «Скелет» раздачи: файлов на сервере нет (уехали в SMB-витрину),
            # но метаданные на месте. Раньше такая папка молча пропускалась —
            # раздача исчезала из интерфейса, и докачать оставшиеся серии было
            # неоткуда. Показываем карточку с табличкой файлов.
            skeleton = bool(is_torrent and not result and not interrupted
                            and (d / ".meta.torrent").is_file()
                            and _published_map(d))
            if not result and not interrupted and not skeleton:
                continue
            mtime = result.stat().st_mtime if result else d.stat().st_mtime
            # Торрент не чистится авто только если есть библиотека (туда он
            # уезжает). Без библиотеки он живёт на сервере по общему retention.
            kept = is_torrent and SHARE_PATH is not None
            remaining = None if kept else max(
                0, int(RETENTION_SECONDS - (now - mtime)))
            # Человеческое имя раздачи — из сохранённых .torrent-метаданных на
            # диске (переживает рестарт сервиса), иначе из title в памяти.
            title = None
            if is_torrent:
                meta = d / ".meta.torrent"
                if meta.exists():
                    title = _torrent_root_name(meta) or None
                if not title:
                    with JOBS_LOCK:
                        job = JOBS.get(d.name)
                        title = job.get("title") if job else None
            items.append({
                "job_id": d.name,
                "filename": result.name if result else None,
                "title": title,
                "size": result.stat().st_size if result else None,
                "remaining": remaining,
                "torrent": is_torrent,
                "state": ("unknown" if any(f["state"] == "unknown" for f in status if f["selected"])
                          else "paused" if (d / ".paused").exists() else "interrupted" if interrupted
                          else "done") if is_torrent else state,
                "interrupted": interrupted,
                "progress": progress,
                "skeleton": skeleton,
                "lib_files": sum(1 for f in status if f["state"] == "library"),
                "total_files": len(status),
                "mtime": mtime,
            })
    items.sort(key=lambda x: x["mtime"], reverse=True)  # новые сверху
    # Свободное место — в этом же ответе (фронт и так опрашивает список файлов,
    # отдельная ручка не нужна). Показывается в шапке «Файлы на сервере».
    free, total = _disk_free()
    return {"files": items, "disk": {"free": free, "total": total,
                                     "reserve": DISK_MIN_FREE_MB * 1024 * 1024}}


@app.get("/api/file/{job_id}")
def get_file(job_id: str, path: str = ""):
    # Файл отдаём без пароля в заголовке — браузер скачивает по прямой ссылке.
    # job_id случайный и неугадываемый, этого достаточно для личного сервера.
    # Чистим job_id так же, как при удалении: только буквы/цифры, чтобы нельзя
    # было выйти за пределы папки загрузок.
    safe = job_id
    job_dir = _job_dir(safe)

    with JOBS_LOCK:
        job = JOBS.get(safe)
        state = job.get("state") if job else None
        library_name = job.get("library_name") if job else None
    if not library_name:
        library_name = _published_map(job_dir).get("__video__")
    if not path and library_name and SHARE_PATH:
        target = _safe_share_file(library_name)
        return FileResponse(target, filename=target.name,
                            media_type="application/octet-stream")

    # path — конкретный файл многофайловой торрент-раздачи (раскрывающаяся
    # табличка); в отличие от запроса без path, отдаём его и во время
    # скачивания раздачи — если конкретно этот файл уже докачан (_file_done),
    # остальные файлы раздачи при этом могут ещё качаться.
    if path:
        target = _resolve_ready_file(job_dir, path)
        return FileResponse(
            target, filename=target.name, media_type="application/octet-stream")

    # Без path — весь результат задачи. Пока задача в работе или на паузе,
    # отдавать нечего: ранняя выдача давала битый/недокачанный файл («чёрный
    # экран с кодом» в браузере). Ищем готовый файл на диске, а не в памяти
    # процесса: так файл можно скачать даже после перезапуска сервиса.
    if state in ("queued", "downloading", "processing", "paused"):
        raise HTTPException(409, "Файл ещё скачивается — дождитесь завершения")
    target = _resolve_ready_file(job_dir)
    return FileResponse(
        target, filename=target.name, media_type="application/octet-stream")


# --- Просмотр в браузере (плеер) --------------------------------------------
# mp4/webm/mp3 и т.п. браузер проигрывает нативно — отдаём файл как есть, с
# правильным Content-Type и inline (не download), Range уже умеет FileResponse.
# Остальное (в первую очередь mkv у торрентов) браузер нативно не проигрывает —
# перепаковываем в mp4 НА ЛЕТУ: ffmpeg -c copy пишет фрагментированный mp4
# прямо в ответ, без временного файла на диске.
#
# ⚠️ Раньше remux писался в кэш рядом с исходником (`.<имя>.play.mp4`): один
# просмотр 8-гигового фильма = ещё 8 ГБ на диске VM плюс ожидание, пока
# перепакуется весь файл. Теперь диск не тратится вообще, и видео стартует
# через секунду. Цена: у потока нет длительности, поэтому родная перемотка
# <video> не работает — фронтенд рисует свой ползунок и перематывает
# перезапросом с ?t=<секунда> (ffmpeg -ss, тоже мгновенно).

FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "ffprobe")
NATIVE_PLAYABLE = {".mp4", ".m4v", ".webm", ".ogv", ".mp3", ".m4a", ".wav", ".ogg"}


def _play_cache_path(target: Path) -> Path:
    """Путь старого remux-кэша (`.<имя>.play.mp4`). Сам кэш больше не
    создаётся — функция осталась, чтобы подчищать файлы, оставшиеся от
    прежней версии, при удалении раздачи (см. /api/torrent/{id}/delete-file)."""
    return target.with_name("." + target.name + ".play.mp4")


# Что браузер умеет декодировать. Всё остальное в mkv с трекера (HEVC-видео,
# AC3/EAC3/DTS-звук) нужно ПЕРЕкодировать, а не копировать: DTS/TrueHD ffmpeg
# в mp4 вообще не запакует — процесс падал на старте, поток приходил пустым, и
# в плеере оставался чёрный квадрат без единого кадра.
BROWSER_VIDEO = {"h264", "vp8", "vp9", "av1"}
BROWSER_AUDIO = {"aac", "mp3"}


def _probe_media(src: Path) -> dict:
    """Длительность (для ползунка перемотки), кодек видео и СПИСОК звуковых
    дорожек (язык/название/каналы) — из него плеер строит выпадашку выбора.
    Пустой dict — ffprobe недоступен или не смог разобрать файл."""
    try:
        out = subprocess.run(
            [FFPROBE_BIN, "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,channels"
             ":stream_tags=language,title",
             "-of", "json", str(src)],
            capture_output=True, text=True, timeout=30)
        data = json.loads(out.stdout)
    except Exception:
        return {}
    info = {"atracks": []}
    try:
        info["duration"] = float(data["format"]["duration"])
    except Exception:
        pass
    for s in data.get("streams", []):
        kind = s.get("codec_type")          # video / audio / subtitle
        if kind == "audio":
            tags = s.get("tags") or {}
            info["atracks"].append({"codec": s.get("codec_name"),
                                    "lang": tags.get("language"),
                                    "title": tags.get("title"),
                                    "channels": s.get("channels")})
        if kind in ("video", "audio") and kind not in info:
            info[kind] = s.get("codec_name")
    return info


def _remux_codec_args(info: dict, a: int = 0) -> list:
    """Аргументы дорожек для ffmpeg: копировать браузерные кодеки как есть,
    остальные перекодировать. Звук перекодируется почти даром, видео (HEVC)
    заметно грузит VM — но иначе смотреть нельзя вообще. `a` — номер выбранной
    звуковой дорожки: смотрим кодек именно её, а не первой в файле."""
    tracks = info.get("atracks") or []
    audio = tracks[a]["codec"] if 0 <= a < len(tracks) else info.get("audio")
    args = []
    if info.get("video") in BROWSER_VIDEO:
        args += ["-c:v", "copy"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                 "-pix_fmt", "yuv420p"]   # 10-битный HEVC иначе браузер не возьмёт
    if audio in BROWSER_AUDIO:
        args += ["-c:a", "copy"]
    else:
        args += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
    return args


def _input_args(src: Path, start: float, a: int, info: dict | None) -> list:
    """Общая часть команды ffmpeg для обоих способов отдачи (mp4-поток и HLS):
    `-ss` ДО `-i` (перемотка по ключевым кадрам без чтения всего файла), видео
    и ОДНА звуковая дорожка — та, что выбрал пользователь.

    Одна, а не все: в раздачах их до пяти (дубляжи, комментарии), каждую
    пришлось бы перекодировать, и достаточно одной экзотической (DTS-HD),
    чтобы ffmpeg упал целиком. Выбор при этом не теряется — дорожка меняется
    перезапросом потока с ?a=<номер> (см. /api/play). Субтитры отбрасываются:
    в mp4 они не влезают, речь только про воспроизведение."""
    cmd = []
    if start > 0:
        cmd += ["-ss", str(start)]
    cmd += ["-i", str(src), "-map", "0:v:0", "-map", f"0:a:{a}?"]
    return cmd + _remux_codec_args(info if info is not None else _probe_media(src), a)


def _remux_cmd(src: Path, start: float = 0.0, info: dict | None = None,
               a: int = 0) -> list:
    """Команда ffmpeg: перепаковка в фрагментированный mp4 в stdout."""
    return ([FFMPEG_BIN, "-hide_banner", "-loglevel", "error"]
            + _input_args(src, start, a, info)
            + ["-movflags", "frag_keyframe+empty_moov+default_base_moof",
               "-f", "mp4", "pipe:1"])


def _remux_diag(src: Path) -> dict:
    """Прогон той же команды на 3 секунды видео с замером: сколько байт отдал
    ffmpeg и что написал в stderr. Нужно, когда в браузере «не воспроизводится»
    — по одному коду ошибки <video> не понять, виноват сервер или клиент, а
    лезть по ssh за журналом ради каждой проверки дорого."""
    cmd = _remux_cmd(src)
    cmd = cmd[:-1] + ["-t", "3", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=120)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "cmd": " ".join(cmd)}
    return {"bytes": len(out.stdout), "code": out.returncode,
            "stderr": out.stderr.decode("utf-8", "replace")[-2000:],
            "cmd": " ".join(cmd)}


def _remux_stream(src: Path, start: float = 0.0, info: dict | None = None,
                  a: int = 0):
    """Генератор кусков mp4 из ffmpeg (см. _remux_cmd)."""
    cmd = _remux_cmd(src, start, info, a)
    # ponytail: stderr в pipe и читаем только после смерти процесса — при
    # -loglevel error там пара строк, забить буфер нечем. Начнёт вешаться —
    # заменить на файл в /tmp.
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    empty = True
    try:
        while True:
            chunk = proc.stdout.read(64 * 1024)
            if not chunk:
                if empty:   # ffmpeg умер, не отдав ни байта — видно в journalctl
                    print("play: ffmpeg не отдал данных:",
                          proc.stderr.read(4096).decode("utf-8", "replace"),
                          flush=True)
                return
            empty = False
            yield chunk
    finally:
        # Закрыли вкладку / перемотали — ffmpeg должен умереть сразу, иначе
        # каждый клик оставлял бы висеть процесс, читающий гигабайты.
        proc.kill()
        proc.stdout.close()


# --- HLS: единственный способ отдать поток в Safari -------------------------
# Установленный факт (Chrome тот же файл играет, Safari — нет, код 4): Safari
# не берёт progressive fMP4 без Content-Length и без поддержки Range. Длины у
# потока перекодирования нет и быть не может, поэтому для Safari отдаём ровно
# то, что он умеет — HLS: тот же ffmpeg пишет сегменты в /tmp, браузер играет
# плейлист нативно (никаких библиотек на фронте). Chrome остаётся на mp4-потоке.
HLS_ROOT = Path(tempfile.gettempdir()) / "vd-hls"
HLS_SESSIONS: dict[str, subprocess.Popen] = {}   # ключ сессии -> ffmpeg
HLS_MAX_LIVE = 3          # больше одновременных сессий = зря греем VM


def _hls_stop(key: str):
    """Убить ffmpeg сессии и стереть её сегменты."""
    proc = HLS_SESSIONS.pop(key, None)
    if proc:
        proc.kill()
    shutil.rmtree(HLS_ROOT / key, ignore_errors=True)


def _hls_cleanup():
    """Сессии, о которых забыли: вкладку закрыли не по-человечески (свернули,
    выключили телефон), stop не пришёл — ffmpeg с `-re` тихо перекодировал бы
    фильм до конца, забивая /tmp. Чистим мёртвых и держим потолок живых."""
    for key in list(HLS_SESSIONS):
        if HLS_SESSIONS[key].poll() is not None:
            HLS_SESSIONS.pop(key, None)
        elif len(HLS_SESSIONS) > HLS_MAX_LIVE:
            _hls_stop(key)                     # dict упорядочен — уходит старейшая
    for d in HLS_ROOT.glob("*"):               # мусор от прошлых запусков сервиса
        if d.is_dir() and d.name not in HLS_SESSIONS \
                and time.time() - d.stat().st_mtime > 600:
            shutil.rmtree(d, ignore_errors=True)


def _hls_start(src: Path, start: float, a: int, info: dict) -> str:
    """Запустить ffmpeg в режиме HLS и дождаться первого сегмента. Возвращает
    ключ сессии; плейлист — /api/hls/<ключ>/index.m3u8."""
    _hls_cleanup()
    key = uuid.uuid4().hex[:12]
    d = HLS_ROOT / key
    d.mkdir(parents=True, exist_ok=True)
    # -re: читать в темпе воспроизведения. Без него ffmpeg перекодирует фильм
    # целиком за считанные минуты и положит все гигабайты сегментов в /tmp.
    # ponytail: запас у плеера = пара сегментов; начнёт спотыкаться на плохой
    # сети — поднять до `-readrate 2` (ffmpeg 5+).
    cmd = ([FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-re"]
           + _input_args(src, start, a, info)
           + ["-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
              "-hls_flags", "independent_segments+temp_file",
              "-hls_segment_filename", str(d / "s%05d.ts"), str(d / "index.m3u8")])
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    HLS_SESSIONS[key] = proc
    playlist = d / "index.m3u8"
    # Плейлист появляется только после первого сегмента: у копии видео это
    # секунды, у перекодирования HEVC на слабой VM — заметно дольше.
    deadline = time.time() + 90
    while time.time() < deadline:
        if playlist.exists() and playlist.stat().st_size > 0:
            return key
        if proc.poll() is not None:
            err = proc.stderr.read(2000).decode("utf-8", "replace").strip()
            _hls_stop(key)
            raise HTTPException(500, f"ffmpeg не смог подготовить поток: {err}")
        time.sleep(0.3)
    _hls_stop(key)
    raise HTTPException(504, "Сервер не успел подготовить поток за 90 секунд.")


@app.get("/api/hls/{key}/{name}")
def hls_file(key: str, name: str):
    """Плейлист и сегменты запущенной HLS-сессии (см. _hls_start)."""
    if not re.fullmatch(r"[a-f0-9]{12}", key) or not re.fullmatch(r"[\w.]+", name):
        raise HTTPException(404, "Не найдено")
    f = HLS_ROOT / key / name
    if not f.is_file():
        raise HTTPException(404, "Не найдено")
    kind = ("application/vnd.apple.mpegurl" if name.endswith(".m3u8")
            else "video/mp2t")
    return FileResponse(f, media_type=kind, headers={"Cache-Control": "no-store"})


@app.post("/api/hls/{key}/stop")
def hls_stop(key: str):
    """Плеер закрыли или перемотали — гасим ffmpeg и стираем сегменты."""
    if re.fullmatch(r"[a-f0-9]{12}", key):
        _hls_stop(key)
    return {"ok": True}


def _play_response(target: Path, t: float = 0.0, probe: int = 0, diag: int = 0,
                   a: int = 0, hls: int = 0):
    """Ответ плеера для готового файла. probe=1 — только справка о файле
    (нативный ли формат, длительность, звуковые дорожки), чтобы фронт решил,
    нужен ли свой ползунок и выпадашка дорожек. diag=1 — отчёт о том, что
    выдаёт ffmpeg (см. _remux_diag). hls=1 — Safari: вместо потока запускаем
    HLS-сессию и отдаём адрес плейлиста. t — с какой секунды начать,
    a — номер звуковой дорожки.
    Общая логика для /api/play (загрузки) и /api/library/play (SMB-витрина):
    откуда взялся файл — не важно, дальше всё одинаково."""
    native = target.suffix.lower() in NATIVE_PLAYABLE

    if diag:
        return dict(_remux_diag(target), name=target.name,
                    size=target.stat().st_size, **_probe_media(target))

    if probe:
        info = {} if native else _probe_media(target)
        return {"native": native, "duration": info.get("duration"),
                "name": target.name,
                # кодеки — чтобы плеер мог написать их в тексте ошибки:
                # «не играет» без названий кодеков нечем чинить
                "video": info.get("video"), "audio": info.get("audio"),
                "atracks": info.get("atracks") or [],
                # перекодирование видео — это медленно, фронт предупреждает
                "recode": bool(info) and info.get("video") not in BROWSER_VIDEO}

    if native:
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return FileResponse(target, media_type=media_type, filename=target.name,
                             content_disposition_type="inline")

    if not shutil.which(FFMPEG_BIN):
        raise HTTPException(500, "ffmpeg не установлен на сервере — "
                                 "просмотр в браузере недоступен.")
    if hls:
        key = _hls_start(target, max(0.0, t), max(0, a), _probe_media(target))
        return {"key": key, "url": f"/api/hls/{key}/index.m3u8"}
    return StreamingResponse(
        _remux_stream(target, max(0.0, t), a=max(0, a)), media_type="video/mp4",
        headers={"Content-Disposition":
                 f'inline; filename="{safe_name(target.stem)}.mp4"',
                 "Cache-Control": "no-store"})


@app.get("/api/play/{job_id}")
def play_file(job_id: str, path: str = "", t: float = 0.0, probe: int = 0,
              diag: int = 0, a: int = 0, hls: int = 0):
    """Просмотр в браузере файла загрузки/раздачи (см. _play_response)."""
    safe = job_id
    with JOBS_LOCK:
        job = JOBS.get(safe)
        library_name = job.get("library_name") if job else None
    if not library_name:
        library_name = _published_map(_job_dir(safe)).get("__video__")
    if library_name and SHARE_PATH:
        return _play_response(_safe_share_file(library_name), t, probe, diag, a, hls)
    return _play_response(_resolve_ready_file(_job_dir(safe), path), t,
                          probe, diag, a, hls)


# --- Торренты (aria2 + поиск по публичному трекеру) ------------------------
# Новые задачи работают в SHARE_DIR/.staging/<INSTANCE_ID>/<job_id>; готовые файлы атомарно
# переименовываются в корень SMB, а metadata сохраняются для resume/add-files.
# Старые папки задач в DOWNLOAD_DIR остаются совместимыми.
# ⚠️ Только личный просмотр легального контента (дистрибутивы и т.п.).

ARIA2_BIN = os.environ.get("ARIA2_BIN", "aria2c")
# Хост публичного трекера для поиска. Через env — на случай смены зеркала.
TRACKER_BASE = os.environ.get("TRACKER_BASE", "https://1337x.to").rstrip("/")
TORRENT_HTTP_TIMEOUT = 20  # секунд на один запрос к трекеру
MAGNET_RE = re.compile(r"^magnet:\?xt=urn:btih:[a-zA-Z0-9]+", re.I)


def _tracker_get(url: str) -> str:
    """GET страницы трекера с браузерным User-Agent (без него часто 403)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/120.0 Safari/537.36"),
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=TORRENT_HTTP_TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def _search_torrents(query: str) -> list:
    """Скрейпит страницу поиска 1337x. Возвращает список раздач с путём к
    странице раздачи (detail) — magnet берём лениво при добавлении, чтобы
    поиск не делал по запросу на каждую строку. ⚠️ Хрупкая часть: трекер
    может сменить вёрстку/уйти за Cloudflare — тогда падаем в 502, а
    пользователь вставляет magnet вручную."""
    page = _tracker_get(f"{TRACKER_BASE}/search/{quote(query)}/1/")
    out = []
    for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        m = re.search(r'href="(/torrent/\d+/[^"]+/)"[^>]*>([^<]+)</a>', row)
        if not m:
            continue
        seeds = re.search(r'coll-2 seeds[^>]*>(\d+)', row)
        leech = re.search(r'coll-3 leeches[^>]*>(\d+)', row)
        size = re.search(r'coll-4 size[^>]*>([\d.,]+\s*[KMGTP]?i?B)', row)
        out.append({
            "title": html.unescape(m.group(2)).strip(),
            "detail": m.group(1),
            "size": size.group(1).strip() if size else "?",
            "seeders": int(seeds.group(1)) if seeds else 0,
            "leechers": int(leech.group(1)) if leech else 0,
        })
        if len(out) >= 30:
            break
    out.sort(key=lambda x: x["seeders"], reverse=True)  # больше сидов — выше
    return out


def _resolve_magnet(detail: str) -> str:
    """Достаёт magnet-ссылку со страницы конкретной раздачи. Источник узнаём по
    самому пути: 1337x отдаёт /torrent/…, rutracker — /viewtopic.php?t=… (его
    страницу открываем с кукой сессии, гостю magnet там не показывают).
    Константы rutracker — в блоке ниже."""
    if detail.startswith(RT_DETAIL_PREFIX):
        if not re.fullmatch(r"/viewtopic\.php\?t=\d+", detail):
            raise HTTPException(400, "Некорректная ссылка на раздачу")
        page = _rt_get(detail)
    elif detail.startswith("/torrent/"):
        page = _tracker_get(f"{TRACKER_BASE}{detail}")
    else:
        raise HTTPException(400, "Некорректная ссылка на раздачу")
    m = re.search(r'href="(magnet:\?xt=urn:btih:[^"]+)"', page)
    if not m:
        raise HTTPException(502, "Не удалось получить magnet-ссылку раздачи")
    return html.unescape(m.group(1))


def _resolve_torrent_source(magnet: str, detail: str) -> str:
    """magnet (ручной ввод) или detail (результат поиска) -> проверенный magnet.
    Общая логика для /api/torrent/files и /api/torrent (путь без token)."""
    magnet = (magnet or "").strip()
    if not magnet and detail:
        magnet = _resolve_magnet(detail.strip())
    if not MAGNET_RE.match(magnet):
        raise HTTPException(400, "Нужна корректная magnet-ссылка")
    return magnet


# --- Rutracker: второй источник поиска (нужен доступ к сайту) --------------
# Rutracker закрыт для РФ-адресов, то есть работает только на инстансе, у
# которого egress идёт через VPN. Какой именно это инстанс, приложение не знает
# и знать не должно: код на обеих машинах одинаковый, а видимость раздела
# решает проба соединения (_rt_probe) — по её результату /api/config говорит
# фронту, показывать карточку поиска или плашку «нужен VPN».
#
# Клиент пишем на stdlib, как и скрейпер 1337x выше: нужны ровно логин и разбор
# таблицы результатов — ради этого не тянем в проект requests+bs4+lxml.
# Скачивание переиспользует общий торрент-пайплайн без изменений: результат
# поиска несёт detail-путь, из которого _resolve_magnet берёт magnet.
# ⚠️ Только личный просмотр легального контента (дистрибутивы и т.п.).

RUTRACKER_BASE = "https://rutracker.org/forum"
RUTRACKER_LOGIN = os.environ.get("RUTRACKER_LOGIN", "")
RUTRACKER_PASSWORD = os.environ.get("RUTRACKER_PASSWORD", "")
RT_DETAIL_PREFIX = "/viewtopic.php?t="  # так отличаем раздачу rutracker от 1337x
RT_TIMEOUT = 20          # секунд на обычный запрос к сайту
RT_PROBE_TIMEOUT = 5     # секунд на пробу доступности: /api/config не ждёт сеть
RT_TTL = 600             # 10 минут — как часто перепроверяем доступность
RT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0 Safari/537.36"),
    "Accept-Language": "ru-RU,ru;q=0.9",
}

_RT_LOCK = threading.Lock()
_RT_OPENER = None        # общий opener с кукой сессии; None — ещё не логинились
# Кеш пробы: state — "ok" | "no_network" | "no_account" | "checking".
_RT_STATE = {"state": "checking", "at": 0.0}


def _rt_decode(raw: bytes) -> str:
    """Страницы rutracker отдаются в windows-1251. Без явного декодирования
    кириллица в названиях раздач превращается в мусор."""
    return raw.decode("cp1251", "replace")


def _rt_login():
    """Логинится и возвращает opener с кукой сессии. Гостю rutracker не
    показывает ни поиск, ни magnet, поэтому без логина смысла нет. Кука живёт
    только в памяти процесса. Пароль не логируем и не подставляем в текст
    ошибок — наружу уходят только свои формулировки."""
    if not (RUTRACKER_LOGIN and RUTRACKER_PASSWORD):
        raise HTTPException(503, "Аккаунт rutracker не настроен на сервере "
                                 "(RUTRACKER_LOGIN / RUTRACKER_PASSWORD).")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar))
    data = urlencode({"login_username": RUTRACKER_LOGIN,
                      "login_password": RUTRACKER_PASSWORD,
                      "login": "вход"}, encoding="cp1251").encode()
    req = urllib.request.Request(f"{RUTRACKER_BASE}/login.php", data=data,
                                  headers=RT_HEADERS)
    try:
        page = _rt_decode(opener.open(req, timeout=RT_TIMEOUT).read())
    except Exception:
        _RT_STATE.update(state="no_network", at=time.time())
        raise HTTPException(502, "Rutracker недоступен с этого сервера "
                                 "(нужен доступ через VPN).")
    # Успех виден по сессионной куке — это надёжнее, чем искать слова на
    # странице: разметка и язык интерфейса меняются, кука нет.
    if not any(c.name == "bb_session" for c in jar):
        raise HTTPException(
            502, "Rutracker просит капчу — зайди на сайт браузером и пройди её."
            if "captcha" in page.lower() else
            "Логин на rutracker не прошёл: проверь RUTRACKER_LOGIN/PASSWORD.")
    return opener


def _rt_get(path: str) -> str:
    """GET страницы rutracker с кукой сессии. Если сессия протухла (сайт снова
    показывает форму логина) — логинимся заново и повторяем ровно один раз."""
    global _RT_OPENER
    req = urllib.request.Request(RUTRACKER_BASE + path, headers=RT_HEADERS)
    for attempt in (1, 2):
        with _RT_LOCK:
            if _RT_OPENER is None:
                _RT_OPENER = _rt_login()
            opener = _RT_OPENER
        try:
            page = _rt_decode(opener.open(req, timeout=RT_TIMEOUT).read())
        except Exception:
            _RT_STATE.update(state="no_network", at=time.time())
            raise HTTPException(502, "Rutracker не ответил (нужен доступ "
                                     "через VPN или сайт лежит).")
        if 'name="login_password"' not in page:
            return page
        with _RT_LOCK:
            _RT_OPENER = None       # протухла — второй заход уже с новым логином
    raise HTTPException(502, "Не удалось войти на rutracker — сессия не держится.")


def _rt_size(n: int) -> str:
    """Размер раздачи человеку: меньше гигабайта показываем в мегабайтах,
    иначе «0.3 ГБ» на каждой второй раздаче."""
    return _gb(n) if n >= 1024 ** 3 else f"{n / 1024 ** 2:.0f} МБ"


def _rt_parse_rows(page: str) -> list:
    """Разбирает таблицу результатов rutracker. Форма ответа — ровно та же,
    что у _search_torrents (1337x): фронт и вся дальнейшая цепочка скачивания
    не различают источники. ⚠️ Хрупкая часть: сменится вёрстка — вернём пусто,
    тогда остаётся ручной magnet. Отделено от сети ради test_rutracker.py."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        m = re.search(r'<a[^>]+href="viewtopic\.php\?t=(\d+)"[^>]*>(.*?)</a>',
                       row, re.S)
        if not m:
            continue
        size = re.search(r'tor-size[^>]*>\s*<u>(\d+)</u>', row)
        seeds = re.search(r'seedmed[^>]*>\s*(\d+)', row)
        leech = re.search(r'leechmed[^>]*>\s*(\d+)', row)
        out.append({
            "title": html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip(),
            "detail": f"{RT_DETAIL_PREFIX}{m.group(1)}",
            "size": _rt_size(int(size.group(1))) if size else "?",
            "seeders": int(seeds.group(1)) if seeds else 0,
            "leechers": int(leech.group(1)) if leech else 0,
        })
        if len(out) >= 30:
            break
    out.sort(key=lambda x: x["seeders"], reverse=True)  # больше сидов — выше
    return out


def _search_rutracker(query: str) -> list:
    """Поиск раздач: страница результатов + разбор (см. _rt_parse_rows)."""
    return _rt_parse_rows(_rt_get(f"/tracker.php?nm={quote(query)}"))


def _rt_probe() -> str:
    """Одна проба: пускает ли сеть этой машины на rutracker. Логин здесь не
    делаем — вопрос ровно один, есть ли доступ (на инстансе без VPN его нет).
    HTTPS выбран намеренно: подменённый DNS или заглушка провайдера дадут
    ошибку TLS, а не ложный 200."""
    if not (RUTRACKER_LOGIN and RUTRACKER_PASSWORD):
        return "no_account"
    req = urllib.request.Request(f"{RUTRACKER_BASE}/index.php",
                                  headers=RT_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=RT_PROBE_TIMEOUT) as r:
            return "ok" if r.status == 200 else "no_network"
    except Exception:
        return "no_network"


def _rt_refresh():
    _RT_STATE.update(state=_rt_probe(), at=time.time())


def rutracker_state() -> str:
    """Состояние для фронта, всегда мгновенно: отдаём кеш, а протухший кеш
    обновляем в фоне — /api/config не должен ждать сеть. Отметку времени
    двигаем до запуска пробы, чтобы параллельные запросы не наплодили потоков.
    """
    if time.time() - _RT_STATE["at"] > RT_TTL:
        _RT_STATE["at"] = time.time()
        threading.Thread(target=_rt_refresh, daemon=True).start()
    return _RT_STATE["state"]


# Первая проба — сразу при старте, в фоне: к моменту, когда кто-то откроет
# страницу, состояние обычно уже известно и плашка не мигает «проверяю…».
threading.Thread(target=_rt_refresh, daemon=True).start()


def _bytes_from_aria2(s: str):
    """'5.2MiB' → байты (для speed/размера из вывода aria2c). None если не разобрать."""
    m = re.match(r"([\d.]+)\s*([KMGTP]?)i?B", s, re.I)
    if not m:
        return None
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3,
            "T": 1024 ** 4, "P": 1024 ** 5}
    return int(float(m.group(1)) * mult.get(m.group(2).upper(), 1))


def _seconds_from_aria2(s: str):
    """'3m30s' / '1h2m' / '45s' → секунды. None если пусто."""
    total = sum(int(n) * {"h": 3600, "m": 60, "s": 1}[u]
                for n, u in re.findall(r"(\d+)([hms])", s))
    return total or None


def _capture_magnet_metadata(job_dir: Path, meta_target: Path):
    """Как только aria2 (--bt-save-metadata) получает .torrent-метаданные
    magnet-раздачи, переименовывает их в канонический .meta.torrent — чтобы
    раздачу, добавленную голым magnet, можно было докачать/возобновить после
    краша так же, как обычную .torrent-раздачу (иначе метаданных нигде нет и
    восстановить список файлов после рестарта сервиса нельзя)."""
    if meta_target.exists():
        return
    for p in job_dir.glob("*.torrent"):
        p.replace(meta_target)
        return


def _maybe_continue_unselected(job_id: str, job_dir: Path, meta_target: Path):
    """Если раздача добавлена с флагом «докачать остальное автоматически»
    (.auto_rest) — после того как выбранные файлы полностью докачаны, сама
    добавляет в закачку оставшиеся невыбранные файлы (как обычная ручная
    докачка). Если очередь занята — ничего не делает, файлы остаются
    доступны для ручной докачки, как и раньше."""
    if not (job_dir / ".auto_rest").exists() or not meta_target.is_file():
        return
    selected = _selected_indices(job_dir)
    if selected is None:
        return  # раздача качалась целиком (без выбора) — докачивать нечего
    try:
        all_indices = {f["index"] for f in _torrent_file_list(meta_target)}
    except Exception:
        return
    # Уехавшее в библиотеку (файлов на сервере нет, но они скачаны) —
    # не «оставшееся»: иначе авто-докачка качает их по второму разу.
    remaining = all_indices - selected - _published_indices(job_dir) - _paused_indices(job_dir)
    if not remaining:
        return
    if _count_active(JOBS, JOBS_LOCK,
                     ("queued", "downloading", "processing")) >= JOB_CEILING:
        return
    with JOBS_LOCK:
        if (job_dir / ".paused").exists() or JOBS[job_id].get("state") != "done" or JOBS[job_id].get("deleting"):
            return
        selected = _selected_indices(job_dir)
        if selected is None:
            return
        remaining = all_indices - selected - _published_indices(job_dir) - _paused_indices(job_dir)
        if not remaining:
            return
        select = sorted(selected | remaining)
        _write_indices(job_dir / ".selected", set(select))
        JOBS[job_id].update(state="queued", percent=None, speed=None,
                            eta=None, filename=None, error=None, cancel=False)
    _run_torrent(job_id, str(meta_target), select=select)


def _finish_pause(job_id: str, source: str):
    """aria2 остановлен по флагу pause. Если паузу поставила докачка на лету
    (add_files — см. /api/torrent/{job_id}/add-files), сразу перезапускаем
    раздачу с расширенным списком файлов: aria2 продолжит уже качавшийся
    файл с того же места по своему .aria2-контрольнику, перерыв — пара
    секунд. Иначе это обычная пауза, ждём кнопки «Продолжить».

    ponytail: перезапуск процесса вместо aria2 RPC — добавить файл в живую
    закачку без рестарта умеет только демон aria2c --enable-rpc; поднимать
    его ради одной кнопки не стали. Рекурсия ровно на один уровень за
    нажатие (нажатия копятся в один набор, см. add-files), апгрейд — RPC,
    если понадобится добавлять файлы пачками во время многочасовой раздачи."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is None:
            return None
        add = job.pop("add_files", None)
        if job.get("deleting"):
            add = None
        if add is not None:
            _write_indices(_job_dir(job_id) / ".selected", add)
        if add is not None and add and not (_job_dir(job_id) / ".paused").exists():
            job.update(state="queued", percent=None, speed=None, eta=None,
                       filename=None, error=None, pause=False, cancel=False)
        else:
            job.update(state="paused", speed=None, eta=None, pause=False)
    if add is not None and add and not (_job_dir(job_id) / ".paused").exists():
        return _run_torrent(job_id, source, sorted(add))
    return None


def _run_torrent(job_id: str, source: str, select=None, auto_rest: bool = False,
                  check_integrity: bool = False):
    """Качает раздачу через aria2c в папку задачи, обновляя те же поля JOBS,
    что и _run_download (state/percent/speed/eta/total) — чтобы фронтовый
    poll() работал без изменений. Уважает job['cancel'] и job['pause'].

    source — либо magnet-ссылка (старый путь, качаем всё), либо путь к уже
    скачанному .torrent-файлу (после предпросмотра списка файлов, или из
    job_dir/.meta.torrent при повторном запуске через «докачать»/«возобновить»)
    — тогда select задаёт список 1-based индексов файлов для --select-file.
    auto_rest=True помечает задачу для _maybe_continue_unselected (маркер на
    диске переживает рестарт сервиса, поэтому повторные вызовы — резюм,
    докачка, авто-резюм при старте — его не передают, он читается с диска).
    check_integrity=True добавляет aria2 --check-integrity=true (перечитать
    хэш уже скачанных кусков) — используется и вручную (кнопка «Перечитать
    хэш»), и один раз автоматически сразу после обычной докачки (см. ниже),
    поэтому сам себя не рекурсирует дважды."""
    proc = None
    job_dir = None
    meta_dir_to_clean = None
    try:
        _require_library()
        job_dir = _job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        # Маркер: эта папка — торрент-задача, автоочистка (_cleanup_loop) её не трогает.
        (job_dir / ".torrent_job").touch()
        (job_dir / ".managed").touch()
        # После паузы и рестарта прогресс staging читается из актуальной
        # карты aria2. Из старой проверки берём только публикации.
        if (job_dir / ".verified").is_file():
            (job_dir / ".verified").replace(job_dir / ".verified.previous")
        if auto_rest:
            (job_dir / ".auto_rest").touch()
        is_magnet = source.startswith("magnet:")
        # .torrent-метаданные и список выбранных файлов сохраняем в самой папке
        # задачи (а не во временной .meta/<token>/, которую раньше стирали сразу
        # после старта) — это единственный способ узнать полный список файлов
        # раздачи (включая пропущенные) для живого статуса и для «докачать».
        meta_target = job_dir / ".meta.torrent"
        if not is_magnet and Path(source).resolve() != meta_target.resolve():
            shutil.copyfile(source, meta_target)
            meta_dir_to_clean = Path(source).parent
            source = str(meta_target)
        if select is None:
            select = _selected_indices(job_dir)
        if meta_target.is_file():
            published = _published_map(job_dir)
            present = {f["index"] for f in _torrent_file_list(meta_target)
                       if f["path"] in published
                       and (SHARE_PATH / published[f["path"]]).is_file()}
            if present:
                if select is None:
                    select = {f["index"] for f in _torrent_file_list(meta_target)}
                select = sorted(set(select) - present)
        if select is not None:
            select = sorted(set(select))
            pending = job_dir / ".selected.part"
            pending.write_text(",".join(str(i) for i in select))
            pending.replace(job_dir / ".selected")
        cmd = [
            ARIA2_BIN,
            "--dir", str(job_dir),
            "--seed-time=0",              # не раздаём после докачки — сразу выходим
            "--summary-interval=1",       # строка прогресса раз в секунду
            "--auto-save-interval=5",     # обновлять карту готовых фрагментов
            "--console-log-level=warn",
            "--file-allocation=none",     # не преаллоцируем весь размер на диск
            "--bt-stop-timeout=300",      # 5 мин без пиров — прекращаем
        ]
        if is_magnet:
            cmd.append("--follow-torrent=mem")
            # Сохранить .torrent-метаданные раздачи на диск, как только они
            # получены от пиров/трекера — без этого голый magnet нельзя ни
            # докачать, ни возобновить после краша (см. _capture_magnet_metadata).
            cmd.append("--bt-save-metadata=true")
        if select:
            cmd.append("--select-file=" + ",".join(str(i) for i in select))
        if check_integrity:
            cmd.append("--check-integrity=true")
        cmd.append(source)
        if select != []:
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1)
            except FileNotFoundError:
                raise RuntimeError("aria2 не установлен на сервере (нужен apt install aria2).")

        with JOBS_LOCK:
            JOBS[job_id].update(state="downloading", error=None, in_library=False)

        for line in proc.stdout if proc else []:
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if not job or job.get("cancel") or job.get("pause"):
                    break
            m = re.search(r"\((\d+)%\)", line)
            if not m:
                continue
            spd = re.search(r"DL:([\d.]+\s*[KMGTP]?i?B)", line)
            eta = re.search(r"ETA:([0-9hms]+)", line)
            tot = re.search(r"/([\d.]+\s*[KMGTP]?i?B)\(", line)
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and not job.get("cancel") and not job.get("pause"):
                    job.update(
                        state="downloading",
                        percent=int(m.group(1)),
                        speed=_bytes_from_aria2(spd.group(1)) if spd else None,
                        eta=_seconds_from_aria2(eta.group(1)) if eta else None,
                        total=_bytes_from_aria2(tot.group(1)) if tot else None)
            if is_magnet:
                _capture_magnet_metadata(job_dir, meta_target)

        with JOBS_LOCK:
            cancelled = JOBS.get(job_id, {}).get("cancel")
            paused = JOBS.get(job_id, {}).get("pause")
        if cancelled:
            if proc:
                proc.terminate()
            try:
                if proc:
                    proc.wait(timeout=10)
            except Exception:
                if proc:
                    proc.kill()
                    proc.wait()
            shutil.rmtree(job_dir, ignore_errors=True)
            with JOBS_LOCK:
                JOBS[job_id].update(state="cancelled", filename=None)
            return
        if paused:
            # В отличие от отмены — файлы на диске не трогаем, aria2
            # корректно допишет свой .aria2-контрольный файл при terminate()
            # (SIGTERM), поэтому «Продолжить» (/resume) докачает с этого места.
            if proc:
                proc.terminate()
            try:
                if proc:
                    proc.wait(timeout=10)
            except Exception:
                if proc:
                    proc.kill()
                    proc.wait()
            return _finish_pause(job_id, source)

        if proc:
            code = proc.wait()
            if is_magnet:
                _capture_magnet_metadata(job_dir, meta_target)
            # При проверенном возобновлении код 13 ведёт к локальной SHA-1-проверке ниже.
            if code != 0 and not (check_integrity and code == 13):
                raise RuntimeError(f"aria2 завершился с ошибкой (код {code}). Можно возобновить загрузку.")
        with JOBS_LOCK:
            JOBS[job_id].update(state="checking", percent=None, speed=None, eta=None)
        _verify_torrent_data(job_dir)
        with JOBS_LOCK:
            JOBS[job_id].update(state="processing")
        rows = _torrent_status_files(job_dir)
        if any(r["selected"] and not r["done"] for r in rows):
            _publish_verified_selection(job_dir, rows)
        real = _torrent_ready_files(job_dir)
        total_size = sum(p.stat().st_size for p in real)
        if not _drain_torrent_to_library(job_id, job_dir):
            raise RuntimeError("Не удалось опубликовать раздачу в библиотеку. Можно возобновить загрузку.")
        with JOBS_LOCK:
            JOBS[job_id].update(state="done", percent=100, filename=None,
                                size=total_size, in_library=True, error=None,
                                speed=None, eta=None)
        # «Докачать» могли нажать в последние секунды загрузки — когда флаг
        # паузы уже никто не прочитает (цикл вывода aria2 закончился). Тогда
        # добираем список здесь, иначе нажатие пропало бы молча.
        with JOBS_LOCK:
            pending_add = bool((JOBS.get(job_id) or {}).get("add_files"))
        if pending_add:
            return _finish_pause(job_id, source)
        # Выбранные файлы готовы — если раньше стоял флаг «докачать остальное
        # автоматически», сейчас самое время добавить в закачку остальное.
        _maybe_continue_unselected(job_id, job_dir, meta_target)
    except Exception as e:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:
            pass
        with JOBS_LOCK:
            cancelled = JOBS.get(job_id, {}).get("cancel")
            paused = JOBS.get(job_id, {}).get("pause")
        if cancelled and job_dir is not None:
            shutil.rmtree(job_dir, ignore_errors=True)
            with JOBS_LOCK:
                JOBS[job_id].update(state="cancelled", filename=None)
        elif paused:
            _finish_pause(job_id, source)
        else:
            traceback.print_exc()
            with JOBS_LOCK:
                JOBS[job_id].update(state="error", error=str(getattr(e, "detail", e))[:200],
                                    percent=None, speed=None, eta=None, in_library=False)
    finally:
        # meta_dir_to_clean — временная .meta/<token>/ с исходным .torrent,
        # который мы уже скопировали в job_dir/.meta.torrent; саму временную
        # папку больше не храним. При повторном запуске (см. «докачать»)
        # source уже указывает на job_dir/.meta.torrent — чистить нечего.
        if meta_dir_to_clean:
            shutil.rmtree(meta_dir_to_clean, ignore_errors=True)


class TorrentRequest(BaseModel):
    magnet: str = ""   # прямая magnet-ссылка (ручной ввод)
    detail: str = ""   # ИЛИ путь к раздаче из результатов поиска
    token: str = ""    # ИЛИ токен предпросмотра файлов (/api/torrent/files)
    files: list[int] = []  # какие файлы качать (1-based индексы), с token
    auto_rest: bool = False  # докачать остальные файлы раздачи автоматически
                              # после выбранных (имеет смысл только с token)


def _check_query(q: str) -> str:
    """Общая проверка поискового запроса для обоих источников."""
    q = (q or "").strip()
    if len(q) < 2:
        raise HTTPException(400, "Слишком короткий запрос")
    if len(q) > 200:
        raise HTTPException(400, "Слишком длинный запрос")
    return q


@app.get("/api/torrent/search", dependencies=[Depends(check_password)])
def torrent_search(q: str):
    try:
        return {"results": _search_torrents(_check_query(q))}
    except HTTPException:
        raise
    except Exception:
        traceback.print_exc()
        raise HTTPException(
            502, "Поиск сейчас недоступен (трекер не ответил или сменил "
                 "вёрстку). Можно вставить magnet-ссылку вручную.")


@app.get("/api/rutracker/search", dependencies=[Depends(check_password)])
def rutracker_search(q: str):
    """Второй источник поиска. Работает только там, где до сайта дотягивается
    сеть; на инстансе без VPN фронт эту карточку не показывает вовсе
    (состояние приходит в /api/config)."""
    try:
        return {"results": _search_rutracker(_check_query(q))}
    except HTTPException:
        raise
    except Exception:
        traceback.print_exc()
        raise HTTPException(
            502, "Поиск по rutracker не удался (сайт не ответил или сменил "
                 "вёрстку). Можно вставить magnet-ссылку вручную.")


def _bdecode(data: bytes, i: int = 0):
    """Мини-декодер bencode (.torrent) — нужны только int/bytes/list/dict,
    без внешней зависимости. Возвращает (значение, позиция-после)."""
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c == b"l":
        i += 1
        out = []
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    colon = data.index(b":", i)
    length = int(data[i:colon])
    start = colon + 1
    return data[start:start + length], start + length


def _torrent_file_list(torrent_path: Path) -> list[dict]:
    """Список файлов раздачи (path, size) из .torrent-файла, в том порядке,
    в котором aria2 их нумерует для --select-file (1-based). path — реальный
    путь на диске относительно job_dir: для многофайловой раздачи aria2
    кладёт файлы в подпапку с именем раздачи, поэтому добавляем её к path."""
    info, _ = _bdecode(torrent_path.read_bytes())
    info = info[b"info"]
    if b"files" in info:
        root = info[b"name"].decode("utf-8", "replace")
        files = []
        for f in info[b"files"]:
            path = "/".join(p.decode("utf-8", "replace") for p in f[b"path"])
            files.append({"path": f"{root}/{path}", "size": f[b"length"]})
    else:
        files = [{"path": info[b"name"].decode("utf-8", "replace"),
                  "size": info[b"length"]}]
    return [dict(f, index=i) for i, f in enumerate(files, start=1)]


def _torrent_piece_progress(job_dir: Path, files: list[dict]) -> dict[int, int]:
    """Байты проверенных фрагментов по файлам из контрольного файла aria2."""
    try:
        data = (job_dir / ".meta.torrent").read_bytes()
        if data[:1] != b"d":
            return {}
        pos = 1
        while data[pos:pos + 1] != b"e":
            key, pos = _bdecode(data, pos)
            start = pos
            value, pos = _bdecode(data, pos)
            if key == b"info":
                info = value
                info_hash = hashlib.sha1(data[start:pos]).digest()
                break
        else:
            return {}
        name = info[b"name"].decode("utf-8", "replace")
        if name in ("", ".", "..") or "/" in name or "\\" in name:
            return {}
        control = _checked_work_path(job_dir / (name + ".aria2"), job_dir)
        with control.open("rb") as f:
            raw = f.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024 or len(raw) < 34 or raw[:2] != b"\x00\x01":
            return {}
        hash_len = int.from_bytes(raw[6:10], "big")
        offset = 10 + hash_len
        if hash_len != 20 or raw[10:offset] != info_hash or len(raw) < offset + 24:
            return {}
        piece = int.from_bytes(raw[offset:offset + 4], "big")
        total = int.from_bytes(raw[offset + 4:offset + 12], "big")
        length = int.from_bytes(raw[offset + 20:offset + 24], "big")
        bits = raw[offset + 24:offset + 24 + length]
        if (piece <= 0 or piece != info[b"piece length"] or total != sum(f["size"] for f in files)
                or len(info[b"pieces"]) != ((total + piece - 1) // piece) * 20
                or length != ((total + piece - 1) // piece + 7) // 8 or len(bits) != length):
            return {}
        result, start = {}, 0
        for file in files:
            end = start + file["size"]
            result[file["index"]] = sum(
                min(end, (i + 1) * piece) - max(start, i * piece)
                for i in range(start // piece, (end + piece - 1) // piece)
                if bits[i // 8] & (0x80 >> (i % 8)))
            start = end
        return result
    except (OSError, ValueError, KeyError, IndexError, TypeError, HTTPException):
        return {}


def _torrent_data_paths(job_dir: Path, files: list[dict]) -> list[Path]:
    published = _published_map(job_dir)
    paths = []
    for f in files:
        path = _checked_work_path(job_dir / f["path"], job_dir)
        if f["path"] in published and SHARE_PATH:
            name = published[f["path"]]
            if not isinstance(name, str) or Path(name).name != name:
                raise ValueError("Некорректная карта библиотеки")
            # aria2 может создать разреженный хвост предыдущей серии.
            original = _safe_share_file(name)
            if original.is_file() or not path.is_file():
                path = original
        paths.append(path)
    return paths


def _torrent_signatures(paths: list[Path]) -> list:
    signatures = []
    for p in paths:
        try:
            s = p.stat()
            signatures.append([s.st_size, s.st_mtime_ns])
        except FileNotFoundError:
            signatures.append(None)
    return signatures


def _torrent_verified_progress(job_dir: Path, files: list[dict]) -> dict[int, int]:
    try:
        verified = job_dir / ".verified"
        previous = not verified.is_file()
        if previous:
            verified = job_dir / ".verified.previous"
        saved = json.loads(verified.read_text(encoding="utf-8"))
        if saved["meta"] != hashlib.sha256((job_dir / ".meta.torrent").read_bytes()).hexdigest():
            return {}
        paths = _torrent_data_paths(job_dir, files)
        current = _torrent_signatures(paths)
        progress = {int(k): int(v) for k, v in saved["progress"].items()}
        if not previous and saved["signatures"] == current:
            return progress
        # Изменения в staging не отменяют уже проверенную публикацию.
        return {f["index"]: f["size"] for f, path, old, new in
                zip(files, paths, saved["signatures"], current)
                if old == new and new and path.parent == SHARE_PATH
                and progress.get(f["index"]) == f["size"]}
    except (OSError, ValueError, KeyError, TypeError, HTTPException):
        return {}


def _verify_torrent_data(job_dir: Path):
    """Проверяет SHA-1 каждого куска локально, без запуска сетевой загрузки."""
    meta = (job_dir / ".meta.torrent").read_bytes()
    torrent, end = _bdecode(meta)
    if end != len(meta):
        raise ValueError("Некорректные метаданные торрента")
    info = torrent[b"info"]
    piece = info[b"piece length"]
    hashes = info[b"pieces"]
    files = _torrent_file_list(job_dir / ".meta.torrent")
    total = sum(f["size"] for f in files)
    if not isinstance(piece, int) or piece <= 0 or len(hashes) != ((total + piece - 1) // piece) * 20:
        raise ValueError("Некорректная карта хэшей торрента")
    paths = _torrent_data_paths(job_dir, files)
    signatures = _torrent_signatures(paths)
    progress = {f["index"]: 0 for f in files}
    offsets = []
    start = 0
    for f in files:
        offsets.append(start)
        start += f["size"]
    first = 0
    for n in range((total + piece - 1) // piece):
        start, end = n * piece, min(total, (n + 1) * piece)
        while first < len(files) and offsets[first] + files[first]["size"] <= start:
            first += 1
        digest = hashlib.sha1()
        overlaps = []
        valid = True
        i = first
        while i < len(files) and offsets[i] < end:
            f, path, offset = files[i], paths[i], offsets[i]
            i += 1
            a, b = max(start, offset), min(end, offset + f["size"])
            if a >= b:
                continue
            overlaps.append((f["index"], b - a))
            try:
                with path.open("rb") as stream:
                    stream.seek(a - offset)
                    remaining = b - a
                    while remaining:
                        chunk = stream.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            valid = False
                            break
                        digest.update(chunk)
                        remaining -= len(chunk)
            except FileNotFoundError:
                valid = False
            if not valid:
                break
        if valid and digest.digest() == hashes[n * 20:(n + 1) * 20]:
            for index, size in overlaps:
                progress[index] += size
    if signatures != _torrent_signatures(paths):
        raise RuntimeError("Файлы изменились во время проверки; повторите её")
    data = {"meta": hashlib.sha256(meta).hexdigest(), "signatures": signatures, "progress": progress}
    pending = job_dir / ".verified.part"
    pending.write_text(json.dumps(data), encoding="utf-8")
    pending.replace(job_dir / ".verified")
    (job_dir / ".verified.previous").unlink(missing_ok=True)


def _selected_indices(job_dir: Path):
    """1-based индексы файлов, выбранных при старте/докачке раздачи (см.
    _run_torrent). None — раздача скачивалась без выбора (весь торрент),
    тогда все файлы на диске считаются выбранными."""
    f = job_dir / ".selected"
    if not f.is_file():
        return None
    return {int(x) for x in f.read_text().split(",") if x.strip()}


def _paused_indices(job_dir: Path) -> set:
    path = job_dir / ".paused_files"
    return {int(x) for x in path.read_text().split(",") if x.strip()} if path.is_file() else set()


def _write_indices(path: Path, indices: set):
    pending = path.with_name(path.name + ".part")
    pending.write_text(",".join(str(i) for i in sorted(indices)))
    pending.replace(path)


def _natkey(s: str):
    """Ключ «человеческой» сортировки имён: S01E2 раньше S01E10 (цифры
    сравниваем как числа, а не как строки)."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _torrent_status_files(job_dir: Path) -> list[dict]:
    """Файлы раздачи с признаком done (см. _file_done — уже докачан, а не
    вся раздача целиком) и selected (участвует в текущей загрузке). Если для
    задачи сохранены .meta.torrent-метаданные, в список попадают и ещё не
    выбранные файлы (size есть, done=False, selected=False) — их можно
    докачать через /api/torrent/{job_id}/add-files.

    У каждой строки есть state — что с файлом прямо сейчас:
      done        — лежит готовым на сервере;
      library     — на сервере его нет, он уехал в SMB-витрину (lib — имя
                    файла там), см. _drain_torrent_to_library;
      gone        — уехал в витрину, но оттуда его удалили вручную: качать
                    заново или нет, решает человек;
      downloading — выбран и ещё качается;
      skipped     — при старте не выбирали, можно докачать."""
    meta = job_dir / ".meta.torrent"
    try:
        expected = _torrent_file_list(meta)
        paths = _torrent_data_paths(job_dir, expected)
    except (OSError, ValueError, KeyError, IndexError, TypeError, HTTPException):
        return []
    progress = _torrent_verified_progress(job_dir, expected)
    with JOBS_LOCK:
        job_state = (JOBS.get(job_dir.name) or {}).get("state")
    if not (job_dir / ".verified").exists():
        live = _torrent_piece_progress(job_dir, expected)
        progress.update({f["index"]: live[f["index"]] for f, path in zip(expected, paths)
                         if path.parent != SHARE_PATH and f["index"] in live})
    selected = _selected_indices(job_dir)
    paused = _paused_indices(job_dir)
    published = _published_map(job_dir)
    checking = job_state == "checking"
    rows = []
    for f, path in zip(expected, paths):
        index, size = f["index"], f["size"]
        is_selected = selected is None or index in selected
        lib = published.get(f["path"])
        exists = path.is_file()
        known = index in progress
        downloaded = min(size, progress[index]) if known else None
        done = known and downloaded == size and exists and path.stat().st_size >= size
        if checking:
            state = "checking"
        elif lib and not exists:
            state = "gone"
        elif done:
            state = "library" if lib and SHARE_PATH and path.parent == SHARE_PATH else "done"
        elif index in paused or (job_dir / ".paused").exists() and is_selected:
            state = "paused" if known else "unknown"
        elif not is_selected and not lib:
            state = "skipped"
        else:
            state = "downloading" if known else "unknown"
        rows.append({"path": f["path"], "size": size, "downloaded": downloaded,
                     "done": done, "percent": (100 if done else min(99, downloaded * 100 // size) if size and known else None),
                     "index": index, "selected": is_selected, "paused": index in paused,
                     "state": state, "lib": lib})
    return rows

# Предпросмотр файлов раздачи: magnet -> (только метаданные) -> .torrent на
# диске -> список файлов. Токен живёт до TORRENT_META_TTL или до фактического
# скачивания (torrent_add забирает и стирает запись).
TORRENT_META: dict[str, dict] = {}
TORRENT_META_LOCK = threading.Lock()
TORRENT_META_TTL = 1800  # 30 минут — если так и не скачали, чистим за собой
TORRENT_META_DIR = (STAGING_DIR / ".meta") if STAGING_DIR else DOWNLOAD_DIR / ".meta"


def _prune_torrent_meta():
    _checked_work_path(TORRENT_META_DIR, SHARE_PATH or DOWNLOAD_DIR)
    now = time.time()
    with TORRENT_META_LOCK:
        stale = [t for t, v in TORRENT_META.items()
                 if now - v["created"] > TORRENT_META_TTL]
        for t in stale:
            TORRENT_META.pop(t, None)
    for t in stale:
        d = _checked_work_path(TORRENT_META_DIR / t, SHARE_PATH or DOWNLOAD_DIR)
        shutil.rmtree(d, ignore_errors=True)


@app.post("/api/torrent/files", dependencies=[Depends(check_password)])
def torrent_files_preview(req: TorrentRequest):
    _require_library()
    magnet = _resolve_torrent_source(req.magnet, req.detail)
    _require_disk_space()
    _prune_torrent_meta()
    token = uuid.uuid4().hex[:12]
    meta_dir = _checked_work_path(TORRENT_META_DIR / token, SHARE_PATH or DOWNLOAD_DIR)
    meta_dir.mkdir(parents=True, exist_ok=True)
    cmd = [ARIA2_BIN, "--dir", str(meta_dir),
           "--bt-metadata-only=true", "--bt-save-metadata=true",
           "--console-log-level=warn", magnet]
    try:
        subprocess.run(cmd, timeout=25, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        shutil.rmtree(meta_dir, ignore_errors=True)
        raise HTTPException(
            500, "aria2 не установлен на сервере (нужен apt install aria2).")
    except subprocess.TimeoutExpired:
        shutil.rmtree(meta_dir, ignore_errors=True)
        raise HTTPException(
            504, "Не удалось получить список файлов (нет пиров/метаданных). "
                 "Можно скачать раздачу целиком без выбора файлов.")
    found = list(meta_dir.glob("*.torrent"))
    if not found:
        shutil.rmtree(meta_dir, ignore_errors=True)
        raise HTTPException(
            502, "Не удалось получить метаданные раздачи. "
                 "Можно скачать раздачу целиком без выбора файлов.")
    try:
        files = _torrent_file_list(found[0])
    except Exception:
        shutil.rmtree(meta_dir, ignore_errors=True)
        raise HTTPException(502, "Не удалось разобрать метаданные раздачи.")
    with TORRENT_META_LOCK:
        TORRENT_META[token] = {"torrent_path": str(found[0]), "created": time.time()}
    return {"token": token, "files": files,
            "total_size": sum(f["size"] for f in files)}


def _selected_size(torrent_path: str, select=None) -> int:
    """Сколько байт займут выбранные файлы раздачи (select — 1-based индексы,
    None — вся раздача). 0, если метаданных нет или они не читаются: для
    голого magnet размер заранее не известен, тогда проверяем только запас
    свободного места."""
    if not torrent_path or torrent_path.startswith("magnet:"):
        return 0
    try:
        files = _torrent_file_list(Path(torrent_path))
    except Exception:
        return 0
    return sum(f["size"] for f in files
               if select is None or f["index"] in set(select))


@app.post("/api/torrent", dependencies=[Depends(check_password)])
def torrent_add(req: TorrentRequest):
    _require_library()
    source = None
    select = None
    if req.token:
        with TORRENT_META_LOCK:
            meta = TORRENT_META.pop(req.token, None)
        if not meta:
            raise HTTPException(
                400, "Список файлов устарел — обновите его и выберите заново.")
        if not req.files:
            shutil.rmtree(Path(meta["torrent_path"]).parent, ignore_errors=True)
            raise HTTPException(400, "Выберите хотя бы один файл")
        source = meta["torrent_path"]
        select = sorted(set(req.files))
        title = _torrent_root_name(source)
    else:
        source = _resolve_torrent_source(req.magnet, req.detail)
        title = _magnet_name(source)
    # Размер выбранных файлов известен заранее (метаданные уже на диске) —
    # проверяем место сразу, а не ловим забитый диск посреди закачки.
    _require_disk_space(_selected_size(source, select))
    if _count_active(JOBS, JOBS_LOCK,
                     ("queued", "downloading", "processing")) >= JOB_CEILING:
        raise HTTPException(429, "Сейчас слишком много загрузок — попробуйте позже.")
    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "state": "queued", "percent": None, "speed": None,
            "eta": None, "title": title or "Торрент", "filename": None,
            "error": None, "cancel": False, "total": None, "size": None,
            "type": "torrent",
        }
    threading.Thread(
        target=_run_torrent,
        args=(job_id, source, select),
        kwargs={"auto_rest": req.auto_rest and bool(req.token)},
        daemon=True).start()
    return {"job_id": job_id}


@app.get("/api/torrent/{job_id}/files", dependencies=[Depends(check_password)])
def torrent_job_files(job_id: str):
    """Файлы торрент-задачи с живым статусом (done/selected) — читаем с
    диска, а не из JOBS, чтобы список был виден и после рестарта, и опрашиваем
    почаще во время загрузки, чтобы видеть, какие файлы уже готовы."""
    safe = job_id
    job_dir = _job_dir(safe)
    if not job_dir.is_dir():
        raise HTTPException(404, "Задача не найдена")
    files = _torrent_status_files(job_dir)
    return {"files": files}


class TorrentFileActionRequest(BaseModel):
    path: str


class TorrentAddFilesRequest(BaseModel):
    files: list[int] = []


class TorrentDeleteRequest(BaseModel):
    delete_files: bool = False


@contextmanager
def _torrent_operation(job_id: str):
    with JOBS_LOCK:
        created = job_id not in JOBS
        job = JOBS.setdefault(job_id, {"type": "torrent"})
        if job.get("mutating") or job.get("deleting") or job.get("state") == "checking":
            raise HTTPException(409, "Раздача занята")
        job["mutating"] = True
    try:
        yield
    finally:
        with JOBS_LOCK:
            if JOBS.get(job_id) is job:
                job.pop("mutating", None)
                if created:
                    JOBS.pop(job_id, None)


@app.post("/api/torrent/{job_id}/delete-file", dependencies=[Depends(check_password)])
def torrent_delete_file(job_id: str, req: TorrentFileActionRequest):
    """Удаляет один файл раздачи (не всю задачу) — например, ненужную серию."""
    with _torrent_operation(job_id):
        safe = job_id
        with JOBS_LOCK:
            if JOBS.get(safe, {}).get("state") == "checking":
                raise HTTPException(409, "Дождитесь окончания проверки")
        job_dir = _job_dir(safe)
        if not job_dir.is_dir():
            raise HTTPException(404, "Задача не найдена")
        base = job_dir.resolve()
        target = (job_dir / req.path).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            raise HTTPException(400, "Некорректный путь")
        _checked_work_path(job_dir / req.path, job_dir)
        if not target.is_file():
            raise HTTPException(404, "Файл не найден")
        rel = str(target.relative_to(base)).replace("\\", "/")
        sizes = _torrent_expected_sizes(job_dir)
        expected = sizes.get(rel, sizes.get(target.name))
        if not any(row["path"] == rel and row["done"] for row in _torrent_status_files(job_dir)):
            raise HTTPException(409, "Файл ещё скачивается — дождитесь завершения")
        target.unlink()
        _play_cache_path(target).unlink(missing_ok=True)   # remux-кэш плеера, если был
        return {"ok": True}


@app.post("/api/torrent/{job_id}/add-files", dependencies=[Depends(check_password)])
def torrent_add_files(job_id: str, req: TorrentAddFilesRequest):
    """Докачивает ранее пропущенные файлы раздачи: перезапускает aria2c в той
    же папке задачи с расширенным списком --select-file. Уже готовые файлы
    aria2 не перекачивает (проверяет по данным на диске), качаются только
    новые. Работает только для задач, у которых сохранены .meta.torrent
    (то есть скачивание шло через выбор файлов, а не «скачать всё как есть»).

    Раздача прямо сейчас качается — тоже не проблема: файл добавляется на
    лету (раньше тут был отказ 409 «Раздача уже качается», и докачать вторую
    серию, пока идёт первая, было нельзя). Помечаем задачу на перезапуск с
    расширенным списком, останавливаем aria2 тем же флагом pause и сразу
    поднимаем заново — прогресс качающегося файла не теряется, см.
    _finish_pause."""
    safe = job_id
    job_dir = _job_dir(safe)
    meta = job_dir / ".meta.torrent"
    if not job_dir.is_dir() or not meta.is_file():
        raise HTTPException(400, "Для этой раздачи докачка недоступна")
    rows = _torrent_status_files(job_dir)
    with JOBS_LOCK:
        active = (JOBS.get(safe) or {}).get("state") in ("queued", "downloading", "processing")
    if not active and (not rows or any(row["state"] == "unknown" for row in rows if row["selected"] or row["paused"])):
        raise HTTPException(409, "Сначала проверьте хэши раздачи")
    add = set(req.files)
    if not add:
        raise HTTPException(400, "Не выбраны файлы для докачки")
    valid = {f["index"] for f in _torrent_file_list(meta)}
    if not add <= valid:
        raise HTTPException(400, "Некорректные номера файлов")
    # Место нужно только под ДОбавленные файлы — уже скачанные лежат на диске.
    remaining = sum(max(0, r["size"] - (r["downloaded"] or 0))
                    for r in rows if r["index"] in add)
    _require_disk_space(remaining if rows else _selected_size(str(meta), sorted(add)))
    with JOBS_LOCK:
        job = JOBS.get(safe)
        if job and (job.get("deleting") or job.get("mutating")):
            raise HTTPException(409, "Раздача удаляется")
        if job and job.get("state") == "checking":
            raise HTTPException(409, "Дождитесь окончания проверки")
        if not (job_dir / ".torrent_job").is_file() or not meta.is_file():
            raise HTTPException(404, "Раздача не найдена")
        selected = _selected_indices(job_dir)
        select = (valid if selected is None else selected) | add
        _write_indices(job_dir / ".selected", select)
        _write_indices(job_dir / ".paused_files", _paused_indices(job_dir) - add)
        if job and job.get("state") in ("queued", "downloading", "processing"):
            # Нажатия копятся в один набор: пять кнопок подряд — один
            # перезапуск aria2, а не пять.
            job["add_files"] = select
            job["pause"] = True
            return {"ok": True, "queued": True}
        (job_dir / ".paused").unlink(missing_ok=True)
        JOBS[safe] = {
            "state": "queued", "percent": None, "speed": None,
            "eta": None, "title": None, "filename": None, "error": None,
            "cancel": False, "total": None, "size": None, "type": "torrent",
        }
    threading.Thread(
        target=_run_torrent, args=(safe, str(meta), sorted(select)),
        kwargs={"check_integrity": True}, daemon=True).start()
    return {"ok": True}


@app.post("/api/torrent/{job_id}/pause-files", dependencies=[Depends(check_password)])
def torrent_pause_files(job_id: str, req: TorrentAddFilesRequest):
    job_dir = _job_dir(job_id)
    meta = job_dir / ".meta.torrent"
    if not (job_dir / ".torrent_job").is_file() or not meta.is_file():
        raise HTTPException(400, "Нет метаданных раздачи")
    valid = {f["index"] for f in _torrent_file_list(meta)}
    indices = set(req.files)
    if not indices or not indices <= valid:
        raise HTTPException(400, "Некорректные номера файлов")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job and (job.get("deleting") or job.get("mutating")):
            raise HTTPException(409, "Раздача удаляется")
        if job and job.get("state") == "checking":
            raise HTTPException(409, "Дождитесь окончания проверки")
        if not (job_dir / ".torrent_job").is_file() or not meta.is_file():
            raise HTTPException(404, "Раздача не найдена")
        selected = _selected_indices(job_dir)
        selected = (valid if selected is None else selected) - indices
        _write_indices(job_dir / ".selected", selected)
        _write_indices(job_dir / ".paused_files", _paused_indices(job_dir) | indices)
        if job and job.get("state") in ("queued", "downloading", "processing"):
            job["add_files"] = selected
            job["pause"] = True
    return {"ok": True}


@app.post("/api/torrent/{job_id}/delete", dependencies=[Depends(check_password)])
def torrent_delete(job_id: str, req: TorrentDeleteRequest):
    job_dir = _job_dir(job_id)
    if not (job_dir / ".torrent_job").is_file():
        raise HTTPException(404, "Раздача не найдена")
    with JOBS_LOCK:
        if not (job_dir / ".torrent_job").is_file():
            raise HTTPException(404, "Раздача не найдена")
        job = JOBS.get(job_id)
        if job and (job.get("deleting") or job.get("mutating")):
            raise HTTPException(409, "Раздача уже удаляется")
        if job and job.get("state") == "checking":
            raise HTTPException(409, "Дождитесь окончания проверки")
        if not job:
            job = JOBS[job_id] = {"type": "torrent", "state": "paused"}
        job["deleting"] = True
        job.pop("add_files", None)
        if job.get("state") in ("queued", "downloading", "processing"):
            job["pause"] = True
    deadline = time.monotonic() + 20
    while True:
        with JOBS_LOCK:
            active = (JOBS.get(job_id) or {}).get("state") in ("queued", "downloading", "processing")
        if not active:
            break
        if time.monotonic() >= deadline:
            with JOBS_LOCK:
                if JOBS.get(job_id):
                    JOBS[job_id]["deleting"] = False
            raise HTTPException(409, "Не удалось вовремя остановить раздачу; повторите удаление")
        time.sleep(0.1)
    warnings = []
    try:
        if req.delete_files:
            published_file = job_dir / ".published"
            try:
                published = json.loads(published_file.read_text(encoding="utf-8")) if published_file.exists() else {}
                expected = {f["path"] for f in _torrent_file_list(job_dir / ".meta.torrent")}
                if not isinstance(published, dict):
                    raise ValueError("invalid map")
            except Exception:
                published, expected = {}, set()
                warnings.append("Файлы библиотеки с неизвестной принадлежностью сохранены")
            if SHARE_PATH:
                for rel, name in published.items():
                    if not isinstance(rel, str) or rel not in expected or not isinstance(name, str) or Path(name).name != name:
                        warnings.append("Файл библиотеки с неизвестной принадлежностью сохранён")
                        continue
                    shared = any(name in _published_map(d).values() for d in _iter_job_dirs() if d != job_dir)
                    if shared:
                        warnings.append(f"Общий файл сохранён: {name}")
                        continue
                    if (SHARE_PATH / name).is_symlink():
                        warnings.append(f"Ссылка в библиотеке сохранена: {name}")
                        continue
                    _safe_share_file(name).unlink(missing_ok=True)
            elif published:
                warnings.append("Файлы библиотеки сохранены: библиотека недоступна")
            if not published_file.exists():
                warnings.append("Старые файлы библиотеки без карты принадлежности сохранены")
            shutil.rmtree(job_dir)
        else:
            (job_dir / ".preserved").touch()
            for name in SERVICE_FILES - {".preserved", ".torrent_job"}:
                (job_dir / name).unlink(missing_ok=True)
            (job_dir / ".meta.torrent").unlink(missing_ok=True)
            (job_dir / ".torrent_job").unlink()
        with JOBS_LOCK:
            JOBS.pop(job_id, None)
    except Exception as exc:
        with JOBS_LOCK:
            if JOBS.get(job_id):
                JOBS[job_id]["deleting"] = False
        raise HTTPException(500, f"Не удалось удалить раздачу: {exc}")
    return {"ok": True, "warnings": warnings}


@app.post("/api/torrent/{job_id}/verify", dependencies=[Depends(check_password)])
def torrent_verify(job_id: str):
    job_dir = _job_dir(job_id)
    if not (job_dir / ".torrent_job").is_file() or not (job_dir / ".meta.torrent").is_file():
        raise HTTPException(400, "Нет метаданных раздачи для проверки")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job and (job.get("mutating") or job.get("deleting") or job.get("state") in ("queued", "downloading", "processing", "checking")):
            raise HTTPException(409, "Сначала остановите раздачу")
        (job_dir / ".paused").touch()
        JOBS[job_id] = {"type": "torrent", "state": "checking", "title": _torrent_root_name(job_dir / ".meta.torrent"), "error": None}

    def verify():
        try:
            _verify_torrent_data(job_dir)
            _publish_verified_selection(job_dir, _torrent_status_files(job_dir))
            complete = _selected_indices(job_dir) == set() and not _paused_indices(job_dir)
            if complete:
                (job_dir / ".paused").unlink(missing_ok=True)
            with JOBS_LOCK:
                JOBS[job_id].update(state="done" if complete else "paused", error=None,
                                    in_library=complete, percent=100 if complete else None)
        except Exception as exc:
            with JOBS_LOCK:
                JOBS[job_id].update(state="unknown", error=str(exc)[:200])

    threading.Thread(target=verify, daemon=True).start()
    return {"ok": True}


@app.post("/api/torrent/{job_id}/resume", dependencies=[Depends(check_password)])
def torrent_resume(job_id: str, check_integrity: bool = False):
    """Возобновляет прерванную/приостановленную раздачу — перезапускает
    aria2c с тем же .meta.torrent и тем же набором выбранных файлов, что и
    раньше (aria2 сам продолжит с того места, где остановился, по уже
    скачанным на диске кускам). В отличие от «докачать» (add-files) не
    расширяет список файлов, просто продолжает текущий.
    check_integrity=True — это же «▶ Продолжить», но с --check-integrity=true
    (кнопка «🔁 Перечитать хэш»)."""
    safe = job_id
    job_dir = _job_dir(safe)
    meta = job_dir / ".meta.torrent"
    if not job_dir.is_dir() or not meta.is_file():
        raise HTTPException(
            400, "Для этой раздачи возобновление недоступно — нет "
            "сохранённых метаданных (раздача добавлена до появления этой "
            "функции). Удалите и добавьте заново.")
    with JOBS_LOCK:
        job = JOBS.get(safe)
        state = job.get("state") if job else None
        if job and job.get("deleting"):
            raise HTTPException(409, "Раздача удаляется")
    if state in ("queued", "downloading", "processing", "checking"):
        raise HTTPException(409, "Раздача уже качается")
    rows = _torrent_status_files(job_dir)
    if (not rows or not (job_dir / ".managed").exists() and not (job_dir / ".paused").exists()
            or any(row["state"] == "unknown" for row in rows if row["selected"] or row["paused"])):
        raise HTTPException(409, "Сначала проверьте хэши раздачи")
    _require_disk_space()
    if _count_active(JOBS, JOBS_LOCK,
                     ("queued", "downloading", "processing")) >= JOB_CEILING:
        raise HTTPException(429, "Сейчас слишком много загрузок — попробуйте позже.")
    title = _torrent_root_name(meta) or "Торрент"
    with JOBS_LOCK:
        job = JOBS.get(safe)
        if job and (job.get("mutating") or job.get("deleting") or job.get("state") in ("queued", "downloading", "processing", "checking")):
            raise HTTPException(409, "Раздача занята")
        if not (job_dir / ".torrent_job").is_file() or not meta.is_file():
            raise HTTPException(404, "Раздача не найдена")
        select = _selected_indices(job_dir)
        if select == set():
            select = _paused_indices(job_dir)
            if not select:
                raise HTTPException(409, "Нет выбранных файлов для продолжения")
            _write_indices(job_dir / ".selected", select)
            _write_indices(job_dir / ".paused_files", set())
        (job_dir / ".paused").unlink(missing_ok=True)
        JOBS[safe] = {
            "state": "queued", "percent": None, "speed": None,
            "eta": None, "title": title, "filename": None, "error": None,
            "cancel": False, "pause": False, "total": None, "size": None,
            "type": "torrent",
        }
    threading.Thread(
        target=_run_torrent,
        args=(safe, str(meta), sorted(select) if select is not None else None),
        kwargs={"check_integrity": True},
        daemon=True).start()
    return {"ok": True}


@app.post("/api/torrent/{job_id}/pause", dependencies=[Depends(check_password)])
def torrent_pause(job_id: str):
    """Останавливает aria2 для этой раздачи, не удаляя скачанное — в отличие
    от /api/cancel. «Продолжить» — тот же /api/torrent/{id}/resume, что и
    восстановление после краша сервиса (это и есть механизм паузы)."""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Задача не найдена")
        if job.get("type") != "torrent":
            raise HTTPException(400, "Пауза доступна только для торрентов")
        if job.get("state") not in ("queued", "downloading", "processing"):
            raise HTTPException(409, "Раздача сейчас не качается")
        if job.get("deleting"):
            raise HTTPException(409, "Раздача удаляется")
        job_dir = _job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / ".paused").touch()
        job["pause"] = True
    return {"ok": True}


# --- Библиотека: файлы в SMB-витрине (постоянное хранилище для ТВ) ---------
# В отличие от downloads/ (рабочая папка, чистится через RETENTION_HOURS),
# витрина не удаляется автоматически — это библиотека. Даём ей управление
# с сайта: список + скачать + удалить.

def _safe_share_file(name: str) -> Path:
    """Путь к файлу витрины по имени с защитой от выхода за пределы папки
    (path traversal). Берём только имя файла и проверяем, что итог внутри
    SHARE_PATH."""
    if not SHARE_PATH:
        raise HTTPException(404, "Витрина (SMB) не настроена")
    fname = os.path.basename((name or "").strip())
    if not fname or fname in (".", ".."):
        raise HTTPException(400, "Некорректное имя файла")
    base = SHARE_PATH.resolve()
    target = (base / fname).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise HTTPException(400, "Некорректное имя файла")
    return target


def _unverified_library_torrents() -> set[str]:
    """Имена SMB-файлов с известной, но неподтверждённой принадлежностью к торренту."""
    if not SHARE_PATH:
        return set()
    directories = set(_iter_job_dirs())
    root = SHARE_PATH / ".staging"
    try:
        _checked_work_path(root, SHARE_PATH)
        if root.is_dir():
            for instance in root.iterdir():
                try:
                    _checked_work_path(instance, SHARE_PATH)
                except HTTPException:
                    continue
                if not instance.is_dir():
                    continue
                if (instance / ".torrent_job").is_file():
                    directories.add(instance)
                for job in instance.iterdir():
                    try:
                        _checked_work_path(job, SHARE_PATH)
                        if job.is_dir() and (job / ".torrent_job").is_file():
                            directories.add(job)
                    except (OSError, HTTPException):
                        continue
    except (OSError, HTTPException):
        pass
    blocked = set()
    for job in directories:
        try:
            _checked_work_path(job / ".published", job)
            published = _published_map(job)
            rows = {f["path"]: f for f in _torrent_status_files(job)}
            for rel, name in published.items():
                if isinstance(name, str) and rel != "__video__" and not rows.get(rel, {}).get("done"):
                    blocked.add(name)
        except (OSError, ValueError, TypeError, HTTPException):
            blocked.update(name for rel, name in _published_map(job).items()
                           if rel != "__video__" and isinstance(name, str))
    return blocked


class LibraryAddRequest(BaseModel):
    job_id: str


@app.post("/api/library/add", dependencies=[Depends(check_password)])
def library_add(req: LibraryAddRequest):
    """Копирует готовые файлы задачи в SMB-витрину (постоянное хранилище).
    Вызывается кнопкой «В библиотеку» на сайте. Для многофайловой раздачи
    (торрент с несколькими сериями/файлами) копирует ВСЕ готовые файлы, а не
    только самый большой — иначе часть серий молча терялась."""
    with _torrent_operation(req.job_id):
        _require_library()
        # _job_dir строго проверяет ID и принадлежность папки текущему инстансу.
        safe = req.job_id
        job_dir = _job_dir(safe)
        is_torrent = (job_dir / ".torrent_job").exists()
        if is_torrent:
            with JOBS_LOCK:
                if JOBS.get(safe, {}).get("state") in ("queued", "downloading", "processing", "checking"):
                    raise HTTPException(409, "Дождитесь завершения загрузки раздачи")
        try:
            files = _torrent_ready_files(job_dir) if is_torrent else _real_job_files(job_dir)
        except Exception as e:
            raise HTTPException(409, str(e))
        if not files:
            raise HTTPException(404, "Файл не найден")
        names = []
        for f in files:
            try:
                names.append(_publish_torrent_file(job_dir, f) if is_torrent
                             else _publish_to_share(f))
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                raise HTTPException(500, "Не удалось добавить в библиотеку: " + str(e))
        return {"ok": True, "name": names[0], "names": names}


@app.get("/api/library", dependencies=[Depends(check_password)])
def library_list():
    """Список файлов в SMB-витрине. enabled=False — витрина не настроена."""
    if not SHARE_PATH:
        return {"enabled": False, "files": []}
    torrent_files = {}
    for job_dir in _iter_job_dirs():
        if not (job_dir / ".torrent_job").is_file():
            continue
        title = _torrent_root_name(job_dir / ".meta.torrent") or "Торрент"
        for rel, name in _published_map(job_dir).items():
            torrent_files[name] = {"torrent_job_id": job_dir.name, "torrent_title": title}
    blocked = _unverified_library_torrents()
    items = []
    if SHARE_PATH.exists():
        for p in SHARE_PATH.iterdir():
            if not p.is_file() or _is_temp(p) or p.name in blocked:
                continue
            st = p.stat()
            items.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime,
                          **(torrent_files.get(p.name, {}))})
    items.sort(key=lambda x: x["mtime"], reverse=True)  # новые сверху
    return {"enabled": True, "files": items}


@app.get("/api/library/file")
def library_file(name: str):
    # Прямая ссылка для браузера — без пароля в заголовке (как /api/file).
    # Имена файлов видны только из защищённого паролем списка /api/library.
    target = _safe_share_file(name)
    if target.name in _unverified_library_torrents():
        raise HTTPException(409, "Состояние файла торрента не подтверждено — проверьте хэш")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Файл не найден")
    return FileResponse(
        target, filename=target.name, media_type="application/octet-stream")


@app.get("/api/library/play")
def library_play(name: str, t: float = 0.0, probe: int = 0, diag: int = 0,
                 a: int = 0, hls: int = 0):
    """Просмотр файла витрины в браузере — та же логика, что и для загрузок
    (см. _play_response): mp4 отдаём как есть, mkv перепаковываем на лету.
    Без пароля, как /api/library/file: <video> не умеет слать заголовок с
    паролем, а имя файла видно только из защищённого паролем /api/library."""
    target = _safe_share_file(name)
    if target.name in _unverified_library_torrents():
        raise HTTPException(409, "Состояние файла торрента не подтверждено — проверьте хэш")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "Файл не найден")
    return _play_response(target, t, probe, diag, a, hls)


class LibraryDeleteRequest(BaseModel):
    name: str


@app.post("/api/library/delete", dependencies=[Depends(check_password)])
def library_delete(req: LibraryDeleteRequest):
    target = _safe_share_file(req.name)
    if target.exists() and target.is_file():
        try:
            target.unlink()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(500, "Не удалось удалить файл: " + str(e))
    return {"ok": True}


# Отметка «когда таймер последний раз проверял обновления yt-dlp» — это mtime
# файла, который трогает deploy/ytdlp-update.sh. Отдельного формата не нужно:
# всё содержимое отметки — сам факт её существования и дата.
YTDLP_STAMP = BASE_DIR / "data" / "ytdlp_checked"


def _vparts(v: str) -> tuple:
    """Версия в сравнимый вид: «2026.07.04» и «2026.7.4» — одно и то же.

    pip и importlib.metadata отдают версию нормализованной по PEP 440, без
    ведущих нулей, а сам yt_dlp печатает её как есть. Сравнивать эти две
    строки напрямую нельзя — иначе строка внизу страницы вечно показывала бы
    «ждёт перезапуска», даже когда ничего не обновлялось."""
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _ytdlp_status() -> dict:
    """Что сейчас с yt-dlp: какая версия работает и какая лежит на диске.

    `yt_dlp.version.__version__` — версия, импортированная при старте процесса,
    то есть та, которой мы реально качаем. `importlib.metadata.version` читает
    dist-info с диска в момент вызова. Значит, если ночной таймер поставил
    свежий yt-dlp, эти два числа разойдутся — и разойдутся ровно до тех пор,
    пока сервис не перезапустят. Никакого файла состояния для этого не нужно.
    """
    running = getattr(yt_dlp.version, "__version__", "?")
    try:
        installed = importlib.metadata.version("yt-dlp")
    except Exception:      # noqa: BLE001 — сломанный dist-info не повод ронять /api/config
        installed = running
    try:
        checked_at = YTDLP_STAMP.stat().st_mtime
    except OSError:        # таймер ещё ни разу не отрабатывал
        checked_at = None
    return {"running": running, "installed": installed, "checked_at": checked_at,
            "restart_pending": _vparts(installed) != _vparts(running)}


def _is_busy() -> bool:
    """Заняты ли мы чем-то, что нельзя обрывать перезапуском сервиса.

    Спрашивает deploy/ytdlp-update.sh перед тем, как применить новую версию
    yt-dlp. Считаем и загрузки, и транскрибацию: торренты после рестарта
    поднимутся сами (_resume_interrupted_torrents), а вот обычная загрузка и
    получасовой Whisper пропадут молча."""
    return bool(_count_active(JOBS, JOBS_LOCK,
                              ("queued", "downloading", "processing"))
                or _count_active(TJOBS, TJOBS_LOCK,
                                 ("queued", "subtitles", "transcribing")))


@app.get("/api/config")
def config():
    # Фронтенду нужно знать, спрашивать ли пароль.
    # Плюс состояние rutracker: есть ли на этом инстансе доступ к сайту.
    # Читается из кеша, сеть здесь не ждём (см. rutracker_state).
    # Плюс версия yt-dlp — её показывает строка внизу страницы, а `busy`
    # читает ночной скрипт обновления, решая, можно ли сейчас перезапускаться.
    return {"password_required": bool(ACCESS_PASSWORD),
            "rutracker": rutracker_state(),
            "busy": _is_busy(),
            "ytdlp": _ytdlp_status()}


# --- Рекорд тетриса (один глобальный рекорд за всё время) ------------------
# Минимально, без БД: один int в JSON-файле. Общий для всех, кто заходит.
BEST_FILE = Path(os.environ.get(
    "TETRIS_BEST_FILE", BASE_DIR / "data" / "tetris_best.json"))
BEST_FILE.parent.mkdir(parents=True, exist_ok=True)
BEST_LOCK = threading.Lock()
TETRIS_SCORE_CAP = 1_000_000  # выше — считаем мусором/читом и игнорируем


def _read_best() -> int:
    try:
        return int(json.loads(BEST_FILE.read_text()).get("best", 0))
    except Exception:
        return 0


class TetrisScore(BaseModel):
    score: int


@app.get("/api/tetris/best", dependencies=[Depends(check_password)])
def tetris_best():
    return {"best": _read_best()}


@app.post("/api/tetris/best", dependencies=[Depends(check_password)])
def tetris_best_submit(payload: TetrisScore):
    s = payload.score
    if not isinstance(s, int) or s < 0 or s > TETRIS_SCORE_CAP:
        return {"best": _read_best()}          # мусор — просто отдаём текущий
    with BEST_LOCK:
        cur = _read_best()
        if s > cur:
            BEST_FILE.write_text(json.dumps({"best": s}))
            cur = s
    return {"best": cur}


# --- Транскрибация ---------------------------------------------------------
# Сначала пытаемся взять готовые субтитры (быстро, без нагрузки на сервер).
# Если их нет — скачиваем аудио и распознаём локально через faster-whisper
# (модель Whisper на CPU, полностью бесплатно).

# Имя модели Whisper: tiny / base / small / medium. base — компромисс
# скорость/качество на CPU. small точнее для русского, но медленнее.
# Быстрый режим — WHISPER_MODEL (по умолчанию base), точный («свои субтитры»)
# — WHISPER_MODEL_ACCURATE (по умолчанию small): заметно лучше на русском и
# на плохом звуке, ценой скорости.
WHISPER_MODEL_NAME = os.environ.get("WHISPER_MODEL", "base")
WHISPER_MODEL_ACCURATE = os.environ.get("WHISPER_MODEL_ACCURATE", "small")

# Кэш загруженных моделей по имени (быстрая и точная живут одновременно).
_whisper_models: dict[str, object] = {}
_whisper_lock = threading.Lock()

# Задачи транскрибации в памяти: job_id -> dict(state, percent, text, source, error)
TJOBS: dict[str, dict] = {}
TJOBS_LOCK = threading.Lock()

# Ограничиваем число одновременных распознаваний Whisper — оно тяжёлое для CPU.
# Лишние задачи ждут своей очереди на этом семафоре (а не валят сервер).
TRANSCRIBE_SEM = threading.Semaphore(MAX_ACTIVE_TRANSCRIBE)


def _tset(job_id: str, **kw):
    """Короткое обновление полей задачи транскрибации под локом."""
    with TJOBS_LOCK:
        j = TJOBS.get(job_id)
        if j:
            j.update(**kw)


def _tcancelled(job_id: str) -> bool:
    with TJOBS_LOCK:
        j = TJOBS.get(job_id)
        return bool(j and j.get("cancel"))


def _get_whisper(model_name: str):
    """Лениво загружаем модель Whisper один раз на имя (на CPU, int8).
    Первый вызов скачает веса модели с HuggingFace (нужен интернет)."""
    with _whisper_lock:
        model = _whisper_models.get(model_name)
        if model is None:
            from faster_whisper import WhisperModel
            model = WhisperModel(
                model_name, device="cpu", compute_type="int8")
            _whisper_models[model_name] = model
        return model


def _parse_vtt_time(t: str) -> float:
    """'00:01:02.345' / '01:02.345' / '00:01:02,345' → секунды (float)."""
    t = t.strip().replace(",", ".")
    try:
        parts = [float(p) for p in t.split(":")]
    except ValueError:
        return 0.0
    while len(parts) < 3:
        parts.insert(0, 0.0)
    h, m, s = parts[-3], parts[-2], parts[-1]
    return h * 3600 + m * 60 + s


_VTT_TS = re.compile(
    r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})\s*-->\s*"
    r"(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3})")


def _clean_cue(line: str) -> str:
    """Чистим строку субтитра: убираем теги <c>/<00:..>, декодируем сущности."""
    line = re.sub(r"<[^>]+>", "", line)
    line = html.unescape(line.replace("&nbsp;", " "))
    return line.strip()


def _vtt_to_segments(raw: str) -> list[dict]:
    """VTT/SRT → список сегментов [{start, end, text}] с таймкодами.
    Схлопываем подряд идущие дубли (авто-субтитры «прокручиваются» и повторяют
    одну и ту же строку от кадра к кадру): такой повтор просто продлевает
    предыдущий сегмент, а не плодит новые строки."""
    segs: list[dict] = []
    for block in re.split(r"\n[ \t]*\n", raw):
        lines = block.strip("\n").splitlines()
        ts_idx = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ts_idx is None:
            continue
        m = _VTT_TS.search(lines[ts_idx])
        if not m:
            continue
        start, end = _parse_vtt_time(m.group(1)), _parse_vtt_time(m.group(2))
        text = " ".join(
            c for c in (_clean_cue(ln) for ln in lines[ts_idx + 1:]) if c
        ).strip()
        if not text:
            continue
        if segs and segs[-1]["text"] == text:
            segs[-1]["end"] = end        # тот же текст — просто продлеваем
            continue
        segs.append({"start": start, "end": end, "text": text})
    return segs


def _segments_to_text(segs: list[dict]) -> str:
    """Сплошной текст из сегментов (для копирования/поиска)."""
    return "\n".join(s["text"] for s in segs if s.get("text")).strip()


def _pick_sub(subs: dict, langs):
    """Из словаря субтитров yt-dlp выбираем (lang, url) для VTT по приоритету
    языков. Если точных совпадений нет — берём любой доступный язык."""
    if not subs:
        return None
    order = [l for l in langs if l in subs]
    order += [l for l in subs if l not in order]
    for lang in order:
        for fmt in subs.get(lang) or []:
            if fmt.get("ext") == "vtt" and fmt.get("url"):
                return lang, fmt["url"]
    return None


def _try_subtitles(url: str, job_dir: Path, lang: str):
    """Берём готовые/авто-субтитры одним запросом и качаем ровно один файл —
    так не спамим запросами (иначе YouTube отвечает 429) и не падаем на
    отсутствующем языке. Любая осечка → None, тогда отработает Whisper."""
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "noplaylist": True, "socket_timeout": 30, "retries": 2,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            # Приоритет языков: явно заданный → оригинальный язык видео →
            # ru → en → любой доступный (фолбэк внутри _pick_sub).
            # info["language"] — оригинальный язык ролика, чтобы не хватать
            # авто-перевод вместо родной дорожки.
            langs = []
            for l in ([lang] if lang else []) + [info.get("language"), "ru", "en"]:
                if l and l not in langs:
                    langs.append(l)
            # Сначала «ручные» субтитры, потом автоматические.
            pick = (_pick_sub(info.get("subtitles"), langs)
                    or _pick_sub(info.get("automatic_captions"), langs))
            if not pick:
                return None
            raw = ydl.urlopen(pick[1]).read().decode("utf-8", "ignore")
        return _vtt_to_segments(raw) or None
    except Exception:
        traceback.print_exc()
        return None


def _whisper_transcribe(url: str, job_dir: Path, lang: str, job_id: str,
                        quality: str = "fast") -> list[dict]:
    """Скачиваем аудио и распознаём его локально через Whisper.
    Возвращаем сегменты [{start, end, text}] с таймкодами."""
    # Для распознавания важен только звук, качество видео не нужно. Поэтому
    # берём отдельную аудио-дорожку, а если её нет — САМЫЙ ЛЁГКИЙ поток со
    # звуком (worst), а не best: на сайтах без audio-only это превращает
    # закачку из гигабайтов видео в десятки МБ.
    audio_opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "format": "bestaudio/worstaudio/worst",
        "outtmpl": str(job_dir / "audio.%(ext)s"),
        "socket_timeout": 30, "retries": 3,
    }
    _tset(job_id, stage="Скачиваю аудио…")
    with yt_dlp.YoutubeDL(audio_opts) as ydl:
        meta = ydl.extract_info(url, download=True)

    audios = [p for p in job_dir.iterdir()
              if p.is_file() and p.name.startswith("audio.")]
    if not audios:
        raise RuntimeError("Не удалось скачать аудио для распознавания")
    audio = max(audios, key=lambda p: p.stat().st_size)
    duration = meta.get("duration") or 0

    if WHISPER_MAX_MINUTES and duration > WHISPER_MAX_MINUTES * 60:
        raise RuntimeError(
            f"Видео длиннее {int(WHISPER_MAX_MINUTES)} мин — распознавание речью "
            "для такой длины отключено. Попробуйте видео с готовыми субтитрами.")

    accurate = quality == "accurate"
    model_name = WHISPER_MODEL_ACCURATE if accurate else WHISPER_MODEL_NAME
    _tset(job_id, stage="Загружаю модель…")
    model = _get_whisper(model_name)

    # Два режима:
    #  • fast — жадный поиск (beam_size=1) на модели base: быстро, чуть грубее.
    #  • accurate («свои субтитры») — лучевой поиск (beam_size=5) на модели
    #    small + учёт предыдущего текста и мягкий VAD: точнее на русском и на
    #    плохом звуке, но ощутимо медленнее. vad_filter в обоих режимах
    #    пропускает тишину/музыку — на роликах с паузами это большой выигрыш.
    if accurate:
        tr_kwargs = dict(
            beam_size=5, best_of=5, temperature=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
            condition_on_previous_text=True, vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=500))
    else:
        tr_kwargs = dict(beam_size=1, vad_filter=True)

    _tset(job_id, stage="Распознаю речь")
    segments, _ = model.transcribe(
        str(audio), language=lang or None, **tr_kwargs)

    out = []
    for seg in segments:           # генератор: сам прогон идёт здесь
        if _tcancelled(job_id):    # пользователь нажал «Остановить»
            raise _Cancelled()
        text = (seg.text or "").strip()
        if text:
            out.append({"start": seg.start, "end": seg.end, "text": text})
        if duration:
            pct = min(99, round(seg.end / duration * 100))
            _tset(job_id, percent=pct)
    return out


def _transcribe_error(e) -> str:
    if isinstance(e, ModuleNotFoundError) and "faster_whisper" in str(e):
        return ("Для распознавания видео без субтитров нужно установить "
                "faster-whisper на сервере: pip install faster-whisper")
    return friendly_error(e)


def _fetch_meta(url: str) -> dict:
    """Лёгкий запрос метаданных без скачивания: ссылка + описание с площадки.
    Best-effort — при любой осечке возвращаем пустое описание, чтобы не
    ронять саму транскрибацию."""
    try:
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
                "skip_download": True, "socket_timeout": 20, "retries": 1}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        return {"link": info.get("webpage_url") or url,
                "description": (info.get("description") or "").strip()}
    except Exception:
        return {"link": url, "description": ""}


def _run_transcribe(job_id: str, url: str, lang: str,
                    force_whisper: bool = False, quality: str = "fast",
                    include_meta: bool = False):
    job_dir = DOWNLOAD_DIR / ("t_" + job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    try:
        segments = None
        source = "whisper"
        meta = _fetch_meta(url) if include_meta else None

        # Готовые субтитры пропускаем, если пользователь явно попросил «свои
        # субтитры» (force_whisper): встроенные авто-субтитры часто плохие.
        if not force_whisper:
            with TJOBS_LOCK:
                TJOBS[job_id].update(state="subtitles")
            segments = _try_subtitles(url, job_dir, lang)
            if segments:
                source = "subtitles"

        if not segments:
            # Whisper тяжёлый — ждём своей очереди на семафоре,
            # пока показываем «в очереди».
            with TJOBS_LOCK:
                TJOBS[job_id].update(state="queued")
            with TRANSCRIBE_SEM:
                with TJOBS_LOCK:
                    if TJOBS[job_id].get("cancel"):
                        raise _Cancelled()
                    TJOBS[job_id].update(
                        state="transcribing", percent=0, stage="Готовлю…")
                segments = _whisper_transcribe(
                    url, job_dir, lang, job_id, quality)
            source = "whisper"

        if not segments:
            raise RuntimeError("Не удалось получить текст из этого видео")

        with TJOBS_LOCK:
            TJOBS[job_id].update(
                state="done", percent=100, text=_segments_to_text(segments),
                segments=segments, source=source,
                link=(meta or {}).get("link"),
                description=(meta or {}).get("description"))
    except _Cancelled:
        with TJOBS_LOCK:
            TJOBS[job_id].update(state="cancelled", text=None)
    except Exception as e:
        traceback.print_exc()
        with TJOBS_LOCK:
            TJOBS[job_id].update(state="error", error=_transcribe_error(e))
    finally:
        # Аудио и субтитры — временные, текст уже в памяти задачи.
        shutil.rmtree(job_dir, ignore_errors=True)


class TranscribeRequest(BaseModel):
    url: str
    lang: str = ""              # пусто = автоопределение языка
    force_whisper: bool = False  # «свои субтитры»: игнорировать встроенные
    quality: str = "fast"        # fast | accurate
    include_meta: bool = False   # прикрепить ссылку + описание с площадки


@app.post("/api/transcribe", dependencies=[Depends(check_password)])
def transcribe(req: TranscribeRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(400, "Пустая ссылка")
    check_url_safe(url)
    if _count_active(TJOBS, TJOBS_LOCK,
                     ("queued", "subtitles", "transcribing")) >= TJOB_CEILING:
        raise HTTPException(429, "Сейчас слишком много задач распознавания — "
                                 "попробуйте позже.")
    quality = "accurate" if req.quality == "accurate" else "fast"
    job_id = uuid.uuid4().hex[:12]
    with TJOBS_LOCK:
        TJOBS[job_id] = {
            "state": "queued", "percent": None, "stage": None,
            "text": None, "segments": None, "source": None,
            "link": None, "description": None,
            "error": None, "cancel": False,
        }
    threading.Thread(
        target=_run_transcribe,
        args=(job_id, url, req.lang.strip(), bool(req.force_whisper), quality,
              bool(req.include_meta)),
        daemon=True).start()
    return {"job_id": job_id}


@app.get("/api/transcribe/status/{job_id}", dependencies=[Depends(check_password)])
def transcribe_status(job_id: str):
    with TJOBS_LOCK:
        job = TJOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Задача не найдена")
        return dict(job, job_id=job_id)


@app.post("/api/transcribe/cancel/{job_id}", dependencies=[Depends(check_password)])
def transcribe_cancel(job_id: str):
    with TJOBS_LOCK:
        job = TJOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Задача не найдена")
        if job.get("state") in ("done", "error", "cancelled"):
            return {"ok": True, "state": job["state"]}
        job["cancel"] = True
    return {"ok": True}


def _resume_interrupted_torrents():
    """Один раз при старте сервиса докачивает раздачи, прерванные крашем/
    рестартом (см. /api/torrent/{job_id}/resume — та же механика). Кандидат:
    папка с .torrent_job и .meta.torrent, среди выбранных файлов есть
    недокачанный, задачи ещё нет в JOBS (свежий старт процесса). Уважает
    JOB_CEILING — то, что не влезло, остаётся с ручной кнопкой «Возобновить»
    на карточке (см. list_files)."""
    for d in _iter_job_dirs():
        if not (d / ".torrent_job").exists():
            continue
        if (d / ".paused").exists():
            continue
        if not (d / ".managed").is_file():
            continue
        meta = d / ".meta.torrent"
        if not meta.is_file():
            continue
        with JOBS_LOCK:
            if d.name in JOBS:
                continue
        try:
            status = _torrent_status_files(d)
        except Exception:
            continue
        selected_rows = [f for f in status if f["selected"]]
        if any(f["state"] == "unknown" for f in selected_rows):
            continue
        if not selected_rows or all(f["done"] for f in selected_rows):
            continue  # уже всё готово или нечего качать — не наш случай
        if _count_active(JOBS, JOBS_LOCK,
                         ("queued", "downloading", "processing")) >= JOB_CEILING:
            break  # остальное — по ручной кнопке «Возобновить»
        title = _torrent_root_name(meta) or "Торрент"
        select = _selected_indices(d)
        with JOBS_LOCK:
            JOBS[d.name] = {
                "state": "queued", "percent": None, "speed": None,
                "eta": None, "title": title, "filename": None, "error": None,
                "cancel": False, "total": None, "size": None, "type": "torrent",
            }
        threading.Thread(
            target=_run_torrent,
            args=(d.name, str(meta), sorted(select) if select is not None else None),
            daemon=True).start()


threading.Thread(target=_cleanup_loop, daemon=True).start()
threading.Thread(target=_resume_interrupted_torrents, daemon=True).start()


# --- Раздача фронтенда -----------------------------------------------------
# Должно идти последним, чтобы не перехватывать /api/*
app.mount("/", StaticFiles(directory=BASE_DIR / "static", html=True), name="static")
