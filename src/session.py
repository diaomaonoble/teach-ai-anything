# -*- coding: utf-8 -*-
"""会话编排：一次录制 = 录屏录音 + 深度网页采集 + 离线转写 + 材料生成。

对外接口
    SessionRunner(out_dir, target_id, ...).start()   # 开始
    runner.live_counts                                # 录制中实时计数（给 UI 用）
    SessionRunner.stop()                              # 停止并产出全部材料

产物（会话目录内）
    av.mp4                  录屏+麦克风（单进程同钟）
    events.jsonl            原始事件流（UI 线 + 网络线交错，含正文/headers/值）
    transcript.json         句级毫秒时间戳转写
    field_dictionary.json   字段字典候选
    api_contract.json       接口契约（含 OpenAPI 风格的请求/响应形状）
    report.md               给 AI 学习的主材料
    timeline.html           人看的时间线（视频 + 字幕 + 操作 + 接口）
    manifest.json           会话元数据、锚点、计数、已知边界
"""
from __future__ import annotations

import json, os, queue, threading, time
from pathlib import Path

from analyze import (attach_speech, build_report_md, build_timeline_html,
                     collect_field_candidates, index_api)
from av_recorder import AVRecorder, pick_default_mic


def _now_ms():
    return int(time.time() * 1000)


