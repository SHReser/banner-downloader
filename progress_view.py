"""Processing-card renderers for Telegram Widgets and Rich Messages.

Active Rich progress includes a small RGB PNG; the compatibility Widget draws
its bar with CSS. The caller supplies the overall percentage and owns uploads.
"""
from html import escape
from html.parser import HTMLParser
import json
import math
import struct
import zlib

import message_ui as ui


class _Plain(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.feed(str(source))
        self.close()

    def handle_data(self, value):
        self.parts.append(value)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "p", "blockquote", "hr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"p", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")


def _plain(source):
    return " ".join("".join(_Plain(source).parts).split())


def _safe_percent(progress):
    try:
        value = float(progress.get("percent", 0))
    except (TypeError, ValueError, OverflowError, AttributeError):
        return 0.0
    return max(0.0, min(100.0, value)) if math.isfinite(value) else 0.0


def progress_png(percent):
    """Return an opaque 800x48 RGB PNG with a continuous, antialiased blue bar.

    The 792x24 track has 4px horizontal and 12px vertical padding. Four vertical
    samples plus exact horizontal pixel coverage preserve fractional fill lengths.
    There is no text, alpha channel, external image library or file I/O.
    """
    percent = _safe_percent({"percent": percent})
    width, height = 800, 48
    left, top, right, bottom, radius = 4.0, 12.0, 796.0, 36.0, 12.0
    background, track, blue = (255, 255, 255), (224, 235, 247), (22, 139, 255)
    end = left + (right - left) * percent / 100.0
    fill_radius = min(radius, (end - left) / 2.0)

    def span(y, edge, r):
        if not top <= y < bottom or edge <= left:
            return left, left
        dy = max(top + r - y, y - (bottom - r), 0.0)
        inset = r - math.sqrt(max(0.0, r * r - dy * dy))
        return left + inset, edge - inset

    raw = bytearray()
    for y in range(height):
        raw.append(0)  # PNG filter: None.
        if y < top or y >= bottom:
            raw.extend(bytes(background) * width)
            continue
        spans = []
        for sample in range(4):
            sy = y + (sample + 0.5) / 4.0
            a, b = span(sy, right, radius)
            c, d = span(sy, end, fill_radius)
            spans.append((a, b, max(a, c), min(b, d)))
        for x in range(width):
            t = f = 0.0
            for a, b, c, d in spans:
                t += max(0.0, min(x + 1.0, b) - max(float(x), a)) / 4.0
                f += max(0.0, min(x + 1.0, d) - max(float(x), c)) / 4.0
            raw.extend(round(bg + t * (tr - bg) + f * (fg - tr))
                       for bg, tr, fg in zip(background, track, blue))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def _base(content, actions=None):
    p = getattr(content, "progress", None)
    raw = dict(p) if isinstance(p, dict) else None
    title = str((raw or {}).get("banner") or "Banner")
    title = " ".join(_plain(title).split())[:160] or "Banner"
    fields = raw or {}
    status = " ".join(str(fields.get("status") or "").split())[:80]
    speed = ui.progress_metric(fields.get("speed"), 40)
    eta = ui.progress_metric(fields.get("eta"), 80)
    filename = " ".join(_plain((raw or {}).get("filename", "")).split())[:180]
    if not filename and raw:
        filename = ' '.join(title.replace('-', ' ').split()) + ".zip"
    return {
        "title": title,
        "detail": str(raw.get("detail") or "")[:160] if raw is not None else _plain(content),
        "progress": _safe_percent(raw) if raw is not None else None,
        "status": status,
        "speed": speed,
        "eta": eta,
        "filename": filename,
        "actions": [dict(x) for x in (actions or ())],
    }


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def state(content, actions=None):
    """Serialize Widget state within Bot API's 1024 UTF-8 byte limit."""
    value = _base(content, actions)
    if value["progress"] is not None:
        value["percent_text"] = ui.stage_percent(value["progress"])
    value["detail"] = value["detail"][:480]
    for field in ("detail", "filename", "eta", "speed", "status", "title"):
        encoded = _json(value).encode("utf-8")
        if len(encoded) <= 1024:
            break
        text = value[field]
        excess = len(encoded) - 1024 + 4
        value[field] = text[:max(0, len(text) - excess)]
    encoded = _json(value)
    if len(encoded.encode("utf-8")) > 1024:
        raise ValueError("Rich progress state exceeds 1024 UTF-8 bytes")
    return encoded


