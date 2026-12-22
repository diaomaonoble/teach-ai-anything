# -*- coding: utf-8 -*-
"""S2 深度 CDP 采集：网页操作（含元素语义与输入值）+ 完整网络（含请求/响应正文）。

设计要点（"集百家之长"）：
- 单条事件流 events.jsonl，UI 线与网络线按 t_ms 交错，t_ms 相对 session_start_epoch_ms
- 元素描述符：CSS 选择器 + role + aria-label + <label> 文本 + 邻近文本 + 所在表格列名（抄 Session Recorder 的 ElementDescriptor 思路）
- 输入值：默认全录（用户明确内部训练用，抓彻底）
- 网络：请求方法/URL/headers/postData + 响应状态/headers/正文（含 base64 二进制标记）
- 只负责采集与落盘；不分析、不改页面、不点页面（合成页测试除外）
"""
from __future__ import annotations

import asyncio, json, queue, threading, time
from pathlib import Path
from urllib.parse import urlparse

import websockets

CDP_HTTP = "http://127.0.0.1:9222"
ALLOWED_WS_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}

# 注入页面的采集脚本：capture 阶段监听，事件即时经 Runtime.addBinding 回传
INJECT_JS = r"""
(() => {
  if (window.__hermesRecInstalled) return 'already';
  window.__hermesRecInstalled = true;
  const B = (payload) => { try { window.__hermesRec(JSON.stringify(payload)); } catch (e) {} };
  const sel = (el) => {
    if (!el || el.nodeType !== 1) return null;
    const parts = []; let cur = el, d = 0;
    while (cur && cur.nodeType === 1 && d < 8) {
      let s = cur.tagName.toLowerCase();
      if (cur.id) { parts.unshift(s + '#' + cur.id); break; }
      const tid = cur.getAttribute && cur.getAttribute('data-testid');
      if (tid) { parts.unshift(s + '[data-testid="' + tid + '"]'); break; }
      const nm = cur.getAttribute && cur.getAttribute('name');
      if (nm) { parts.unshift(s + '[name="' + nm + '"]'); break; }
      const cls = (cur.className || '').toString().trim().split(/\s+/).filter(Boolean).slice(0, 2);
      if (cls.length) s += '.' + cls.join('.');
      const p = cur.parentElement;
      if (p) { const sib = Array.from(p.children).filter(c => c.tagName === cur.tagName);
               if (sib.length > 1) s += ':nth-of-type(' + (sib.indexOf(cur) + 1) + ')'; }
      parts.unshift(s); cur = cur.parentElement; d++;
    }
    return parts.join(' > ');
  };
  const desc = (el) => {
    if (!el || el.nodeType !== 1) return null;
    const o = { tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || null, selector: sel(el) };
    const aria = el.getAttribute('aria-label'); if (aria) o.aria_label = aria.slice(0, 200);
    const ph = el.getAttribute('placeholder'); if (ph) o.placeholder = ph.slice(0, 200);
    const nm = el.getAttribute('name'); if (nm) o.name = nm;
    const id = el.id; if (id) o.id = id;
    if (el.labels && el.labels.length) o.label_text = Array.from(el.labels).map(l => l.textContent.trim()).join(' | ').slice(0, 200);
    const txt = (el.innerText || '').trim(); if (txt) o.text = txt.slice(0, 200);
    const title = el.getAttribute('title'); if (title) o.title = title.slice(0, 200);
    const v = el.value;
    if (v !== undefined && v !== null && (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA'))
      o.value = String(v).slice(0, 1000);
    if (typeof v === 'boolean') o.checked = v;
    const tr = el.closest && el.closest('tr');
    if (tr) {
      o.row = Array.from(tr.children).map(td => (td.innerText || '').trim().slice(0, 80)).slice(0, 12);
      const tbl = tr.closest('table,[role="grid"]');
      if (tbl) o.grid_headers = Array.from(tbl.querySelectorAll('thead th,[role="columnheader"]'))
        .map(h => (h.innerText || '').trim()).filter(Boolean).slice(0, 20);
      const idx = Array.from(tr.parentElement.children).indexOf(tr);
      if (idx >= 0) o.row_index = idx;
    }
    const cell = el.closest && el.closest('td,[role="gridcell"]');
    if (cell) o.cell_text = (cell.innerText || '').trim().slice(0, 120);
    const path = [];
    let a = el;
    while (a && a !== document.body && path.length < 5) {
      const t = (a.innerText || '').trim();
      if (t && t.length < 120) path.push(t);
      a = a.parentElement;
    }
    if (path.length) o.context_path = path;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (r) o.rect = { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) };
    return o;
  };
  const send = (type, e) => B({
    t_wall_ms: Date.now(), type,
    descriptor: desc(e.target),
    key: e.key || undefined, button: e.button, detail: e.detail,
    modifiers: (e.ctrlKey ? ['ctrl'] : []).concat(e.shiftKey ? ['shift'] : []).concat(e.altKey ? ['alt'] : []),
    value: (e.target && e.target.value !== undefined) ? String(e.target.value).slice(0, 1000) : undefined,
    doc: { url: location.href, title: document.title, scroll_x: Math.round(window.scrollX), scroll_y: Math.round(window.scrollY) },
  });
  ['pointerdown', 'pointerup', 'click', 'dblclick', 'contextmenu', 'change', 'submit', 'focusin', 'keydown']
    .forEach(t => window.addEventListener(t, (e) => {
      if (t === 'keydown' && !(e.ctrlKey || e.altKey || e.metaKey)) return;  // 普通按键太吵，只留组合键
      send(t, e);
    }, true));
  window.addEventListener('input', (e) => B({
    t_wall_ms: Date.now(), type: 'input', descriptor: desc(e.target),
    value: (e.target && e.target.value !== undefined) ? String(e.target.value).slice(0, 1000) : undefined,
    doc: { url: location.href, title: document.title },
  }), true);
  return 'installed';
})()
"""


