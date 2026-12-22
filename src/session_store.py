"""Local session files and timeline export. No network or page actions."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
import json
import time
import uuid

from capture_core import build_timeline_html, safe_label


class SessionStore:
    def __init__(self, root: Path, safe_target_url: str, include_labels: bool):
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
        self.folder = Path(root) / self.session_id
        self.folder.mkdir(parents=True, exist_ok=False)
        self.started_mono_ns = time.monotonic_ns()
        self.started_utc = datetime.now(timezone.utc).isoformat()
        self._lock = Lock()
        self._events: list[dict] = []
        self._stream = (self.folder / "events.jsonl").open("x", encoding="utf-8", newline="\n")
        self.manifest = {
            "schema_version": 1,
            "session_id": self.session_id,
            "started_utc": self.started_utc,
            "ended_utc": None,
            "target": {"url": safe_target_url, "host_only": True},
            "include_visible_labels": bool(include_labels),
            "privacy": {
                "request_headers_captured": False,
                "request_bodies_captured": False,
                "response_bodies_captured": False,
                "form_values_captured": False,
                "cookies_captured": False,
                "query_values_captured": False,
                "GET_query_field_names_captured": True,
            },
            "video_path": None,
            "subtitle_path": None,
            "video_offset_ms": None,
            "events_file": "events.jsonl",
        }
        self._write_manifest()
        self.emit({"kind": "session_start", "label": "采集开始"})

    @property
    def event_count(self) -> int:
        with self._lock:
            return len(self._events)

    @property
    def events(self) -> list[dict]:
        with self._lock:
            return [dict(item) for item in self._events]

    def emit(self, event: dict, host_ns: int | None = None):
        now_ns = host_ns if host_ns is not None else time.monotonic_ns()
        row = dict(event)
        row["session_id"] = self.session_id
        row["t_ms"] = max(0, (now_ns - self.started_mono_ns) // 1_000_000)
        row["wall_time_utc"] = datetime.now(timezone.utc).isoformat()
        if "label" in row:
            row["label"] = safe_label(row["label"])
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._stream.write(line + "\n")
            self._stream.flush()
            self._events.append(row)

    def attach_video(self, path: Path):
        self.manifest["video_path"] = str(Path(path).resolve())
        self._write_manifest()

    def import_subtitles(self, path: Path, cues: list[dict], aligned: list[dict], video_offset_ms: int):
        target = Path(path).resolve()
        # Keep an exact local copy of the subtitle source for reproducibility.
        subtitle_copy = self.folder / "transcript.srt"
        subtitle_copy.write_bytes(target.read_bytes())
        self.manifest["subtitle_path"] = "transcript.srt"
        self.manifest["video_offset_ms"] = int(video_offset_ms)
        self.manifest["subtitle_cue_count"] = len(cues)
        self._write_manifest()
        (self.folder / "transcript_aligned.json").write_text(
            json.dumps(aligned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        all_events = self.events + aligned
        html = build_timeline_html(all_events, self.manifest.get("video_path"), self.session_id, video_offset_ms)
        (self.folder / "timeline.html").write_text(html, encoding="utf-8")

    def finalize(self):
        if self._stream.closed:
            return
        self.emit({"kind": "session_stop", "label": "采集结束"})
        with self._lock:
            self._stream.flush()
            self._stream.close()
        self.manifest["ended_utc"] = datetime.now(timezone.utc).isoformat()
        self.manifest["event_count"] = len(self._events)
        self._write_manifest()

    def _write_manifest(self):
        path = self.folder / "manifest.json"
        tmp = self.folder / "manifest.json.tmp"
        tmp.write_text(json.dumps(self.manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