def _js(value):
    return _json(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


_WIDGET = r'''<style>
body{font-family:system-ui;color:var(--tg-theme-text-color)}
.card{padding:4px;overflow-wrap:anywhere}.title{font-weight:600;margin:4px 0 8px}
#state{font-weight:600}#detail{white-space:pre-line}
.secondary{color:var(--tg-theme-hint-color);font-size:.9em;margin:4px 0}
.track{height:12px;border-radius:12px;overflow:hidden;background:#e0ebf7;margin:12px 0}
.fill{height:100%;width:0%;border-radius:12px;background:#168bff}
.cancel{width:100%;background:#f04444;color:white;border:0;border-radius:10px;padding:11px;font:inherit;font-weight:600;margin:8px 0}
.helpbutton{background:transparent;color:var(--tg-theme-link-color);border:0;padding:8px 0;font:inherit}
</style><div class="card"><div class="title" id="title"></div><div id="state"></div><div id="detail"></div>
<div class="secondary" id="speed"></div><div class="secondary" id="eta"></div>
<div class="track" id="progress_bar"><div class="fill" id="bar_fill"></div></div><button class="cancel" id="cancel"></button>
<div class="secondary" id="filename"></div><div class="secondary" id="note"></div><button class="helpbutton" id="helpbutton">使用帮助</button>
<div class="secondary" id="help" style="display:none">发送 Banner 链接即可开始下载。<br>取消按钮用于停止当前任务。</div></div>
<script>var base=__BASE__;
function node(id){return document.getElementById(id)}
function show(id,text){var e=node(id);e.textContent=text||"";e.style.display=text?"block":"none"}
function metric(label,value){return value && value!=="—" && value!=="计算中" ? label+value : ""}
function draw(){
  var d={};try{d=JSON.parse(TelegramWidget.chatData||"{}")||{}}catch(e){}
  var s=Object.assign({},base,d),active=typeof s.progress==="number"&&isFinite(s.progress);
  show("title",s.title||"Banner");
  var source="progress" in d?d:base;
  var pct=active?(source.percent_text||String(Number(Math.max(0,Math.min(100,s.progress)).toFixed(1)))):"";
  show("state",active?(s.status||"处理中")+" · "+pct+"%":"");
  show("detail",s.detail);show("speed",active&&metric("下载速度：",s.speed));
  show("eta",active&&metric("预计剩余：",s.eta));show("filename",active&&s.filename);
  node("progress_bar").style.display=active?"block":"none";
  node("bar_fill").style.width=(active?Math.max(0,Math.min(100,s.progress)):0)+"%";
  var c=node("cancel"),a=active&&(s.actions||[]).filter(function(x){return x.data})[0];
  show("cancel",a&&(a.text||"取消下载"));c.onclick=null;
  if(a){c.onclick=function(){c.disabled=true;show("note","正在取消…");
    TelegramWidget.request(a.data).then(function(r){var x={};try{x=JSON.parse(r.result||"{}")}catch(e){}
      show("note",x.message||"已收到取消请求")}).catch(function(){c.disabled=false;show("note","请求未完成，请稍后重试")})}}
  else{show("note","")}
}
node("helpbutton").onclick=function(){var h=node("help"),open=h.style.display==="none";
  h.style.display=open?"block":"none";node("helpbutton").textContent=open?"收起帮助":"使用帮助"};
TelegramWidget.onEvent("chatDataChanged",draw);draw();TelegramWidget.ready();</script>'''


def widget_html(content, actions=None):
    html = _WIDGET.replace("__BASE__", _js(json.loads(state(content, actions))))
    encoded = html.encode("utf-8")
    if len(encoded) > 32768 or len(zlib.compress(encoded, 9)) > 4096:
        raise ValueError("Widget HTML exceeds Telegram's size limit")
    return html


def _static_body(content):
    if getattr(content, 'rich_html', None):
        return content.rich_html
    # Keep the card's own title and paragraph boundaries. Static admin/help
    # cards must not acquire progress headings or an idle cancellation hint.
    source = "".join(_Plain(content).parts).strip()
    title, _, detail = source.partition("\n")
    output = ["<h3>" + escape(title.strip()) + "</h3>"]
    for paragraph in detail.strip().split("\n\n"):
        lines = [escape(line.strip()) for line in paragraph.splitlines() if line.strip()]
        if lines:
            output.append("<p>" + "<br/>".join(lines) + "</p>")
    return ''.join(output)


def _static_rich_text(content, actions):
    output = [_static_body(content)]
    style = '' if getattr(content, 'rich_html', None) else ' style="primary"'
    for row in ui.action_rows(actions):
        buttons = []
        for action in row:
            if action.get("url"):
                buttons.append('<tg-button type="url" url="'
                               + escape(action["url"], quote=True) + '">'
                               + escape(action.get("text", "打开链接")) + "</tg-button>")
            elif action.get("data"):
                buttons.append(f'<tg-button type="callback_data"{style} data="'
                               + escape(action["data"], quote=True) + '">'
                               + escape(action.get("text", "继续")) + "</tg-button>")
        if buttons:
            output.append("<tg-button-row>" + "".join(buttons) + "</tg-button-row>")
    return "".join(output)


def _rich_text(content, actions):
    if getattr(content, "progress", None) is None:
        return _static_rich_text(content, actions)
    value = _base(content)
    p = value["progress"] is not None
    title = escape(value["title"], quote=True)
    output = ["<h3>Banner Bot</h3>", f"<h4>{title}</h4>"]
    if p:
        stage = escape(ui.stage_line(value["progress"], value["status"]))
        output.append(f"<p><b>{stage}</b></p>")
        if value["detail"]:
            output.append("<p>" + escape(value["detail"]) + "</p>")
        for key, label in (("speed", "下载速度"), ("eta", "预计剩余")):
            if value[key]:
                output.append(f"<p>{label}：{escape(value[key])}</p>")
        output.append('<img src="tg://photo?id=progress_bar"/>')
        for action in actions:
            if action.get("data"):
                output.append('<tg-button-row><tg-button type="callback_data" style="danger" data="'
                              + escape(action["data"], quote=True) + '">'
                              + escape(action.get("text", "取消下载")) + "</tg-button></tg-button-row>")
    else:
        detail = value["detail"]
        if detail:
            output.append("<p>" + escape(detail) + "</p>")
        for action in actions:
            if action.get("url"):
                output.append('<tg-button-row><tg-button type="url" url="'
                              + escape(action["url"], quote=True) + '">'
                              + escape(action.get("text", "打开链接")) + "</tg-button></tg-button-row>")
            elif action.get("data"):
                output.append('<tg-button-row><tg-button type="callback_data" style="primary" data="'
                              + escape(action["data"], quote=True) + '">'
                              + escape(action.get("text", "继续")) + "</tg-button></tg-button-row>")
    if p and value["filename"]:
        output.append("<footer>" + escape(value["filename"]) + "</footer>")
    output.append("<details><summary>使用帮助</summary><p>发送 Banner 链接即可开始下载。取消按钮用于停止当前任务。下载完成后会发送压缩包。</p></details>")
    return "".join(output)


def rich_payload(content, actions=None):
    """Return (InputRichMessage, PNG bytes or None); the transport wraps InputFile.

    HTML references the media ID, not attach:// directly. Ordinary transports
    replace the fixed media placeholder with InputFile.attach_uri; inline edits
    must replace it with a confirmed Telegram file_id before sending.
    """
    actions = [dict(x) for x in (actions or ())]
    payload = {"html": _rich_text(content, actions)}
    percent = _base(content)["progress"]
    if percent is None:
        return payload, None
    payload["media"] = [{"id": "progress_bar", "media": {
        "type": "photo", "media": "attach://progress_bar"}}]
    return payload, progress_png(percent)
