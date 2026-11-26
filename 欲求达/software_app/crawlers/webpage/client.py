from __future__ import annotations

from software_app.core.task_control import task_cancelled, task_wait

import ipaddress
import mimetypes
import os
import re
import socket
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse, urlunparse

import requests
from http.cookiejar import CookieJar

from software_app.core.adapter import TaskCancelled
from software_app.core.file_conflict import media_output
from software_app.core.network_policy import HTTP_BACKOFF, retry_after_seconds
from software_app.core.bandwidth import limited_chunks
from software_app.core.blocklist import BlocklistStore, work_from_target
from software_app.core.events import CallbackSet
from software_app.core.models import DownloadTask, FileRecord, ProgressEvent, TargetPreview, classify_file
from software_app.core.security import redact_url_query
from software_app.crawlers.common import (
    convert_media_file,
    make_session,
    normalized_media_extension,
    platform_output_root,
    safe_component,
)
from .segmented import download_segments, segment_validator


DIRECT_MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif",
    ".mp4", ".webm", ".mov", ".mkv", ".m4v",
    ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg",
}
CONTENT_TYPE_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/avif": ".avif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
}
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_HTTP_REDIRECTS = 5
HTTP_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_REVIEW_CANDIDATES = 30
_MEDIA_ATTRIBUTE_WORDS = {"image", "video", "audio", "media", "lazy", "original", "poster", "bg", "background"}
_BACKGROUND_URL = re.compile(r"""(?:^|;)\s*background(?:-image)?\s*:[^;]*?\burl\(\s*(['"]?)(.*?)\1\s*\)""", re.I)


@dataclass(frozen=True)
class MediaCandidate:
    url: str
    kind: str


def normalize_page_url(raw_url: str) -> str:
    value = str(raw_url or "").strip()
    if not value:
        raise ValueError("网页地址不能为空")
    initial = urlparse(value)
    if initial.scheme and initial.scheme.lower() not in {"http", "https"}:
        raise ValueError("只支持 http/https 网页地址")
    if not initial.scheme:
        value = f"https://{value}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("只支持 http/https 网页地址")
    if parsed.username or parsed.password:
        raise ValueError("网页地址不能包含账号或密码")
    host = parsed.hostname.rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("不允许爬取本机地址")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and not address.is_global:
        raise ValueError("不允许爬取内网或保留地址")
    return urlunparse(parsed._replace(fragment=""))


def _validate_public_destination(raw_url: str) -> str:
    """Reject destinations that resolve to loopback, private, or reserved IPs."""
    url = normalize_page_url(raw_url)
    parsed = urlparse(url)
    host = str(parsed.hostname or "")
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(result[4][0].split("%", 1)[0])
                for result in socket.getaddrinfo(host, parsed.port, type=socket.SOCK_STREAM)
            }
        except (OSError, ValueError) as exc:
            raise ValueError(f"无法安全解析网页地址：{host}") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("不允许访问解析到内网或保留地址的网页")
    return url


