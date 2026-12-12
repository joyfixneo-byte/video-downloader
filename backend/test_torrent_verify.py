import hashlib
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from test_instance_staging import instances
from test_torrent_files import bencode


def test_offline_verification_crosses_file_boundaries_and_detects_corruption(instances):
    app, _ = instances
    job = app.STAGING_DIR / 'crosspiece'
    (job / 'show').mkdir(parents=True)
    payload = b'abcdefgh'
    info = {b'name': b'show', b'piece length': 4,
            b'pieces': hashlib.sha1(payload[:4]).digest() + hashlib.sha1(payload[4:]).digest(),
            b'files': [{b'path': [b'a'], b'length': 3}, {b'path': [b'b'], b'length': 5}]}
    (job / '.meta.torrent').write_bytes(bencode({b'info': info}))
    (job / '.torrent_job').touch()
    (job / '.selected').write_text('1,2')
    (job / 'show/a').write_bytes(payload[:3])
    (job / 'show/b').write_bytes(b'X' + payload[4:])
    app._verify_torrent_data(job)
    rows = app._torrent_status_files(job)
    assert [r['downloaded'] for r in rows] == [0, 4]
    assert not any(r['done'] for r in rows)
    (job / 'show/b').write_bytes(payload[3:])
    assert app._torrent_verified_progress(job, app._torrent_file_list(job / '.meta.torrent')) == {}
    app._verify_torrent_data(job)
    assert all(r['done'] for r in app._torrent_status_files(job))


def test_verify_blocks_competing_operations(instances, monkeypatch):
    app, _ = instances
    job = app.STAGING_DIR / 'checkingjob'
    job.mkdir()
    info = {b'name': b'a', b'length': 3, b'piece length': 4, b'pieces': hashlib.sha1(b'abc').digest()}
    (job / '.meta.torrent').write_bytes(bencode({b'info': info}))
    (job / '.torrent_job').touch()
    (job / '.selected').write_text('1')
    (job / 'a').write_bytes(b'abc')
    monkeypatch.setattr(app.threading, 'Thread', Mock())
    app.torrent_verify('checkingjob')
    actions = [lambda: app.torrent_verify('checkingjob'),
               lambda: app.torrent_resume('checkingjob'),
               lambda: app.torrent_delete('checkingjob', app.TorrentDeleteRequest(delete_files=True)),
               lambda: app.torrent_pause_files('checkingjob', app.TorrentAddFilesRequest(files=[1])),
               lambda: app.torrent_add_files('checkingjob', app.TorrentAddFilesRequest(files=[1])),
               lambda: app.library_add(app.LibraryAddRequest(job_id='checkingjob'))]
    for action in actions:
        with pytest.raises(HTTPException) as error:
            action()
        assert error.value.status_code == 409
    assert (job / 'a').read_bytes() == b'abc'
