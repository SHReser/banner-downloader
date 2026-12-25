"""Banner downloads with bounded streaming, cooperative cancellation and safe errors.

Only ``requests`` is required. Progress is expressed in percent (0 through 100).
A banner must contain at least one successfully downloaded image.
When none succeeds, no new archive is published.
"""

import json
import ipaddress
import math
import re
import socket
import threading
from contextlib import contextmanager
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool


class DownloadError(Exception):
    """A readable download failure, without internal paths or request details."""


class DownloadCancelled(Exception):
    """The caller requested cancellation."""


class DownloadTimeout(Exception):
    """The overall download deadline expired."""


@dataclass
class DownloadResult:
    zip_path: Path
    banner_id: str
    title: str
    image_count: int
    missing_images: int


_IMAGE_LIMIT = 20 * 1024 * 1024
_API_LIMIT = 8 * 1024 * 1024
_CHUNK_SIZE = 64 * 1024
_RETRY_STATUSES = frozenset((429, 500, 502, 503, 504))
_ATTEMPTS = 3
_REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))
_MAX_REDIRECTS = 10


def _validated_url(value: str) -> tuple[str, list[tuple]]:
    """Validate a download URL and pin its DNS answers for the request.

    Only HTTPS on the standard port is accepted.  Every DNS answer must be a
    globally routable address; the request's resolver is temporarily pinned to
    those exact answers, while the original hostname remains in the URL for
    HTTP Host and TLS SNI/certificate validation.
    """
    try:
        if not isinstance(value, str) or any(ord(c) < 0x21 or ord(c) == 0x7f for c in value):
            raise ValueError
        parsed = urlparse(value)
        if (parsed.scheme.lower() != "https" or not parsed.netloc or
                parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise ValueError
        hostname = parsed.hostname
        if not hostname or parsed.port not in (None, 443):
            raise ValueError
        hostname = hostname.rstrip(".").encode("idna").decode("ascii").lower()
        if hostname == "localhost" or hostname.endswith(".localhost") or hostname == "localhost.localdomain":
            raise ValueError
        try:
            literal = ipaddress.ip_address(hostname)
        except ValueError:
            answers = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        else:
            family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
            sockaddr = (str(literal), 443, 0, 0) if literal.version == 6 else (str(literal), 443)
            answers = [(family, socket.SOCK_STREAM, 6, "", sockaddr)]
        if not answers:
            raise ValueError
        for answer in answers:
            ip = ipaddress.ip_address(answer[4][0])
            if ip.version == 6 and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                raise ValueError
    except (ValueError, OSError, UnicodeError, TypeError, IndexError):
        raise DownloadError("图片地址无效") from None
    return value, answers


@contextmanager
def _pinned_dns(url: str):
    value, answers = _validated_url(url)
    parsed = urlparse(value)
    host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    addresses = tuple(dict.fromkeys(answer[4][0] for answer in answers))
    yield host, addresses


def _pinned_adapter(host: str, addresses: tuple[str, ...]) -> HTTPAdapter:
    """Build a one-host pool whose TCP sockets use only validated IPs.

    The urllib3 connection still carries the original DNS hostname, so its
    HTTPS wrapping retains normal SNI and certificate-name verification.
    """
    class PinnedConnection(HTTPSConnection):
        def _new_conn(self):
            last_error = None
            for address in addresses:
                try:
                    return socket.create_connection((address, self.port), self.timeout,
                                                    source_address=self.source_address)
                except OSError as exc:
                    last_error = exc
            raise last_error or OSError("no validated address")

    class PinnedPool(HTTPSConnectionPool):
        ConnectionCls = PinnedConnection

    class PinnedAdapter(HTTPAdapter):
        def get_connection(self, url, proxies=None):
            return PinnedPool(host, port=443, assert_hostname=host)

        # requests 2.32+ routes sends through this hook.  Keep the same pinned
        # pool there instead of falling back to PoolManager DNS resolution.
        def get_connection_with_tls_context(self, request, verify, proxies=None, cert=None):
            return PinnedPool(host, port=443, assert_hostname=host)

    return PinnedAdapter(max_retries=0)


def clean_title(value: str) -> str:
    """Remove exactly one terminal hyphen followed by four ASCII alphanumerics."""
    return re.sub(r"-[A-Za-z0-9]{4}\Z", "", value)


def extract_banner_id(value: str) -> Optional[str]:
    """Accept raw Unicode IDs and HTTP(S) banner/bnrs links.

    Parse the URL before unquoting its path so encoded punctuation cannot change
    its query or fragment. Retain the legacy last-path-component URL fallback.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"[\w-]+", value, flags=re.UNICODE):
        return value
    try:
        parsed = urlparse(value)
        if parsed.scheme.lower() not in ("https", "http") or not parsed.netloc:
            return None
        path = unquote(parsed.path).strip("/")
    except ValueError:
        return None
    match = re.search(r"(?:^|/)(?:banner|bnrs)/([^/]+)", path)
    if match:
        return match.group(1).strip() or None
    parts = [part for part in path.split("/") if part]
    return parts[-1].strip() or None if parts else None


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", value)
    value = value.strip().rstrip(". ")[:150]
    value = value.encode("utf-8")[:180].decode("utf-8", errors="ignore").rstrip(". ")
    # These names are reserved even when a filename extension is appended.
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", value, re.I):
        value = "_" + value
    return value


def _image_extension(header: bytes) -> Optional[str]:
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith(b"BM"):
        return ".bmp"
    if header.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if header.startswith(b"\x00\x00\x01\x00"):
        return ".ico"
    if header[4:8] == b"ftyp" and header[8:12] in (b"avif", b"avis"):
        return ".avif"
    return None


class _Retryable(Exception):
    pass


class _Transfer:
    def __init__(self, session, cancel_event, deadline):
        self.session = session
        self.cancel_event = cancel_event
        self.deadline = deadline

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise DownloadCancelled("下载已取消")
        if time.monotonic() >= self.deadline:
            raise DownloadTimeout("下载整体超时")

    def wait(self, seconds):
        self.check()
        seconds = min(seconds, max(0.0, self.deadline - time.monotonic()))
        if self.cancel_event is None:
            time.sleep(seconds)
        else:
            self.cancel_event.wait(seconds)
        self.check()

    def request(self, url, message):
        """Follow bounded hops without Requests' implicit redirect-body drain.

        This transfer owns its Session. Even allow_redirects=False invokes
        resolve_redirects to build Response.next, so suppress the resolver for
        the duration of get and restore it on every exit path.
        """
        for hop in range(_MAX_REDIRECTS + 1):
            self.check()
            remaining = self.deadline - time.monotonic()
            resolver = self.session.resolve_redirects
            self.session.resolve_redirects = lambda *args, **kwargs: iter(())
            try:
                with _pinned_dns(url) as (host, addresses):
                    previous_adapter = None
                    adapter = None
                    if all(hasattr(self.session, name) for name in ("mount", "get_adapter")):
                        previous_adapter = self.session.get_adapter(url)
                        adapter = _pinned_adapter(host, addresses)
                        self.session.mount("https://", adapter)
                    try:
                        response = self.session.get(
                            url, stream=True, allow_redirects=False,
                            headers={"Accept-Encoding": "identity"},
                            timeout=(min(10.0, remaining), min(5.0, remaining)),
                        )
                    finally:
                        if adapter is not None:
                            self.session.mount("https://", previous_adapter)
                            adapter.close()
            finally:
                self.session.resolve_redirects = resolver
            try:
                self.check()
                location = response.headers.get("Location")
                if response.status_code not in _REDIRECT_STATUSES or not location:
                    return response
                if hop == _MAX_REDIRECTS:
                    raise DownloadError("远程服务重定向次数过多")
                url = requests.utils.requote_uri(urljoin(url, location))
                _validated_url(url)
            except BaseException:
                response.close()
                raise
            # Never drain a redirect body: it may be infinite or compressed.
            response.close()
        raise DownloadError(message)

    @contextmanager
    def read_guard(self, response):
        """Interrupt blocking 64 KiB reads on deadline/cancel, including framing.

        urllib3 2.0.7 has no read1. Using http.client.read1 instead is also
        insufficient: chunk headers/trailers can trickle inside readline.
        Keep urllib3's normal decoding/framing/error handling and interrupt the
        owning socket. shutdown (not close) wakes HTTP and TLS reads; the reader
        owns close, after the monitor has stopped, avoiding descriptor reuse.
        """
        raw = getattr(response, "raw", None)
        fp = getattr(getattr(raw, "_fp", None), "fp", None)
        sock = getattr(getattr(fp, "raw", None), "_sock", None)
        if sock is None:
            # Empty/closed responses need no socket. Fail closed for a live
            # custom transport whose blocking reads we cannot interrupt.
            if fp is not None:
                raise DownloadError("远程服务使用了不支持的响应流")
            yield
            return
        stopped = threading.Event()

        def monitor():
            while not stopped.is_set():
                remaining = self.deadline - time.monotonic()
                cancelled = self.cancel_event is not None and self.cancel_event.is_set()
                if cancelled or remaining <= 0:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return
                stopped.wait(min(0.05, remaining))

        watcher = threading.Thread(target=monitor, name="download-read-guard", daemon=True)
        watcher.start()
        try:
            yield
        finally:
            stopped.set()
            watcher.join()

    def fetch(self, url, limit, consume, message, on_chunk=None):
        """Retry the entire streamed transfer, including interrupted response bodies."""
        for attempt in range(_ATTEMPTS):
            self.check()
            response = None
            try:
                response = self.request(url, message)
                self.check()
                if response.status_code in _RETRY_STATUSES:
                    raise _Retryable()
                if response.status_code in (401, 403):
                    raise DownloadError('来源限制访问，请确认该页面可公开打开。')
                if response.status_code in (404, 410):
                    raise DownloadError('来源文件不存在，请检查并重新复制页面链接。')
                if not 200 <= response.status_code < 300:
                    raise DownloadError(message)
                if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                    raise DownloadError("远程服务返回了不支持的压缩响应")
                length = response.headers.get("Content-Length")
                try:
                    declared_length = int(length) if length is not None else 0
                except (TypeError, ValueError):
                    declared_length = 0
                if declared_length > limit:
                    raise DownloadError("远程文件超过大小限制")

                def chunks():
                    size = 0
                    # Bound memory and Python work; read_guard interrupts even
                    # a trickle that never fills this chunk or its HTTP framing.
                    iterator = iter(response.iter_content(chunk_size=min(_CHUNK_SIZE, limit + 1)))
                    while True:
                        self.check()
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            break
                        self.check()
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > limit:
                            raise DownloadError("远程文件超过大小限制")
                        if on_chunk is not None:
                            on_chunk(len(chunk))
                        yield chunk
                    self.check()

                with self.read_guard(response):
                    result = consume(chunks())
                self.check()
                return result
            except (requests.RequestException, _Retryable) as exc:
                self.check()
                if attempt == _ATTEMPTS - 1:
                    detail = ('来源服务繁忙，请稍后重试。' if isinstance(exc, _Retryable)
                              else '连接来源服务失败，请稍后重新发送链接。')
                    raise DownloadError(detail) from None
            finally:
                if response is not None:
                    response.close()
            self.wait(0.5 * (2 ** attempt))
        raise DownloadError(message)


def download_banner(
    banner_url: str,
    work_dir: Path,
    log_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[float, str], None]] = None,
    cancel_event=None,
    timeout_seconds=600,
    transfer_callback: Optional[Callable[[int], None]] = None,
) -> DownloadResult:
    """Download numeric-keyed missions and atomically publish their ZIP archive.

    Cancellation/deadline checks surround blocking operations and every streamed
    chunk. Requests' connect/read timeouts are capped by the remaining budget;
    a per-response monitor interrupts blocked body reads on deadline/cancel.
    Packing (88..98) counts uncompressed bytes accepted by the ZIP writer,
    at most once per whole percent of that stage. 98 means the ZIP is closed;
    100 means the local archive was atomically published, not delivered.
    ``transfer_callback`` receives cumulative image-body bytes, counting bytes
    read again on retries; it is throttled to one update per 0.2 seconds, with
    a forced final update. API bytes are excluded. Callback exceptions are ignored.
    Error messages and callbacks never include
    remote content, URLs or local filesystem paths. Each call owns its Session
    and an isolated staging directory, so previous missions are never included.
    """
    started = time.monotonic()
    try:
        budget = float(timeout_seconds)
    except (TypeError, ValueError, OverflowError):
        raise DownloadError("整体超时设置无效") from None
    if not math.isfinite(budget):
        raise DownloadError("整体超时设置无效")

    def notify(callback, *args):
        if callback is not None:
            try:
                callback(*args)
            except Exception:
                pass

    def report(percent, status):
        transfer.check()
        notify(progress_callback, float(percent), status)
        transfer.check()

    transferred_image_bytes = 0
    last_transfer_update = None

    def count_image_chunk(size):
        nonlocal transferred_image_bytes, last_transfer_update
        transferred_image_bytes += size
        now = time.monotonic()
        if last_transfer_update is None or now - last_transfer_update >= 0.2:
            last_transfer_update = now
            notify(transfer_callback, transferred_image_bytes)

    session = None
    transfer = _Transfer(None, cancel_event, started + budget)
    try:
        transfer.check()
        banner_id = extract_banner_id(banner_url)
        if not banner_id:
            raise DownloadError("无法解析 Banner ID")
        report(0, "解析中")
        root = Path(work_dir)
        root.mkdir(parents=True, exist_ok=True)
        transfer.check()
        session = requests.Session()
        session.trust_env = False
        transfer.session = session
        api_url = "https://api.bannergress.com/bnrs/" + quote(banner_id, safe="")
        notify(log_callback, "正在获取 Banner 数据")
        report(5, "解析中")
        payload = transfer.fetch(
            api_url, _API_LIMIT, lambda chunks: b"".join(chunks), "获取 Banner 数据失败"
        )
        try:
            data = json.loads(payload)
        except (ValueError, UnicodeError, RecursionError):
            raise DownloadError("Banner 数据格式无效") from None
        transfer.check()
        if not isinstance(data, dict):
            raise DownloadError("Banner 数据格式无效")
        missions = data.get("missions", {})
        if not isinstance(missions, dict):
            raise DownloadError("任务数据格式无效")
        if any(not isinstance(key, str) or not re.fullmatch(r"[0-9]{1,12}", key)
               or not isinstance(mission, dict) for key, mission in missions.items()):
            raise DownloadError("任务数据格式无效")
        if not missions:
            raise DownloadError("该 Banner 下没有任务")
        title = data.get("title")
        if not isinstance(title, str) or not title.strip() or title == banner_id:
            title = clean_title(banner_id) or "Banner"
        zip_name = (sanitize_filename(' '.join(clean_title(banner_id).replace('-', ' ').split())) or "banner") + ".zip"
        zip_path = root / zip_name
        ordered = sorted(missions.items(), key=lambda item: (int(item[0]), item[0]))
        image_count = 0
        files = []
        report(10, "下载中")
        with tempfile.TemporaryDirectory(prefix=".banner-", dir=root) as temp:
            staging = Path(temp)
            used_bases = set()
            for position, (key, mission) in enumerate(ordered):
                transfer.check()
                mission_title = mission.get("title")
                if not isinstance(mission_title, str) or not mission_title:
                    mission_title = "mission"
                base = sanitize_filename(f"{int(key) + 1:02d}_{mission_title}")
                if base.casefold() in used_bases:
                    base += f"_{position + 1}"
                    while base.casefold() in used_bases:
                        base += "_"
                used_bases.add(base.casefold())
                description = mission.get("description")
                if description is None:
                    description = ""
                if not isinstance(description, str):
                    raise DownloadError("任务描述格式无效")
                text_path = staging / (base + ".txt")
                text_part = staging / (base + ".txt.part")
                text_part.write_text(description, encoding="utf-8")
                transfer.check()
                text_part.replace(text_path)
                files.append(text_path)
                picture = mission.get("picture")
                if picture:
                    part = staging / (base + ".image.part")

                    def save_image(chunks):
                        header = bytearray()
                        with part.open("wb") as output:
                            for chunk in chunks:
                                if len(header) < 32:
                                    header.extend(chunk[:32 - len(header)])
                                output.write(chunk)
                                transfer.check()
                        extension = _image_extension(bytes(header))
                        if extension is None:
                            raise DownloadError("图片内容无效")
                        transfer.check()
                        destination = staging / (base + extension)
                        part.replace(destination)
                        return destination

                    try:
                        if not isinstance(picture, str):
                            raise DownloadError("图片地址无效")
                        _validated_url(picture)
                        image = transfer.fetch(
                            picture, _IMAGE_LIMIT, save_image, "下载图片失败",
                            on_chunk=count_image_chunk,
                        )
                    except DownloadError:
                        notify(log_callback, "部分图片未能下载，已保留任务描述")
                    except ValueError:
                        notify(log_callback, "图片地址无效，已保留任务描述")
                    else:
                        files.append(image)
                        image_count += 1
                    finally:
                        part.unlink(missing_ok=True)
                report(10 + 75 * (position + 1) / max(1, len(ordered)), "下载中")
            transfer.check()
            if image_count == 0:
                raise DownloadError("未能下载任何图片，请稍后重试")
            report(88, "打包中")
            total_input = 0
            for file in files:
                transfer.check()
                total_input += file.stat().st_size
            packed_bytes = last_pack_percent = 0
            archive_part = staging / "archive.zip.part"
            with zipfile.ZipFile(archive_part, "w", zipfile.ZIP_DEFLATED) as archive:
                for file in files:
                    transfer.check()
                    with file.open("rb") as source, archive.open(file.name, "w", force_zip64=True) as target:
                        while True:
                            transfer.check()
                            chunk = source.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            written = target.write(chunk)
                            transfer.check()
                            if written != len(chunk):
                                raise DownloadError("压缩包内容写入不完整")
                            packed_bytes += written
                            # A valid downloaded image makes total_input positive.
                            # Reserve the final step for the ZIP central directory.
                            pack_percent = min(99, packed_bytes * 100 // total_input)
                            if pack_percent > last_pack_percent:
                                last_pack_percent = pack_percent
                                report(88 + pack_percent / 10, "打包中")
                transfer.check()
            report(98, "打包中")
            transfer.check()
            archive_part.replace(zip_path)
        # Publishing is the commit point: callbacks cannot cancel an already
        # committed archive and turn a successful publication into a failure.
        notify(progress_callback, 100.0, "完成")
        notify(log_callback, "打包完成")
        return DownloadResult(zip_path, banner_id, title, image_count, len(ordered) - image_count)
    except (DownloadCancelled, DownloadTimeout, DownloadError):
        raise
    except (OSError, ValueError, TypeError, OverflowError, zipfile.BadZipFile):
        transfer.check()
        raise DownloadError("无法完成下载或保存文件，请稍后重试") from None
    except requests.RequestException:
        transfer.check()
        raise DownloadError("网络连接失败，请稍后重试") from None
    finally:
        try:
            if session is not None:
                session.close()
        finally:
            # Report final cumulative bytes on success, failure or cancellation.
            notify(transfer_callback, transferred_image_bytes)
