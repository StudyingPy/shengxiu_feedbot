import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from pixivfeed.channel.telegram import handlers as h
from pixivfeed.channel.telegram.jobqueue import JobQueueManager


@pytest.mark.asyncio
async def test_cancel_during_start_never_runs_and_finished_is_final():
    jq = JobQueueManager(set())
    jq.register("test", 1)
    entered = asyncio.Event()
    job = AsyncMock()
    cancelled = AsyncMock()

    async def start():
        entered.set()
        await asyncio.Event().wait()

    await jq.start_all()
    try:
        handle = await jq.submit("test", user_id=1, coro_factory=job, on_started=start, on_cancelled=cancelled)
        await asyncio.wait_for(entered.wait(), 2)
        assert await handle.cancel() == "running"
        await asyncio.wait_for(handle.queue._queue.join(), 2)
        job.assert_not_awaited()
        cancelled.assert_awaited_once()
        assert await handle.cancel() == "already-cancelled"
        done = await jq.submit("test", user_id=1, coro_factory=job)
        await asyncio.wait_for(done.queue._queue.join(), 2)
        assert await done.cancel() == "finished"
        job.assert_awaited_once()
    finally:
        await jq.stop_all()


@pytest.mark.asyncio
async def test_cancel_token_lifetime_and_queue_limit():
    jq = JobQueueManager(set())
    jq.register("test", 1, max_per_user_pending=1)
    ctx = NS(bot_data={"job_queue": jq})
    msg = NS(message_id=1, edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    results = []

    async def work():
        progress = h.Progress(msg)
        h._attach_progress_markup(progress, msg)
        results.append(bool(progress._markup))
        await h._drop_cancel_button(msg, progress)
        await progress.status("publishing")
        results.append(msg.edit_text.await_args.kwargs["reply_markup"])

    async def submit(fn):
        return await h._enqueue(ctx, category="test", user_id=1, placeholder=msg, work_label="job", coro_factory=fn)

    skipped = AsyncMock()
    assert await submit(skipped)
    assert not await submit(skipped)
    assert len(h._CANCEL_TOKENS) == 1
    handle = next(iter(h._CANCEL_TOKENS.values()))["handle"]
    assert await handle.cancel() == "queued"
    assert await submit(work)
    await jq.start_all()
    try:
        await asyncio.wait_for(handle.queue._queue.join(), 2)
        assert results == [True, None]
        skipped.assert_not_awaited()
        assert not h._CANCEL_TOKENS
        assert await submit(AsyncMock(side_effect=ValueError("mock failure")))
        await asyncio.wait_for(handle.queue._queue.join(), 2)
        assert not h._CANCEL_TOKENS
    finally:
        await jq.stop_all()
