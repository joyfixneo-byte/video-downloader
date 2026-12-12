"""Browser regressions against the real page with offline mocked APIs."""
import json
from pathlib import Path

from playwright.sync_api import sync_playwright


HTML = Path(__file__).with_name("static").joinpath("index.html").read_text(encoding="utf-8")
BASE = "http://192.0.2.1:8000"


def open_page(page, state):
    def route_handler(route, request):
        path = request.url.removeprefix(BASE)
        if path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=HTML)
        elif path == "/api/config":
            route.fulfill(json={"password_required": False, "rutracker": "no_network"})
        elif path == "/api/files":
            route.fulfill(json={"files": state["files"], "disk": {"free": 0, "total": 0}})
        elif path == "/api/library":
            route.fulfill(json={"enabled": True, "files": state["library"]})
        elif path == "/api/jobs":
            route.fulfill(json={"jobs": []})
        elif path == "/api/torrents":
            route.fulfill(json={"torrents": state.get("torrents", [])})
        elif path == "/api/torrent/manage123/files":
            route.fulfill(json={"files": [state["torrent_file"]]})
        elif path == "/api/torrent/manage123/verify":
            state["calls"].append((path, None))
            if state.get("verify_error"):
                route.fulfill(status=400, json={"detail": state["verify_error"]})
            else:
                state["torrents"][0]["state"] = "checking"
                state["torrent_file"]["state"] = "checking"
                route.fulfill(json={"ok": True})
        elif path in ("/api/torrent/manage123/pause-files", "/api/torrent/manage123/add-files"):
            data = request.post_data_json
            state["calls"].append((path, data))
            paused = path.endswith("pause-files")
            state["torrent_file"].update(paused=paused, selected=not paused,
                                         state="paused" if paused else "downloading")
            route.fulfill(json={"ok": True})
        elif path in ("/api/torrent/manage123/delete", "/api/torrent/second123/delete"):
            data = request.post_data_json
            state["calls"].append((path, data))
            job_id = path.split("/")[3]
            state["torrents"][:] = [t for t in state["torrents"] if t["job_id"] != job_id]
            route.fulfill(json={"ok": True, "warnings": []})
        elif path == "/api/download":
            route.fulfill(json={"job_id": "download123"})
        elif path == "/api/torrent/resume123/resume":
            route.fulfill(json={"ok": True})
        elif path == "/api/status/download123":
            route.fulfill(json={"job_id": "download123", "state": "downloading", "percent": 1})
        elif path == "/api/status/resume123":
            route.fulfill(json={"job_id": "resume123", "type": "torrent", "title": "Show",
                                "state": "downloading", "percent": 25})
        elif path == "/api/torrent/resume123/files":
            route.fulfill(json={"files": [{"index": 1, "path": "Show/E01.mkv", "size": 100,
                                            "downloaded": 25, "percent": 25, "selected": True,
                                            "done": False, "state": "downloading"}]})
        else:
            route.fulfill(status=200, json={"ok": True, "files": []})

    page.route("**/*", route_handler)
    page.goto(BASE, wait_until="domcontentloaded")
    page.locator("#url").wait_for()
    page.wait_for_function("window.RT_STATE !== 'checking'")


def test_playlist_download_starts_over_plain_http():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        open_page(page, {"files": [], "library": []})
        assert page.locator("#url").is_visible()
        assert page.locator("#actionOpen").count() == 0
        assert page.locator("#gameCard").evaluate("el => el.parentElement.lastElementChild === el")
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.evaluate("""() => {
          PARSED = {type: 'playlist', title: 'Playlist', entries: [
            {url: 'https://example.invalid/one', title: 'One'}]};
          document.getElementById('epList').innerHTML =
            '<input type="checkbox" checked data-i="0">';
          GAME.start = () => {};
          startDownload();
        }""")
        page.get_by_text("One", exact=True).wait_for()
        assert not errors
        browser.close()