class _Client:
    """一个 CDP 会话；被动采集，不做任何页面操作。"""

    def __init__(self, ws_url, sink, session_start_ms, include_values=True, max_body_bytes=2_000_000,
                 capture_bodies=True, capture_headers=True, test_steps=None):
        self.ws_url = ws_url
        self.sink = sink
        self.session_start_ms = session_start_ms
        self.include_values = include_values
        self.capture_bodies = capture_bodies
        self.capture_headers = capture_headers
        self.max_body_bytes = max_body_bytes
        self.stop_event = threading.Event()
        self.error = None
        self.counts = {}
        self.binding_name = "__hermesRec"
        self.pending_bodies = {}
        self.body_requests = {}
        self.response_mime = {}
        self.response_type = {}
        self.body_fetch_failed = 0
        self.body_fetched = 0
        # 只有合成测试页才由本会话自己派发输入。
        # 实测（Edge 156）：在同一 tab 上另开第二个 flat session 派发 Input 事件，
        # 会让本会话收不到 Network.responseReceived / loadingFinished（请求只有去程没有回程）。
        # 生产里由真人自己点，不需要这条通路。
        self.test_steps = list(test_steps or [])
        self.test_log = []
        self.test_waiters = {}

    def _emit(self, ev):
        ev["t_ms"] = int(ev.get("t_wall_ms", int(time.time() * 1000))) - self.session_start_ms
        self.counts[ev["kind"]] = self.counts.get(ev["kind"], 0) + 1
        self.sink(ev)

    async def run(self):
        try:
            async with websockets.connect(self.ws_url, max_size=256 * 1024 * 1024,
                                          ping_interval=20, ping_timeout=20) as ws:
                self.ws = ws
                self.next_id = 0
                await self._bootstrap()
                if self.test_steps:
                    asyncio.create_task(self._run_test_steps())
                while not self.stop_event.is_set():
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    await self._handle(json.loads(raw))
        except Exception as exc:          # noqa: BLE001 - 采集失败要如实上报，不静默
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit({"kind": "capture_error", "t_wall_ms": int(time.time() * 1000), "error": self.error})

    async def _send(self, method, params=None):
        self.next_id += 1
        await self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params or {}}))
        return self.next_id

    async def _bootstrap(self):
        await self._send("Runtime.enable")
        await self._send("Page.enable")
        await self._send("Runtime.addBinding", {"name": self.binding_name})
        await self._send("Page.addScriptToEvaluateOnNewDocument", {"source": INJECT_JS})
        await self._send("Network.enable", {"maxTotalBufferSize": 256 * 1024 * 1024,
                                            "maxResourceBufferSize": 64 * 1024 * 1024,
                                            "maxPostDataSize": 16 * 1024 * 1024})
        if not self.include_values:
            await self._send("Network.setBypassServiceWorker", {"bypass": False})
        res = await self._send("Runtime.evaluate", {"expression": INJECT_JS, "returnByValue": True})
        self._emit({"kind": "capture_started", "t_wall_ms": int(time.time() * 1000),
                    "inject_request_id": res})

    async def _handle(self, m):
        meth = m.get("method")
        p = m.get("params") or {}
        if meth == "Runtime.bindingCalled" and p.get("name") == self.binding_name:
            try:
                payload = json.loads(p["payload"])
            except (json.JSONDecodeError, TypeError):
                return
            if not self.include_values:
                payload.pop("value", None)
                if payload.get("descriptor"):
                    payload["descriptor"].pop("value", None)
            payload["kind"] = "ui_action"
            payload["epoch_ms"] = payload.get("t_wall_ms")
            self._emit(payload)
        elif m.get("id") and m["id"] in self.test_waiters:
            self.test_waiters.pop(m["id"]).set_result(m)
        elif meth == "Network.requestWillBeSent":
            r = p["request"]
            ev = {"kind": "api_request", "t_wall_ms": int(p.get("wallTime", time.time()) * 1000),
                  "request_id": p["requestId"], "method": r["method"], "url": r["url"],
                  "host": urlparse(r["url"]).netloc, "path": urlparse(r["url"]).path,
                  "query": r["url"][len(urlparse(r["url"]).scheme) + 3:] if "?" in r["url"] else "",
                  "resource_type": p.get("type"), "initiator": (p.get("initiator") or {}).get("type"),
                  "frame_url": p.get("documentURL")}
            if self.capture_headers:
                ev["request_headers"] = r.get("headers", {})
            if r.get("postData"):
                ev["post_data"] = r["postData"][:200_000]
                if r.get("postDataEntries"):
                    ev["post_data_entries_n"] = len(r["postDataEntries"])
            self._emit(ev)
        elif meth == "Network.responseReceived":
            rid = p["requestId"]
            resp = p["response"]
            ev = {"kind": "api_response", "t_wall_ms": int(p.get("wallTime", time.time()) * 1000),
                  "request_id": rid, "status": resp["status"], "status_text": resp.get("statusText"),
                  "mime_type": resp.get("mimeType"), "from_disk_cache": resp.get("fromDiskCache"),
                  "from_service_worker": resp.get("fromServiceWorker"),
                  "encoded_data_length": resp.get("encodedDataLength"), "url": resp["url"],
                  "resource_type": p.get("type")}
            if self.capture_headers:
                ev["response_headers"] = resp.get("headers", {})
            self._emit(ev)
            self.response_mime[rid] = resp.get("mimeType") or ""
            self.response_type[rid] = p.get("type") or ""
        elif meth == "Network.loadingFailed":
            self._emit({"kind": "api_failed", "t_wall_ms": int(time.time() * 1000),
                        "request_id": p["requestId"], "error_text": p.get("errorText"),
                        "canceled": p.get("canceled")})
        elif meth == "Network.loadingFinished":
            rid = p["requestId"]
            self.pending_bodies[rid] = int(p.get("encodedDataLength") or 0)
            if self.capture_bodies:
                mime = self.response_mime.get(rid, "")
                rtype = self.response_type.get(rid, "")
                want = (mime.startswith("application/json") or "json" in mime or "text" in mime
                        or mime.startswith("application/xml") or rtype in ("Fetch", "XHR", "Document"))
                if want and p.get("encodedDataLength", 0) > 0:
                    try:
                        rpc = await self._send("Network.getResponseBody", {"requestId": rid})
                        self.body_requests[rpc] = rid
                    except Exception:            # noqa: BLE001 - 单个 body 取不到不影响整场
                        self.body_fetch_failed += 1
        elif meth == "Runtime.consoleAPICalled":
            args = []
            for a in p.get("args", [])[:8]:
                args.append(a.get("value", a.get("description", a.get("type"))))
            self._emit({"kind": "console", "t_wall_ms": int(time.time() * 1000),
                        "level": p.get("type"), "args": args})
        elif meth == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            self._emit({"kind": "page_error", "t_wall_ms": int(time.time() * 1000),
                        "text": d.get("text"), "url": d.get("url"), "line": d.get("lineNumber")})
        elif meth == "Page.frameNavigated" and not p.get("frame", {}).get("parentId"):
            self._emit({"kind": "navigation", "t_wall_ms": int(time.time() * 1000),
                        "url": p["frame"]["url"], "frame_id": p["frame"]["id"]})
        elif meth == "Page.loadEventFired":
            self._emit({"kind": "page_load", "t_wall_ms": int(time.time() * 1000)})
        elif m.get("id") and m["id"] in self.body_requests:
            rid = self.body_requests.pop(m["id"])
            res = m.get("result") or {}
            if not res:
                self.body_fetch_failed += 1
                self._emit({"kind": "api_body_unavailable", "t_wall_ms": int(time.time() * 1000),
                            "request_id": rid, "reason": (m.get("error") or {}).get("message", "unknown")})
                return
            body = res.get("body", "")
            self.body_fetched += 1
            self._emit({"kind": "api_body", "t_wall_ms": int(time.time() * 1000), "request_id": rid,
                        "body_bytes": len(body), "base64_encoded": bool(res.get("base64Encoded")),
                        "body": body[: self.max_body_bytes],
                        "truncated": len(body) > self.max_body_bytes})

    async def fetch_body(self, request_id):
        return await self._send("Network.getResponseBody", {"requestId": request_id})

    # ---- 合成测试输入（仅 127.0.0.1 / localhost 页面）----

    async def call(self, method, params=None, timeout=10):
        """在同一会话里发命令并等回复（仅测试路径使用）。"""
        fut = asyncio.get_running_loop().create_future()
        rid = self.next_id + 1
        self.test_waiters[rid] = fut
        self.next_id += 1
        await self.ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
        return await asyncio.wait_for(fut, timeout=timeout)

    async def _click_selector(self, selector):
        expr = ("(()=>{const b=document.querySelector(%s);if(!b)return 'NO_ELEMENT';"
                "const r=b.getBoundingClientRect();"
                "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2})})()" % json.dumps(selector))
        res = await self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True})
        v = (res.get("result") or {}).get("result", {}).get("value")
        if v == "NO_ELEMENT":
            self._emit({"kind": "test_input_error", "t_wall_ms": int(time.time() * 1000),
                        "selector": selector, "reason": "NO_ELEMENT"})
            return False
        rect = json.loads(v)
        for typ in ("mousePressed", "mouseReleased"):
            await self.call("Input.dispatchMouseEvent",
                            {"type": typ, "x": rect["x"], "y": rect["y"], "button": "left", "clickCount": 1})
        self.test_log.append({"step": "click", "selector": selector, "rect": rect})
        return True

    async def _run_test_steps(self):
        await asyncio.sleep(1.5)   # 等页面就绪
        for step in self.test_steps:
            try:
                if step[0] == "click":
                    await self._click_selector(step[1])
                elif step[0] == "type":
                    await self.call("Runtime.evaluate",
                                    {"expression": f"document.querySelector({json.dumps(step[1])}).focus()"})
                    await self.call("Input.insertText", {"text": step[2]})
                    self.test_log.append({"step": "type", "selector": step[1], "text_len": len(step[2])})
                elif step[0] == "wait":
                    await asyncio.sleep(step[1])
            except Exception as exc:                      # noqa: BLE001
                self._emit({"kind": "test_input_error", "t_wall_ms": int(time.time() * 1000),
                            "reason": f"{type(exc).__name__}: {exc}"})