def _request_public_url(
    session: requests.Session,
    raw_url: str,
    *,
    timeout: tuple[int, int],
    headers: dict[str, str] | None = None,
    cancel_event=None,
    follow_redirects: bool = True,
) -> requests.Response:
    """Fetch a public URL while validating every redirect before following it."""
    current_url = _validate_public_destination(raw_url)
    request_headers = dict(headers or {})
    original = urlparse(current_url)
    original_origin = (original.scheme, str(original.hostname or "").casefold(), original.port)
    for redirect_count in range(MAX_HTTP_REDIRECTS + 1):
        HTTP_BACKOFF.wait(current_url, cancel_event)
        response = session.get(
            current_url,
            stream=True,
            timeout=timeout,
            allow_redirects=False,
            headers=request_headers,
        )
        if response.status_code not in HTTP_REDIRECT_STATUSES:
            if response.status_code in {429, 503}:
                HTTP_BACKOFF.defer(current_url, retry_after_seconds(response.headers.get("Retry-After"), 1.0))
            return response
        location = str(response.headers.get("Location") or "").strip()
        response.close()
        if not follow_redirects:
            raise requests.TooManyRedirects("分段请求的资源地址发生变化")
        if not location:
            raise requests.HTTPError(f"网页重定向缺少目标地址：HTTP {response.status_code}")
        if redirect_count >= MAX_HTTP_REDIRECTS:
            raise requests.TooManyRedirects(f"网页重定向超过 {MAX_HTTP_REDIRECTS} 次")
        next_url = _validate_public_destination(urljoin(current_url, location))
        next_parts = urlparse(next_url)
        next_origin = (next_parts.scheme, str(next_parts.hostname or "").casefold(), next_parts.port)
        if next_origin != original_origin:
            sensitive_headers = {"authorization", "proxy-authorization", "cookie"}
            cookies = getattr(session, "cookies", None)
            unscoped_cookies = (
                bool(cookies) if isinstance(cookies, dict)
                else isinstance(cookies, CookieJar) and any(not cookie.domain for cookie in cookies)
            )
            if session.auth or unscoped_cookies or any(
                str(key).casefold() in sensitive_headers for key in session.headers
            ) or any(
                str(key).casefold() in sensitive_headers for key in request_headers
            ):
                raise ValueError("携带账号凭据的网页不允许跳转到其他主机")
            request_headers = {
                key: value for key, value in request_headers.items()
                if str(key).casefold() not in sensitive_headers | {"referer"}
            }
        current_url = next_url
    raise requests.TooManyRedirects(f"网页重定向超过 {MAX_HTTP_REDIRECTS} 次")


def _media_url(raw_url: str, base_url: str) -> str:
    value = str(raw_url or "").strip()
    if not value:
        return ""
    try:
        resolved = urlparse(urljoin(base_url, value))
        if resolved.scheme not in {"http", "https"} or not resolved.hostname:
            return ""
        return normalize_page_url(urlunparse(resolved._replace(fragment="")))
    except ValueError:
        return ""


def _direct_media_suffix(value: str) -> str:
    try:
        suffix = Path(urlparse(value).path).suffix.lower()
    except ValueError:
        return ""
    return suffix if suffix in DIRECT_MEDIA_EXTENSIONS else ""


def _srcset_urls(value: str) -> list[str]:
    return [part.strip().split()[0] for part in str(value or "").split(",") if part.strip()]


