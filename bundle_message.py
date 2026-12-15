"""Build a single Rich ZIP result and validate its document receipts (PTB 22.8)."""
from collections.abc import Mapping
from dataclasses import dataclass
from html import escape
from os import fstat
from pathlib import Path

from telegram import InputFile, Message

import message_ui as ui
from upload_parts import MAX_UPLOAD_BYTES

MAX_PARTS = 50
HTTP_TIMEOUTS = dict(read_timeout=180, write_timeout=180, connect_timeout=15, pool_timeout=15)


@dataclass(frozen=True)
class PartRef:
    file_id: str
    file_unique_id: str


def positive_id(value):
    return type(value) is int and value > 0


def _file_token(value):
    # Do not let a purported Telegram file_id turn into a new URL/upload reference.
    return (isinstance(value, str) and bool(value) and value.isascii() and value.isprintable()
            and not any(c.isspace() for c in value) and '://' not in value)


def document_ref(doc, *, filename, size, require_metadata=False):
    if not isinstance(doc, Mapping) or not all(_file_token(doc.get(k)) for k in ('file_id', 'file_unique_id')):
        raise RuntimeError('Missing or invalid Telegram document identity')
    if require_metadata or 'file_name' in doc:
        if doc.get('file_name') != filename:
            raise RuntimeError('Acknowledged ZIP name does not match')
    if require_metadata or 'file_size' in doc:
        if type(doc.get('file_size')) is not int or doc['file_size'] != size:
            raise RuntimeError('Acknowledged ZIP size does not match')
    return PartRef(doc['file_id'], doc['file_unique_id'])


def rich_payload(values, filenames, *, total, title, banner_id, image_count, missing_images):
    """Each value is a checked file_id or the single new InputFile's attach_uri."""
    k = len(values)
    if not 1 <= k <= total <= MAX_PARTS or len(filenames) != k:
        raise ValueError('Invalid Rich bundle length')
    if any(type(v) is not int or v < 0 for v in (image_count, missing_images)):
        raise ValueError('Invalid image count')
    if not isinstance(banner_id, str) or not banner_id.strip():
        raise ValueError('Missing Banner ID')
    final = k == total
    heading = ('部分下载完成' if missing_images else '下载完成') if final else '上传中'
    progress = '' if final else f'上传中 · {94 + 5 * k / total:.1f}%。其余分包会追加到本条消息。'
    display_title = ' '.join(str(title).replace('-', ' ').split())
    html = [f'<h3>{heading}</h3><p><b>{ui.text(display_title, 180)}</b></p>']
    if total > 1:
        html.append(f'<p>ZIP 分包：{k}/{total}。每个 ZIP 可独立解压。{progress}</p>')
    elif progress:
        html.append(f'<p>{progress}</p>')
    if missing_images:
        html.append(f'<p>有 {missing_images} 张图片未能获取。</p>')

    media = []
    for i, (value, name) in enumerate(zip(values, filenames), 1):
        html.append(f'<tg-document src="tg://document?id=p{i}"></tg-document>')
        media.append({'id': f'p{i}', 'media': {'type': 'document', 'media': value,
                                               'disable_content_type_detection': True}})
    url = escape(ui.banner_url(banner_id), quote=True)
    html.append(f'<tg-button-row><tg-button type="url" url="{url}">查看 Banner</tg-button></tg-button-row>')
    if final:
        html.append('<tg-button-row><tg-button type="callback_data" data="card:done:start">使用帮助</tg-button></tg-button-row>')
    return {'html': ''.join(html), 'media': media}


