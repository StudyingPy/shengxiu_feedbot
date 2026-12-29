"""e-hentai / exhentai Provider，支持四种抓取模式。

模式定义见 ./_modes.py：page_sample / page_original / archive_resample / archive_original
archive 流水线见 ./_archive.py

URL 形式：
    https://e-hentai.org/g/{gid}/{token}
    https://exhentai.org/g/{gid}/{token}

ParsedRef.id 使用 'gid/token' 复合 key，handler 拿到后可以选择不同 mode 调
fetch_and_download_with_mode(ref, mode)。

公共契约 fetch_and_download(ref) 走该 Provider 的 default_mode（由 config 提供）。
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from ...utils import logger
from .. import GalleryImage, GalleryWork, ParsedRef, ProgressHook, Provider, StatusUpdater
from .._common import (
    download_to_file,
    make_http_client,
    relative_url,
    safe_ext_from_url,
)
from ._archive import (
    ArchiveError,
    ArchiveLockedError,
    ArchiveRateLimitedError,
    compute_archive_timeout,
    download_archive_with_timeout,
    extract_archive,
    fetch_archiver_token,
    refresh_download_link,
    request_archive,
)
from ._modes import BASE_HEADERS, EHMode
from ._search import (
    EHSearchAuthError,
    EHSearchBlockedError,
    EHSearchError,
    SearchResultItem,
    SearchResultPage,
    search_eh,
)
from ._tagdb import EHTagDB


class EHError(Exception):
    """e-hentai/exhentai 解析或下载失败的统一类型。"""


class EHArchiveCancelled(asyncio.CancelledError):
    """归档申请后取消，保留已知 GP，同时让队列仍按取消处理。"""

    def __init__(self, gp_cost: int):
        super().__init__()
        self.gp_cost = gp_cost


class EHArchiveError(EHError):
    """archive 申请后发生的失败，保留 chooser 显示的 GP 消耗。"""

    def __init__(self, message: str, *, gp_cost: int = 0):
        super().__init__(message)
        self.gp_cost = max(0, int(gp_cost))


class EHGalleryUnavailable(EHError):
    """画廊在当前 host 上不可用（404、被搬到 ex、需要更高权限等）。

    handler 拿到这个异常时可以考虑 fallback：在 e-hentai 上不可用 → 试试 exhentai。
    """


@dataclass
class EHGallery:
    """画廊元数据。fetch_meta 阶段就拿全的字段。"""

    host: str
    gallery_id: str
    token: str
    title: str
    page_count: int                # 总页数（从主页第一页 HTML 抠到）
    image_page_urls: list[str]     # 子页 URL（page_sample / page_original 用）
    # 详情页头部信息（v0.7.x 新增；不影响下载流程，纯展示用）
    category: str = ""                                    # "Doujinshi" / "Manga" / ...
    tags: list[str] = field(default_factory=list)        # ["language:chinese", "parody:voiceroid", ...]


# ---------------------------------------------------------------------------
# URL/HTML 解析常量（DojinGo 移植 + 扩展）
# ---------------------------------------------------------------------------

_EH_TITLE_RE = re.compile(r'<h1 id="gn">(.*?)</h1>')
# 主页 HTML 里的 "X pages" 文本
_EH_PAGE_COUNT_RE = re.compile(r"<td class=\"gdt2\">(\d+)\s*pages?</td>", re.IGNORECASE)
_EH_IMAGE_RE = re.compile(r'<img id="img" src="(.*?)"')
# 子页里 "Download original X x Y" 链接的 href。
# e-hentai 在 2025 前后把这条链接从 query 形式改成路径形式，两种都要兼容：
#   老式 query : https://e-hentai.org/fullimg.php?gid=X&page=Y&key=Z
#   新式 path  : https://e-hentai.org/fullimg/X/Y/Z/N.png  （无 .php、无 ?）
# 老正则只接受 `?query` → 在新页面上拿不到 fullimg，_extract_page_image_urls
# 会静默 fallback 回 sample，导致 PAGE_ORIGINAL 实际产出 = PAGE_SAMPLE 大小。
# `<a[^>]*?href=` 是为了兼容 href 不在第一个属性位（极少见但便宜）。
_EH_FULLIMG_RE = re.compile(
    r'<a[^>]*?href="(https?://[^"]+/fullimg(?:\.php\?[^"]+|/[^"]+?))"',
    re.IGNORECASE,
)
# 画廊不可用的几类错误文案。eh 通常返回 200 + 错误页，需要识别这些文案
# 才能把"真正 404"和"网络抖动"区分开。
_EH_UNAVAILABLE_RE = re.compile(
    r"(Gallery (Not Available|not found|removed)|"
    r"This gallery has been removed|"
    r"Key missing, or incorrect key provided|"
    r"You are not allowed to view this gallery|"
    r"This gallery is unavailable due to a copyright claim)",
    re.IGNORECASE,
)


def _next_page_marker(album_url: str, next_page: int) -> str:
    return f'<a href="{album_url}/?p={next_page}" onclick="return false">'


def _normalize_gallery_url(host: str, raw_url: str) -> tuple[str, str, str]:
    raw = raw_url.strip().rstrip("/")
    for prefix in (f"https://{host}", f"http://{host}"):
        if raw.startswith(prefix):
            path = raw[len(prefix):]
            break
    else:
        raise EHError(f"unrecognized eh url: {raw_url!r}")
    parts = [p for p in path.split("/") if p]
    if len(parts) < 3 or parts[0] != "g":
        raise EHError(f"invalid eh gallery path: {raw_url!r}")
    return f"https://{host}/g/{parts[1]}/{parts[2]}", parts[1], parts[2]


def _parse_gallery_detail(soup: BeautifulSoup) -> tuple[str, list[str]]:
    """从画廊详情页第一页 HTML 抠出 category + 全部 tags。

    解析失败（HTML 结构变了）时不抛异常，返回 ("", [])，调用方按"没拿到详情"
    处理——下载流程仍然能跑，只是详情卡少了几个字段。

    selector：
    - 分类：``#gdc .cs`` 文本（"Doujinshi" / "Manga" / ...）
    - tags：``#taglist table tr`` 每行 ``td.tc`` 是 namespace（带尾巴冒号），
      第 2 个 td 里所有 ``div.gt | div.gtl | div.gtw`` 的 ``a`` 文本是 value。
      .gt/.gtl/.gtw 分别对应正常/低权重/警告 tag，列表里不区分。
    """
    category = ""
    cs = soup.select_one("#gdc .cs")
    if cs:
        category = cs.get_text(strip=True)

    tags: list[str] = []
    for tr in soup.select("#taglist table tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        ns = tds[0].get_text(strip=True).rstrip(":")
        if not ns:
            continue
        for tag_div in tds[1].select("div.gt, div.gtl, div.gtw"):
            a = tag_div.find("a")
            value = (a.get_text(strip=True) if a else tag_div.get_text(strip=True)).strip()
            if value:
                tags.append(f"{ns}:{value}")

    return category, tags


# ---------------------------------------------------------------------------
# 主 Provider
# ---------------------------------------------------------------------------


class _EHFamilyProvider(Provider):
    """e-hentai 与 exhentai 共享的实现基类。"""

    HOST: str = ""

    def __init__(
        self,
        cache_dir: str | Path,
        public_base_url: str,
        *,
        config,                       # Config 实例，运行时读 default_mode 等
    ):
        self.cache_dir = Path(cache_dir)
        self.public_base_url = public_base_url.rstrip("/")
        self.config = config

    @property
    def name(self) -> str:
        return self.HOST  # 'e-hentai.org' 或 'exhentai.org'

    def _cookies_for(self, mode: EHMode | None) -> dict[str, str]:
        """根据 mode 决定使用的 cookie。

        基类只放 nw=1。子类按需 override 加 ipb_pass_hash 等登录 cookie。

        在 e-hentai 上：
          - PAGE_SAMPLE：纯公开数据，nw=1 即可
          - 其他模式：需要登录态（消耗 GP/Credits 或免费 archive 配额），
            借用 exhentai 的 cookie——同一个账户用 e-hentai 域名也认。
        在 exhentai 上：所有 mode 都需要登录 cookie。
        """
        return {"nw": "1"}

    @property
    def _site_url_re(self) -> re.Pattern:
        return re.compile(
            rf"https?://{re.escape(self.HOST)}/g/\w+/[\w-]+",
            re.IGNORECASE,
        )

    @property
    def _collector_cfg(self):
        """从 self.config 读对应的 ehentai/exhentai 子配置。"""
        if self.HOST == "e-hentai.org":
            return self.config.collectors.ehentai
        return self.config.collectors.exhentai

    @property
    def _shared_cfg(self):
        return self.config.collectors

    @property
    def default_mode(self) -> EHMode:
        return EHMode(self._collector_cfg.default_mode)

    @property
    def archive_timeout(self) -> int:
        return self._collector_cfg.archive_timeout

    def can_handle(self, text: str) -> bool:
        if not self._collector_cfg.enabled:
            return False
        return bool(self._site_url_re.search(text))

    def extract_refs(self, text: str) -> list[ParsedRef]:
        seen: set[str] = set()
        refs: list[ParsedRef] = []
        for m in self._site_url_re.finditer(text):
            url = m.group(0)
            try:
                _, gid, token = _normalize_gallery_url(self.HOST, url)
            except EHError:
                continue
            key = f"{gid}/{token}"
            if key in seen:
                continue
            seen.add(key)
            refs.append(ParsedRef(provider=self.name, kind="gallery", id=key, raw=url))
        return refs

    # ------------------------------------------------------------------
    # 公共契约：fetch_work 拉 meta，fetch_and_download 用默认模式抓
    # ------------------------------------------------------------------

    async def fetch_work(self, ref: ParsedRef) -> EHGallery:
        gid, token = ref.id.split("/", 1)
        return await self._fetch_gallery_meta(gid, token)

    async def fetch_and_download(
        self, ref: ParsedRef, *, on_progress: ProgressHook = None
    ) -> GalleryWork:
        return await self.fetch_and_download_with_mode(
            ref, self.default_mode, on_progress=on_progress,
        )

    async def fetch_and_download_with_mode(
        self,
        ref: ParsedRef,
        mode: EHMode,
        *,
        on_progress: ProgressHook = None,
        on_status: StatusUpdater = None,
    ) -> GalleryWork:
        """供按钮交互层调用：明确指定模式。

        - PAGE_*：`on_progress` 是 item hook（按图片张数）。
        - ARCHIVE_*：`on_status` 优先（富文本带 `[N线程]` 后缀、动态超时已自动算），
          没传时 fallback 到 `on_progress`（bytes hook，无后缀）。
        """
        gid, token = ref.id.split("/", 1)
        gallery = await self._fetch_gallery_meta(gid, token)

        # 针对每个 mode 单独建子目录，避免不同分辨率串图
        work_dir = self.cache_dir / f"{self._cache_prefix()}_{gid}_{token}_{mode.cache_key}"
        work_dir.mkdir(parents=True, exist_ok=True)
        archive_gp_cost = 0
        sample_indices: set[int] = set()

        async with self._make_client(mode) as client:
            if mode == EHMode.PAGE_SAMPLE:
                image_urls = await self._extract_page_image_urls(
                    client, gallery.image_page_urls, full=False,
                )
                local_paths = await self._download_direct(
                    client, image_urls, work_dir, on_progress=on_progress,
                )
            elif mode == EHMode.PAGE_ORIGINAL:
                image_urls = await self._extract_page_image_urls(
                    client, gallery.image_page_urls, full=True, sample_indices=sample_indices,
                )
                local_paths = await self._download_direct(
                    client, image_urls, work_dir, on_progress=on_progress, sample_indices=sample_indices,
                )
            else:  # archive
                local_paths, archive_gp_cost = await self._archive_pipeline(
                    client, gallery, mode, work_dir,
                    on_progress=on_progress, on_status=on_status,
                )

        images = [
            GalleryImage(
                page_index=i,
                local_path=p,
                public_url=relative_url(self.public_base_url, self.cache_dir, p),
            )
            for i, p in enumerate(local_paths)
        ]

        return GalleryWork(
            provider=self.name,
            kind="gallery",
            work_id=ref.id,
            source_url=f"https://{self.HOST}/g/{gid}/{token}",
            title=gallery.title,
            author="",
            images=images,
            extra_vars={
                "gallery_id": gid,
                "token": token,
                "host": self.HOST,
                "mode": mode.value,
                "sample_fallback_pages": sorted(i + 1 for i in sample_indices),
                # 只记录 archiver chooser 明确展示的 GP；网页逐页原图不纳入。
                "archive_gp_cost": archive_gp_cost,
                # 原始 tag 列表（["language:chinese", ...]）。翻译需要 ehtagdb
                # （在 channel 层 bot_data），所以这里只透传原文，渲染留给 channel。
                "eh_tag_list": list(gallery.tags),
            },
        )

    # ------------------------------------------------------------------
    # 内部：HTTP client 与画廊主页解析
    # ------------------------------------------------------------------

    def _make_client(self, mode: EHMode | None = None) -> httpx.AsyncClient:
        return make_http_client(
            headers=BASE_HEADERS,
            cookies=self._cookies_for(mode),
            timeout=self._shared_cfg.timeout,
        )

    def _cache_prefix(self) -> str:
        return "eh" if self.HOST == "e-hentai.org" else "ex"

    async def _fetch_gallery_meta(self, gid: str, token: str) -> EHGallery:
        album_url = f"https://{self.HOST}/g/{gid}/{token}"
        async with self._make_client() as client:
            pages_html = await self._paged_fetch(client, album_url)

        if not pages_html:
            raise EHError(f"{album_url}: no pages fetched")

        # 错误页识别（eh 常 200 返回错误文案）
        first_page = pages_html[0]
        if err := _EH_UNAVAILABLE_RE.search(first_page):
            raise EHGalleryUnavailable(
                f"{self.HOST}: gallery {gid}/{token} unavailable ({err.group(0)[:60]})"
            )

        title_match = _EH_TITLE_RE.search(first_page)
        title = title_match.group(1) if title_match else f"{self.HOST}-{gid}"

        page_count_match = _EH_PAGE_COUNT_RE.search(first_page)
        page_count = int(page_count_match.group(1)) if page_count_match else 0

        subpage_re = re.compile(
            rf"(?:(?:https:)?//{re.escape(self.HOST)})?(/s/\w+/{re.escape(gid)}-\d+)"
        )
        first_soup = BeautifulSoup(first_page, "html.parser")
        subpages: list[str] = []
        seen: set[str] = set()
        for index, html in enumerate(pages_html):
            soup = first_soup if index == 0 else BeautifulSoup(html, "html.parser")
            thumbnails = soup.find(id="gdt") or soup
            for anchor in thumbnails.find_all("a", href=True):
                match = subpage_re.fullmatch(anchor["href"])
                if match:
                    subpage_url = f"https://{self.HOST}{match[1]}"
                    if subpage_url not in seen:
                        seen.add(subpage_url)
                        subpages.append(subpage_url)

        if not subpages:
            if first_soup.select_one("#gn, #gdt"):
                reason = "已收到画廊详情页，未识别到图片子页链接"
            else:
                reason = "HTTP 200，但返回页面缺少画廊标题和缩略图区，请核对 Bot 的登录状态"
            error_type = EHGalleryUnavailable if self.HOST == "e-hentai.org" else EHError
            raise error_type(f"{self.HOST}: {reason}")

        if page_count == 0:
            page_count = len(subpages)

        category, detail_tags = _parse_gallery_detail(first_soup)

        return EHGallery(
            host=self.HOST,
            gallery_id=gid,
            token=token,
            title=title,
            page_count=page_count,
            image_page_urls=subpages,
            category=category,
            tags=detail_tags,
        )

    @staticmethod
    async def _paged_fetch(client: httpx.AsyncClient, album_url: str) -> list[str]:
        pages: list[str] = []
        for page in range(0, 200):
            url = f"{album_url}/?p={page}"
            resp = await client.get(url)
            if resp.url.host == "forums.e-hentai.org":
                raise EHGalleryUnavailable("请求转到了 EH 论坛，请核对 Bot 的登录 Cookie")
            if resp.status_code == 404:
                raise EHGalleryUnavailable(f"GET {url} returned HTTP 404")
            if resp.status_code != 200:
                raise EHError(f"GET {url} returned HTTP {resp.status_code}")
            if resp.url.host == "exhentai.org" and (
                not resp.content.strip() or resp.headers.get("content-type", "").lower().startswith("image/")
            ):
                raise EHError("EX 返回了空响应或图片，请核对 Bot 的登录 Cookie 和服务器出口")
            html = resp.text
            pages.append(html)
            if _next_page_marker(album_url, page + 1) not in html:
                break
        else:
            logger.warning(f"{album_url}: paged_fetch hit safety limit (200 pages)")
        return pages

    # ------------------------------------------------------------------
    # 模式 1 & 2：网页逐页抓取
    # ------------------------------------------------------------------

    async def _extract_page_image_urls(
        self,
        client: httpx.AsyncClient,
        subpages: list[str],
        *,
        full: bool,
        sample_indices: set[int] | None = None,
    ) -> list[str]:
        """对每个子页 GET → 抠图片 URL。

        full=False: <img id="img"> 的 sample URL
        full=True : "Download original X x Y" 链接（302 后才是真原图，但 httpx 跟 302）
        """
        from asyncio import Semaphore, gather
        sem = Semaphore(self._shared_cfg.download_concurrency)

        async def _one(idx: int, sub_url: str) -> str:
            async with sem:
                last_exc: Exception | None = None
                for attempt in range(3):
                    try:
                        resp = await client.get(sub_url)
                        if resp.status_code != 200:
                            raise EHError(f"subpage {sub_url} HTTP {resp.status_code}")
                        text = resp.text
                        if full:
                            m = _EH_FULLIMG_RE.search(text)
                            if m:
                                return m.group(1)
                            # 没有 fullimg 链接 = 用户没买原图权限或不让下；fallback 到 sample
                            logger.debug(
                                f"{sub_url}: no 'Download original' link, fallback to sample"
                            )
                        m_sample = _EH_IMAGE_RE.search(text)
                        if not m_sample:
                            raise EHError(f"subpage {sub_url}: image src not found")
                        if full and sample_indices is not None:
                            sample_indices.add(idx)
                        return m_sample.group(1)
                    except Exception as e:
                        last_exc = e
                assert last_exc is not None
                raise last_exc

        return list(await gather(*(_one(i, u) for i, u in enumerate(subpages))))

    async def _download_direct(
        self,
        client: httpx.AsyncClient,
        urls: list[str],
        work_dir: Path,
        *,
        on_progress: ProgressHook = None,
        sample_indices: set[int] | None = None,
    ) -> list[Path]:
        """直接下载图片到本地。每张图按 idx 命名。"""
        from asyncio import Lock, Semaphore, gather
        sem = Semaphore(self._shared_cfg.download_concurrency)

        dests: list[Path] = []
        for idx, url in enumerate(urls):
            ext = safe_ext_from_url(url, default=".jpg")
            suffix = "_sample" if sample_indices and idx in sample_indices else ""
            dests.append(work_dir / f"p{idx}{suffix}{ext}")

        total = len(urls)
        done = 0
        done_lock = Lock()

        async def _tick() -> None:
            nonlocal done
            if on_progress is None:
                return
            async with done_lock:
                done += 1
                cur = done
            try:
                await on_progress(cur, total)
            except Exception:
                logger.exception("eh/ex download progress hook raised; suppressed")

        async def _one(url: str, dest: Path) -> None:
            async with sem:
                # PAGE_ORIGINAL 有时会拿到 fullimg.php 那种带 query 的 URL
                # 服务端 302 到真正的图片，httpx follow_redirects=True 默认开了
                await download_to_file(client, url, dest, retries=3)
            await _tick()

        await gather(*(_one(u, d) for u, d in zip(urls, dests)))
        return dests

    # ------------------------------------------------------------------
    # 模式 3 & 4：archive 流水线
    # ------------------------------------------------------------------

    async def _archive_pipeline(
        self,
        client: httpx.AsyncClient,
        gallery: EHGallery,
        mode: EHMode,
        work_dir: Path,
        *,
        on_progress: ProgressHook = None,
        on_status: StatusUpdater = None,
    ) -> tuple[list[Path], int]:
        """走 archiver.php 拿 zip → 解压。

        - 用 `request_archive` 返回的预估字节数计算动态超时（5min + 5s/MB，封顶 1h），
          避免大画廊（>500MB）固定 300s timeout 死循环；config 的 archive_timeout
          作为下限，用户调高也尊重。
        - on_status / on_progress 透传给 `download_archive_with_timeout`。
        - 返回图片路径和 chooser 显示的 GP；失败时由 EHArchiveError 保留已知 GP。
        """
        album_url = f"https://{self.HOST}/g/{gallery.gallery_id}/{gallery.token}"
        gp_cost = 0
        zip_path = work_dir / f"archive-{uuid.uuid4().hex}.zip"
        try:
            archiver_token = await fetch_archiver_token(client, album_url)
            zip_url, estimated, gp_cost = await request_archive(
                client,
                self.HOST,
                gallery.gallery_id,
                gallery.token,
                archiver_token,
                mode,
            )
            timeout = compute_archive_timeout(self.archive_timeout, estimated)
            if estimated > 0:
                logger.info(
                    f"[{self.HOST}/{gallery.gallery_id}] zip url obtained "
                    f"(estimated {estimated} bytes, timeout {timeout}s), downloading..."
                )
            else:
                logger.info(
                    f"[{self.HOST}/{gallery.gallery_id}] zip url obtained "
                    f"(estimated size unknown, timeout {timeout}s), downloading..."
                )

            # H@H 临时节点偶发连接超时或返回 5xx。/archive 直出路径已经有
            # H@H → 主站的备用下载，但链接详情卡也走这里，必须共享同一回退策略。
            candidate_urls = [zip_url]
            parsed = urlparse(zip_url)
            if (
                parsed.hostname
                and parsed.hostname.lower().endswith(".hath.network")
                and parsed.path.startswith("/archive/")
            ):
                local_url = f"https://{self.HOST}{parsed.path}"
                if parsed.query:
                    local_url += "?" + parsed.query
                candidate_urls.append(local_url)
                logger.info(
                    f"[{self.HOST}/{gallery.gallery_id}] zip link is hath.network "
                    f"({zip_url[:80]}...), main host fallback: {local_url[:80]}..."
                )

            last_error: Exception | None = None
            download_done = False
            for index, candidate_url in enumerate(candidate_urls):
                try:
                    if index:
                        logger.warning(
                            f"[{self.HOST}/{gallery.gallery_id}] archive candidate {index} "
                            f"failed ({_describe_archive_exception(last_error)}); "
                            f"trying {candidate_url[:120]}..."
                        )
                        if on_status is not None:
                            await on_status(
                                f"⏳ 切换到备用下载链接 ({index + 1}/{len(candidate_urls)})..."
                            )
                        partial = zip_path.with_suffix(zip_path.suffix + ".part")
                        if partial.exists():
                            try:
                                partial.unlink()
                            except OSError:
                                pass
                    await download_archive_with_timeout(
                        client, candidate_url, zip_path, timeout,
                        on_progress=on_progress, on_status=on_status,
                    )
                    download_done = True
                    break
                except (ArchiveLockedError, ArchiveRateLimitedError):
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        f"[{self.HOST}/{gallery.gallery_id}] archive candidate {index} "
                        f"failed: {_describe_archive_exception(exc)}"
                    )

            if not download_done and last_error is not None:
                # 节点尚未就绪时，重新 GET archiver 页面可能拿到已经准备好的新链接；
                # 不重新 POST，避免重复申请并消耗 archive 配额。
                error_text = str(last_error).lower()
                if "not ready" in error_text or "http 404" in error_text:
                    if on_status is not None:
                        await on_status("⏳ 链接失效，刷新中...")
                    refreshed_url = await refresh_download_link(
                        client, self.HOST, gallery.gallery_id, gallery.token,
                    )
                    if refreshed_url and refreshed_url not in candidate_urls:
                        logger.info(
                            f"[{self.HOST}/{gallery.gallery_id}] retrying refreshed archive link"
                        )
                        try:
                            await download_archive_with_timeout(
                                client, refreshed_url, zip_path, timeout,
                                on_progress=on_progress, on_status=on_status,
                            )
                            download_done = True
                        except (ArchiveLockedError, ArchiveRateLimitedError):
                            raise
                        except Exception as exc:
                            last_error = exc

            if not download_done:
                assert last_error is not None
                raise ArchiveError(
                    _describe_archive_exception(last_error)
                ) from last_error

            # 取消协程不会停止线程。释放队列名额和删除 ZIP 前等待解压线程退出。
            extraction = asyncio.create_task(asyncio.to_thread(extract_archive, zip_path, work_dir))
            try:
                extract = await asyncio.shield(extraction)
            except asyncio.CancelledError:
                await asyncio.gather(extraction, return_exceptions=True)
                raise
            return extract.image_paths, gp_cost
        except asyncio.CancelledError as exc:
            raise EHArchiveCancelled(gp_cost) from exc
        except ArchiveLockedError as e:
            # session 已被锁；底层已自动 invalidate，让消息流上层用户看到提示而不是
            # "archive download failed" 的笼统错误。
            raise EHArchiveError(
                "archive session 已被锁定（多 IP 滥用风控），"
                "已自动取消旧链接，请稍后重新提交本画廊",
                gp_cost=gp_cost,
            ) from e
        except ArchiveError as e:
            raise EHArchiveError(
                f"archive download failed: {_describe_archive_exception(e)}",
                gp_cost=gp_cost,
            ) from e
        except Exception as e:
            raise EHArchiveError(
                f"archive pipeline failed: {_describe_archive_exception(e)}",
                gp_cost=gp_cost,
            ) from e
        finally:
            for path in (zip_path, zip_path.with_suffix(".zip.part")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("archive temporary file cleanup failed")


def _describe_archive_exception(exc: BaseException | None) -> str:
    """为用户和日志生成不会为空的归档异常摘要。"""
    if exc is None:
        return "unknown error"
    detail = str(exc).strip()
    return detail or type(exc).__name__


# ---------------------------------------------------------------------------
# 具体子类
# ---------------------------------------------------------------------------


class EHentaiProvider(_EHFamilyProvider):
    HOST = "e-hentai.org"

    def _cookies_for(self, mode: EHMode | None) -> dict[str, str]:
        """e-hentai：

        - 任何阶段（包括 meta、PAGE_SAMPLE）：如果用户配了 ex cookie，都带上。
          原因：部分画廊（年龄分类、特殊 tag）即便在 e-hentai 域名下也需要登录态
          才能访问，未登录会被 "Gallery Not Available" 错误页拦截，被误报为 404。
          E-Hentai 和 ExHentai 共用账户，ex cookie 在 e-hentai 域名也认。
        - 没配 ex cookie 时仅放 nw=1，公开画廊正常工作；受限画廊会自然失败 →
          上层 handler 会 fallback 到 exhentai 重试。
        """
        cookies = {"nw": "1"}
        ex_cfg = self.config.collectors.exhentai
        if ex_cfg.ipb_pass_hash and ex_cfg.ipb_member_id and ex_cfg.igneous:
            cookies["ipb_pass_hash"] = ex_cfg.ipb_pass_hash
            cookies["ipb_member_id"] = ex_cfg.ipb_member_id
            cookies["igneous"] = ex_cfg.igneous
        return cookies


class ExHentaiProvider(_EHFamilyProvider):
    HOST = "exhentai.org"

    def _cookies_for(self, mode: EHMode | None) -> dict[str, str]:
        """exhentai：所有 mode 都需要登录 cookie。"""
        cfg = self.config.collectors.exhentai
        cookies = {"nw": "1"}
        if cfg.ipb_pass_hash and cfg.ipb_member_id and cfg.igneous:
            cookies["ipb_pass_hash"] = cfg.ipb_pass_hash
            cookies["ipb_member_id"] = cfg.ipb_member_id
            cookies["igneous"] = cfg.igneous
        return cookies


__all__ = [
    "EHentaiProvider",
    "ExHentaiProvider",
    "EHGallery",
    "EHError",
    "EHArchiveError",
    "EHArchiveCancelled",
    "EHGalleryUnavailable",
    "EHMode",
    "EHSearchAuthError",
    "EHSearchBlockedError",
    "EHSearchError",
    "SearchResultItem",
    "SearchResultPage",
    "search_eh",
    "EHTagDB",
]