def test_torrent_tab_file_controls_and_delete_options():
    state = {
        "files": [], "library": [], "calls": [],
        "torrents": [
            {"job_id": "manage123", "title": "Active torrent", "state": "downloading", "percent": 25, "speed": 1048576},
            {"job_id": "second123", "title": "Finished torrent", "state": "done", "percent": 100},
        ],
        "torrent_file": {"index": 1, "path": "Show/E01.mkv", "size": 100,
                         "downloaded": 25, "percent": 25, "selected": True,
                         "done": False, "state": "downloading", "paused": False},
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        open_page(page, state)
        page.get_by_role("button", name="Торренты", exact=True).click()
        active = page.locator('#torrentJobs .job[data-job-id="manage123"]')
        finished = page.locator('#torrentJobs .job[data-job-id="second123"]')
        active.get_by_text("Скачивание · 25% · 1.0 МБ/с").wait_for()
        finished.get_by_text("Готово · 100%").wait_for()
        active.get_by_text("Файлы в раздаче").click()
        active.locator('[data-act="pause"]').click()
        active.get_by_text("На паузе 25%", exact=True).wait_for()
        active.locator('[data-act="add"]').get_by_text("Продолжить").click()
        active.get_by_text("качается… 25%", exact=True).wait_for()
        active.locator('[data-torrent-act="delete"]').click()
        active.get_by_role("button", name="Удалить раздачу, сохранить файлы").click()
        active.wait_for(state="detached")
        finished.locator('[data-torrent-act="delete"]').click()
        finished.get_by_role("button", name="Удалить раздачу и файлы").click()
        finished.wait_for(state="detached")
        assert state["calls"] == [
            ("/api/torrent/manage123/pause-files", {"files": [1]}),
            ("/api/torrent/manage123/add-files", {"files": [1]}),
            ("/api/torrent/manage123/delete", {"delete_files": False}),
            ("/api/torrent/second123/delete", {"delete_files": True}),
        ]
        browser.close()


def test_resumed_job_survives_library_refresh_and_library_files_remain_visible():
    state = {
        "files": [{"job_id": "resume123", "filename": None, "title": "Show", "torrent": True,
                   "interrupted": True, "progress": {"percent": 20, "done_files": 0, "total_files": 2},
                   "mtime": 1}],
        "library": [
            {"name": "E01.mkv", "size": 10, "mtime": 1,
             "torrent_job_id": "resume123", "torrent_title": "Show"},
            {"name": "E02.mkv", "size": 20, "mtime": 2,
             "torrent_job_id": "resume123", "torrent_title": "Show"},
            {"name": "Other.mkv", "size": 5, "mtime": 3,
             "torrent_job_id": "other123", "torrent_title": "Other"},
        ],
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        open_page(page, state)
        page.locator("#serverList .job button").get_by_text("Возобновить").click()
        page.get_by_text("Скачивание 25%", exact=False).wait_for()
        page.evaluate("loadFiles()")
        page.wait_for_function("ACTIVE_JOBS.has('resume123')")
        assert page.locator('#serverList .job[data-job-id="resume123"]').count() == 1

        # SMB files are displayed in the separate library table.
        page.wait_for_function("document.querySelectorAll('#libraryTable tr').length === 3")
        for name in ("E01.mkv", "E02.mkv", "Other.mkv"):
            assert page.locator("#libraryTable tr").filter(has_text=name).count() == 1
        browser.close()


def test_library_layout_and_controls_across_viewports():
    long_name = "a" + "x" * 100 + ".mkv"
    state = {
        "files": [],
        "library": [
            {"name": long_name, "size": 20, "mtime": 1},
            {"name": "z-other.mp4", "size": 10, "mtime": 2},
        ],
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1366, "height": 900})
        open_page(page, state)
        page.get_by_role("button", name="Библиотека", exact=True).click()
        page.locator("#libraryTable tr").first.wait_for()

        long_row = page.locator("#libraryTable tr").filter(has_text=long_name)
        long_row.locator('input[type="checkbox"]').check()
        assert page.locator("#librarySelectedCount").inner_text() == "Выбрано: 1"
        page.locator('[data-library-sort="size"]').click()
        page.wait_for_function("document.querySelector('#libraryTable .file-name')?.textContent.startsWith('a')")
        assert page.locator("#libraryTable .file-name").all_text_contents() == [long_name, "z-other.mp4"]
        assert page.locator("#librarySelectedCount").inner_text() == "Выбрано: 1"

        for width in (375, 768, 1366):
            page.set_viewport_size({"width": width, "height": 900})
            wrap = page.locator(".wrap")
            assert wrap.evaluate("el => el.classList.contains('library-wide')")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            assert long_row.evaluate("el => getComputedStyle(el).display") == ("flex" if width == 375 else "table-row")
            assert long_row.get_by_role("button", name="Смотреть", exact=True).is_visible()
            assert long_row.get_by_role("link", name="Скачать", exact=True).is_visible()
            assert long_row.get_by_role("button", name="Удалить", exact=True).is_visible()

            wrap_width = wrap.evaluate("el => el.getBoundingClientRect().width")
            if width >= 768:
                assert wrap_width > 720
                assert wrap_width <= min(width, 1200)
            else:
                assert wrap_width == width
            if width == 1366:
                name_box = long_row.locator(".file-name").evaluate("el => el.getBoundingClientRect().toJSON()")
                actions_box = long_row.locator(".file-actions").evaluate("el => el.getBoundingClientRect().toJSON()")
                assert name_box["width"] >= 300
                assert name_box["right"] <= actions_box["left"] + 1

            for tab_name in ("Видео", "Торренты"):
                page.get_by_role("button", name=tab_name, exact=True).click()
                assert not wrap.evaluate("el => el.classList.contains('library-wide')")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                if width >= 768:
                    assert wrap.evaluate("el => el.getBoundingClientRect().width <= 720")
                page.get_by_role("button", name="Библиотека", exact=True).click()
                assert wrap.evaluate("el => el.classList.contains('library-wide')")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()


def test_unknown_torrent_requires_verification_before_playback_or_resume():
    state = {
        "files": [{"job_id": "manage123", "title": "Show", "filename": "E01.mkv",
                   "torrent": True, "state": "unknown", "mtime": 1}],
        "library": [], "calls": [],
        "torrents": [{"job_id": "manage123", "title": "Show", "state": "unknown", "percent": None}],
        "torrent_file": {"index": 1, "path": "Show/E01.mkv", "size": 100,
                         "percent": None, "selected": True, "done": True, "state": "unknown"},
    }
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        open_page(page, state)
        server = page.locator('#serverList .job[data-job-id="manage123"]')
        server.locator(".meta").get_by_text("Состояние неизвестно", exact=False).wait_for()
        assert server.get_by_role("button", name="Смотреть").count() == 0
        assert server.locator("a.dl").count() == 0
        page.get_by_role("button", name="Торренты", exact=True).click()
        torrent = page.locator('#torrentJobs .job[data-job-id="manage123"]')
        torrent.locator(".meta").get_by_text("Состояние неизвестно", exact=False).wait_for()
        assert torrent.get_by_role("button", name="Продолжить").count() == 0
        torrent.get_by_text("Файлы в раздаче").click()
        torrent.get_by_text("Show/E01.mkv").wait_for()
        assert torrent.get_by_role("button", name="Смотреть").count() == 0
        assert torrent.locator("a.dl").count() == 0
        state["verify_error"] = "Нет метаданных торрента"
        with page.expect_event("dialog") as error:
            torrent.get_by_role("button", name="Проверить хэши").click()
        assert error.value.message == "Не удалось: Нет метаданных торрента"
        error.value.accept()
        assert torrent.get_by_role("button", name="Проверить хэши").is_enabled()
        state["calls"].clear()
        del state["verify_error"]
        torrent.get_by_role("button", name="Проверить хэши").click()
        torrent.get_by_text("Проверка хэшей", exact=False).wait_for()
        assert state["calls"] == [("/api/torrent/manage123/verify", None)]
        browser.close()
