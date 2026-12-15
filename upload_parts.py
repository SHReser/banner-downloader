"""Prepare size-bounded, independently extractable ZIP uploads.

An archive already within the limit is reused. A larger archive is streamed
into ordinary ZIP files, not byte-split volumes; every original entry occurs
exactly once across the returned files, in source order. No entry is extracted
onto the filesystem. Call from a worker thread and keep its work directory
until the worker has stopped, including after cancellation.

Returned repacked files live in a new directory beside the original archive.
The caller owns that directory (normally the download job's work directory).
The original is never modified; all newly-created files are removed on error.
"""

from copy import copy
from dataclasses import dataclass
import errno
from pathlib import Path, PurePosixPath
import re
import shutil
import struct
import tempfile
import warnings
import zipfile
import zlib


MAX_UPLOAD_BYTES = 48 * 1024 * 1024
_CHUNK = 64 * 1024


class UploadPreparationError(Exception):
    """Safe, user-readable upload preparation failure, without internal paths."""


class UploadPreparationCancelled(Exception):
    """The caller cancelled preparation before files were ready to upload."""


@dataclass(frozen=True)
class UploadBundle:
    paths: tuple[Path, ...]
    original_bytes: int
    total_bytes: int
    entry_count: int
    repacked: bool

    @property
    def is_split(self) -> bool:
        return len(self.paths) > 1


class _PartTooLarge(Exception):
    pass


class _LimitedOutput:
    """Bound the file's high-water mark, while allowing ZIP header rewrites."""

    def __init__(self, output, limit):
        self.output = output
        self.limit = limit

    def write(self, data):
        if self.output.tell() + len(data) > self.limit:
            raise _PartTooLarge()
        return self.output.write(data)

    def __getattr__(self, name):
        return getattr(self.output, name)


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise UploadPreparationCancelled("分包已取消")


def _safe_stem(path):
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", path.stem).strip(" .")
    stem = stem.encode("utf-8")[:140].decode("utf-8", errors="ignore").rstrip(" .") or "banner"
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", stem, re.I):
        stem = "_" + stem
    return stem