class DeepCDPCapture:
    """后台线程里跑 asyncio；主线程只调用 start()/stop()/counts。"""

    def __init__(self, sink, session_start_ms, session_id="live", include_values=True,
                 capture_bodies=True, capture_headers=True, max_body_bytes=2_000_000,
                 test_steps=None):
        self.sink = sink
        self.session_start_ms = session_start_ms
        self.session_id = session_id
        self.include_values = include_values
        self.capture_bodies = capture_bodies
        self.capture_headers = capture_headers
        self.max_body_bytes = max_body_bytes
        self.test_steps = list(test_steps or [])
        self.thread = None
        self.client = None
        self.target_id = None
        self.target_url = None
        self._loop = None

    @staticmethod
    def list_pages(timeout=5):
        import urllib.request
        data = json.load(urllib.request.urlopen(CDP_HTTP + "/json/list", timeout=timeout))
        return [t for t in data if t.get("type") == "page"]

    @staticmethod
    def is_allowed_ws(ws_url):
        return urlparse(ws_url).hostname in {h.strip("[]") for h in ALLOWED_WS_HOSTS}

    def start(self, target_id):
        pages = self.list_pages()
        target = next((t for t in pages if t["id"] == target_id), None)
        if target is None:
            raise RuntimeError(f"target_id 不存在或已关闭: {target_id}")
        ws_url = target["webSocketDebuggerUrl"]
        if not self.is_allowed_ws(ws_url):
            raise RuntimeError(f"拒绝非本机调试端点: {ws_url}")
        self.target_id = target_id
        self.target_url = target["url"]
        self.client = _Client(ws_url, self.sink, self.session_start_ms,
                              include_values=self.include_values,
                              capture_bodies=self.capture_bodies,
                              capture_headers=self.capture_headers,
                              max_body_bytes=self.max_body_bytes,
                              test_steps=self.test_steps)

        def runner():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self.client.run())

        self.thread = threading.Thread(target=runner, name="deep-cdp", daemon=True)
        self.thread.start()
        return self.target_url

    def stop(self, timeout=15):
        if self.client:
            self.client.stop_event.set()
        if self.thread:
            self.thread.join(timeout=timeout)
        return {"error": self.client.error if self.client else None,
                "counts": dict(self.client.counts) if self.client else {}}
