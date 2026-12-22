# -*- coding: utf-8 -*-
"""S4 分析层：把 events.jsonl + transcript.json 合成「AI 学习材料」。

核心产物
- shape_summary(obj)：JSON 压成「键名:类型」形状（抄 Session Recorder 的 L2 思路），用于生成字段字典
- index_api(events)：按 path 归并接口契约（方法/查询字段/请求头名/响应形状）
- attach_speech(events, transcript, window_ms)：把讲解句挂到时间轴（前最近操作、后最近接口）
- build_report_md(...)：report.md —— 给 AI 读的主材料
- build_timeline_html(...)：人看的时间线（视频 + 字幕 + 操作 + 接口）
"""
from __future__ import annotations

import html
import json
from collections import OrderedDict
from pathlib import Path
from evidence_view import event_payload, event_text, iter_refs

PAYLOAD_NOISE = {"__typename", "_links", "_meta", "etag"}


def _type_name(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return f"str({len(v)})" if len(v) > 40 else "str"
    if isinstance(v, list):
        return f"array[{len(v)}]" if v else "array[0]"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def shape_summary(obj, max_depth=3, max_keys=60):
    """把任意 JSON 压成形状字符串：{ code:str, total:float, value:array[2] of { id:str, ... } }"""
    def walk(node, depth):
        if depth > max_depth:
            return "..."
        if isinstance(node, dict):
            keys = list(node.keys())[:max_keys]
            inner = ", ".join(f"{k}: {walk(node[k], depth + 1)}" for k in keys)
            more = ", …" if len(node) > max_keys else ""
            return "{" + inner + more + "}"
        if isinstance(node, list):
            if not node:
                return "array[0]"
            return f"array[{len(node)}] of {walk(node[0], depth + 1)}"
        return _type_name(node)
    return walk(obj, 1)


def parse_json_body(body, base64_encoded=False):
    if base64_encoded:
        return None, "base64_binary"
    try:
        return json.loads(body), None
    except (json.JSONDecodeError, TypeError):
        return None, "not_json"


def collect_data_keys(obj, prefix="", out=None, max_keys=400):
    """有界字段候选（过滤协议元字段噪声）；数组仅观察首个样本，不宣称全量schema。"""
    if out is None:
        out = OrderedDict()
    if len(out) >= max_keys:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if len(out) >= max_keys:
                break
            if k in PAYLOAD_NOISE:
                continue
            path = f"{prefix}.{k}" if prefix else k
            if path not in out:
                out[path] = _type_name(v)
            collect_data_keys(v, path, out, max_keys)
    elif isinstance(obj, list) and obj:
        collect_data_keys(obj[0], prefix + "[]", out, max_keys)
    return out


def _request_identity(event):
    """Never use URL containment or a global request_id as a response join."""
    if event.get('request_key') is not None:
        key = event['request_key']
        return ('key', json.dumps(key, sort_keys=True) if isinstance(key, (dict, list)) else str(key))
    if event.get('kind') == 'api_batch_item':
        return ('batch', str(event.get('parent_request_key')), event.get('index'))
    if event.get('request_id') is None:
        return None
    return ('legacy', event.get('session'), event.get('request_id'), event.get('redirect_hop', 0))


def index_api(events, root=None):
    """Index exact scoped request identities; retain batch subcalls separately.

    The repeatable stream is scanned twice. Only request/endpoint summaries are
    retained; archived bodies and all DOM events are never held in a global list.
    """
    from urllib.parse import urlparse, parse_qs
    api, requests = OrderedDict(), {}
    for raw in events:
        batch = raw.get('kind') == 'api_batch_item'
        if raw.get('kind') != 'api_request' and not (batch and raw.get('direction') == 'request'):
            continue
        e = event_payload(raw, root)
        u = urlparse(e.get('url') or e.get('target') or e.get('path') or '')
        key = f"{e.get('method')} {u.path}"
        rec = api.setdefault(key, {
            'method': e.get('method'), 'path': u.path, 'host': u.netloc,
            'query_fields': [], 'calls': 0, 'batch_calls': 0, 'statuses': {},
            'response_shape': None, 'request_shape': None, 'sample_query_keys': [],
            'resource_types': set(), 'first_t_ms': e.get('t_ms', 0), 'last_t_ms': e.get('t_ms', 0),
            'evidence_refs': [],
        })
        rec['batch_calls' if batch else 'calls'] += 1
        rec['first_t_ms'] = min(rec['first_t_ms'] or 0, e.get('t_ms') or 0)
        rec['last_t_ms'] = max(rec['last_t_ms'] or 0, e.get('t_ms') or 0)
        if e.get('resource_type'):
            rec['resource_types'].add(e['resource_type'])
        for field in parse_qs(u.query, keep_blank_values=True):
            if field not in rec['query_fields']:
                rec['query_fields'].append(field)
        post = event_text(e, 'body' if batch else 'post_data', root)
        if post is not None:
            obj, err = parse_json_body(post)
            rec['request_shape'] = shape_summary(obj) if err is None else f'raw({len(post.encode("utf-8"))}B)'
        rec['sample_query_keys'] = sorted(e.get('request_headers') or e.get('headers') or {})[:12]
        identity = _request_identity(e)
        if identity is not None:
            requests[identity] = key
        for _, ref in iter_refs(e):
            if len(rec['evidence_refs']) < 8 and ref not in rec['evidence_refs']:
                rec['evidence_refs'].append(ref)
    for raw in events:
        kind = raw.get('kind')
        batch_response = kind == 'api_batch_item' and raw.get('direction') == 'response'
        if kind not in ('api_response', 'api_body', 'api_request_body') and not batch_response:
            continue
        e = event_payload(raw, root)
        key = requests.get(_request_identity(e))
        if key is None:
            continue  # Unmatched evidence remains in raw stream/audit, never guessed.
        rec = api[key]
        if kind == 'api_request_body':
            # Async getRequestPostData may finish after the response (or appear
            # before the request in a replay). Join only the full scoped key;
            # this is evidence for an existing call, never another network call.
            post = event_text(e, 'post_data', root)
            if post is not None:
                obj, err = parse_json_body(post)
                rec['request_shape'] = shape_summary(obj) if err is None else f'raw({len(post.encode("utf-8"))}B)'
        if kind == 'api_response' or batch_response:
            status = str(e.get('status'))
            rec['statuses'][status] = rec['statuses'].get(status, 0) + 1
        if kind == 'api_body' or batch_response:
            body = event_text(e, 'body', root)
            if body is not None:
                obj, err = parse_json_body(body, e.get('base64_encoded') and not e.get('body_ref'))
                if rec['response_shape'] is None:
                    rec['response_shape'] = shape_summary(obj) if err is None else err
        for _, ref in iter_refs(e):
            if len(rec['evidence_refs']) < 8 and ref not in rec['evidence_refs']:
                rec['evidence_refs'].append(ref)
    for rec in api.values():
        rec['resource_types'] = sorted(rec['resource_types'])
    return api


def collect_field_candidates(events, root=None):
    """Candidates from checked originals, never a body preview presented as full."""
    resp_keys, grid_headers, labels = OrderedDict(), OrderedDict(), OrderedDict()
    for raw in events:
        kind = raw.get('kind')
        if kind not in ('api_body', 'api_batch_item', 'ui_action'):
            continue
        e = event_payload(raw, root)
        if kind == 'api_body' or (kind == 'api_batch_item' and e.get('direction') == 'response'):
            body = event_text(e, 'body', root)
            obj, err = parse_json_body(body, e.get('base64_encoded') and not e.get('body_ref'))
            if err is None:
                for k, v in collect_data_keys(obj).items():
                    resp_keys.setdefault(k, v)
        if kind == 'ui_action':
            d = e.get('descriptor') or {}
            for h in d.get('grid_headers') or []:
                grid_headers.setdefault(h, d.get('selector'))
            for k in ('label_text', 'aria_label', 'placeholder', 'name'):
                v = d.get(k)
                if v:
                    labels.setdefault(f'{k}={v}', d.get('selector'))
    return {'response_fields': resp_keys, 'grid_headers': grid_headers, 'form_labels': labels}


def hover_intervals(events, root=None):
    """Pair recorded hover evidence, never infer historical hovers from clicks.

    Open starts remain explicitly incomplete and are not extended to session end.
    IDs are scoped to the actual CDP session/frame/world, not globally unique.
    """
    records = OrderedDict()
    selected = (event_payload(e, root) for e in events if e.get('kind') == 'ui_action'
                and e.get('type') in ('hover_start', 'hover_update', 'hover_end'))
    for e in sorted(selected, key=lambda e: e.get("t_ms", 0)):
        if not e.get("hover_id"):
            continue
        key = (e.get("session"), e.get("frame_id"), e.get("execution_context_id"), e["hover_id"])
        r = records.setdefault(key, {})
        r.update(_brief(e))
        r["start_t_ms"] = e.get("start_t_ms", r.get("start_t_ms", e.get("t_ms", 0)))
        if e.get("type") == "hover_end":
            r["end_t_ms"] = e.get("end_t_ms", e.get("t_ms"))
            r["duration_ms"] = e.get("duration_ms", max(0, r["end_t_ms"]-r["start_t_ms"]))
            r["complete"] = True
        else:
            r.setdefault("end_t_ms", None)
            r.setdefault("complete", False)
    return list(records.values())


def attach_speech(events, transcript, before_window_ms=4000, after_window_ms=2500, root=None):
    """把每句讲解与时间轴上最近的操作/接口关联。
    原则：时间相邻 ≠ 因果，只标「邻近」，不写因果断言。"""
    sentences = (transcript or {}).get("sentences") or []
    actions = sorted((_brief(event_payload(e, root)) for e in events if e.get('kind') == 'ui_action'
               and e.get('type') in ('click', 'dblclick', 'change', 'submit', 'input')),
               key=lambda e: e.get('t_ms') or 0)
    reqs = sorted((_brief_req(e) for e in events if e.get('kind') == 'api_request'),key=lambda e:e.get('t_ms') or 0)
    resps = [dict(t_ms=e.get('t_ms'),status=e.get('status'),mime_type=e.get('mime_type'),url=e.get('url'))
             for e in events if e.get('kind') == 'api_response']
    hovers = hover_intervals(events, root)
    out = []
    for s in sentences:
        mid = (s["start_ms"] + s["end_ms"]) // 2
        prev_actions = [a for a in actions if a.get("t_ms", 0) <= mid and mid - a.get("t_ms", 0) <= before_window_ms]
        next_actions = [a for a in actions if a.get("t_ms", 0) > mid and a.get("t_ms", 0) - mid <= after_window_ms]
        nearby_reqs = [r for r in reqs if abs(r.get("t_ms", 0) - mid) <= max(before_window_ms, after_window_ms)]
        nearby_resps = [r for r in resps if abs(r.get("t_ms", 0) - mid) <= max(before_window_ms, after_window_ms)]
        out.append({
            "start_ms": s["start_ms"], "end_ms": s["end_ms"], "text": s["text"],
            "speaker": s.get("speaker"),
            "prev_action": prev_actions[-1] if prev_actions else None,
            "next_action": next_actions[0] if next_actions else None,
            "overlapping_hovers": [h for h in hovers if h.get("complete")
                and h["start_t_ms"] <= s["end_ms"] and h["end_t_ms"] >= s["start_ms"]],
            "nearby_requests": [_brief_req(r) for r in nearby_reqs[:4]],
            "nearby_responses": [{"t_ms": r.get("t_ms"), "status": r.get("status"),
                                  "mime": r.get("mime_type"), "url": (r.get("url") or "")[:120]}
                                 for r in nearby_resps[:4]],
        })
    return out


def _brief(a):
    d = a.get("descriptor") or {}
    return {"t_ms": a.get("t_ms"), "type": a.get("type"), "tag": d.get("tag"),
            "selector": d.get("selector"), "text": d.get("text"), "label": d.get("label_text") or d.get("aria_label"),
            "value": a.get("value") or d.get("value"), "row": d.get("row"), "row_index": d.get("row_index"),
            "grid_headers": d.get("grid_headers"), "column_index": d.get("column_index"),
            "column_header": d.get("column_header"), "hover_id": a.get("hover_id"),
            "tooltip": a.get("tooltip"), "hover_style": a.get("hover_style"),
            "end_reason": a.get("end_reason"), "end_estimated": a.get("end_estimated", False)}


def _brief_req(r):
    return {"t_ms": r.get("t_ms"), "method": r.get("method"), "path": r.get("path"),
            "url": (r.get("url") or "")[:160], "post_data": (r.get("post_data") or "")[:200]}


def build_report_md(session_meta, events, transcript, aligned=None, api=None, fields=None, root=None):
    api = api if api is not None else index_api(events, root)
    fields = fields if fields is not None else collect_field_candidates(events, root)
    aligned = aligned if aligned is not None else attach_speech(events, transcript, root=root)
    m = session_meta or {}
    recorder = str(m.get("recorder_name") or "")
    recorder = recorder if recorder.strip() else "未填写(旧版)"
    L = []
    A = L.append
    A(f"# 业务讲解录制材料：{m.get('title') or '目标网站 业务教学'}")
    A("")
    A(f"- 录制人：{html.escape(recorder).replace(chr(13), ' ').replace(chr(10), ' ')}")
    A(f"- 录制开始（本地时间）：{m.get('started_at_local')}")
    A(f"- 录制时长：{m.get('duration_s')} 秒")
    A(f"- 定位页面：`{m.get('target_url')}`")
    A(f"- 音视频文件：`{m.get('av_file')}`（{'含音频' if m.get('has_audio') else '无音频'}）")
    A(f"- 采集口径：{m.get('capture_note')}")
    A(f"- 采集完整性：{json.dumps(m.get('capture_quality') or {'status': '未审计(旧版)'}, ensure_ascii=False)}")
    A("- 审计原件：[capture_audit.json](capture_audit.json) / [采集完整性.md](采集完整性.md) / [evidence_index.jsonl](evidence_index.jsonl) / [events.jsonl](events.jsonl)")
    A("- 仅在声明范围内已记录：没有ASR不等于没有讲解；未加载不等于全库；服务端SQL不可见；近邻不等于因果。")
    A("- 正文优先读取完整归档并校验 SHA-256/原字节数；预算不足、取回失败或截断须以审计缺口为准，预览不是原件。")
    A(f"- 事件数：{len(events)}；讲解句：{len((transcript or {}).get('sentences') or [])}；接口种类：{len(api)}")
    if m.get('asr_note'):
        A(f"- 转写：{m['asr_note']}")
    A("")
    A("> 阅读顺序建议：先看「二、讲解与操作时间线」，再看「三、接口与数据契约」，"
      "最后用「四、字段字典候选」核对字段含义。时间相邻不等于是因果，"
      "工具只保证**同一毫秒时间轴上的先后与邻近**；业务因果以业务人员的说明为准。")
    A("")

    A("## 一、时间轴锚点")
    A("")
    A("| 锚点 | 毫秒 | 说明 |")
    A("|---|---:|---|")
    A(f"| 会话起点 epoch | {m.get('session_start_epoch_ms')} | 所有 t_ms 的原点 |")
    A(f"| ffmpeg 起录 epoch | {m.get('av_start_epoch_ms')} | 视频时间轴原点，与上一行差值即起始偏移 |")
    A(f"| ffmpeg 停录 epoch | {m.get('av_stop_epoch_ms')} | 用于核对尾帧 |")
    A("")

    A("## 二、讲解与操作时间线")
    A("")
    A("| 时刻 | 业务人员讲解 | 讲解前最近一步操作 | 讲解后紧接的操作 | 同时段悬停（非因果） | 邻近接口 |")
    A("|---:|---|---|---|---|---|")
    for s in aligned:
        t = f"{s['start_ms'] / 1000:.1f}s"
        pa = s.get("prev_action")
        pa_s = "" if not pa else (f"`{pa.get('type')}` {pa.get('tag') or ''} " +
                                 f"「{pa.get('text') or pa.get('label') or ''}」" +
                                 (f" 值=「{pa['value']}」" if pa.get("value") else "") +
                                 (f" 选中行={pa.get('row')}" if pa.get("row") else ""))
        na = s.get("next_action")
        na_s = "" if not na else (f"{na.get('type')} " +
                                  f"「{na.get('text') or na.get('label') or ''}」".replace("「」", ""))
        nr = s.get("nearby_requests") or []
        nr_s = "<br>".join(f"`{r['method']} {r['path']}`" for r in nr[:2])
        hs = "<br>".join(f"悬停「{h.get('label') or h.get('text') or h.get('selector')}」 "
            f"{h['start_t_ms']}–{h['end_t_ms']}ms（{h.get('duration_ms')}ms）"
            + (f" 列={h['column_header']}" if h.get('column_header') else "")
            for h in s.get("overlapping_hovers") or [])
        A(f"| {t} | {s['text']} | {pa_s} | {na_s} | {hs} | {nr_s} |")
    A("")

    recorded_hovers = hover_intervals(events, root)
    A("### 2.1 DOM 悬停教学证据")
    A("")
    A("悬停来自 DOM/CDP，不依赖图像识别。computedStyle 是悬停时的前端样式快照，不是后台接口，"
      "也不是已证明由 :hover 规则引起的前后差值。tooltip 尽力采集；原生浏览器气泡未捕获，"
      "邻近 role=tooltip 未确认归属。行列号是从零开始的 DOM 索引，不是虚拟表格全局业务行号；"
      "rowspan/colspan 不推算。跨进程 iframe/closed shadow DOM 不保证采集。")
    if not recorded_hovers:
        A("本材料没有录到悬停；不能从旧点击、坐标或视频补造历史悬停。")
    for h in recorded_hovers:
        A(f"- 悬停 `{h.get('selector')}`：{h['start_t_ms']}–{h.get('end_t_ms')}ms；"
          f"时长 {h.get('duration_ms', '未知')}ms；完整={h['complete']}；"
          f"结束={h.get('end_reason')}（结束时间估计={h.get('end_estimated', False)}）")
        A(f"  - 语义/表格：{h.get('label') or h.get('text') or ''}；行={h.get('row_index')} "
          f"列={h.get('column_index')} / {h.get('column_header')}；行内容={h.get('row')}")
        if h.get("tooltip"):
            A("  - tooltip：" + json.dumps(h['tooltip'], ensure_ascii=False))
        if h.get("hover_style"):
            A("  - computedStyle：" + json.dumps(h['hover_style'], ensure_ascii=False))
    A("")

    A("## 三、接口与数据契约")
    A("")
    A("调用次数仅计外层网络请求；batch_calls 单独记录批处理子调用，不重复计入网络次数。")
    A(f"外层网络请求：{sum(r['calls'] for r in api.values())}；批处理子调用：{sum(r.get('batch_calls', 0) for r in api.values())}。")
    A("| 接口 | 调用次数 | 状态码 | 查询/表单字段 | 响应形状 |")
    A("|---|---:|---|---|---|")
    for key, r in api.items():
        A(f"| `{key}` | {r['calls']} | {r['statuses'] or '—'} | "
          f"{', '.join(r['query_fields'][:12]) or '—'} | `{(r['response_shape'] or '—')[:180]}` |")
        if r.get('batch_calls'):
            A(f"- `{key}` 批处理子调用：{r['batch_calls']}")
        for ref in r.get('evidence_refs') or []:
            A(f"- 原件 `{ref.get('path')}`；sha256=`{ref.get('sha256')}`；byte_length={ref.get('byte_length')}；compression={ref.get('compression')}；status={ref.get('status')}")
    A("")
    if any(r.get("request_shape") for r in api.values()):
        A("### 请求体形状")
        A("")
        for key, r in api.items():
            if r.get("request_shape"):
                A(f"- `{key}` → `{r['request_shape'][:200]}`")
        A("")

    A("## 四、字段字典候选")
    A("")
    A("### 4.1 响应字段路径（来自本场录到的真实返回）")
    A("")
    A("字段候选是结构样本：每响应最多400条路径，仅首个数组样本；不是全量schema或业务字段定义。完整归档可复核或重新分析。")
    A("| 字段路径 | 类型 |")
    A("|---|---|")
    if len(fields['response_fields']) > 200:
        A("仅展示前200个字段候选，全部候选见 field_dictionary.json；完整原件见 events.jsonl / evidence_index.jsonl。")
    for k, v in list(fields["response_fields"].items())[:200]:
        A(f"| `{k}` | {v} |")
    A("")
    if fields["grid_headers"]:
        A("### 4.2 页面表格列名")
        A("")
        for k in fields["grid_headers"]:
            A(f"- {k}")
        A("")
    if fields["form_labels"]:
        A("### 4.3 表单标签 / 可访问名")
        A("")
        for k in list(fields["form_labels"])[:60]:
            A(f"- {k}")
        A("")

    gaps = {
        "未挂到任何操作的讲解句": sum(1 for s in aligned if not s.get("prev_action") and not s.get("next_action") and not s.get("overlapping_hovers")),
        "缺少结束证据的悬停区间": sum(1 for h in recorded_hovers if not h['complete']),
        "没有邻近接口的讲解句": sum(1 for s in aligned if not s.get("nearby_requests")),
        "取不到正文的响应": sum(1 for e in events if e.get("kind") == "api_body_unavailable"),
        "加载失败的请求": sum(1 for e in events if e.get("kind") == "api_failed"),
    }
    A("## 五、证据空隙（应用来判断可信度）")
    A("")
    for k, v in gaps.items():
        A(f"- {k}：{v}")
    if m.get("limitations"):
        A("")
        A("### 已知边界")
        A("")
        for x in m["limitations"]:
            A(f"- {x}")
    A("")
    return "\n".join(L)


def build_timeline_html(session_meta, events, transcript, aligned=None, av_file=None, root=None, max_events=3000):
    aligned = aligned if aligned is not None else attach_speech(events, transcript, root=root)
    m = session_meta or {}
    recorder = str(m.get("recorder_name") or "")
    recorder = recorder if recorder.strip() else "未填写(旧版)"
    rows, counts = [], OrderedDict()
    groups = {name: {'count': 0, 'samples': []} for name in ('dom','scroll','control','app_state')}
    if max_events < 0:
        raise ValueError('max_events must not be negative')
    for position, raw in enumerate(events):
        k = raw.get('kind') or 'unknown'
        counts[k] = counts.get(k, 0) + 1
        family = ('app_state' if k.startswith('app_state') else
                  'dom' if k.startswith('dom_') else
                  'scroll' if 'scroll' in k or raw.get('type') == 'scroll' else
                  'control' if 'control' in k or k in ('capture_scope','capture_gap','capture_error','marker') else None)
        if family:
            groups[family]['count'] += 1
            if len(groups[family]['samples']) < 5:
                summary = {name: raw.get(name) for name in ('kind','type','t_ms','session','frame_id','document_id','seq','node_id','code','reason') if raw.get(name) is not None}
                summary['references'] = {name: ref for name, ref in iter_refs(raw)}
                groups[family]['samples'].append(html.escape(json.dumps(summary,ensure_ascii=False)))
        if position >= max_events:
            continue
        e = event_payload(raw, root) if k == 'ui_action' else raw
        k = e.get("kind")
        if k == "ui_action":
            d = e.get("descriptor") or {}
            label = e.get("type", "")
            detail = (f"{d.get('tag', '')} {d.get('selector') or ''} " +
                      f"「{d.get('text') or d.get('label_text') or d.get('aria_label') or ''}」" +
                      (f" 值=「{e.get('value')}」" if e.get("value") else ""))
            if label.startswith("hover_"):
                label = {"hover_start":"悬停开始", "hover_update":"悬停补充", "hover_end":"悬停结束"}.get(label, label)
                detail += " " + json.dumps({key: e.get(key) for key in
                    ("hover_id", "start_t_ms", "end_t_ms", "duration_ms", "end_reason", "end_estimated",
                     "frame_id", "tooltip", "hover_style")}, ensure_ascii=False)
                detail += " " + json.dumps({key:d.get(key) for key in
                    ("row", "row_index", "column_index", "column_header", "grid_headers")}, ensure_ascii=False)
        elif k == "api_request":
            label = f"{e.get('method')} {e.get('path')}"
            detail = (e.get("url") or "")[:200]
        elif k == "api_response":
            label = f"← {e.get('status')} {e.get('mime_type')}"
            detail = (e.get("url") or "")[:200]
        elif k == "api_body":
            label = '正文归档' if e.get('body_ref') else '正文（内联/旧版）'
            detail = ('短预览（不是原件）：' if e.get('body_preview') else '') + (e.get("body") or "")[:300]
        elif k == "navigation":
            label, detail = "导航", e.get("url", "")
        else:
            label, detail = k, json.dumps({kk: vv for kk, vv in e.items() if kk not in ("kind", "t_ms", "body", "payload")},
                                          ensure_ascii=False)[:200]
        references = ' '.join(f"{name}: {json.dumps(ref, ensure_ascii=False)}" for name, ref in iter_refs(raw))
        detail = str(detail)[:1500] + (' 原件/校验：' + references if references else '')
        rows.append(f"<tr><td>{e.get('t_ms', 0) / 1000:.3f}s</td><td>{html.escape(k or '')}</td>"
                    f"<td>{html.escape(str(label))}</td><td><code>{html.escape(str(detail))}</code></td></tr>")
    speech_rows = "".join(
        f"<tr><td>{s['start_ms'] / 1000:.1f}s</td><td>讲解</td><td>{html.escape(s['text'])}</td>"
        f"<td><code>{html.escape(json.dumps({'prev': (s.get('prev_action') or {}).get('text'), '悬停': s.get('overlapping_hovers') or [], 'req': [r['path'] for r in s.get('nearby_requests') or []]}, ensure_ascii=False))}</code></td></tr>"
        for s in aligned)
    av = ""
    if av_file:
        av = (f'<video controls preload="metadata" src="{html.escape(str(av_file))}"></video>')
    quality = html.escape(json.dumps(m.get('capture_quality') or {'status':'未审计(旧版)'},ensure_ascii=False))
    shown = min(sum(counts.values()), max_events)
    notice = (f'仅展示前{shown}条（按落盘顺序）；全部见 events.jsonl / evidence_index.jsonl。'
              if sum(counts.values()) > max_events else '展示本次原始事件摘要；原件见 events.jsonl / evidence_index.jsonl。')
    categories = ''.join(f'<li>{html.escape(str(k))}：{v}</li>' for k,v in counts.items())
    group_links = ' · '.join(f'<a href="#evidence-{name}">{name}</a>' for name in groups)
    group_sections = ''.join(f'<section id="evidence-{name}"><h3>{name}：{group["count"]} 条</h3>'
        + ('<p>本流未观察到此类事件；不是该通道完整性通过。</p>' if not group['count'] else
           '<p>仅展示前5条摘要，全部见 events.jsonl / evidence_index.jsonl。</p>')
        + ''.join(f'<p><code>{sample}</code></p>' for sample in group['samples']) + '</section>'
        for name,group in groups.items())
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>录制时间线 · {html.escape(str(m.get('title') or '目标网站 教学'))}</title>
<style>
body{{font-family:system-ui,'Microsoft YaHei',sans-serif;margin:16px;background:#111;color:#eee}}
h1{{font-size:18px}} h2{{font-size:15px;margin-top:20px;color:#ff8a80}}
table{{border-collapse:collapse;width:100%;font-size:12px}}
th,td{{border:1px solid #333;padding:4px 6px;vertical-align:top;text-align:left}}
th{{background:#1d1d1d;position:sticky;top:0}} code{{color:#9fd3ff;word-break:break-all}}
video{{width:100%;max-width:960px;background:#000}}
.meta{{font-size:12px;color:#aaa}}
</style></head><body>
<h1>{html.escape(str(m.get('title') or '目标网站 业务教学录制'))}</h1>
<p class="meta">录制人：{html.escape(recorder)} · 开始 {html.escape(str(m.get('started_at_local')))} · 时长 {m.get('duration_s')}s ·
页面 {html.escape(str(m.get('target_url')))} · 事件 {len(events)} · 讲解 {len(aligned)} 句</p>
{av}
<h2>采集完整性（不是全库完整性）</h2>
<p>{quality}</p><p>仅在声明范围内已记录；没有ASR不等于没有讲解；未加载不等于全库；SQL不可见；近邻不等于因果。</p>
<p><a href="capture_audit.json">capture_audit.json</a> · <a href="采集完整性.md">采集完整性.md</a> ·
<a href="evidence_index.jsonl">evidence_index.jsonl</a> · <a href="events.jsonl">events.jsonl</a></p>
<h2>证据分类摘要入口：DOM / scroll / control / app_state</h2>
<p>{group_links}</p>{group_sections}
<p>分类计数来自完整落盘流；各类原件引用路径、sha256、byte_length、压缩方式见 evidence_index.jsonl，不将未采集项标为成功。</p><ul>{categories}</ul>
<p class="meta">DOM/CDP 悬停不依赖图像识别；computedStyle 是前端快照，不是后台接口或已证明的 :hover 样式差值。
tooltip/iframe/open shadow DOM 尽力采集，原生气泡与跨进程 iframe/closed shadow 不保证；时间重叠不等于讲解指向或业务因果。</p>
<h2>讲解（业务人员口述，句级时间戳）</h2>
<table><tr><th>时刻</th><th>类型</th><th>内容</th><th>邻近证据</th></tr>{speech_rows}</table>
<h2>原始事件流（操作 + 网络 + 控制台）</h2>
<p>{notice}</p>
<table><tr><th>时刻</th><th>类型</th><th>摘要</th><th>明细</th></tr>{''.join(rows)}</table>
</body></html>"""
