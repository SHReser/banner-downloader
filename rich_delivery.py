"""Exactly-once-attempt Rich delivery; an unconfirmed request is never replayed."""
import asyncio
from collections.abc import Mapping
from itertools import islice
import logging
from os import fstat
from pathlib import Path
from stat import S_ISREG

from telegram import InputFile, Message
from telegram.error import BadRequest

import bundle_message as bundle

log = logging.getLogger(__name__)



class CachedFileUnavailable(Exception):
    """Telegram definitively rejected a cached file_id; safe to download again."""


def _invalid_cached_file(exc):
    reason = str(exc).casefold().replace('_', ' ')
    return any(token in reason for token in (
        'wrong file identifier', 'wrong file id', 'invalid file identifier',
        'file id invalid', 'invalid file id', 'file reference expired',
        'file reference invalid', 'file reference is invalid', 'wrong remote file',
    ))


_NOT_EDITABLE = frozenset({"message can't be edited", 'message can not be edited',
                           'message cannot be edited', 'message to edit not found',
                           'there is no text in the message to edit'})


def _field(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def _check_cancel(job):
    if job.cancel_event.is_set():
        raise asyncio.CancelledError


def _mark_unconfirmed(job):
    if getattr(job, 'upload_started', False) and not getattr(job, 'delivery_complete', False):
        job.delivery_unconfirmed = True


def _parts(paths):
    if isinstance(paths, (str, bytes, Path)):
        raise ValueError('Expected a sequence of ZIP paths')
    parts = tuple(Path(p) for p in islice(paths, bundle.MAX_PARTS + 1))
    if not 1 <= len(parts) <= bundle.MAX_PARTS:
        raise ValueError('Expected 1..50 ZIP parts')
    metadata = []
    for path in parts:
        stat = path.stat()
        if not S_ISREG(stat.st_mode) or not 0 < stat.st_size <= bundle.MAX_UPLOAD_BYTES:
            raise ValueError('Expected a nonempty ZIP part of at most 48 MiB')
        metadata.append((path.name, stat.st_size))
    return parts, tuple(metadata)


def _ordinary_status(job):
    msg = job.status_message
    mid = _field(msg, 'message_id')
    cid = _field(_field(msg, 'chat'), 'id', _field(msg, 'chat_id'))
    reply = job.reply_to_message_id
    marker = _field(getattr(job, 'pending_inline_marker', None), 'message_id')
    if (not bundle.positive_id(mid) or mid in (reply, marker)
            or type(cid) is not int or cid != job.chat_id):
        raise ValueError('Invalid progress message identity')
    widget = _field(msg, 'is_widget') is True or bool(_field(msg, 'api_kwargs', {}).get('widget'))
    # Native media-only messages cannot be turned into Rich text. Other normal
    # status messages are tried once; only an explicit edit rejection authorizes send.
    native_media = isinstance(msg, Message) and not (msg.text or msg.api_kwargs.get('rich_message'))
    return mid, None if widget or native_media else mid, (mid, reply, marker)


def _clear_edit_rejection(exc):
    reason = str(exc).casefold().replace('’', "'").replace('_', ' ').strip()
    return reason.removeprefix('bad request: ').rstrip('.') in _NOT_EDITABLE


async def _claim(job, n, *, seal):
    # No status edit that started before this point may finish after the seal.
    async with job.status_lock:
        _check_cancel(job)
        if (job.status_sealed or job.delivery_complete or job.sent_parts or
                job.delivery_message_id is not None or job.upload_started):
            raise RuntimeError('Delivery already attempted; do not replay it')
        job.total_parts = n
        job.upload_started = True
        job.status_sealed = seal


def _cache_parts(refs, metadata):
    return tuple(dict(file_id=ref.file_id, file_unique_id=ref.file_unique_id, filename=name, size=size)
                 for ref, (name, size) in zip(refs, metadata, strict=True))


def _rich_from_refs(refs, metadata, info):
    return bundle.rich_payload([ref.file_id for ref in refs], [name for name, _ in metadata],
                               total=len(refs), **info)


async def _ordinary(bot, job, paths, metadata, info, on_upload, *, cached=()):
    status_id, target, excluded = _ordinary_status(job)
    n, previous = len(metadata), ()
    rich = _rich_from_refs(cached, metadata, info) if cached else None
    await _claim(job, n, seal=target is not None)

    async def post(index, message_id):
        args = dict(chat_id=job.chat_id, message_id=message_id, metadata=metadata[:index],
                    reply_to_message_id=job.reply_to_message_id, message_thread_id=job.message_thread_id)
        if cached:
            return await bundle.send_bundle(bot, rich, previous=cached, **args)
        return await bundle.append_part(bot, previous=previous, path=paths[index - 1],
                                        index=index, total=n, **info, **args)

    # All cached parts fit into one request. New uploads append one document per ACK.
    for k in ((n,) if cached else range(1, n + 1)):
        _check_cancel(job)
        try:
            mid, previous = await post(k, target)
        except BadRequest as exc:
            if job.sent_parts or target != status_id or not _clear_edit_rejection(exc):
                _mark_unconfirmed(job)
                raise
            _check_cancel(job)
            target = None
            async with job.status_lock:
                job.status_sealed = False  # The server definitively rejected conversion of this status.
            try:
                mid, previous = await post(k, None)
            except BaseException:
                _mark_unconfirmed(job)
                raise
        except BaseException:
            _mark_unconfirmed(job)
            raise
        if target is None and mid in excluded:
            raise RuntimeError('New Rich message collides with an existing message')
        # Commit before ANY await, including callbacks and cleanup. Only a
        # separately identified status may accept subsequent progress updates.
        target = job.delivery_message_id = mid
        job.sent_parts = k
        job.delivery_complete = k == n
        job.status_sealed = mid == status_id
        if k < n and on_upload is not None:
            await on_upload(k, n)
    job.cache_parts = _cache_parts(previous, metadata)
    return target


def _private_channel(chat, channel_id):
    return (type(_field(chat, 'id')) is int and _field(chat, 'id') == channel_id
            and _field(chat, 'type') == 'channel' and not _field(chat, 'username')
            and not _field(chat, 'active_usernames'))


def _storage_ack(bot, result, channel_id, known, expected):
    if isinstance(result, Message):
        result = result.to_dict()
    if not isinstance(result, Mapping) or not _private_channel(result.get('chat'), channel_id):
        raise RuntimeError('Wrong storage channel in upload acknowledgement')
    mid = result.get('message_id')
    if not bundle.positive_id(mid) or mid in known:
        raise RuntimeError('Storage upload did not acknowledge a new message')
    if result.get('has_protected_content') is False or result.get('forward_origin') is not None:
        raise RuntimeError('Unexpected unprotected or forwarded storage receipt')
    sender = result.get('sender_chat')
    if sender is not None and _field(sender, 'id') != channel_id:
        raise RuntimeError('Unexpected sender channel in storage receipt')
    author = result.get('from')
    if author is not None and (_field(author, 'is_bot') is not True or _field(author, 'id') != bot.id):
        raise RuntimeError('Unexpected author in storage receipt')
    ref = bundle.document_ref(result.get('document'), filename=expected[0], size=expected[1], require_metadata=True)
    return mid, ref


async def _discard(bot, channel_id, owned):
    for mid in reversed(owned):
        try:
            if await bot.delete_message(chat_id=channel_id, message_id=mid) is not True:
                log.warning('Temporary ZIP deletion was not confirmed')
        except Exception:
            log.warning('Could not delete an acknowledged temporary ZIP')


async def _finish_discard(bot, channel_id, owned):
    try:
        async with asyncio.timeout(30):
            await _discard(bot, channel_id, owned)
    except asyncio.TimeoutError:
        log.warning('Temporary ZIP cleanup exceeded deadline')


async def _inline(bot, job, paths, metadata, info, channel_id, on_upload):
    if type(channel_id) is not int or channel_id >= 0:
        raise ValueError('Inline delivery requires an explicitly configured private channel')
    _check_cancel(job)
    chat = await bot.get_chat(chat_id=channel_id)
    if not _private_channel(chat, channel_id):
        raise ValueError('Configured storage is not the requested private channel')
    n = len(paths)
    await _claim(job, n, seal=False)
    owned, refs = [], []
    try:
        for k, (path, expected) in enumerate(zip(paths, metadata), 1):
            _check_cancel(job)
            with path.open('rb') as stream:
                if fstat(stream.fileno()).st_size != expected[1]:
                    raise ValueError('ZIP changed after preparation')
                doc = InputFile(stream, filename=path.name, read_file_handle=False)
                result = await bot.send_document(chat_id=channel_id, document=doc, protect_content=True,
                                                 disable_notification=True, disable_content_type_detection=True,
                                                 **bundle.HTTP_TIMEOUTS)
            mid, ref = _storage_ack(bot, result, channel_id, owned, expected)
            owned.append(mid)  # No other message IDs enter the cleanup set.
            refs.append(ref)
            if k < n and on_upload is not None:
                await on_upload(k, n)  # Staged, not delivered: sent_parts stays zero.
        return await _edit_inline_bundle(bot, job, refs, metadata, info)
    finally:
        if owned:
            # A cancellation during cleanup must not strand the rest of the receipts
            # or turn an already committed delivery into a second upload attempt.
            cleanup = asyncio.create_task(_finish_discard(bot, channel_id, owned))
            cancelled = False
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await asyncio.shield(asyncio.wait_for(cleanup, 30))
            cleanup.result()
            if cancelled and not job.delivery_complete:
                raise asyncio.CancelledError


async def _edit_inline_bundle(bot, job, refs, metadata, info):
    rich = _rich_from_refs(refs, metadata, info)
    async with job.status_lock:
        _check_cancel(job)
        job.status_sealed = True
    try:
        result = await bot.do_api_request('editMessageText', api_kwargs={
            'inline_message_id': job.inline_message_id, 'rich_message': rich,
            'reply_markup': {'inline_keyboard': []}}, **bundle.HTTP_TIMEOUTS)
    except BaseException:
        _mark_unconfirmed(job)
        raise
    if result is not True:
        raise RuntimeError('Inline Rich edit was not confirmed')
    job.delivery_message_id = job.inline_message_id
    job.sent_parts = len(refs)
    job.delivery_complete = True
    job.cache_parts = _cache_parts(refs, metadata)
    return job.delivery_message_id


async def deliver_cached(bot, job, entry):
    """Use the same receipt and status guards as a fresh upload, without a ZIP."""
    _check_cancel(job)
    if entry['banner_id'] != job.banner_id:
        raise ValueError('Cached Banner does not match request')
    metadata = tuple((p['filename'], p['size']) for p in entry['parts'])
    refs = tuple(bundle.document_ref(p, filename=name, size=size)
                 for p, (name, size) in zip(entry['parts'], metadata))
    info = {key: entry[key] for key in ('title', 'banner_id', 'image_count', 'missing_images')}
    try:
        if job.inline_message_id is None and type(job.chat_id) is int and job.chat_id:
            return await _ordinary(bot, job, (), metadata, info, None, cached=refs)
        if job.chat_id is None and isinstance(job.inline_message_id, str) and job.inline_message_id.strip():
            await _claim(job, len(refs), seal=True)
            return await _edit_inline_bundle(bot, job, refs, metadata, info)
        raise ValueError('Ambiguous cached delivery destination')
    except BadRequest as exc:
        if not _invalid_cached_file(exc) or job.sent_parts or job.delivery_complete:
            raise
        # Only an explicit invalid-file rejection permits a fresh download in this job.
        async with job.status_lock:
            job.upload_started = job.status_sealed = False
            job.total_parts = 1
        raise CachedFileUnavailable from exc


async def deliver(bot, job, paths, *, title, image_count, missing_images, storage_chat_id=None, on_upload=None):
    """Return the confirmed message ID (inline: str). Never discover a storage destination.

    on_upload(k, n) runs between uploads after a validated ACK. For inline this
    counts only private staging; a single boolean edit receipt commits all parts.
    """
    _check_cancel(job)
    paths, metadata = _parts(paths)
    info = dict(title=title, banner_id=job.banner_id, image_count=image_count, missing_images=missing_images)
    inline = job.inline_message_id
    if inline is None and type(job.chat_id) is int and job.chat_id != 0:
        return await _ordinary(bot, job, paths, metadata, info, on_upload)
    if job.chat_id is None and isinstance(inline, str) and inline.strip():
        return await _inline(bot, job, paths, metadata, info, storage_chat_id, on_upload)
    raise ValueError('Expected either an ordinary chat ID or an inline message ID')