class _MediaHTMLParser(HTMLParser):
    def __init__(self, base_url: str, *, collect_for_review: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.rows: list[MediaCandidate] = []
        self.seen: set[str] = set()
        self.collect_for_review = collect_for_review
        self.review: dict[str, str] = {}

    def _add(self, raw_url: str, kind: str) -> None:
        url = _media_url(raw_url, self.base_url)
        if url and url not in self.seen:
            self.seen.add(url)
            self.rows.append(MediaCandidate(url, kind))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {str(key).lower(): str(value or "") for key, value in attrs}
        tag = tag.lower()
        if self.collect_for_review:
            self._add_review_candidates(tag, values)
        if tag == "meta":
            property_name = (values.get("property") or values.get("name") or "").lower()
            if property_name in {"og:image", "twitter:image", "og:video", "twitter:player:stream", "og:audio"}:
                self._add(values.get("content", ""), "metadata")
            return
        if tag == "img":
            for name in ("src", "data-src", "data-original", "data-lazy-src"):
                self._add(values.get(name, ""), "image")
            for url in _srcset_urls(values.get("srcset", "")):
                self._add(url, "image")
            return
        if tag == "video":
            self._add(values.get("poster", ""), "image")
            self._add(values.get("src", ""), "video")
            return
        if tag == "audio":
            self._add(values.get("src", ""), "audio")
            return
        if tag == "source":
            self._add(values.get("src", ""), "media")
            for url in _srcset_urls(values.get("srcset", "")):
                self._add(url, "media")
            return
        if tag == "a":
            href = values.get("href", "")
            if _direct_media_suffix(href):
                self._add(href, "link")

    def _add_review_candidates(self, tag, values):
        if len(self.review) >= MAX_REVIEW_CANDIDATES or tag in {"script", "meta", "link", "input", "iframe"}:
            return
        candidates = [(match[1], f"{tag} 的背景图") for match in _BACKGROUND_URL.findall(values.get("style", ""))]
        for name, value in values.items():
            if not name.startswith("data-") or not _MEDIA_ATTRIBUTE_WORDS.intersection(name[5:].split("-")):
                continue
            urls = _srcset_urls(value) if name.endswith("srcset") else [value]
            candidates.extend((url, f"{tag} 的 {name}") for url in urls)
        for raw_url, source in candidates:
            if len(self.review) >= MAX_REVIEW_CANDIDATES:
                break
            url = _media_url(raw_url, self.base_url)
            if _direct_media_suffix(url):
                self.review.setdefault(url, source)


def _parse_media(html: str, base_url: str, *, collect_for_review: bool = False) -> _MediaHTMLParser:
    parser = _MediaHTMLParser(normalize_page_url(base_url), collect_for_review=collect_for_review)
    parser.feed(str(html or ""))
    parser.close()
    return parser


def extract_media_candidates(html: str, base_url: str) -> list[MediaCandidate]:
    return _parse_media(html, base_url).rows


def _html_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _write_media_response(response, path, max_bytes, cancel_event, *, expected_size=None) -> int:
    size = 0
    with path.open("wb") as output:
        for chunk in limited_chunks(response, cancel_event):
            if task_cancelled(cancel_event):
                raise TaskCancelled("任务已取消")
            if not chunk:
                continue
            size += len(chunk)
            if size > max_bytes:
                raise ValueError("资源超过单文件大小限制")
            output.write(chunk)
    if expected_size is not None and size != expected_size:
        raise ValueError("下载内容长度与响应不一致")
    return size


class WebPageCrawler:
    def __init__(self, session: requests.Session | None = None, browser=None) -> None:
        self.session = session
        if browser is None:
            from .browser import DynamicPageBrowser

            browser = DynamicPageBrowser()
        self.browser = browser

    def _session(self, options: dict | None = None) -> requests.Session:
        if self.session is not None:
            return self.session
        options = options or {}
        return make_session(
            proxy_url=str(options.get("proxy_url") or ""),
            cookie_file=options.get("cookie_file") or None,
        )

    def preview(self, raw_target: str, options: dict | None = None) -> TargetPreview:
        try:
            url = normalize_page_url(raw_target)
        except ValueError as exc:
            return TargetPreview("website", raw_target, raw_target, title="网页资源", description=str(exc), status="error")
        parsed = urlparse(url)
        metadata: dict = {"input_kind": "webpage", "host": parsed.hostname or ""}
        title = parsed.hostname or "网页资源"
        description = "地址有效，可由软件内置网页资源爬虫提取图片、视频和音频"
        if options and options.get("live"):
            html, final_url = self._fetch_html(url, self._session(options), threading.Event(), options)
            parsed_media = _parse_media(html, final_url, collect_for_review=True)
            reviewed = [{"url": redact_url_query(media_url), "source": source}
                        for media_url, source in parsed_media.review.items() if media_url not in parsed_media.seen]
            title = _html_title(html) or title
            description = f"发现 {len(parsed_media.rows)} 个页面媒体候选"
            if reviewed:
                description += f"，另有 {len(reviewed)} 个低置信候选待核对"
            metadata.update({"page_html": html, "media_count": len(parsed_media.rows), "final_url": final_url,
                             "media_review_candidates": reviewed})
        return TargetPreview("website", raw_target, url, title=title, description=description, metadata=metadata)

    def download(self, task: DownloadTask, callbacks: CallbackSet, cancel_event: threading.Event) -> None:
        page_url = normalize_page_url(task.target)
        session = self._session(task.options)
        callbacks.on_progress(ProgressEvent(task.task_id, task.module_id, "info", f"正在分析候选网页: {page_url}"))
        html = ""
        page_title = ""
        browser_payloads: dict[str, object] = {}
        if task.options.get("browser_render"):
            callbacks.on_progress(
                ProgressEvent(task.task_id, task.module_id, "info", f"正在浏览器中打开候选详情页: {page_url}")
            )
            browser_result = self.browser.collect(task.task_id, page_url, cancel_event, task.options)
            final_url = browser_result.final_url
            page_title = browser_result.title
            candidates = browser_result.candidates
            browser_payloads = browser_result.media_payloads
        elif task.options.get("webpage_parallel_download") is True and _direct_media_suffix(page_url):
            final_url = page_url
            candidates = [MediaCandidate(page_url, "link")]
        else:
            html, final_url = self._fetch_html(page_url, session, cancel_event, task.options)
            candidates = extract_media_candidates(html, final_url)
        allowed_media_hosts = tuple(
            str(host).strip().casefold().lstrip(".")
            for host in task.options.get("_allowed_media_hosts") or ()
            if str(host).strip()
        )
        if allowed_media_hosts:
            candidates = [
                candidate for candidate in candidates
                if (lambda host: any(host == allowed or host.endswith("." + allowed) for allowed in allowed_media_hosts))(
                    str(urlparse(candidate.url).hostname or "").casefold()
                )
            ]
            browser_payloads = {
                url: payload for url, payload in browser_payloads.items()
                if any(
                    str(urlparse(url).hostname or "").casefold() == allowed
                    or str(urlparse(url).hostname or "").casefold().endswith("." + allowed)
                    for allowed in allowed_media_hosts
                )
            }
        blocklist_path = str(task.options.get("_blocklist_path") or "")
        inspected_work_id = str(task.options.get("pixiv_work_id") or "")
        final_work = work_from_target("website", final_url)
        author_id = str(task.options.get("author_id") or "")
        if inspected_work_id and final_work != ("pixiv", inspected_work_id):
            author_id = ""
        if blocklist_path and BlocklistStore(blocklist_path).is_blocked(
            "website", final_url, author_id=author_id
        ):
            callbacks.on_progress(ProgressEvent(
                task.task_id, task.module_id, "info", f"跳过黑名单页面: {final_url}",
                metadata={"skipped_blocked": 1, "page_url": final_url},
            ))
            return
        if task.options.get("browser_render") and not candidates:
            raise RuntimeError(
                "浏览器已打开候选详情页，但没有发现可下载媒体；"
                "页面可能已删除、需要登录，或网页结构已经变化"
            )
        max_files = max(1, min(int(task.options.get("max_files") or 50), 200))
        max_file_bytes = max(1, min(int(task.options.get("max_file_mb") or 200), 2048)) * 1024 * 1024
        parsed = urlparse(final_url)
        page_name = safe_component(page_title or _html_title(html) or Path(parsed.path).stem or "page")
        output_platform = str(task.options.get("_output_platform") or "website").strip().casefold()
        if output_platform not in {"website", "instagram", "twitter"}:
            output_platform = "website"
        root = platform_output_root(task.output_dir, output_platform) / safe_component(parsed.hostname or "site") / page_name
        downloaded = 0
        skipped = 0
        last_error: Exception | None = None
        for index, candidate in enumerate(candidates[:max_files], 1):
            if task_cancelled(cancel_event):
                raise TaskCancelled("任务已取消")
            media_retries = max(1, min(int(task.options.get("media_retries") or 3), 6))
            record = None
            for attempt in range(1, media_retries + 1):
                try:
                    prefetched = browser_payloads.get(candidate.url) if attempt == 1 else None
                    if prefetched is not None:
                        record = self._download_browser_payload(
                            prefetched,
                            candidate,
                            root,
                            index,
                            max_file_bytes,
                            task,
                            final_url,
                            cancel_event=cancel_event,
                        )
                    else:
                        record = self._download_candidate(
                            session,
                            candidate,
                            root,
                            index,
                            max_file_bytes,
                            task,
                            final_url,
                            cancel_event,
                            task.options,
                        )
                    break
                except TaskCancelled:
                    raise
                except (requests.RequestException, OSError, ValueError, RuntimeError) as exc:
                    last_error = exc
                    if attempt >= media_retries:
                        break
                    callbacks.on_progress(
                        ProgressEvent(
                            task.task_id,
                            task.module_id,
                            "warning",
                            f"资源下载失败，重试 {attempt}/{media_retries}: {candidate.url} | {exc}",
                        )
                    )
                    if task_wait(cancel_event, min(5.0, 0.8 * (2 ** (attempt - 1)))):
                        raise TaskCancelled("任务已取消") from None
            if record is None:
                skipped += 1
                callbacks.on_progress(
                    ProgressEvent(task.task_id, task.module_id, "warning", f"资源多次下载失败: {candidate.url} | {last_error}")
                )
                continue
            downloaded += 1
            callbacks.on_file(record)
            mode = "（三段并发）" if record.metadata.get("transfer_mode") == "segmented" else ""
            callbacks.on_progress(
                ProgressEvent(task.task_id, task.module_id, "info", f"已下载 {downloaded}/{min(len(candidates), max_files)}{mode}: {record.path.name}", current=downloaded, total=min(len(candidates), max_files))
            )
        if candidates and downloaded == 0:
            raise RuntimeError(
                f"页面发现 {len(candidates)} 个媒体，但全部下载失败：{last_error or '未知下载错误'}"
            ) from last_error
        callbacks.on_progress(
            ProgressEvent(
                task.task_id,
                task.module_id,
                "info",
                f"候选网页完成：发现 {len(candidates)} 个资源，下载 {downloaded} 个，跳过 {skipped} 个",
                metadata={"discovered": len(candidates), "downloaded": downloaded, "skipped": skipped, "page_url": final_url},
            )
        )

    def cancel(self, task_id: str) -> None:
        self.browser.cancel(task_id)

    @staticmethod
    def _fetch_html(
        url: str,
        session: requests.Session,
        cancel_event: threading.Event,
        options: dict | None = None,
    ) -> tuple[str, str]:
        if task_cancelled(cancel_event):
            raise TaskCancelled("任务已取消")
        options = options or {}
        connect_timeout = max(10, min(int(options.get("page_connect_timeout") or 20), 120))
        read_timeout = max(30, min(int(options.get("page_read_timeout") or 60), 600))
        with _request_public_url(
            session, url, timeout=(connect_timeout, read_timeout), cancel_event=cancel_event
        ) as response:
            response.raise_for_status()
            final_url = normalize_page_url(response.url)
            content_type = response.headers.get("Content-Type", "").lower()
            if "html" not in content_type and "xhtml" not in content_type:
                raise ValueError(f"候选地址不是 HTML 网页: {content_type or '未知类型'}")
            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if task_cancelled(cancel_event):
                    raise TaskCancelled("任务已取消")
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_HTML_BYTES:
                    raise ValueError("网页 HTML 超过 5 MB，已停止分析")
                chunks.append(chunk)
            encoding = response.encoding or response.apparent_encoding or "utf-8"
            return b"".join(chunks).decode(encoding, errors="replace"), final_url

    @staticmethod
    def _download_candidate(
        session: requests.Session,
        candidate: MediaCandidate,
        root: Path,
        index: int,
        max_bytes: int,
        task: DownloadTask,
        page_url: str,
        cancel_event: threading.Event,
        options: dict | None = None,
    ) -> FileRecord:
        headers = {"Referer": page_url}
        options = options or {}
        allow_segments = (
            task.module_id == "website"
            and options.get("webpage_parallel_download") is True
            and not options.get("browser_render")
            and not options.get("cookie_file")
            and not urlparse(candidate.url).query
        )
        if allow_segments:
            headers["Accept-Encoding"] = "identity"
        segmented = False
        connect_timeout = max(10, min(int(options.get("media_connect_timeout") or 20), 120))
        read_timeout = max(30, min(int(options.get("media_read_timeout") or 120), 1200))
        with _request_public_url(
            session,
            candidate.url,
            cancel_event=cancel_event,
            timeout=(connect_timeout, read_timeout),
            headers=headers,
        ) as response:
            response.raise_for_status()
            final_media_url = normalize_page_url(response.url)
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if not content_type.startswith(("image/", "video/", "audio/")):
                suffix = Path(urlparse(final_media_url).path).suffix.lower()
                if suffix not in DIRECT_MEDIA_EXTENSIONS:
                    raise ValueError(f"不是受支持的媒体类型: {content_type or '未知类型'}")
            declared_size = int(response.headers.get("Content-Length") or 0)
            if declared_size > max_bytes:
                raise ValueError("资源超过单文件大小限制")
            request = getattr(response, "request", None)
            request_headers = getattr(request, "headers", {})
            etag = (
                segment_validator(response, declared_size)
                if (allow_segments and not urlparse(final_media_url).query
                    and not any(key.lower() in {"cookie", "authorization"} for key in request_headers)
                    and not getattr(session, "cookies", None) and not getattr(session, "auth", None))
                else ""
            )
            raw_name = unquote(Path(urlparse(final_media_url).path).name)
            suffix = Path(raw_name).suffix.lower()
            if suffix not in DIRECT_MEDIA_EXTENSIONS:
                suffix = CONTENT_TYPE_EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type) or ".bin"
            stem = safe_component(Path(raw_name).stem, f"media-{index:03d}", max_length=90)
            final_suffix = normalized_media_extension(content_type, suffix, candidate.kind, task.options) or suffix
            destination = root / f"{index:03d}-{stem}{final_suffix}"
            destination.parent.mkdir(parents=True, exist_ok=True)
            source_temporary = destination.with_name(destination.stem + f".source{suffix}.part")
            conversion_source = source_temporary.with_suffix("")
            with media_output(destination, task.options.get("file_conflict", "reuse"), cancel_event,
                              related_paths=(conversion_source,)) as destination:
                from software_app.core.file_conflict import reuse_existing
                reused = reuse_existing(destination, task.options.get("file_conflict", "reuse"))
                size = destination.stat().st_size if reused else 0
                try:
                    if not reused:
                        if etag:
                            response.close()
                            segmented = WebPageCrawler._download_validated_segments(
                                session, candidate.url, final_media_url, content_type, headers,
                                (connect_timeout, read_timeout), options, source_temporary,
                                declared_size, max_bytes, etag, cancel_event,
                            )
                        else:
                            _write_media_response(response, source_temporary, max_bytes, cancel_event)
                        if task_cancelled(cancel_event):
                            raise TaskCancelled("任务已取消")
                        os.replace(source_temporary, conversion_source)
                        convert_media_file(conversion_source, destination, final_suffix, cancel_event=cancel_event)
                    size = destination.stat().st_size
                finally:
                    for temporary in (source_temporary, conversion_source):
                        if temporary.exists():
                            try:
                                temporary.unlink()
                            except OSError:
                                pass
        return FileRecord(
            path=destination.resolve(),
            module_id=task.module_id,
            task_id=task.task_id,
            media_type=classify_file(destination),
            size=size,
            title=destination.name,
            source_url=final_media_url,
            source_id=str(index),
            metadata={"page_url": page_url, "candidate_kind": candidate.kind,
                      **({"transfer_mode": "segmented" if segmented else "single"} if allow_segments else {})},
        )

    @staticmethod
    def _download_validated_segments(
        session, original_url, final_url, content_type, headers, timeout, options, path,
        declared_size, max_bytes, etag, cancel_event,
    ) -> bool:
        @contextmanager
        def open_segment(range_headers):
            with make_session(proxy_url=str(options.get("proxy_url") or "")) as segment_session:
                with _request_public_url(
                    segment_session, final_url, timeout=timeout, cancel_event=cancel_event,
                    headers={**headers, **range_headers}, follow_redirects=False,
                ) as response:
                    if normalize_page_url(response.url) != final_url:
                        raise requests.TooManyRedirects("分段响应的最终地址发生变化")
                    yield response

        if download_segments(open_segment, path, declared_size, etag, cancel_event):
            return True
        with _request_public_url(session, original_url, timeout=timeout, cancel_event=cancel_event,
                                 headers=headers) as response:
            response.raise_for_status()
            fallback_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if (response.status_code != 200 or normalize_page_url(response.url) != final_url
                    or fallback_type != content_type):
                raise ValueError("回退单连接时媒体地址或类型发生变化")
            length = response.headers.get("Content-Length")
            expected = int(length) if length and response.headers.get("Content-Encoding", "identity").lower() in {
                "", "identity",
            } else None
            if expected is not None and not 0 <= expected <= max_bytes:
                raise ValueError("资源超过单文件大小限制")
            _write_media_response(response, path, max_bytes, cancel_event, expected_size=expected)
        return False

    @staticmethod
    def _download_browser_payload(
        payload: object,
        candidate: MediaCandidate,
        root: Path,
        index: int,
        max_bytes: int,
        task: DownloadTask,
        page_url: str,
        *, cancel_event=None,
    ) -> FileRecord:
        cancel_event = cancel_event if cancel_event is not None else threading.Event()
        if task_cancelled(cancel_event):
            raise TaskCancelled("任务已取消")
        data = bytes(getattr(payload, "data", b""))
        content_type = str(getattr(payload, "content_type", "") or "").split(";", 1)[0].strip().lower()
        final_media_url = normalize_page_url(str(getattr(payload, "final_url", "") or candidate.url))
        if not data:
            raise ValueError("浏览器返回了空媒体")
        if len(data) > max_bytes:
            raise ValueError("资源超过单文件大小限制")
        raw_name = unquote(Path(urlparse(final_media_url).path).name)
        suffix = Path(raw_name).suffix.lower()
        if not content_type.startswith(("image/", "video/", "audio/")) and suffix not in DIRECT_MEDIA_EXTENSIONS:
            raise ValueError(f"不是受支持的媒体类型: {content_type or '未知类型'}")
        if suffix not in DIRECT_MEDIA_EXTENSIONS:
            suffix = CONTENT_TYPE_EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type) or ".bin"
        stem = safe_component(Path(raw_name).stem, f"media-{index:03d}", max_length=90)
        final_suffix = normalized_media_extension(content_type, suffix, candidate.kind, task.options) or suffix
        destination = root / f"{index:03d}-{stem}{final_suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_temporary = destination.with_name(destination.stem + f".source{suffix}.part")
        conversion_source = source_temporary.with_suffix("")
        with media_output(destination, task.options.get("file_conflict", "reuse"), cancel_event,
                          related_paths=(conversion_source,)) as destination:
            from software_app.core.file_conflict import reuse_existing
            try:
                if not reuse_existing(destination, task.options.get("file_conflict", "reuse")):
                    source_temporary.write_bytes(data)
                    os.replace(source_temporary, conversion_source)
                    convert_media_file(conversion_source, destination, final_suffix, cancel_event=cancel_event)
            finally:
                for temporary in (source_temporary, conversion_source):
                    if temporary.exists():
                        try:
                            temporary.unlink()
                        except OSError:
                            pass
        return FileRecord(
            path=destination.resolve(),
            module_id=task.module_id,
            task_id=task.task_id,
            media_type=classify_file(destination),
            size=destination.stat().st_size,
            title=destination.name,
            source_url=final_media_url,
            source_id=str(index),
            metadata={"page_url": page_url, "candidate_kind": candidate.kind, "transport": "browser"},
        )
