import hashlib
import struct
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from test_instance_staging import instances
from test_torrent_files import bencode


@pytest.mark.parametrize("control", ["incomplete", "missing", "corrupt"])
def test_full_sized_incomplete_torrent_is_never_playable_after_restart(instances, monkeypatch, control):
    app, _ = instances
    job = app.STAGING_DIR / "pausedjob"
    (job / "Show").mkdir(parents=True)
    payload = b"downloaded pieces"
    info = {b"name": b"Show", b"piece length": 8,
            b"pieces": hashlib.sha1(payload[:8]).digest() + hashlib.sha1(payload[8:16]).digest() + hashlib.sha1(payload[16:]).digest(),
            b"files": [{b"path": [b"video.mp4"], b"length": len(payload)}]}
    (job / ".meta.torrent").write_bytes(bencode({b"info": info}))
    (job / ".torrent_job").touch()
    (job / ".selected").write_text("1")
    (job / ".paused").touch()
    (job / "Show/video.mp4").write_bytes(payload[:8] + b"\0" * (len(payload) - 8))
    if control != "missing":
        digest = hashlib.sha1(bencode(info)).digest() if control == "incomplete" else b"x" * 20
        (job / "Show.aria2").write_bytes(struct.pack(">HII", 1, 1, 20) + digest + struct.pack(">IQQI", 8, len(payload), 0, 1) + b"\x80" + b"\0" * 4)
    worker = Mock()
    monkeypatch.setattr(app.threading, "Thread", worker)
    app._resume_interrupted_torrents()
    worker.assert_not_called()
    row = app.torrent_job_files("pausedjob")["files"][0]
    assert not row["done"] and row["percent"] != 100
    listing = app.list_torrents()["torrents"]
    assert listing[0]["state"] != "done"
    for action in (lambda: app.get_file("pausedjob", "Show/video.mp4"),
                   lambda: app.play_file("pausedjob", "Show/video.mp4")):
        with pytest.raises(HTTPException):
            action()


def test_published_file_is_guarded_on_both_instances_until_verified(instances):
    a, b = instances
    job = b.STAGING_DIR / "otherjob"
    job.mkdir()
    content = b"verified contents"
    info = {b"name": b"Show", b"piece length": len(content),
            b"pieces": hashlib.sha1(content).digest(),
            b"files": [{b"path": [b"video.mp4"], b"length": len(content)}]}
    (job / ".meta.torrent").write_bytes(bencode({b"info": info}))
    (job / ".torrent_job").touch()
    (job / ".published").write_text('{"Show/video.mp4":"saved.mp4"}', encoding="utf-8")
    (a.SHARE_PATH / "saved.mp4").write_bytes(content)
    (a.SHARE_PATH / "unrelated.mp4").write_bytes(b"not a torrent")
    for instance in (a, b):
        assert {f["name"] for f in instance.library_list()["files"]} == {"unrelated.mp4"}
        for action in (lambda: instance.library_file("saved.mp4"), lambda: instance.library_play("saved.mp4")):
            with pytest.raises(HTTPException) as error:
                action()
            assert error.value.status_code == 409
    b._verify_torrent_data(job)
    for instance in (a, b):
        assert {f["name"] for f in instance.library_list()["files"]} == {"saved.mp4", "unrelated.mp4"}
        assert instance.library_file("saved.mp4").path == a.SHARE_PATH / "saved.mp4"