def _validate_entry(info):
    # The downloader produces flat, sanitized names. Reject unsafe archives
    # rather than silently rename entries and change their contents/identity.
    name = info.filename
    components = name.rstrip("/").split("/")
    if (not name or PurePosixPath(name).is_absolute() or "\\" in name
            or any(part in {"", ".", ".."} for part in components)
            or re.match(r"[A-Za-z]:", name)
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise UploadPreparationError("压缩包包含不安全的文件名，无法自动分包")
    if info.flag_bits & 1:
        raise UploadPreparationError("不支持自动分包加密压缩包")


def _copy_info(info):
    result = copy(info)
    result.compress_type = zipfile.ZIP_DEFLATED
    # ZIP64 stores offsets and sizes and must be regenerated for the new ZIP.
    # Preserve all other well-formed metadata fields verbatim.
    extra = bytearray()
    offset = 0
    while offset < len(info.extra):
        if offset + 4 > len(info.extra):
            raise UploadPreparationError("压缩包元数据无效，无法自动分包")
        kind, size = struct.unpack_from("<HH", info.extra, offset)
        end = offset + 4 + size
        if end > len(info.extra):
            raise UploadPreparationError("压缩包元数据无效，无法自动分包")
        if kind != 1:
            extra.extend(info.extra[offset:end])
        offset = end
    result.extra = bytes(extra)
    return result


def _estimated_entry_bytes(info):
    # An estimate only chooses candidate groups. The writer enforces the real
    # byte limit, including local headers, central directory and ZIP comments.
    return info.compress_size + 2 * len(info.filename.encode("utf-8")) + 2 * len(info.extra) + len(info.comment) + 128


def _write_group(source, entries, destination, comment, max_bytes, cancel_event):
    """Return False if a real ZIP would exceed the limit; leave no partial ZIP."""
    complete = False
    try:
        _check_cancel(cancel_event)
        with destination.open("xb") as raw:
            with zipfile.ZipFile(_LimitedOutput(raw, max_bytes), "w", compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=6, allowZip64=True) as output:
                output.comment = comment
                for info in entries:
                    _check_cancel(cancel_event)
                    member = _copy_info(info)
                    # Duplicate names are deliberately preserved by ZipInfo,
                    # never looked up by name (which would select the last).
                    with warnings.catch_warnings():
                        warnings.filterwarnings("ignore", message="Duplicate name:.*", category=UserWarning)
                        with source.open(info, "r") as incoming, output.open(
                                member, "w", force_zip64=info.file_size >= zipfile.ZIP64_LIMIT) as outgoing:
                            while True:
                                _check_cancel(cancel_event)
                                chunk = incoming.read(_CHUNK)
                                if not chunk:
                                    break
                                outgoing.write(chunk)
                                _check_cancel(cancel_event)
                _check_cancel(cancel_event)
        if destination.stat().st_size > max_bytes:
            raise _PartTooLarge()
        # Source reads validated CRCs, and ZipFile recomputed each output CRC.
        # Reopen each finished file to verify its directory and exact membership.
        with zipfile.ZipFile(destination, "r") as check:
            if [(i.filename, i.file_size, i.CRC) for i in check.infolist()] != [
                    (i.filename, i.file_size, i.CRC) for i in entries]:
                raise UploadPreparationError("分包内容校验失败，请稍后重试")
        _check_cancel(cancel_event)
        complete = True
        return True
    except _PartTooLarge:
        return False
    finally:
        if not complete:
            destination.unlink(missing_ok=True)


def prepare_uploads(zip_path, *, max_bytes=MAX_UPLOAD_BYTES, cancel_event=None) -> UploadBundle:
    """Return a ready-to-send upload plan, each file at most ``max_bytes``.

    A single member that still exceeds the limit in its own recompressed ZIP
    cannot be divided without changing the original file, so it raises a safe
    error. Existing downloader image limits keep ordinary images below this
    threshold. Timestamps, file comments, attributes and non-ZIP64 extra fields
    are retained; compression and generated ZIP offsets are recalculated.
    """
    if type(max_bytes) is not int or max_bytes < 22:
        raise UploadPreparationError("分包大小设置无效")
    root = None
    complete = False
    try:
        _check_cancel(cancel_event)
        original = Path(zip_path)
        original_bytes = original.stat().st_size
        with zipfile.ZipFile(original, "r") as source:
            entries = source.infolist()
            for info in entries:
                _check_cancel(cancel_event)
                _validate_entry(info)
            if original_bytes <= max_bytes:
                _check_cancel(cancel_event)
                return UploadBundle((original,), original_bytes, original_bytes, len(entries), False)
            if not entries or len(source.comment) + 22 > max_bytes:
                raise UploadPreparationError("压缩包说明超过分包大小限制，无法自动分包")
            # A normal repack needs another archive-sized allocation, plus one
            # bounded candidate and a little reserve. I/O failures are also
            # caught below in case space is consumed concurrently.
            reserve = min(8 * 1024 * 1024, max_bytes)
            if shutil.disk_usage(original.parent).free < original_bytes + min(max_bytes, original_bytes) + reserve:
                raise UploadPreparationError("服务器可用空间不足，暂时无法准备分包，请稍后重试")
            root = Path(tempfile.mkdtemp(prefix=".upload-parts-", dir=original.parent))
            groups, group = [], []
            current_size = len(source.comment) + 22
            for info in entries:
                estimate = _estimated_entry_bytes(info)
                if group and current_size + estimate > max_bytes:
                    groups.append(group)
                    group = []
                    current_size = len(source.comment) + 22
                group.append(info)
                current_size += estimate
            if group:
                groups.append(group)

            paths = []
            attempt = 0

            def pack(group):
                nonlocal attempt
                _check_cancel(cancel_event)
                attempt += 1
                path = root / f"candidate-{attempt:06d}.zip.part"
                if _write_group(source, group, path, source.comment, max_bytes, cancel_event):
                    paths.append(path)
                elif len(group) == 1:
                    raise UploadPreparationError("单个文件仍超过上传大小限制，无法自动分包")
                else:
                    # Recompression can differ from the source estimate. Use
                    # actual output bytes as authority and divide until valid.
                    middle = len(group) // 2
                    pack(group[:middle])
                    pack(group[middle:])

            for group in groups:
                pack(group)
            _check_cancel(cancel_event)
            stem = _safe_stem(original)
            published = []
            for index, path in enumerate(paths, 1):
                destination = root / f"{stem}_part{index:03d}-of-{len(paths):03d}.zip"
                path.replace(destination)
                published.append(destination)
            _check_cancel(cancel_event)
            total = sum(path.stat().st_size for path in published)
            complete = True
            return UploadBundle(tuple(published), original_bytes, total, len(entries), True)
    except (UploadPreparationError, UploadPreparationCancelled):
        raise
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise UploadPreparationError("服务器可用空间不足，暂时无法准备分包，请稍后重试") from None
        raise UploadPreparationError("无法准备上传分包，请稍后重试") from None
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, ValueError, NotImplementedError,
            EOFError, zlib.error, struct.error, OverflowError):
        raise UploadPreparationError("压缩包内容无效，无法准备上传分包") from None
    finally:
        if root is not None and not complete:
            shutil.rmtree(root, ignore_errors=True)
