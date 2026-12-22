# -*- coding: utf-8 -*-
"""专用录制浏览器 + 浏览器级自动附着采集（用户设想的实现）。

与 v2 的 v1 采集器不同：这里连的是**本工具自己拉起的浏览器**，
用 Target.setAutoAttach 做浏览器级自动附着，因此：
- 不需要人工点选「要录哪个页面」
- 同标签页内跳转、另开标签页、弹窗新页都自动纳入
- 新页面天然是干净的（不存在「被多会话反复附着的旧页收不到响应」问题）

隐私口径：这是内部训练用的专用浏览器，默认全保真（输入值、请求/响应头与正文）。
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import websockets

def _browser_candidates():
    """列出浏览器可执行文件的候选位置。

    为什么不能只写死 5 条固定路径：同事电脑上 Chrome 可能装在
    %LOCALAPPDATA%（用户级安装，本机就是这种）、Program Files、
    或者干脆用的是 Edge/Brave/360/QQ 浏览器；也有人用便携版解压在任意目录。
    只认开发机那几条路径 → 同事机器一律报"未找到浏览器"。
    """
    la = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")

    cands = []
    # (安装根目录, 子路径) —— 先 Chromium 系，再国产/其他内核
    products = [
        (r"Google\Chrome", "chrome.exe"),
        (r"Google\Chrome Beta", "chrome.exe"),
        (r"Google\Chrome Dev", "chrome.exe"),
        (r"Google\Chrome SxS", "chrome.exe"),          # Canary
        (r"Chromium", "chrome.exe"),
        (r"Microsoft\Edge", "msedge.exe"),
        (r"BraveSoftware\Brave-Browser", "brave.exe"),
        (r"Vivaldi", "vivaldi.exe"),
        (r"360Chrome\Chrome", "360chrome.exe"),
        (r"Tencent\QQBrowser", "QQBrowser.exe"),
        (r"Tencent\QQBrowser9", "QQBrowser.exe"),
    ]
    for root in (la, pf, pf86):
        if not root:
            continue
        for sub, exe in products:
            cands.append(Path(root) / sub / "Application" / exe)
    # WinGet 安装的 Chrome（目录带哈希，需通配）
    if la:
        wp = Path(la) / "Microsoft" / "WinGet" / "Packages"
        if wp.is_dir():
            cands += sorted(wp.glob("Google.Chrome*/**/chrome.exe"), reverse=True)
    # 与本程序放在一起的便携版（放在同目录或其下的 browser\ 里）
    # 用 paths.app_dir()：冻结成 EXE 后 __file__ 指向 _internal\，会找错地方。
    try:
        from paths import app_dir as _app_dir
        here = _app_dir()
    except Exception:                                     # noqa: BLE001
        here = Path(__file__).resolve().parent
    for exe in ("chrome.exe", "msedge.exe", "brave.exe"):
        cands += [here / exe, here / "browser" / exe]
    return [str(c) for c in cands]


def find_browser():
    """返回可用的浏览器可执行文件路径；找不到时给出人能照着做的建议。"""
    for c in _browser_candidates():
        if Path(c).exists():
            return c
    raise RuntimeError(
        "没找到可用的浏览器（录制需要它来打开要演示的网页）。\n"
        "请任选一种办法：\n"
        "  1) 安装 Google Chrome 或 Microsoft Edge（推荐 Chrome）；\n"
        "  2) 若已装但装在非常规位置，把 chrome.exe 复制到本工具同一个文件夹里；\n"
        "  3) 用便携版浏览器时，把 chrome.exe 放到本工具目录下的 browser\\ 子目录。\n"
        "注：浏览器只需已安装即可，本工具会用独立身份启动它，不影响你日常的浏览器。"
    )


def pick_free_port(preferred=9333, span=12):
    """挑一个本机可用的端口，避免同事电脑上端口被占导致录制直接失败。

    ⚠️ 刻意**不设** SO_REUSEADDR：Windows 的 SO_REUSEADDR 语义与 Linux 不同——
    只要占用方也设了这个选项，第二个套接字仍能绑上同一个端口，于是"探测是否空闲"
    会得出错的结论，把正在被占用的端口交给 Chrome，录制照样失败。
    不设时走 Windows 默认的独占绑定，才能真正探出占用情况（实测：占用方设了
    SO_REUSEADDR 时，带该选项的探测会误判为可用）。

    也不用 bind(("",0)) 让系统随机分配：调试端口固定且靠前更容易过防火墙，
    且端口可预测便于排查；这里按 preferred 起逐个试，都不可用才让系统分配。
    """
    for port in range(preferred, preferred + span):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RecordBrowser:
    """拉起一个专用浏览器（独立 profile），用于录制教学演示。"""

    def __init__(self, profile_dir, start_url="about:blank", port=None, browser_path=None, log=print):
        self.profile_dir = Path(profile_dir)
        self.start_url = start_url
        # port=None → 自动挑可用端口；显式传入则尊重调用方（测试用固定端口）
        self.port = pick_free_port(port) if port is None else port
        self.browser_path = browser_path or find_browser()
        self.proc = None
        self.log = log

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.port}"

    def launch(self, timeout=40):
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = [self.browser_path, f"--remote-debugging-port={self.port}",
               f"--user-data-dir={self.profile_dir}",
               "--no-first-run", "--no-default-browser-check",
               "--disable-sync",
               "--disable-features=Translate,OptimizationHints",
               "--new-window", self.start_url]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        end = time.time() + timeout
        while time.time() < end:
            try:
                v = self.version()
                self.log(f"[browser] 已就绪 {v.get('Browser')} 端口 {self.port}")
                return v
            except Exception:
                time.sleep(0.5)
        raise RuntimeError(f"专用浏览器未在 {timeout}s 内就绪（端口 {self.port} 可能被占用）")

    def version(self, timeout=5):
        return json.load(urllib.request.urlopen(self.endpoint + "/json/version", timeout=timeout))

    def list_pages(self, timeout=5):
        data = json.load(urllib.request.urlopen(self.endpoint + "/json/list", timeout=timeout))
        return [t for t in data if t.get("type") == "page"]

    def is_running(self):
        try:
            self.version()
            return True
        except Exception:
            return False

    def close(self):
        """只关我们自己拉起的实例（按 PID 杀进程树）。"""
        if self.proc is None:
            return
        subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                       capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.proc = None
        self.log("[browser] 已关闭专用浏览器")


# Inline resource: frozen/source builds need no additional JavaScript asset.
# 350ms qualifies a dwell; a 90ms leave grace absorbs nested-element jitter.
INJECT_JS = r"""
(() => {
  if (window.__hermesRecInstalled) return 'already';
  window.__hermesRecInstalled = true;
  const includeValues = true; // replaced per capture before injection
  const controller = new AbortController();
  const listen = (target, type, callback) => target.addEventListener(type, callback,
    {capture:true, passive:true, signal:controller.signal});
  const B = (payload) => { try { window.__hermesRec(JSON.stringify(payload)); } catch (e) {} };
  const wall = () => Math.round(performance.timeOrigin + performance.now());
  const doc = () => ({url:location.href, title:document.title,
    scroll_x:Math.round(scrollX), scroll_y:Math.round(scrollY), is_top:window === window.top});
  const secretSeen = new WeakSet();
  const valueControl = (el) => !!(el && el.matches && el.matches('input,textarea,select,option,[contenteditable]:not([contenteditable="false"]),[role="textbox"],[role="searchbox"],[role="combobox"],[role="listbox"],[role="option"],[role="checkbox"],[role="radio"],[role="slider"],[role="spinbutton"]'));
  const sensitive = (el) => {
    try {
      if (window.__hermesDeepIsSensitive && window.__hermesDeepIsSensitive(el)) return true;
      let n = el, budget = 128;
      while (n && budget-- > 0) {
        if (n.nodeType === 1) {
          if (secretSeen.has(n)) return true;
          const auth = /password|passwd|passcode|one[-_]?time[-_]?code|(?:access|refresh|id)[_-]?token|api[_-]?key|client[_-]?secret|authorization|auth[_-]?token|验证码|口令|密钥/i;
          if (n.type === 'password' || auth.test([n.id,n.getAttribute('name'),n.getAttribute('autocomplete')].join(' '))) {
            secretSeen.add(n); return true;
          }
        }
        n = n.parentElement || (n.getRootNode && n.getRootNode().host);
      }
      return !!n; // Unknown ancestry must not release a control value.
    } catch (e) { return true; }
  };
  const valueOf = (el) => includeValues && el && !sensitive(el) && el.value !== undefined ? String(el.value) : undefined;
  // One policy for target text, ancestor rows and tooltip previews. Business
  // values remain available in full mode; known authentication nodes stay tainted.
  const text = (el, limit=200) => {
    if (!el || sensitive(el)) return '';
    const chunks = [], stack = [el]; let length = 0, budget = 4096;
    while (stack.length && length < limit && budget-- > 0) {
      const n = stack.pop();
      if (n.nodeType === 3) { const v=n.textContent || ''; chunks.push(v); length+=v.length; continue; }
      if (n.nodeType !== 1 || sensitive(n) || n.matches('script,style') || (!includeValues && valueControl(n))) continue;
      for (let i=n.childNodes.length-1;i>=0;i--) stack.push(n.childNodes[i]);
    }
    return chunks.join(' ').replace(/\s+/g,' ').trim().slice(0,limit);
  };
  const localSel = (el) => {
    const parts = []; let cur = el, d = 0;
    while (cur && cur.nodeType === 1 && d++ < 8) {
      let s = cur.tagName.toLowerCase();
      if (cur.id) { parts.unshift(s + '#' + CSS.escape(cur.id)); break; }
      const tid = cur.getAttribute('data-testid');
      if (tid) { parts.unshift(s + '[data-testid=' + JSON.stringify(tid) + ']'); break; }
      const nm = cur.getAttribute('name');
      if (nm) { parts.unshift(s + '[name=' + JSON.stringify(nm) + ']'); break; }
      const p = cur.parentElement;
      if (p) { const sib = Array.from(p.children).filter(c => c.tagName === cur.tagName);
               if (sib.length > 1) s += ':nth-of-type(' + (sib.indexOf(cur) + 1) + ')'; }
      parts.unshift(s); cur = p;
    }
    return parts.join(' > ');
  };
  const sel = (el) => {
    if (!el || el.nodeType !== 1) return null;
    const path = [localSel(el)]; let root = el.getRootNode();
    while (root.host && path.length < 8) { path.unshift(localSel(root.host)); root = root.host.getRootNode(); }
    return path.join(' >>> '); // explicit open-shadow boundary, not ordinary CSS
  };
  const desc = (el) => {
    if (!el || el.nodeType !== 1) return null;
    const o = {tag:el.tagName.toLowerCase(), role:el.getAttribute('role') || null, selector:sel(el),
      preview_limits:{text:200, attributes:200, row_cells:12, cell_text:80, grid_headers:20}};
    if (window.__hermesDeepDescribe) {
      try { const deep = window.__hermesDeepDescribe(el); if(deep) {
        o.node_id=deep.node_id; o.document_id=deep.document_id;
      }} catch(e) {}
    }
    for (const [attr,key] of [['aria-label','aria_label'],['placeholder','placeholder'],['name','name'],['id','id'],['title','title']]) {
      if (!['name','id'].includes(attr) && (sensitive(el) || (!includeValues && valueControl(el)))) continue;
      const v = el.getAttribute(attr); if (v) o[key] = v.slice(0,200);
    }
    const href = el.getAttribute('href'); if (href) o.href = String(href).slice(0,300);
    if (el.labels && el.labels.length) o.label_text = Array.from(el.labels).map(l => text(l)).join(' | ').slice(0,200);
    const txt = text(el); if (txt) o.text = txt;
    const v = valueOf(el); if (v !== undefined) o.value = v;
    const tr = el.closest('tr,[role="row"]');
    if (tr) {
      const cells = Array.from(tr.children).filter(c => c.matches('td,th,[role="gridcell"],[role="cell"],[role="columnheader"],[role="rowheader"]'));
      o.row = cells.slice(0,12).map(td => text(td,80));
      const tbl = tr.closest('table,[role="grid"],[role="table"]');
      if (tbl) o.grid_headers = Array.from(tbl.querySelectorAll('thead th,[role="columnheader"]')).slice(0,20).map(h => text(h));
      const rows = Array.from(tr.parentElement.children).filter(c => c.matches('tr,[role="row"]'));
      o.row_index = rows.indexOf(tr);
      const cell = el.closest('td,th,[role="gridcell"],[role="cell"],[role="columnheader"],[role="rowheader"]');
      if (cell) {
        o.column_index = cells.indexOf(cell);
        if (o.grid_headers) o.column_header = o.grid_headers[o.column_index] || null;
        o.table_index_note = 'zero-based DOM sibling indices; rowspan/colspan and virtual absolute row not inferred';
      }
    }
    const r = el.getBoundingClientRect();
    o.rect = {x:Math.round(r.x), y:Math.round(r.y), w:Math.round(r.width), h:Math.round(r.height)};
    return o;
  };
  const send = (type, e) => B({
    t_wall_ms:wall(), type, descriptor:desc(e.composedPath()[0]),
    key:e.key || undefined, button:e.button, detail:e.detail,
    modifiers:(e.ctrlKey ? ['ctrl'] : []).concat(e.shiftKey ? ['shift'] : []).concat(e.altKey ? ['alt'] : []),
    value:valueOf(e.composedPath()[0]), doc:doc(),
  });
  ['pointerdown','pointerup','click','dblclick','contextmenu','change','submit','focusin','keydown','input']
    .forEach(t => listen(window, t, (e) => {
      if (t === 'keydown' && !(e.ctrlKey || e.altKey || e.metaKey)) return;
      send(t,e);
    }));

  // No mousemove listener and no per-pixel logging. One qualified interval,
  // at most one delayed tooltip/style update, then an end event.
  const semantic = 'button,a[href],input,select,textarea,label,[contenteditable],summary,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="combobox"],[role="slider"]';
  const cellOrLabel = 'td,th,[role="gridcell"],[role="cell"],[role="columnheader"],[role="rowheader"],[aria-label],[title],[data-testid]';
  const normalize = (el) => {
    if (!el || el.nodeType !== 1) return null;
    return el.closest(semantic) || el.closest(cellOrLabel) ||
      el.closest('p,h1,h2,h3,h4,li,dt,dd,legend') ||
      (el.matches('span,strong,em') && text(el) ? el : null) ||
      (el.matches('div') && Array.from(el.childNodes).some(n => n.nodeType === 3 && n.textContent.trim()) && text(el) ? el : null);
  };
  const visible = (el) => {
    if (!el) return false;
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) > 0 && r.width > 0 && r.height > 0;
  };
  const tooltip = (el) => {
    if (sensitive(el) || (!includeValues && valueControl(el)))
      return {title_attribute:null,visible:[],native_popup_captured:false,privacy_omitted:true};
    const root = el.getRootNode(), tips = [], ids = (el.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean).slice(0,8);
    for (const id of ids) { const t = root.getElementById ? root.getElementById(id) : null;
      if (visible(t)) tips.push({source:'aria-describedby', text:text(t,300)}); }
    // Unlinked visible role=tooltip only when spatially near the hovered target.
    const r = el.getBoundingClientRect();
    for (const t of Array.from(root.querySelectorAll('[role="tooltip"]')).slice(0,30)) {
      if (!visible(t) || ids.includes(t.id)) continue;
      const b = t.getBoundingClientRect();
      if (Math.max(b.left-r.right,r.left-b.right,0) <= 100 && Math.max(b.top-r.bottom,r.top-b.bottom,0) <= 100)
        tips.push({source:'nearby-role-tooltip-unconfirmed', text:text(t,300)});
    }
    return {title_attribute:el.getAttribute('title') || null, visible:tips.slice(0,3), native_popup_captured:false};
  };
  const style = (el) => {
    const s = getComputedStyle(el), properties = {};
    for (const k of ['cursor','color','backgroundColor','fontWeight','textDecorationLine','outlineStyle','borderColor','opacity']) properties[k] = s[k];
    return {source:'getComputedStyle while hovered; not a before/after CSS delta', hovered:el.matches(':hover'), properties};
  };
  let active = null, dwellTimer = null, leaveTimer = null, updateTimer = null, seq = 0;
  const snapshot = (a) => { a.descriptor=desc(a.el); a.tooltip=tooltip(a.el); a.hover_style=style(a.el); };
  const emit = (type,a,reason) => {
    const at = type === 'hover_end' && a.leave ? a.leave : {wall:wall(), mono:performance.now()};
    B({type, hover_id:a.id, t_wall_ms:type === 'hover_start' ? a.start_wall_ms : at.wall,
      start_wall_ms:a.start_wall_ms, end_wall_ms:type === 'hover_end' ? at.wall : undefined,
      duration_ms:Math.max(0,Math.round(at.mono-a.start_mono)),
      descriptor:a.descriptor, tooltip:a.tooltip, hover_style:a.hover_style,
      end_reason:reason, doc:doc(), dwell_threshold_ms:350, leave_grace_ms:90});
  };
  const finish = (reason) => {
    clearTimeout(dwellTimer); clearTimeout(leaveTimer); clearTimeout(updateTimer);
    if (active && active.sent) emit('hover_end',active,reason);
    active = null;
  };
  const qualify = (a) => {
    const el = a.el;
    dwellTimer = setTimeout(() => {
      if (active !== a || a.leave || !el.isConnected || !el.matches(':hover')) return;
      snapshot(a); a.sent=true; emit('hover_start',a);
      updateTimer = setTimeout(() => {
        if (active !== a || a.leave || !el.isConnected || !el.matches(':hover')) return;
        const before = JSON.stringify([a.tooltip,a.hover_style]); snapshot(a);
        if (before !== JSON.stringify([a.tooltip,a.hover_style])) emit('hover_update',a);
      },750);
    },Math.max(0,350-(performance.now()-a.start_mono)));
  };
  const enter = (el) => {
    clearTimeout(leaveTimer);
    if (active && active.el === el) {
      if (active.leave) { active.leave=null; if (!active.sent) qualify(active); }
      return;
    }
    finish(el ? 'target_change' : 'pointer_leave');
    if (!el) return;
    const a = active = {el, id:wall()+'-'+(++seq), start_wall_ms:wall(), start_mono:performance.now(), sent:false};
    qualify(a);
  };
  listen(window,'pointerover',e => { if (e.pointerType !== 'touch') enter(normalize(e.composedPath()[0])); });
  listen(window,'pointerout',e => {
    if (!active || e.pointerType === 'touch') return;
    const next = normalize(e.relatedTarget);
    if (next === active.el) return;
    clearTimeout(leaveTimer);
    clearTimeout(dwellTimer); clearTimeout(updateTimer);
    // Delay emission for jitter, not the reported end of actual residence.
    active.leave = {wall:wall(), mono:performance.now()};
    leaveTimer = setTimeout(() => finish('pointer_leave'),90);
  });
  listen(window,'blur',() => finish('window_blur'));
  listen(document,'visibilitychange',() => {if (document.hidden) finish('document_hidden');});
  listen(window,'pagehide',() => finish('pagehide'));
  window.__hermesRecStop = (reason='recorder_stop') => { finish(reason); controller.abort(); window.__hermesRecInstalled=false; return 'stopped'; };
  return 'installed';
})()
"""


class BrowserWideCapture:
    """浏览器级自动附着：所有标签页（含新开的）都自动纳入同一时间轴。"""

    def __init__(self, endpoint, sink, session_start_ms, include_values=True, capture_bodies=True,
                 capture_headers=True, max_body_bytes=2_000_000, port=9333):
        self.endpoint = endpoint.rstrip("/")
        self.sink = sink
        self.session_start_ms = session_start_ms
        self.include_values = include_values
        self.capture_bodies = capture_bodies
        self.capture_headers = capture_headers
        self.max_body_bytes = max_body_bytes
        self.port = port
        self.thread = None
        self.stop_event = threading.Event()
        self.error = None
        self.counts = {}
        self.tabs = {}                 # session_id -> {target_id, url}
        self.pending_bodies = {}       # cdp_id -> (session_id, request_id)
        self.response_meta = {}        # (session_id, request_id) -> {mime, type}
        self.body_ok = 0
        self.body_fail = 0
        self.current_target = None     # 最近活跃标签页（用于录屏范围提示）
        self.page_urls = []
        self.contexts = {}             # (session_id, execution_context_id) -> frame_id
        self.active_hovers = {}        # (session_id, context_id, hover_id) -> last payload
        self.inject_js = INJECT_JS.replace("const includeValues = true;",
                                          f"const includeValues = {str(bool(include_values)).lower()};")

    # ---- 对外 ----
    def start(self):
        self.thread = threading.Thread(target=self._run, name="browser-wide-cdp", daemon=True)
        self.thread.start()
        return {"endpoint": self.endpoint}

    def stop(self, timeout=15):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=timeout)
        return {"error": self.error, "counts": dict(self.counts), "tabs": dict(self.tabs),
                "body_fetched": self.body_ok, "body_failed": self.body_fail}

    @property
    def live_counts(self):
        return dict(self.counts)

    # ---- 内部 ----
    def _emit(self, ev):
        """统一时间轴：一律用本机墙钟换算 t_ms。

        ⚠️ 踩过的坑：CDP 事件里的 `timestamp`（如 Page.loadEventFired、
        Runtime.consoleAPICalled、Network.loadingFailed）是**单调时钟秒**，
        起点是浏览器进程启动时刻，不是 Unix epoch，也不是本次会话起点。
        直接拿来当墙钟用会算出离谱的负时间——实测一场 114 秒的录制里，
        22 条 console 与 1 条 page_load 的 t_ms 变成 -18 秒甚至 -1.79e12，
        在报告里排在 0 秒之前，等于把时间轴搞脏。
        事件到达时刻与实际发生时刻相差仅毫秒级，所以统一取"到达时的墙钟"。
        """
        ev["t_ms"] = int(ev.get("t_wall_ms") or int(time.time() * 1000)) - self.session_start_ms
        self.counts[ev["kind"]] = self.counts.get(ev["kind"], 0) + 1
        self.sink(ev)

    def _run(self):
        # asyncio.run在结束时取消/回收剩余任务并关闭本线程事件循环，防长录制反复开关泄漏。
        try:
            asyncio.run(self._main())
        except Exception as exc:                     # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            self._emit({"kind": "capture_error", "t_wall_ms": int(time.time() * 1000), "error": self.error})

    async def _main(self):
        ver = json.load(urllib.request.urlopen(self.endpoint + "/json/version", timeout=5))
        ws_url = ver["webSocketDebuggerUrl"]
        host = urlparse(ws_url).hostname
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError(f"拒绝非本机调试端点：{ws_url}")
        async with websockets.connect(ws_url, max_size=256 * 1024 * 1024,
                                      ping_interval=20, ping_timeout=20) as ws:
            self.ws = ws
            self.next_id = 0
            self.replies = {}
            await self._send("Target.setDiscoverTargets", {"discover": True}, wait=False)
            await self._send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False,
                                                      "flatten": True, "filter": [{"type": "page"}]},
                             wait=False)
            self._emit({"kind": "browser_attached", "t_wall_ms": int(time.time() * 1000),
                        "browser": ver.get("Browser"), "endpoint": self.endpoint})
            while not self.stop_event.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                self._handle(json.loads(raw))
            # Still inside the same websocket: flush live frame contexts before
            # closing it. _send remains the only recv reader during this phase.
            for (sid, cid) in list(self.contexts):
                try:
                    await self._send("Runtime.evaluate", {"expression":
                        "window.__hermesRecStop && window.__hermesRecStop('recorder_stop')",
                        "contextId": cid, "returnByValue": True}, sid, timeout=1)
                except (TimeoutError, websockets.ConnectionClosed):
                    break
            self._finish_hovers(reason="recorder_stop", estimated=True)

    def _finish_hovers(self, sid=None, context_id=None, reason="context_destroyed", estimated=True):
        """Backend fallback when a document dies before its pagehide/stop binding.

        The upper bound is receipt time, explicitly estimated, not fabricated
        exact pointer-leave evidence. Never synthesize a hover that had no start.
        """
        now = int(time.time() * 1000)
        for key, last in list(self.active_hovers.items()):
            if sid is not None and key[0] != sid:
                continue
            if context_id is not None and key[1] != context_id:
                continue
            ev = dict(last)
            ev.update(type="hover_end", t_wall_ms=now, end_wall_ms=now,
                      end_t_ms=now-self.session_start_ms, end_reason=reason,
                      duration_ms=max(0, now-last["start_wall_ms"]), end_estimated=estimated)
            self.active_hovers.pop(key, None)
            self._emit(ev)

    async def _send(self, method, params=None, sid=None, wait=True, timeout=10):
        self.next_id += 1
        my_id = self.next_id
        msg = {"id": my_id, "method": method, "params": params or {}}
        if sid:
            msg["sessionId"] = sid
        await self.ws.send(json.dumps(msg))
        if not wait:
            return my_id
        end = time.time() + timeout
        while time.time() < end:
            if my_id in self.replies:
                return self.replies.pop(my_id)
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            m = json.loads(raw)
            if m.get("id") is not None:
                self.replies[m["id"]] = m
            else:
                self._handle(m)          # 等回复期间的采集事件不能丢
        raise TimeoutError(f"{method} 无回复")

    async def _setup_tab(self, sid, target_id, url):
        url = safe_url(url)
        self.tabs[sid] = {"target_id": target_id, "url": url}
        if url and not url.startswith("about:"):
            if url not in self.page_urls:
                self.page_urls.append(url)
        self._emit({"kind": "tab_attached", "t_wall_ms": int(time.time() * 1000), "session": sid[:8],
                    "target_id": target_id[:12], "url": url})
        for m, p in (("Network.enable", {"maxTotalBufferSize": 256 * 1024 * 1024,
                                         "maxResourceBufferSize": 64 * 1024 * 1024,
                                         "maxPostDataSize": 16 * 1024 * 1024}),
                     ("Page.enable", {}),
                     ("Runtime.addBinding", {"name": "__hermesRec"}),
                     ("Page.addScriptToEvaluateOnNewDocument", {"source": self.inject_js}),
                     ("Runtime.enable", {}),
                     ("Runtime.evaluate", {"expression": self.inject_js, "returnByValue": True})):
            try:
                await self._send(m, p, sid, wait=False)
            except Exception as exc:                 # noqa: BLE001
                self._emit({"kind": "capture_warning", "t_wall_ms": int(time.time() * 1000),
                            "where": m, "detail": f"{type(exc).__name__}: {exc}"})

    def _handle(self, m):
        meth = m.get("method")
        p = m.get("params") or {}
        sid = m.get("sessionId")
        if meth == "Runtime.executionContextCreated":
            context = p.get("context") or {}
            aux = context.get("auxData") or {}
            if aux.get("isDefault") and context.get("id") is not None:
                cid = context["id"]
                self.contexts[(sid, cid)] = aux.get("frameId")
                # Runtime.enable enumerates existing iframe worlds as well;
                # injecting only the top document silently misses loaded frames.
                asyncio.create_task(self._send("Runtime.evaluate", {"expression": self.inject_js,
                    "contextId": cid, "returnByValue": True}, sid, wait=False))
        elif meth == "Runtime.executionContextDestroyed":
            cid = p.get("executionContextId")
            self._finish_hovers(sid, cid)
            self.contexts.pop((sid, cid), None)
        elif meth == "Runtime.executionContextsCleared":
            self._finish_hovers(sid)
            self.contexts = {k: v for k, v in self.contexts.items() if k[0] != sid}
        elif meth == "Target.detachedFromTarget":
            detached = p.get("sessionId")
            self._finish_hovers(detached, reason="target_detached")
            self.contexts = {k: v for k, v in self.contexts.items() if k[0] != detached}
        elif meth == "Target.attachedToTarget":
            info = p.get("targetInfo") or {}
            if info.get("type") == "page":
                asyncio.create_task(self._setup_tab(p["sessionId"], info["targetId"], info.get("url", "")))
        elif meth == "Target.targetCreated":
            ti = p.get("targetInfo") or {}
            if ti.get("type") == "page":
                self._emit({"kind": "tab_created", "t_wall_ms": int(time.time() * 1000),
                            "url": safe_url(ti.get("url") or ""), "opener": (ti.get("openerId") or "")[:12]})
        elif meth == "Target.targetDestroyed":
            self._emit({"kind": "tab_closed", "t_wall_ms": int(time.time() * 1000),
                        "target_id": (p.get("targetId") or "")[:12]})
        elif meth == "Network.requestWillBeSent":
            r = p["request"]
            u = urlparse(r["url"])
            self.current_target = sid
            ev = {"kind": "api_request", "t_wall_ms": int(p.get("wallTime", time.time()) * 1000),
                  "session": (sid or "")[:8], "request_id": p["requestId"], "method": r["method"],
                  "url": r["url"], "host": u.netloc, "path": u.path,
                  "query": u.query, "resource_type": p.get("type"),
                  "initiator": (p.get("initiator") or {}).get("type"),
                  "tab_url": (self.tabs.get(sid) or {}).get("url", "")[:200]}
            if self.capture_headers:
                ev["request_headers"] = r.get("headers", {})
            if r.get("postData"):
                ev["post_data"] = r["postData"][:200_000]
            self._emit(ev)
        elif meth == "Network.responseReceived":
            rid = p["requestId"]
            resp = p["response"]
            ev = {"kind": "api_response", "t_wall_ms": int(p.get("wallTime", time.time()) * 1000),
                  "session": (sid or "")[:8], "request_id": rid, "status": resp["status"],
                  "mime_type": resp.get("mimeType"), "encoded_data_length": resp.get("encodedDataLength"),
                  "url": resp["url"], "resource_type": p.get("type")}
            if self.capture_headers:
                ev["response_headers"] = resp.get("headers", {})
            self._emit(ev)
            self.response_meta[(sid, rid)] = {"mime": resp.get("mimeType") or "",
                                              "type": p.get("type") or ""}
        elif meth == "Network.loadingFailed":
            self._emit({"kind": "api_failed", "t_wall_ms": int(time.time() * 1000),
                        "session": (sid or "")[:8], "request_id": p["requestId"],
                        "error_text": p.get("errorText"), "canceled": p.get("canceled")})
        elif meth == "Network.loadingFinished":
            if self.capture_bodies:
                rid = p["requestId"]
                meta = self.response_meta.get((sid, rid)) or {}
                mime, rtype = meta.get("mime", ""), meta.get("type", "")
                want = ("json" in mime or "text" in mime or mime.startswith("application/xml")
                        or rtype in ("Fetch", "XHR", "Document"))
                if want and (p.get("encodedDataLength") or 0) > 0:
                    try:
                        cid = await_ = None
                        self.next_id += 1
                        cid = self.next_id
                        await_ = cid
                        self.pending_bodies[await_] = (sid, rid)
                        asyncio.create_task(self._get_body(cid, sid, rid))
                    except Exception:            # noqa: BLE001
                        self.body_fail += 1
        elif meth == "Runtime.bindingCalled" and p.get("name") == "__hermesRec":
            try:
                payload = json.loads(p["payload"])
            except (json.JSONDecodeError, TypeError):
                return
            if not isinstance(payload, dict):
                return
            if not self.include_values:
                def strip_values(node):
                    if isinstance(node, dict):
                        return {k: strip_values(v) for k, v in node.items() if k not in ("value", "raw_value", "input_value")}
                    if isinstance(node, list):
                        return [strip_values(v) for v in node]
                    return node
                payload = strip_values(payload)
            payload["kind"] = "ui_action"
            payload["session"] = sid or ""
            payload["tab_url"] = (self.tabs.get(sid) or {}).get("url", "")[:200]
            cid = p.get("executionContextId")
            payload["frame_id"] = self.contexts.get((sid, cid))
            payload["execution_context_id"] = cid
            if payload.get("type") in ("hover_start", "hover_update", "hover_end"):
                start = payload.get("start_wall_ms") or payload.get("t_wall_ms") or int(time.time()*1000)
                payload["start_wall_ms"] = start
                payload["start_t_ms"] = start-self.session_start_ms
                key = (sid, cid, payload.get("hover_id"))
                if payload["type"] == "hover_end":
                    end = payload.get("end_wall_ms") or payload.get("t_wall_ms")
                    payload["end_t_ms"] = end-self.session_start_ms
                    payload["end_estimated"] = False
                    self.active_hovers.pop(key, None)
                else:
                    self.active_hovers[key] = dict(payload)
            self._emit(payload)
        elif meth == "Runtime.consoleAPICalled":
            args = [a.get("value", a.get("description", a.get("type"))) for a in (p.get("args") or [])[:8]]
            self._emit({"kind": "console", "t_wall_ms": int(time.time() * 1000),
                        "session": (sid or "")[:8], "level": p.get("type"), "args": args})
        elif meth == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            self._emit({"kind": "page_error", "t_wall_ms": int(time.time() * 1000),
                        "session": (sid or "")[:8], "text": d.get("text"), "url": d.get("url")})
        elif meth == "Page.frameNavigated" and not (p.get("frame") or {}).get("parentId"):
            fr = p["frame"]
            url = safe_url(fr.get("url", ""))
            if sid in self.tabs:
                self.tabs[sid]["url"] = url
                if url and not url.startswith("about:") and url not in self.page_urls:
                    self.page_urls.append(url)
            self._emit({"kind": "navigation", "t_wall_ms": int(time.time() * 1000),
                        "session": (sid or "")[:8], "url": url})
        elif meth == "Page.loadEventFired":
            self._emit({"kind": "page_load", "t_wall_ms": int(time.time() * 1000),
                        "session": (sid or "")[:8]})
        elif m.get("id") is not None:
            self.replies[m["id"]] = m

    async def _get_body(self, cid, sid, rid):
        try:
            self.next_id += 1
            my = self.next_id
            await self.ws.send(json.dumps({"id": my, "method": "Network.getResponseBody",
                                           "params": {"requestId": rid}, "sessionId": sid}))
            end = time.time() + 10
            while time.time() < end:
                if my in self.replies:
                    res = (self.replies.pop(my).get("result")) or {}
                    if not res:
                        self.body_fail += 1
                        return
                    body = res.get("body", "")
                    self.body_ok += 1
                    self._emit({"kind": "api_body", "t_wall_ms": int(time.time() * 1000),
                                "session": (sid or "")[:8], "request_id": rid,
                                "body_bytes": len(body), "base64_encoded": bool(res.get("base64Encoded")),
                                "body": body[: self.max_body_bytes],
                                "truncated": len(body) > self.max_body_bytes})
                    return
                await asyncio.sleep(0.05)
            self.body_fail += 1
        except Exception:                            # noqa: BLE001
            self.body_fail += 1


from deep_capture import create_capture_class, safe_url
BrowserWideCapture = create_capture_class(BrowserWideCapture)


def clear_profile_browser_lock(profile_dir):
    """清理上一次异常退出留下的锁文件，否则浏览器可能拒绝启动。"""
    profile_dir = Path(profile_dir)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        f = profile_dir / name
        try:
            if f.exists():
                f.unlink()
        except OSError:
            pass
