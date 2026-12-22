"""Passive, metadata-only CDP collector for a local 目标网站 teaching session."""
from __future__ import annotations

from pathlib import Path
from threading import Thread, Lock, Event
from urllib.request import urlopen
from urllib.parse import urlsplit
from datetime import datetime, timezone
import json
import time

from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed

from capture_core import is_allowed_target, network_summary, safe_action_script, sanitize_url, safe_label

CDP_VERSION_URL = "http://127.0.0.1:9222/json/version"
CDP_TARGETS_URL = "http://127.0.0.1:9222/json/list"
ALLOWED_WS_HOSTS = {"127.0.0.1", "localhost", "::1"}


def discover_web_targets(timeout: float = 2.0) -> list[dict]:
    """Return only top-level HTTPS 目标网站 pages; never return query strings or titles."""
    with urlopen(CDP_TARGETS_URL, timeout=timeout) as response:
        targets = json.loads(response.read().decode("utf-8"))
    found = []
    for target in targets:
        raw_url = target.get("url", "")
        ws_url = target.get("webSocketDebuggerUrl", "")
        if target.get("type") != "page" or not is_allowed_target(raw_url) or not ws_url:
            continue
        parsed_ws = urlsplit(ws_url)
        if parsed_ws.scheme != "ws" or parsed_ws.hostname not in ALLOWED_WS_HOSTS:
            continue
        found.append({
            "target_id": target.get("id", ""),
            "safe_url": sanitize_url(raw_url),
            "websocket_url": ws_url,
        })
    return found


class CDPConnection:
    """One persistent local CDP websocket. Commands are correlated by numeric id."""
    def __init__(self, websocket_url: str, on_event):
        parsed = urlsplit(websocket_url)
        if parsed.scheme != "ws" or parsed.hostname not in ALLOWED_WS_HOSTS:
            raise ValueError("CDP websocket must be loopback-only")
        self.websocket_url = websocket_url
        self.on_event = on_event
        self._ws = connect(websocket_url, origin=None, open_timeout=5, close_timeout=2, max_size=2**20)
        self._send_lock = Lock()
        self._state_lock = Lock()
        self._pending: dict[int, tuple[Event, dict]] = {}
        self._next_id = 1
        self._closed = False
        self._reader = Thread(target=self._read_loop, name="TeachAICDP", daemon=True)
        self._reader.start()

    def send(self, method: str, params: dict | None = None, timeout: float = 5.0) -> dict:
        with self._state_lock:
            if self._closed:
                raise RuntimeError("CDP connection is closed")
            command_id = self._next_id
            self._next_id += 1
            ready = Event()
            result: dict = {}
            self._pending[command_id] = (ready, result)
        message = json.dumps({"id": command_id, "method": method, "params": params or {}}, separators=(",", ":"))
        try:
            with self._send_lock:
                self._ws.send(message)
            if not ready.wait(timeout):
                raise TimeoutError(f"CDP command timed out: {method}")
            if "error" in result:
                raise RuntimeError(f"CDP {method} failed: {result['error'].get('message', 'unknown error')}")
            return result.get("result", {})
        finally:
            with self._state_lock:
                self._pending.pop(command_id, None)

    def _read_loop(self):
        try:
            while not self._closed:
                message = json.loads(self._ws.recv())
                if "id" in message:
                    with self._state_lock:
                        pending = self._pending.get(message["id"])
                    if pending:
                        ready, result = pending
                        result.update(message)
                        ready.set()
                elif "method" in message:
                    try:
                        self.on_event(message["method"], message.get("params", {}), time.monotonic_ns())
                    except Exception:
                        # The recorder is observational: a malformed event must not affect 目标网站 behavior.
                        continue
        except (ConnectionClosed, OSError, ValueError):
            pass
        finally:
            with self._state_lock:
                self._closed = True
                pending_items = list(self._pending.values())
            for ready, result in pending_items:
                result.setdefault("error", {"message": "CDP socket closed"})
                ready.set()

    def close(self):
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._ws.close()
        finally:
            if self._reader.is_alive():
                self._reader.join(timeout=2)


class CDPCapture:
    """Install passive UI and Network listeners on a user-selected 目标网站 page."""
    def __init__(self, websocket_url: str, emit, include_labels: bool = False):
        self.emit = emit
        self.include_labels = include_labels
        self.requests: dict[str, dict] = {}
        self.lock = Lock()
        self.started = False
        self.connection = CDPConnection(websocket_url, self._on_event)

    def start(self):
        c = self.connection
        c.send("Runtime.enable")
        c.send("Page.enable")
        c.send("Network.enable")
        c.send("Runtime.addBinding", {"name": "__hermesCapture"})
        source = safe_action_script(self.include_labels)
        c.send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
        c.send("Runtime.evaluate", {"expression": source, "returnByValue": True})
        self.started = True

    def _on_event(self, method: str, params: dict, host_ns: int):
        if not self.started and method != "Runtime.bindingCalled":
            return
        if method == "Runtime.bindingCalled" and params.get("name") == "__hermesCapture":
            try:
                data = json.loads(params.get("payload", "{}"))
            except (TypeError, json.JSONDecodeError):
                return
            data["page_url"] = sanitize_url(data.get("page_url", ""))
            target = data.get("target") or {}
            if not self.include_labels:
                # Default mode keeps geometry/role only; UI text and free-form attributes can contain names.
                for key in ("name", "data_testid", "aria_label", "title", "visible_label"):
                    target.pop(key, None)
            else:
                for key in ("name", "data_testid", "aria_label", "title", "visible_label"):
                    if key in target:
                        target[key] = safe_label(target[key])
            data["target"] = target
            self.emit(data, host_ns)
            return

        if method == "Network.requestWillBeSent":
            request = params.get("request", {})
            raw_url = request.get("url", "")
            if not is_allowed_target(raw_url):
                return
            resource_type = params.get("type", "")
            if resource_type not in {"XHR", "Fetch", "Document"}:
                return
            request_id = str(params.get("requestId", ""))
            if not request_id:
                return
            with self.lock:
                self.requests[request_id] = {
                    "url": raw_url,
                    "method": request.get("method", "GET"),
                    "type": resource_type,
                    "started_ns": host_ns,
                    "cdp_start": params.get("timestamp"),
                    "status": None,
                    "mime_type": "",
                }
            return

        if method == "Network.responseReceived":
            request_id = str(params.get("requestId", ""))
            response = params.get("response", {})
            with self.lock:
                item = self.requests.get(request_id)
                if item:
                    item["status"] = response.get("status")
                    item["mime_type"] = response.get("mimeType", "")
                    item["response_cdp_time"] = params.get("timestamp")
            return

        if method in {"Network.loadingFinished", "Network.loadingFailed"}:
            request_id = str(params.get("requestId", ""))
            with self.lock:
                item = self.requests.pop(request_id, None)
            if not item:
                return
            end_cdp = params.get("timestamp")
            duration = None
            if isinstance(end_cdp, (int, float)) and isinstance(item.get("cdp_start"), (int, float)):
                duration = max(0.0, (end_cdp - item["cdp_start"]) * 1000.0)
            event = network_summary(
                item["url"], item["method"], item.get("status"), item.get("mime_type", ""),
                0, duration, request_id,
            )
            event["kind"] = "api_request"
            event["resource_type"] = item["type"]
            event["finished"] = method == "Network.loadingFinished"
            event["failed"] = method == "Network.loadingFailed"
            self.emit(event, item["started_ns"])

    def close(self):
        self.started = False
        self.connection.close()
