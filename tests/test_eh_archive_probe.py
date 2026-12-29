from __future__ import annotations

import asyncio
from email.utils import formatdate

import httpx
import pytest

from pixivfeed.provider.ehentai._archive import (
    ArchiveError,
    ArchiveLockedError,
    ArchiveRateLimitedError,
    _retry_after_seconds,
    download_archive_with_timeout,
)

NODE = "https://node.hath.network/archive/123/private"
ZIP = b"PK\x03\x04" + b"x" * 4092


@pytest.fixture
def waits(monkeypatch):
    delays = []

    async def record(seconds):
        delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)
    return delays


def _download(tmp_path, handler, *, timeout=300):
    dest = tmp_path / "test.zip"

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await download_archive_with_timeout(client, NODE, dest, timeout, min_parallel_size=1)

    asyncio.run(run())
    assert dest.read_bytes() == ZIP
    assert not dest.with_suffix(".zip.part").exists()


def test_hath_range_429_waits_before_each_single_stream_retry(tmp_path, waits):
    ranges = []
    singles = []

    def handler(request):
        assert str(request.url) == NODE + "?start=1"
        assert request.method == "GET"
        if "Range" in request.headers:
            ranges.append(request.headers["Range"])
            if len(ranges) == 1:
                return httpx.Response(206, headers={"Content-Range": "bytes 0-2047/4096"}, content=ZIP[:2048])
            return httpx.Response(429, headers={"Retry-After": "9"})
        assert not (tmp_path / "test.zip.part").exists()
        singles.append(list(waits))
        if len(singles) == 1:
            return httpx.Response(429)
        return httpx.Response(200, content=ZIP)

    _download(tmp_path, handler)
    assert ranges == ["bytes=0-2047", "bytes=0-2047", "bytes=2048-4095"]
    assert singles == [[9], [9, 30]]


def test_probe_429_retries_bounded_without_range(tmp_path, waits):
    attempts = []

    def handler(request):
        attempts.append(request.headers.get("Range"))
        return httpx.Response(429, headers={"Retry-After": "invalid"})

    with pytest.raises(ArchiveRateLimitedError, match="HTTP 429"):
        _download(tmp_path, handler)
    assert attempts == ["bytes=0-2047", None, None]
    assert waits == [15, 30]
    assert not list(tmp_path.iterdir())


def test_single_stream_retry_after_exceeds_deadline(tmp_path, waits):
    def handler(request):
        if "Range" in request.headers:
            return httpx.Response(200, content=ZIP)
        return httpx.Response(429, headers={"Retry-After": "120"})

    with pytest.raises(ArchiveRateLimitedError, match="HTTP 429"):
        _download(tmp_path, handler, timeout=60)
    assert not waits


def test_retry_after_supports_http_date(monkeypatch):
    monkeypatch.setattr("time.time", lambda: 1735689600.5)
    assert _retry_after_seconds(formatdate(1735689610, usegmt=True)) == 10


@pytest.mark.parametrize("body", [b"<html>private</html>", b""])
def test_plain_get_after_rate_limit_must_be_zip(tmp_path, waits, body):
    def handler(request):
        if "Range" in request.headers:
            return httpx.Response(429)
        return httpx.Response(200, content=body)

    with pytest.raises(ArchiveError, match="非 ZIP|空文件"):
        _download(tmp_path, handler)
    assert waits == [15]
    assert not list(tmp_path.iterdir())


def test_locked_session_stops_single_stream_retries(tmp_path, waits):
    def handler(request):
        if "Range" in request.headers:
            return httpx.Response(429)
        return httpx.Response(404, text="This archive session has been used from too many different locations.")

    with pytest.raises(ArchiveLockedError):
        _download(tmp_path, handler)
    assert waits == [15]


@pytest.mark.parametrize("status", [404, 503, 200])
def test_probe_exhaustion_preserves_reason_and_skips_last_sleep(tmp_path, waits, status):
    def handler(request):
        return httpx.Response(status, text="<title>Archiver</title>")

    with pytest.raises(ArchiveError, match=f"6 probe attempts .*HTTP {status}"):
        _download(tmp_path, handler)
    assert waits == [5, 7, 9, 11, 13]