def _ack(result, *, chat_id, message_id, previous, metadata, thread):
    if isinstance(result, Message):
        result = result.to_dict()  # Includes rich_message from Message.api_kwargs on PTB 22.8.
    if not isinstance(result, Mapping):
        raise RuntimeError('Expected a Rich Message receipt, not an inline acknowledgement')
    mid, chat, rich = result.get('message_id'), result.get('chat'), result.get('rich_message')
    if not (positive_id(mid) and (message_id is None or mid == message_id)
            and isinstance(chat, Mapping) and type(chat.get('id')) is int and chat['id'] == chat_id
            and isinstance(rich, Mapping) and isinstance(rich.get('blocks'), (list, tuple))):
        raise RuntimeError('Rich Message receipt is missing or mismatched')
    if thread is not None and result.get('message_thread_id', thread) != thread:
        raise RuntimeError('Wrong message thread in Rich receipt')
    docs = [b.get('document') for b in rich['blocks'] if isinstance(b, Mapping) and b.get('type') == 'document']
    if len(docs) != len(metadata):
        raise RuntimeError('Unexpected number of acknowledged ZIPs')
    refs = []
    for i, (doc, expected) in enumerate(zip(docs, metadata)):
        if expected is None:  # The public append API may only know old IDs, not old paths.
            if not isinstance(doc, Mapping) or not all(_file_token(doc.get(k)) for k in ('file_id', 'file_unique_id')):
                raise RuntimeError('Missing earlier ZIP identity')
            ref = PartRef(doc['file_id'], doc['file_unique_id'])
        else:
            ref = document_ref(doc, filename=expected[0], size=expected[1])
        if i < len(previous) and ref.file_unique_id != previous[i].file_unique_id:
            raise RuntimeError('An earlier ZIP is missing or out of order')
        refs.append(ref)
    return mid, tuple(refs)


async def append_part(bot, *, chat_id, message_id, previous, path, index, total, title, banner_id,
                      image_count, missing_images, reply_to_message_id=None, message_thread_id=None,
                      metadata=None):
    """Make exactly one multipart request. A first part may replace a known status ID."""
    previous = tuple(previous)
    if (type(chat_id) is not int or not chat_id or not positive_id(index) or not positive_id(total)
            or not 1 <= index <= total <= MAX_PARTS or len(previous) != index - 1
            or not all(isinstance(r, PartRef) and _file_token(r.file_id) and _file_token(r.file_unique_id) for r in previous)
            or (index > 1 and message_id is None) or (message_id is not None and not positive_id(message_id))):
        raise ValueError('Invalid Rich bundle sequence')
    path = Path(path)
    with path.open('rb') as stream:
        size = fstat(stream.fileno()).st_size
        if not 0 < size <= MAX_UPLOAD_BYTES:
            raise ValueError('ZIP outside per-part upload budget')
        expected = tuple(metadata) if metadata is not None else (None,) * len(previous) + ((path.name, size),)
        if len(expected) != index or expected[-1] != (path.name, size):
            raise ValueError('ZIP changed after preparation')
        upload = InputFile(stream, filename=path.name, attach=True, read_file_handle=False)
        rich = rich_payload([r.file_id for r in previous] + [upload.attach_uri],
                            [v[0] if v else None for v in expected], total=total, title=title,
                            banner_id=banner_id, image_count=image_count, missing_images=missing_images)
        return await send_bundle(bot, rich, chat_id=chat_id, message_id=message_id,
                                 reply_to_message_id=reply_to_message_id, message_thread_id=message_thread_id,
                                 previous=previous, metadata=expected, upload=upload)


async def send_bundle(bot, rich, *, chat_id, message_id, reply_to_message_id, message_thread_id,
                      previous, metadata, upload=None):
    """Validate all documents, including the order of previously uploaded parts."""
    data = {'chat_id': chat_id, 'rich_message': rich}
    if upload is not None:
        data['upload_zip'] = upload
    if message_id is None:
        endpoint = 'sendRichMessage'
        if reply_to_message_id is not None:
            data['reply_parameters'] = {'message_id': reply_to_message_id}
        if message_thread_id is not None:
            data['message_thread_id'] = message_thread_id
    else:
        endpoint = 'editMessageText'
        data['message_id'] = message_id
        data['reply_markup'] = {'inline_keyboard': []}
    result = await bot.do_api_request(endpoint, api_kwargs=data, **HTTP_TIMEOUTS)
    return _ack(result, chat_id=chat_id, message_id=message_id, previous=previous,
                metadata=metadata, thread=message_thread_id)
