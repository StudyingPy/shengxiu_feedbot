import zipfile
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from pixivfeed.channel.telegram import handlers
from pixivfeed.provider import ParsedRef
from pixivfeed.provider.ehentai import EHGallery, EHMode, EHentaiProvider
from pixivfeed.provider.ehentai._archive import extract_archive
from pixivfeed.storage.cache_keymap import cache_keys_for_path_segment


def test_extract_only_new_images_in_natural_order(tmp_path):
    target = tmp_path / "gallery"
    target.mkdir()
    (target / "stale.jpg").write_bytes(b"old")
    archive = tmp_path / "input.zip"
    names = ["a/1.jpg", "a/2.jpg", "a/10.jpg", "b/1.jpg", "b/p#3.png"]
    with zipfile.ZipFile(archive, "w") as zf:
        for name in reversed(names):
            zf.writestr(name, name)
        zf.writestr("info.txt", "ignored")
    images = extract_archive(archive, target).image_paths
    assert [img.read_text(encoding="utf-8") for img in images] == names
    assert all(img.parent == target and "#" not in img.name for img in images)
    assert not list(target.glob(".extract-*"))


@pytest.mark.asyncio
async def test_sample_fallback_does_not_poison_original_cache(tmp_path, monkeypatch):
    cfg = NS(
        collectors=NS(download_concurrency=2),
        storage=NS(r2=NS(enabled=False)),
        templates=NS(gallery=NS(page_title="", page_header="", page_footer="")),
    )
    provider = EHentaiProvider(tmp_path, "https://cache.invalid", config=cfg)
    ref = ParsedRef(provider.name, "gallery", "123/abc", "")
    gallery = EHGallery(provider.name, "123", "abc", "gallery", 2, ["https://test.invalid/1", "https://test.invalid/2"])
    available = False

    def respond(request):
        path = request.url.path
        if path in ("/1", "/2"):
            if path == "/2" and not available:
                return httpx.Response(200, text='<img id="img" src="https://test.invalid/sample.jpg">')
            return httpx.Response(200, text=f'<a href="https://test.invalid/fullimg{path}.jpg">link</a>')
        return httpx.Response(200, content=path.encode())

    monkeypatch.setattr(provider, "_fetch_gallery_meta", AsyncMock(return_value=gallery))
    monkeypatch.setattr(provider, "_make_client", lambda mode: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    cache = NS(get=AsyncMock(return_value=None), put=AsyncMock())
    publisher = NS(publish_gallery=AsyncMock(return_value=NS(
        primary_url="https://telegra.ph/test", page_count=1, durable=True,
        r2_image_count=2, fallback_image_count=0, fallback_reason="",
    )))
    ctx = NS(bot_data=dict(config=cfg, registry=NS(find_by_name=lambda name: provider),
                           publisher=publisher, telegraph_cache=cache, allowlist=None))
    msg = NS(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())

    async def publish():
        await handlers._eh_run_with_mode(NS(), ctx, ref, mode=EHMode.PAGE_ORIGINAL, placeholder=msg)
        return publisher.publish_gallery.await_args.args[0]

    first = await publish()
    assert first.extra_vars["sample_fallback_pages"] == [2]
    assert "第 2 页" in msg.edit_text.await_args.args[0]
    cache.put.assert_not_awaited()
    available = True
    second = await publish()
    assert second.extra_vars["sample_fallback_pages"] == []
    assert second.images[1].local_path.read_bytes() == b"/fullimg/2.jpg"
    assert first.images[1].local_path.read_bytes() == b"/sample.jpg"
    cache.put.assert_awaited_once()
    kind = cache.put.await_args.args[0]
    assert kind != "e-hentai.org/gallery/page_original"
    assert cache_keys_for_path_segment(second.images[1].local_path.parent.name) == [(kind, ref.id)]