class SessionRunner:
    def __init__(self, out_dir, target_id, title="目标网站 业务教学",
                 record_av=True, audio_device=None, region=None, framerate=15, crf=26,
                 include_values=True, capture_bodies=True, capture_headers=True,
                 max_body_bytes=2_000_000, hotwords="", test_steps=None, target_url=None,
                 audio_filter="highpass=f=100,dynaudnorm=f=200:g=15,volume=18dB",
                 log=print):
        self.out_dir = Path(out_dir)
        self.target_id = target_id
        self.title = title
        self.record_av = record_av
        self.audio_device = audio_device
        self.region = region
        self.framerate = framerate
        self.crf = crf
        self.include_values = include_values
        self.capture_bodies = capture_bodies
        self.capture_headers = capture_headers
        self.max_body_bytes = max_body_bytes
        self.hotwords = hotwords
        self.test_steps = test_steps
        self.target_url = target_url
        self.audio_filter = audio_filter
        self.log = log

        self.session_start_ms = None
        self.av = None
        self.capture = None
        self.events = []
        self._events_path = None
        self._fh = None
        self._lock = threading.Lock()
        self.state = "idle"
        self.error = None

    # ---------- 录制 ----------

    def start(self):
        if self.state != "idle":
            raise RuntimeError(f"状态 {self.state} 不能开始")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.session_start_ms = _now_ms()
        self._events_path = self.out_dir / "events.jsonl"
        self._fh = self._events_path.open("w", encoding="utf-8")

        if self.record_av:
            self.av = AVRecorder(self.out_dir / "av.mp4", audio_device=self.audio_device,
                                 region=self.region, framerate=self.framerate, crf=self.crf,
                                 audio_filter=self.audio_filter)
            if not self.av.audio_device:
                self.log("[warn] 未找到麦克风设备，本次只录屏")
            self.av.start()
            self.log(f"[av] 开始录屏录音 device={self.av.audio_device} region={self.region}")

        from cdp_deep import DeepCDPCapture
        self.capture = DeepCDPCapture(sink=self._on_event, session_start_ms=self.session_start_ms,
                                      include_values=self.include_values,
                                      capture_bodies=self.capture_bodies,
                                      capture_headers=self.capture_headers,
                                      max_body_bytes=self.max_body_bytes,
                                      test_steps=self.test_steps)
        self.capture.start(self.target_id)
        self.target_url = self.target_url or self.capture.target_url
        self.state = "recording"
        self.log(f"[cdp] 已附着 {self.target_url}")
        return {"session_start_epoch_ms": self.session_start_ms,
                "av_start_epoch_ms": self.av.av_start_epoch_ms if self.av else None,
                "target_url": self.target_url}

    def _on_event(self, ev):
        with self._lock:
            self.events.append(ev)
            if self._fh:
                self._fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self._fh.flush()

    @property
    def live_counts(self):
        counts = {}
        for e in self.events:
            counts[e.get("kind")] = counts.get(e.get("kind"), 0) + 1
        return counts

    # ---------- 停止与产出 ----------

    def stop(self, transcribe_device="cuda:0"):
        if self.state != "recording":
            raise RuntimeError(f"状态 {self.state} 不能停止")
        self.state = "stopping"
        t_stop = _now_ms()
        cap_info = self.capture.stop() if self.capture else {}
        av_info = None
        if self.av:
            rc = self.av.stop()
            av_info = {"returncode": rc, "av_start_epoch_ms": self.av.av_start_epoch_ms,
                       "av_stop_epoch_ms": self.av.av_stop_epoch_ms, "probe": self.av.probe(),
                       "audio_device": self.av.audio_device, "stderr_tail": self.av.stderr_tail}
            self.log(f"[av] 停止 rc={rc} 时长={av_info['probe'].get('duration_s')}s")
        if self._fh:
            self._fh.close()
            self._fh = None

        duration_s = round((t_stop - self.session_start_ms) / 1000, 2)
        artifacts = {"events": str(self._events_path), "event_count": len(self.events)}
        transcript, asr_note = None, ""
        if self.record_av and av_info and (av_info["probe"].get("audio")):
            self.state = "transcribing"
            try:
                from transcribe import run as transcribe_run
                transcript = transcribe_run(self.out_dir / "av.mp4", self.out_dir / "transcript.json",
                                            hotwords=self.hotwords or None, device=transcribe_device,
                                            log=self.log)
                asr_note = (f"{transcript['model']}（{transcript['device']}）"
                            f"{transcript['n_sentences']} 句，用时 {transcript['asr_seconds']}s，"
                            f"时间戳异常 {transcript['timestamp_anomalies']} 处")
                artifacts["transcript"] = str(self.out_dir / "transcript.json")
            except Exception as exc:                     # noqa: BLE001 - 转写失败不影响原始材料
                asr_note = f"转写失败：{type(exc).__name__}: {exc}"
                self.log("[warn] " + asr_note)
        elif self.record_av:
            asr_note = "本次录制无音轨，未做转写"
        else:
            asr_note = "本次未录音，仅采集网页与接口"

        self.state = "analyzing"
        events = self.events
        api = index_api(events)
        fields = collect_field_candidates(events)
        aligned = attach_speech(events, transcript)

        meta = {
            "title": self.title,
            "session_id": self.out_dir.name,
            "started_at_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.session_start_ms / 1000)),
            "duration_s": duration_s,
            "target_url": self.target_url,
            "target_id": self.target_id,
            "av_file": "av.mp4" if self.record_av else None,
            "has_audio": bool(av_info and av_info["probe"].get("audio")) if self.record_av else False,
            "session_start_epoch_ms": self.session_start_ms,
            "av_start_epoch_ms": av_info["av_start_epoch_ms"] if av_info else None,
            "av_stop_epoch_ms": av_info["av_stop_epoch_ms"] if av_info else None,
            "av_probe": av_info["probe"] if av_info else None,
            "capture_note": ("全保真：录输入值、请求/响应头与正文；生产用内部训练场景"
                             if self.include_values else "脱敏：不录输入值"),
            "asr_note": asr_note,
            "counts": self.live_counts,
            "capture_counts": cap_info.get("counts"),
            "capture_error": cap_info.get("error"),
            "limitations": [
                "所有时刻均为本机会话相对毫秒；音视频为单进程同容器编码，与事件时间轴起始偏移见锚点。",
                "时间相邻不等于因果：报告只呈现先后与邻近，业务因果需业务人员确认。",
                "只能看到浏览器发出的请求；服务端内部 SQL/后台任务不可见。",
                "响应正文超过上限会被截断（记录 truncated 标记与原始字节数）。",
            ],
        }
        (self.out_dir / "report.md").write_text(
            build_report_md(meta, events, transcript, aligned, api, fields), encoding="utf-8")
        (self.out_dir / "timeline.html").write_text(
            build_timeline_html(meta, events, transcript, aligned, av_file="av.mp4" if self.record_av else None),
            encoding="utf-8")
        (self.out_dir / "field_dictionary.json").write_text(json.dumps(
            {"response_fields": fields["response_fields"], "grid_headers": fields["grid_headers"],
             "form_labels": fields["form_labels"]}, ensure_ascii=False, indent=1), encoding="utf-8")
        (self.out_dir / "api_contract.json").write_text(json.dumps(
            {"observed_at_local": meta["started_at_local"], "endpoints": api,
             "note": "由本场录到的真实请求/响应归纳；查询与表单字段名保留，字面值不进入本文件"},
            ensure_ascii=False, indent=1), encoding="utf-8")
        (self.out_dir / "manifest.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

        artifacts.update({"report": str(self.out_dir / "report.md"),
                          "timeline": str(self.out_dir / "timeline.html"),
                          "field_dictionary": str(self.out_dir / "field_dictionary.json"),
                          "api_contract": str(self.out_dir / "api_contract.json"),
                          "manifest": str(self.out_dir / "manifest.json")})
        if self.record_av:
            artifacts["av"] = str(self.out_dir / "av.mp4")
        self.state = "done"
        self.log(f"[done] 会话材料已生成于 {self.out_dir}")
        return {"manifest": meta, "artifacts": artifacts, "api_endpoints": list(api),
                "n_sentences": (transcript or {}).get("n_sentences", 0)}


def make_session_dir(base, title="web_lesson"):
    ts = time.strftime("%Y%m%d_%H%M%S")
    d = Path(base) / f"{title}_{ts}"
    d.mkdir(parents=True, exist_ok=True)
    return d
