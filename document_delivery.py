"""Deliver one ordinary ZIP once. Only definitive edit rejections may fall back."""
import asyncio

from telegram import InputFile, InputMediaDocument, Message
from telegram.error import BadRequest, NetworkError, RetryAfter

import message_cards as cards
import message_ui as ui


HTTP_TIMEOUTS = dict(read_timeout=180, write_timeout=180, connect_timeout=15, pool_timeout=15)
_NOT_EDITABLE = {"message can't be edited", "message can not be edited", "message to edit not found",
                 "there is no media in the message to edit", "message is not a media message"}


def _reason(exc):
    reason = str(exc).casefold().strip().replace('’', "'").replace('_', ' ')
    return reason.removeprefix('bad request: ').rstrip('.')


def _field(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _positive(value):
    return type(value) is int and value > 0


def _mark_unconfirmed(job):
    if getattr(job, 'upload_started', False) and not getattr(job, 'delivery_complete', False):
        job.delivery_unconfirmed = True


def status_id(job):
    msg = job.status_message
    mid = _field(msg, 'message_id')
    cid = _field(_field(msg, 'chat'), 'id')
    if cid is None:
        cid = _field(msg, 'chat_id')
    if not _positive(mid) or mid == job.reply_to_message_id or (cid is not None and cid != job.chat_id):
        raise ValueError('Invalid progress message identity')
    return mid


def can_replace(job):
    msg = job.status_message
    status_id(job)
    if isinstance(msg, cards.CardMessage):
        return not msg.is_widget
    return isinstance(msg, Message) and bool(msg.text or msg.api_kwargs.get('rich_message'))


def _receipt(result, job, path, *, edited):
    mid = _field(result, 'message_id')
    doc = _field(result, 'document')
    file_id = _field(doc, 'file_id')
    cid = _field(_field(result, 'chat'), 'id')
    if cid is None:
        cid = _field(result, 'chat_id')
    source = status_id(job)
    if not (_positive(mid) and type(cid) is int and cid == job.chat_id
            and mid != job.reply_to_message_id and ((mid == source) if edited else (mid != source))
            and isinstance(file_id, str) and file_id.strip()):
        raise RuntimeError('Document delivery acknowledgement is missing or mismatched')
    size, name = _field(doc, 'file_size'), _field(doc, 'file_name')
    if (size is not None and (type(size) is not int or size != path.stat().st_size)
            or name is not None and name != path.name):
        raise RuntimeError('Document metadata does not match the submitted file')
    return mid


def _final_keyboard(caption):
    # Help must not replace a delivered attachment with a navigation card.
    actions = [({'text': a['text'], 'callback_data': 'card:done:start'}
                if a.get('command') == 'start' else a) for a in caption.actions]
    return cards.keyboard(ui.Card(str(caption), actions=actions))


async def put_single(bot, job, path, caption):
    """Return the confirmed message ID. Never write status over an uncertain edit."""
    mid = status_id(job)
    markup = _final_keyboard(caption)
    if can_replace(job):
        # Drain any refresh already in flight; all later status edits see the seal.
        async with job.status_lock:
            job.status_sealed = True
        if job.cancel_event.is_set():
            job.status_sealed = False
            raise asyncio.CancelledError
        with path.open('rb') as handle:
            media = InputMediaDocument(media=InputFile(handle, filename=path.name, attach=True,
                                                       read_file_handle=False), caption=str(caption),
                                       parse_mode='HTML', disable_content_type_detection=True)
            job.upload_started = True
            try:
                async with asyncio.timeout(180):
                    result = await bot.edit_message_media(chat_id=job.chat_id, message_id=mid,
                                                          media=media, reply_markup=markup, **HTTP_TIMEOUTS)
            except BadRequest as exc:
                reason = _reason(exc)
                # An already-applied edit must never be overwritten, even if the
                # server cannot provide a receipt for this attempt.
                if reason.startswith('message is not modified'):
                    raise
                job.status_sealed = False
                if reason not in _NOT_EDITABLE:
                    _mark_unconfirmed(job)
                    raise
            except BaseException:
                job.status_sealed = False
                _mark_unconfirmed(job)
                raise
            else:
                try:
                    receipt = _receipt(result, job, path, edited=True)
                except BaseException:
                    _mark_unconfirmed(job)
                    raise
                job.status_sealed = True
                return receipt
    if job.cancel_event.is_set():
        raise asyncio.CancelledError
    with path.open('rb') as handle:
        # A definitive edit rejection may have consumed the first file handle.
        job.upload_started = True
        try:
            async with asyncio.timeout(180):
                result = await bot.send_document(chat_id=job.chat_id, document=handle, filename=path.name,
                                                 caption=str(caption), parse_mode='HTML', reply_markup=markup,
                                                 reply_to_message_id=job.reply_to_message_id,
                                                 message_thread_id=job.message_thread_id, **HTTP_TIMEOUTS)
        except BaseException:
            _mark_unconfirmed(job)
            raise
    try:
        receipt = _receipt(result, job, path, edited=False)
    except BaseException:
        _mark_unconfirmed(job)
        raise
    return receipt


async def delete_message(message):
    """Return True only for an acknowledged removal or an already-absent message."""
    for attempt in range(2):
        try:
            return await message.delete() is True
        except BadRequest as exc:
            return _reason(exc) == 'message to delete not found'
        except RetryAfter as exc:
            delay = exc.retry_after
            delay = delay.total_seconds() if hasattr(delay, 'total_seconds') else delay
            if attempt or not isinstance(delay, (int, float)) or not 0 <= delay <= 3:
                return False
            await asyncio.sleep(delay)
        except (NetworkError, TimeoutError):
            if attempt:
                return False
        except Exception:
            return False
    return False
