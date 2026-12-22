"""Pure helpers for 目标网站 teaching capture; all data stays in the selected local session folder."""
from __future__ import annotations
import os

from html import escape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit
import json
import re

GUID_RE = re.compile(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{6,}(?!\d)")
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[ .()\-]*){8,15}(?!\d)")
SRT_TIME_RE = re.compile(r"(?:(\d{2,}):)?(\d{2}):(\d{2})[,.](\d{3})")


def sanitize_url(url: str) -> str:
    """Keep only scheme/host/path; never retain query, fragment, or obvious record IDs."""
    try:
        parsed = urlsplit(str(url))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "[non-http-url]"
        host = parsed.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        netloc = host + (f":{parsed.port}" if parsed.port else "")
        path = GUID_RE.sub("[ID]", parsed.path)
        path = LONG_DIGITS_RE.sub("[ID]", path)
        return urlunsplit((parsed.scheme.lower(), netloc, path, "", ""))
    except (ValueError, TypeError):
        return "[invalid-url]"


def safe_label(value: object, limit: int = 96) -> str:
    """Best-effort label scrubber. Never pass input values to this function."""
    text = str(value or "").replace("\x00", " ").strip()
    text = GUID_RE.sub("[ID]", text)
    text = EMAIL_RE.sub("[EMAIL]", text)
    text = PHONE_RE.sub("[PHONE]", text)
    text = LONG_DIGITS_RE.sub("[ID]", text)
    return text[:limit]


