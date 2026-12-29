import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import RetryAfter

from pixivfeed.channel.telegram import handlers as h
from pixivfeed.provider import ParsedRef
from pixivfeed.provider.ehentai import EHMode
from pixivfeed.provider.pixiv import downloader


@pytest.mark.asyncio
async def test_document_stream_reopens_on_retry(tmp_path, monkeypatch):
    path = tmp_path / "test.zip"
    path.write_bytes(b"x" * 300000)
    streams = []

    async def send(document, **kwargs):
        stream = document.input_file_content
        assert stream.tell() == 0
        streams.append(stream)
        request = httpx.Request("POST", "https://test.invalid", files={"document": document.field_tuple})
        sizes = [len(chunk) async for chunk in request.stream]
        assert sum(sizes) > 300000 and max(sizes) < 300000
        if len(streams) == 1:
            raise RetryAfter(1)

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    ctx = NS(bot=NS(send_document=send), bot_data={"config": NS(telegram=NS(base_url="local", local_mode=True))})
    msg = NS(message_id=12, edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    assert await h._send_zip_file(ctx, 1, path, h.Progress(msg), caption="", reply_to=3)
    assert len(streams) == 2 and all(f.closed for f in streams)


@pytest.mark.asyncio
async def test_conversion_holds_pixiv_slots(tmp_path, monkeypatch):
    gate = asyncio.Event()
    full = asyncio.Event()
    count = 0

    async def offload(fn, *args):
        nonlocal count
        if fn is downloader._to_tg_photo:
            count += 1
            if count == 2:
                full.set()
            await gate.wait()
            args[1].write_bytes(b"thumb")
        else:
            fn(*args)

    monkeypatch.setattr(asyncio, "to_thread", offload)
    api = NS(download_image=AsyncMock(return_value=b"raw"))
    dl = downloader.PixivDownloader(api, tmp_path, concurrency=2)
    task = asyncio.create_task(dl.download_illust("42", ["https://test.invalid/p.jpg"] * 20))
    await asyncio.wait_for(full.wait(), 2)
    before = api.download_image.await_count
    gate.set()
    assert len(await task) == 20
    assert before == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", list(EHMode))
async def test_group_queue_and_download_use_same_mode(monkeypatch, mode):
    provider = NS(default_mode=mode)
    enqueue = AsyncMock()
    run = AsyncMock()
    monkeypatch.setattr(h, "_ctx", lambda c: (None,) * 5)
    monkeypatch.setattr(h, "_eh_provider", lambda *args: provider)
    monkeypatch.setattr(h, "_gate_disk_space", AsyncMock(return_value=True))
    monkeypatch.setattr(h, "_enqueue", enqueue)
    monkeypatch.setattr(h, "_eh_run_with_mode", run)
    update = NS(effective_chat=NS(type="group"), effective_user=NS(id=1), message=NS(reply_text=AsyncMock()))
    await h._handle_ref(update, NS(), ParsedRef("exhentai.org", "gallery", "1/t", ""), mode="auto")
    kwargs = enqueue.await_args.kwargs
    assert kwargs["category"] == ("archive_zip" if mode.is_archive else "telegraph_publish")
    provider.default_mode = EHMode.PAGE_SAMPLE
    await kwargs["coro_factory"]()
    assert run.await_args.kwargs["mode"] is mode
