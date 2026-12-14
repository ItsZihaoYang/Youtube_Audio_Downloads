from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

import youtube_dl_server as srv


@pytest.fixture()
def client():
    with TestClient(srv.app) as c:
        yield c


def test_home_and_compat_pages(client: TestClient):
    for path in ("/", "/youtube-dl"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert 'addEventListener("paste"' in resp.text
        assert 'value="best_native"' in resp.text


def test_healthz(client: TestClient):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["tools"]["ffmpeg"] is True
    assert body["tools"]["ffprobe"] is True
    assert body["tools"]["deno"] is True


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/watch?v=jNQXAC9IVRw", True),
        ("https://youtu.be/jNQXAC9IVRw", True),
        ("https://music.youtube.com/watch?v=jNQXAC9IVRw&list=RDAMVM", True),
        ("https://www.youtube.com/shorts/abcdefghijk", True),
        ("https://www.youtube.com/playlist?list=PL123456", True),
        ("https://m.youtube.com/watch?v=jNQXAC9IVRw", True),
        ("not a url", False),
        ("https://example.com/video", False),
        ("javascript:alert(1)", False),
    ],
)
def test_is_youtube_url(url: str, expected: bool):
    assert srv.is_youtube_url(url) is expected


def test_build_ydl_opts_presets(tmp_path: Path):
    native = srv.build_ydl_opts("best_native", tmp_path)
    assert native["format"] == "bestaudio/best"
    assert native["noplaylist"] is True
    assert native["windowsfilenames"] is True
    assert native["writethumbnail"] is False
    assert native["postprocessors"][0]["preferredcodec"] == "best"

    mp3 = srv.build_ydl_opts("mp3", tmp_path)
    assert mp3["writethumbnail"] is True
    assert mp3["postprocessors"][0]["preferredcodec"] == "mp3"
    assert mp3["postprocessors"][0]["preferredquality"] == "320"
    assert any(pp["key"] == "EmbedThumbnail" for pp in mp3["postprocessors"])

    m4a = srv.build_ydl_opts("m4a", tmp_path)
    assert m4a["postprocessors"][0]["preferredcodec"] == "m4a"
    assert m4a["postprocessors"][0]["preferredquality"] == "0"

    flac = srv.build_ydl_opts("flac", tmp_path)
    assert flac["postprocessors"][0]["preferredcodec"] == "flac"

    custom = srv.build_ydl_opts(
        "unknown_fmt",
        tmp_path,
        proxy=" http://127.0.0.1:8902 ",
        cookies_browser="Chrome",
        allow_playlist=True,
    )
    assert custom["postprocessors"][0]["preferredcodec"] == "best"
    assert custom["proxy"] == "http://127.0.0.1:8902"
    assert custom["cookiesfrombrowser"] == ("chrome",)
    assert custom["noplaylist"] is False


def test_api_download_rejects_invalid_url(client: TestClient):
    resp = client.post("/api/download", json={"url": "ftp://youtube.com/watch?v=123"})
    assert resp.status_code == 400

    resp2 = client.post("/api/download", json={"url": "just text"})
    assert resp2.status_code == 400


def test_api_download_enqueues_and_deduplicates(client: TestClient):
    with srv.TASKS_LOCK:
        srv.TASKS.clear()

    with patch.object(srv.EXECUTOR, "submit") as mock_submit:
        r1 = client.post(
            "/api/download",
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "format": "best_native"},
        )
        r2 = client.post(
            "/api/download",
            json={"url": "https://www.youtube.com/watch?v=jNQXAC9IVRw", "format": "best_native"},
        )

    assert r1.status_code == 202
    assert r2.status_code == 202
    d1, d2 = r1.json(), r2.json()
    assert d1["deduplicated"] is False
    assert d2["deduplicated"] is True
    assert d1["task_id"] == d2["task_id"]
    assert mock_submit.call_count == 1


def test_path_traversal_blocked(client: TestClient):
    for bad_path in ("..%2Fyoutube_dl_server.py", "../youtube_dl_server.py", "..\\youtube_dl_server.py"):
        r_get = client.get(f"/files/{bad_path}")
        assert r_get.status_code in (400, 404)
        r_del = client.delete(f"/api/files/{bad_path}")
        assert r_del.status_code in (400, 404)