def is_allowed_target(url: str) -> bool:
    """Allow any http(s) origin by default, or restrict via TEACH_AI_ALLOWED_HOSTS."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        allow = os.environ.get("TEACH_AI_ALLOWED_HOSTS", "").strip()
        if not allow:
            return True
        hosts = {h.strip().lower() for h in allow.split(",") if h.strip()}
        return parsed.hostname.lower() in hosts
    except (ValueError, TypeError):
        return False




def query_schema(url: str) -> dict:
    """Keep safe query parameter schema names/operators; discard filter literals and secret values."""
    try:
        params = parse_qs(urlsplit(str(url)).query, keep_blank_values=False)
    except ValueError:
        params = {}
    field_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_./:-]{0,95}$")
    def field_list(key: str) -> list[str]:
        result = []
        for raw in params.get(key, []):
            for item in raw.split(","):
                field = item.strip()
                if field_re.fullmatch(field) and field not in result:
                    result.append(field)
        return result
    select = field_list("$select")
    expand = []
    for raw in params.get("$expand", []):
        for item in raw.split(","):
            name = item.split("(", 1)[0].strip()
            if field_re.fullmatch(name) and name not in expand:
                expand.append(name)
    orderby = []
    for raw in params.get("$orderby", []):
        for item in raw.split(","):
            parts = item.strip().split()
            if parts and field_re.fullmatch(parts[0]):
                direction = parts[1].lower() if len(parts) > 1 and parts[1].lower() in {"asc", "desc"} else "asc"
                pair = {"field": parts[0], "direction": direction}
                if pair not in orderby:
                    orderby.append(pair)
    filter_fields = []
    filter_re = re.compile(r"([A-Za-z_][A-Za-z0-9_./:-]{0,95})\s+(eq|ne|gt|ge|lt|le|contains|startswith|endswith)\b", re.I)
    for raw in params.get("$filter", []):
        for match in filter_re.finditer(raw):
            item = {"field": match.group(1), "operator": match.group(2).lower()}
            if item not in filter_fields:
                filter_fields.append(item)
    allowed_keys = {"$select", "$expand", "$orderby", "$filter", "$top", "$count", "$skip"}
    option_names = sorted(key for key in params if key in allowed_keys)
    return {"query_options": option_names, "select": select, "expand": expand, "orderby": orderby, "filter_fields": filter_fields}


def network_summary(url: str, method: str, status: int | None, mime_type: str, t_ms: int, duration_ms: float | None, request_id: str) -> dict:
    """Allowlisted, metadata-only network event. No headers, query literals, or bodies."""
    safe_url = sanitize_url(url)
    parsed = urlsplit(safe_url)
    return {
        "kind": "api_request",
        "t_ms": int(t_ms),
        "request_id": safe_label(request_id, 64),
        "method": safe_label(method.upper(), 12),
        "host": parsed.hostname or "",
        "path": parsed.path,
        "query_schema": query_schema(url),
        "status": int(status) if status is not None else None,
        "mime_type": safe_label(mime_type, 64),
        "duration_ms": round(float(duration_ms), 2) if duration_ms is not None else None,
    }


def _srt_ms(stamp: str) -> int:
    match = SRT_TIME_RE.fullmatch(stamp.strip())
    if not match:
        raise ValueError(f"Invalid SRT timestamp: {stamp!r}")
    hours = int(match.group(1) or 0)
    minutes, seconds, millis = map(int, match.groups()[1:])
    if minutes > 59 or seconds > 59:
        raise ValueError(f"Invalid SRT timestamp: {stamp!r}")
    return (((hours * 60 + minutes) * 60) + seconds) * 1000 + millis


def parse_srt(content: str) -> list[dict]:
    """Parse SRT cues without changing their wording; cues stay in a private local file."""
    content = str(content).lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", content.strip()) if content.strip() else []
    cues = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        time_index = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if time_index is None:
            continue
        pair = lines[time_index].split("-->", 1)
        if len(pair) != 2:
            raise ValueError("Malformed SRT cue timing")
        start = _srt_ms(pair[0].strip())
        end_token = pair[1].strip().split()[0]
        end = _srt_ms(end_token)
        if end < start:
            raise ValueError("SRT cue ends before it starts")
        text = "\n".join(lines[time_index + 1:])
        cues.append({"start_ms": start, "end_ms": end, "text": text})
    return cues


def align_srt_to_marker(cues: list[dict], events: list[dict], phrase: str) -> tuple[list[dict], int]:
    """Align a video-relative SRT to capture time using a spoken-and-clicked marker."""
    phrase = str(phrase).strip().casefold()
    if not phrase:
        raise ValueError("Sync phrase is required")
    marker_event = next((e for e in events if e.get("kind") == "sync_marker" and phrase in str(e.get("label", "")).casefold()), None)
    marker_cue = next((c for c in cues if phrase in str(c.get("text", "")).casefold()), None)
    if marker_event is None or marker_cue is None:
        raise ValueError("Could not find the sync phrase in both the event log and SRT")
    offset = int(marker_event["t_ms"]) - int(marker_cue["start_ms"])
    aligned = []
    for cue in cues:
        item = dict(cue)
        item["t_ms"] = int(cue["start_ms"]) + offset
        item["end_t_ms"] = int(cue["end_ms"]) + offset
        item["kind"] = "speech"
        aligned.append(item)
    return aligned, offset


def safe_action_script(include_labels: bool = False) -> str:
    """Passive DOM event instrumentation. It never reads form values or sends page content."""
    labels = "true" if include_labels else "false"
    return r"""(() => {
  if (window.__hermesTeachingCaptureInstalled) return;
  window.__hermesTeachingCaptureInstalled = true;
  const INCLUDE_LABELS = __INCLUDE_LABELS__;
  const send = window.__hermesCapture;
  if (typeof send !== 'function') return;
  const selector = 'button,a,input,select,textarea,[role="button"],[role="link"],[role="menuitem"],[contenteditable="true"]';
  const events = ['pointerdown','pointerup','click','dblclick','input','change','submit','keydown'];
  function record(e) {
    const raw = e.target;
    if (!(raw instanceof Element)) return;
    const el = raw.closest(selector);
    if (!el) return;
    if (e.type === 'keydown' && !['Enter','Tab','Escape'].includes(e.key)) return;
    const r = el.getBoundingClientRect();
    const item = {
      kind: 'ui_action', event: e.type,
      page_time_ms: Math.round(performance.now()),
      page_url: location.origin + location.pathname,
      target: {
        tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '',
        type: el instanceof HTMLInputElement ? el.type : '',
        x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height)
      },
      click_detail: typeof e.detail === 'number' ? e.detail : null,
      pointer_type: typeof e.pointerType === 'string' ? e.pointerType : ''
    };
    if (INCLUDE_LABELS) {
      item.target.name = el.getAttribute('name') || '';
      item.target.data_testid = el.getAttribute('data-testid') || '';
      item.target.aria_label = el.getAttribute('aria-label') || '';
      item.target.title = el.getAttribute('title') || '';
      if (['BUTTON','A'].includes(el.tagName) || el.getAttribute('role') === 'button')
        item.target.visible_label = (el.innerText || '').trim().slice(0, 96);
    }
    try { send(JSON.stringify(item)); } catch (_) {}
  }
  for (const name of events) window.addEventListener(name, record, true);
})();""".replace("__INCLUDE_LABELS__", labels)


def build_timeline_html(events: list[dict], video_path: str | None, session_id: str, video_offset_ms: int = 0) -> str:
    """Generate a self-contained, offline timeline viewer with escaped event text."""
    rows = []
    labels = {
        "session_start": "会话开始", "session_stop": "会话结束", "sync_marker": "同步点",
        "ui_action": "网页操作", "api_request": "API请求", "speech": "讲解字幕",
    }
    action_labels = {
        "pointerdown": "鼠标按下", "pointerup": "鼠标释放", "click": "单击",
        "dblclick": "双击", "input": "输入动作（值不记录）", "change": "字段变更（值不记录）",
        "submit": "表单事件", "keydown": "键盘动作（具体按键不记录）",
    }
    for event in sorted(events, key=lambda e: int(e.get("t_ms", 0))):
        t_ms = int(event.get("t_ms", 0))
        raw_kind = str(event.get("kind", "event"))
        kind = labels.get(raw_kind, raw_kind)
        target = event.get("target") or {}
        if raw_kind == "ui_action":
            action = action_labels.get(str(event.get("event", "")), str(event.get("event", "网页操作")))
            label = action
            detail = f"{target.get('tag','')} role={target.get('role','')} x={target.get('x','?')},y={target.get('y','?')}"
            if target.get("visible_label") or target.get("aria_label"):
                detail += " label=" + str(target.get("visible_label") or target.get("aria_label"))
        elif raw_kind == "api_request":
            label = f"{event.get('method','')} → HTTP {event.get('status','未知')} ({event.get('duration_ms') or '?'} ms)"
            detail = str(event.get("path", ""))
            schema = event.get("query_schema") or {}
            selected = schema.get("select") or []
            filters = schema.get("filter_fields") or []
            if selected:
                detail += " | 读取字段: " + ", ".join(str(x) for x in selected)
            if filters:
                detail += " | 筛选: " + ", ".join(f"{x.get('field')} {x.get('operator')} [值已省略]" for x in filters)
        else:
            label = str(event.get("text") or event.get("label") or event.get("event") or "")
            detail = str(event.get("detail") or event.get("path") or "")
        rows.append(
            f'<tr><td>{t_ms / 1000:.3f}s</td><td>{escape(kind)}</td><td>{escape(label)}</td><td>{escape(detail)}</td>'
            f'<td><button data-ms="{t_ms}" class="seek">跳到此处</button></td></tr>'
        )
    rows_html = "\n".join(rows) or '<tr><td colspan="5">暂无事件</td></tr>'
    if video_path:
        source = Path(video_path).resolve().as_uri()
        player = f'<video id="video" controls preload="metadata" src="{escape(source, quote=True)}"></video>'
    else:
        player = '<p class="notice">尚未关联录屏文件；可先查看事件和字幕时间线。</p>'
    safe_session = escape(str(session_id))
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Teach AI Anything 教学时间线 - {safe_session}</title>
<style>
body{{font:16px system-ui,sans-serif;margin:20px;color:#222}}h1{{font-size:22px}}video{{width:min(100%,1100px);max-height:65vh;background:#111}}table{{border-collapse:collapse;width:100%;margin-top:16px}}th,td{{border:1px solid #ddd;padding:8px;text-align:left;vertical-align:top}}th{{background:#f4f4f4}}button{{padding:6px 10px}}.notice{{color:#8a4b00}}
</style>
<h1>Teach AI Anything 教学时间线</h1><p>会话：{safe_session}；视频对齐偏移：{video_offset_ms / 1000:.3f}s</p>
{player}
<table><thead><tr><th>会话时间</th><th>类型</th><th>讲解/操作</th><th>脱敏详情</th><th>视频</th></tr></thead><tbody>{rows_html}</tbody></table>
<script>
const offset = {int(video_offset_ms)};
for (const b of document.querySelectorAll('.seek')) b.addEventListener('click', () => {{
  const v = document.getElementById('video'); if (v) v.currentTime = Math.max(0, (Number(b.dataset.ms)-offset)/1000);
}});
</script></html>"""
