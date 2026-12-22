# -*- coding: utf-8 -*-
"""会话编排（专用录制浏览器版）：录屏录音 + 全浏览器采集 + 离线转写 + 材料生成。

与 session.SessionRunner 的区别：采集后端换成
  RecordBrowser（工具自己拉起的专用浏览器）
+ BrowserWideCapture（浏览器级自动附着，所有标签页自动纳入）

好处：不需要人工选页面；页面跳转、另开标签页都自动记录；新页天然干净。
代价：专用浏览器是独立身份，首次需要在窗口里登录一次你要教 AI 的目标网站。
"""
from __future__ import annotations

import json, sys, threading, time
from collections import Counter, deque
from pathlib import Path
from evidence_view import EventStream

from finalize import DEMO_MODE_NOTE, LIMITS
from av_recorder import AVRecorder, pick_default_mic
from rec_browser import BrowserWideCapture, RecordBrowser, clear_profile_browser_lock
from deep_capture import safe_url
from session_export import TRANSCRIBE_KIT_FILES, export_session


def _now_ms():
    return int(time.time() * 1000)


class BrowserSessionRunner:
    def __init__(self, out_dir, title="网页操作教学", record_av=True, audio_device=None, region=None,
                 framerate=None, crf=26, include_values=True, capture_bodies=True, capture_headers=True,
                 max_body_bytes=2_000_000, hotwords="", local_transcribe=True,
                 start_url=os.environ.get("TEACH_AI_START_URL", "about:blank"),
                 browser_port=9333, profile_dir=None, browser=None, log=print, recorder_name=""):
        self.out_dir = Path(out_dir)
        self.title = title
        # Preserve the entered identity, not the filename-safe/truncated form.
        # Empty is accepted only for compatibility with existing callers.
        self.recorder_name = recorder_name if recorder_name is not None else ""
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
        self.local_transcribe = bool(local_transcribe)
        self.start_url = start_url
        self.browser_port = browser_port
        self.profile_dir = Path(profile_dir) if profile_dir else (self.out_dir.parent / "_rec_browser_profile")
        # browser 传入时表示复用外部已拉起的实例（先登录再录制），停止时不关它
        self.browser = browser
        self._owns_browser = browser is None
        self.audio_exported = False
        self.audio_export_error = ""
        self.transcribe_kit_error = ""
        self.log = log

        self.session_start_ms = None
        self.av = None
        self.capture = None
        self.events = EventStream(self.out_dir / "events.jsonl")
        self._event_counts = Counter()
        self._live_events = deque(maxlen=512)
        self._fh = None
        self._lock = threading.Lock()
        self.state = "idle"

    # ---------- 录制 ----------

    def start(self):
        if self.state != "idle":
            raise RuntimeError(f"状态 {self.state} 不能开始")
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.session_start_ms = _now_ms()
        self._fh = (self.out_dir / "events.jsonl").open("w", encoding="utf-8")
        self.state = "starting"
        try:
            if self.record_av:
                self.av = AVRecorder(self.out_dir / "av.mp4", audio_device=self.audio_device,
                                     region=self.region, framerate=self.framerate, crf=self.crf)
                if not self.av.audio_device:
                    self.log("[warn] 未找到麦克风设备，本次只录屏")
                self.av.start()
                self.log(f"[av] 开始录屏录音 device={self.av.audio_device} "
                         f"region={self.region or '主屏整屏'} "
                         f"{self.av.framerate}fps{'（自动）' if self.av.framerate_auto else ''} "
                         f"编码={self.av.encoder_name}（{self.av.encoder_desc}）")
            if self._owns_browser:
                clear_profile_browser_lock(self.profile_dir)
            if self.browser is None:
                self.browser = RecordBrowser(self.profile_dir, start_url=self.start_url,
                                             port=self.browser_port, log=self.log)
            ver = self.browser.launch() if not self.browser.is_running() else self.browser.version()
            self.capture = BrowserWideCapture(self.browser.endpoint, sink=self._on_event,
                                             session_start_ms=self.session_start_ms,
                                             include_values=self.include_values,
                                             capture_bodies=self.capture_bodies,
                                             capture_headers=self.capture_headers,
                                             max_body_bytes=self.max_body_bytes,
                                             port=self.browser_port, archive_dir=self.out_dir)
            self.capture.start()
            if not self.capture.wait_ready(timeout=20):
                raise RuntimeError("网页采集尚未就绪，未开始教学录制：" + str(self.capture.error or "绑定/观察器安装超时"))
        except Exception:
            info = self.capture.stop() if self.capture else {}
            if self.av:
                self.av.stop()
            if not info.get("thread_alive"):
                if self._fh:
                    self._fh.close()
                    self._fh = None
                if self._owns_browser and self.browser:
                    self.browser.close()
            self.state = "stopping" if info.get("thread_alive") else "failed"
            raise
        self.state = "recording"
        self.log(f"[cdp] 浏览器级采集已开始（{ver.get('Browser')}，端口 {self.browser_port}）")
        return {"session_start_epoch_ms": self.session_start_ms,
                "av_start_epoch_ms": self.av.av_start_epoch_ms if self.av else None,
                "browser": ver.get("Browser"), "start_url": safe_url(self.start_url),
                "profile": str(self.profile_dir)}

    def _on_event(self, ev):
        with self._lock:
            if self._fh:
                self._fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self._fh.flush()
            self._event_counts[ev.get("kind", "unknown")] += 1
            # Durable evidence above is exact; the GUI queue is a byte-light,
            # explicitly marked preview, not another copy of DOM/body payloads.
            from itertools import islice
            preview={}
            for key,value in islice(ev.items(),48):
                if value is None or isinstance(value,(int,float,bool)):
                    preview[key]=value
                elif isinstance(value,str):
                    preview[key]=value[:200]
            descriptor=ev.get('descriptor')
            if isinstance(descriptor,dict):
                preview['descriptor']={key:str(descriptor[key])[:200] for key in
                    ('tag','role','selector','text','aria_label','label_text','id','name','node_id','document_id') if key in descriptor}
            preview['ui_preview_only']=True
            preview['summary']={key:len(value) for key,value in islice(ev.items(),48) if isinstance(value,(list,dict))}
            self._live_events.append(preview)

    def take_live_events(self, limit=200):
        """Bounded GUI preview only; every original event remains in JSONL."""
        with self._lock:
            return [self._live_events.popleft() for _ in range(min(max(0, limit), len(self._live_events)))]

    @property
    def capture_gap_count(self):
        with self._lock:
            return sum(self._event_counts[k] for k in ("capture_gap", "capture_error", "api_body_unavailable"))

    def _export_audio_only(self, av_info):
        """Export both audio files through bounded ffmpeg calls and atomic outputs."""
        import os
        import subprocess
        import uuid
        from av_recorder import FFMPEG_BIN

        self.audio_exported = False
        self.audio_export_error = ""
        root = self.out_dir.resolve()
        src = root / "av.mp4"
        errors, made = [], []
        if not src.is_file():
            self.audio_export_error = "没有 av.mp4，无法导出原声"
            self.log("[warn] " + self.audio_export_error)
            return
        duration = (av_info or {}).get("probe", {}).get("duration_s") or 0
        timeout = max(60, min(3600, float(duration) * 2 + 30))
        for args, name in ((["-vn", "-c:a", "copy"], "audio.m4a"),
                           (["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"], "audio.wav")):
            dst = root / name
            temporary = root / f".{dst.stem}-{uuid.uuid4().hex}.part{dst.suffix}"
            try:
                result = subprocess.run(
                    [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                     *args, str(temporary)], capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=timeout,
                    creationflags=0x08000000 if sys.platform.startswith("win") else 0)
                if result.returncode != 0 or not temporary.is_file() or temporary.stat().st_size <= 1000:
                    raise RuntimeError(f"rc={result.returncode}: {(result.stderr or '')[-160:]}")
                os.replace(temporary, dst)
                made.append(f"{name}({dst.stat().st_size // 1024}KB)")
            except Exception as exc:  # Keep previous good outputs and report incomplete exports.
                error = f"{name} 导出失败：{type(exc).__name__}: {exc}"
                errors.append(error)
                self.log("[warn] " + error)
            finally:
                temporary.unlink(missing_ok=True)
        self.audio_exported = len(made) == 2
        self.audio_export_error = "；".join(errors)
        if made:
            self.log(f"[audio] 已导出原声 {' '.join(made)}；补转录请带走完整会话目录")

    def _write_transcribe_kit(self):
        """把「补转录.bat」与它依赖的脚本放进材料目录，使该目录自带转录能力。

        业务人员的电脑不用装模型；把整个材料目录拷到装了模型的机器上，
        双击 补转录.bat 即可补出 transcript.json 并重生成报告与时间线。
        """
        import shutil
        kit = TRANSCRIBE_KIT_FILES
        if getattr(sys, "frozen", False):
            here = Path(sys._MEIPASS) / "transcribe_kit"
        else:
            here = Path(__file__).resolve().parent
        missing = [name for name in kit if not (here / name).is_file()]
        if missing:
            raise FileNotFoundError("补转录工具包缺少脚本：" + "、".join(missing) + f"（资源目录：{here}）")
        copied = []
        for name in kit:
            src = here / name
            shutil.copy2(src, self.out_dir / name)
            copied.append(name)
        bat = self.out_dir / "补转录.bat"
        bat.write_text(
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            "title 补转录（把本目录的原声转成文本并重出报告）\r\n"
            "cd /d \"%~dp0\"\r\n"
            "echo 正在用本机模型转写，请稍候……\r\n"
            "echo （需要本机已安装 funasr 与 ffmpeg，并已放好模型）\r\n"
            "echo.\r\n"
            "py -3.13 -B -X utf8 retranscribe.py \"%~dp0.\" %*\r\n"
            "if errorlevel 1 (\r\n"
            "  echo.\r\n"
            "  echo 失败：请确认本机有 Python 3.13、funasr、ffmpeg 与 %FUNASR_MODELS_DIR% (default ~/ai_models/funasr) 模型。\r\n"
            "  echo 也可以手动执行：python retranscribe.py .\r\n"
            ")\r\n"
            "pause\r\n", encoding="utf-8", newline="")
        readme = self.out_dir / "怎么补转录.txt"
        readme.write_text(
            f"录制人：{str(self.recorder_name) if str(self.recorder_name).strip() else '未填写(旧版)'}\r\n"
            f"教学主题：{self.title}\r\n\r\n"
            "这个材料目录里没有文本转写（录制时未在本机转写，或本机转写失败）。\r\n"
            "录制电脑不用安装模型；音视频与网页材料可直接交接。\r\n\r\n"
            "补救办法：\r\n"
            "1) 把整个材料目录拷到一台装了模型的电脑（本机是 py -3.13 + funasr + ffmpeg）；\r\n"
            "2) 双击目录里的「补转录.bat」；\r\n"
            "3) 跑完会生成 transcript.json，并把 report.md / timeline.html 更新成带讲解字幕的版本。\r\n\r\n"
            "也可以命令行：py -3.13 retranscribe.py .\r\n"
            "指定设备：py -3.13 retranscribe.py . --device cuda:0   （慢机器可用 --cpu）\r\n"
            "指定业务名词（提高准确率）：py -3.13 retranscribe.py . 年消费频次,收款记录\r\n",
            encoding="utf-8", newline="")
        self.log(f"[kit] 已放入转录工具包：{'、'.join(copied)} + 补转录.bat")
        return bat

    @property
    def live_counts(self):
        with self._lock:
            return dict(self._event_counts)

    @property
    def tabs(self):
        return dict(self.capture.tabs) if self.capture else {}

    # ---------- 停止与产出 ----------

    def stop(self, transcribe_device="cuda:0", close_browser=True):
        if self.state != "recording":
            raise RuntimeError(f"状态 {self.state} 不能停止")
        self.state = "stopping"
        t_stop = _now_ms()
        cap_info = self.capture.stop() if self.capture else {}
        if cap_info.get("thread_alive"):
            if self.av:
                self.av.stop()
            # The GUI keeps this runner protected until its actual writer ends.
            # Never close its file or publish a racing ZIP.
            raise RuntimeError(cap_info.get("error") or "采集仍在写入，未发布交接材料；请等待安全停止。")
        av_info = None
        if self.av:
            rc = self.av.stop()
            av_info = {"returncode": rc, "av_start_epoch_ms": self.av.av_start_epoch_ms,
                       "av_stop_epoch_ms": self.av.av_stop_epoch_ms, "probe": self.av.probe(),
                       "audio_device": self.av.audio_device, "stderr_tail": self.av.stderr_tail}
            self.log(f"[av] 停止 rc={rc} 时长={av_info['probe'].get('duration_s')}s")
        if close_browser and self.browser and self._owns_browser:
            self.browser.close()
        if self._fh:
            self._fh.close()
            self._fh = None

        duration_s = round((t_stop - self.session_start_ms) / 1000, 2)
        transcript, asr_note = None, ""
        def prepare_handoff():
            self._export_audio_only(av_info)
            try:
                self._write_transcribe_kit()
            except Exception as exc:
                self.transcribe_kit_error = f"补转录脚本导出失败：{type(exc).__name__}: {exc}"
                self.log("[warn] " + self.transcribe_kit_error)

        has_audio = bool(self.record_av and av_info and av_info["probe"].get("audio"))
        if not self.record_av:
            asr_note = "本次未录音，仅采集网页与接口"
        elif not has_audio:
            asr_note = "本次录制无音轨，未做转写"
        elif not self.local_transcribe:
            # 业务人员电脑不跑模型：只导出原声，转写交给另一台机器
            asr_note = ("本机不转写（按设置）：原声与补转录脚本的实际状态见 manifest，"
                        "请把整个会话目录带回并运行「补转录.bat」生成 transcript.json")
            prepare_handoff()
        else:
            self.state = "transcribing"
            try:
                from transcribe import run as transcribe_run
                transcript = transcribe_run(self.out_dir / "av.mp4", self.out_dir / "transcript.json",
                                            hotwords=self.hotwords or None, device=transcribe_device,
                                            log=self.log)
                asr_note = (f"{transcript['model']}（{transcript['device']}）{transcript['n_sentences']} 句，"
                            f"用时 {transcript['asr_seconds']}s，时间戳异常 {transcript['timestamp_anomalies']} 处")
            except Exception as exc:                     # noqa: BLE001
                asr_note = f"转写失败：{type(exc).__name__}: {exc}"
                self.log("[warn] " + asr_note)
                prepare_handoff()

        if self.audio_export_error or self.transcribe_kit_error:
            asr_note += "；" + "；".join(e for e in (self.audio_export_error, self.transcribe_kit_error) if e)

        self.state = "analyzing"
        events = self.events
        cap_info_local = cap_info or {}
        tabs = [{"session": s, "url": safe_url(i.get("url") or ""), "target_id": i.get("target_id")}
                for s, i in (cap_info_local.get("tabs") or {}).items() if i.get("target_type", "page") == "page"]
        meta = {
            "capture_schema": "deep-v1",
            "recorder_build": "20261117-depth",
            "app_snapshot_version": None,
            "ontology_version": None,
            "title": self.title,
            "recorder_name": self.recorder_name,
            "session_id": self.out_dir.name,
            "started_at_local": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.session_start_ms / 1000)),
            "duration_s": duration_s,
            "mode": "专用录制浏览器（浏览器级自动附着）",
            "start_url": safe_url(self.start_url),
            "target_url": safe_url(self.start_url),
            "tabs_seen": tabs,
            "tab_count": len(tabs),
            "av_file": "av.mp4" if self.record_av else None,
            "has_audio": has_audio,
            # ⚠️ 必须把业务名词写进 manifest：默认流程是"录制机只采集、性能机补转录"，
            # 补转录时是拿不到界面输入的，只能从 manifest 读。漏了它的话，
            # 用户填的业务名词在补转录时被静默丢弃（真人测试时就是这样）。
            "hotwords": (self.hotwords or "").strip(),
            "transcribed_on_recording_machine": bool(transcript),
            "audio_exported": bool(getattr(self, "audio_exported", False)),
            "audio_export_error": self.audio_export_error,
            "transcribe_kit_error": self.transcribe_kit_error,
            "session_start_epoch_ms": self.session_start_ms,
            "av_start_epoch_ms": av_info["av_start_epoch_ms"] if av_info else None,
            "av_stop_epoch_ms": av_info["av_stop_epoch_ms"] if av_info else None,
            "av_probe": av_info["probe"] if av_info else None,
            "av_encoder": self.av.encoder_name if self.av else None,
            "av_encoder_desc": self.av.encoder_desc if self.av else None,
            "av_framerate": self.av.framerate if self.av else None,
            "av_framerate_auto": self.av.framerate_auto if self.av else None,
            "capture_note": ("内部训练深录：业务输入/页面状态/请求响应原文归档；认证头及已识别口令字段过滤，其他客户资料仍敏感"
                             if self.include_values else "脱敏：不录输入值"),
            "asr_note": asr_note,
            "counts": self.live_counts,
            "capture_counts": cap_info_local.get("counts"),
            "capture_error": cap_info_local.get("error"),
            "body_fetched": cap_info_local.get("body_fetched"),
            "body_failed": cap_info_local.get("body_failed"),
            "limitations": list(LIMITS),
        }
        if self.start_url.startswith("http://127.0.0.1") or self.start_url.startswith("http://localhost"):
            meta["demo_mode"] = True
            meta["limitations"] = [DEMO_MODE_NOTE] + list(LIMITS)

        import finalize
        res = finalize.build_all(self.out_dir, meta, events, transcript)
        artifacts = res["artifacts"]
        artifacts["events"] = str(self.out_dir / "events.jsonl")
        artifacts["manifest"] = str(self.out_dir / "manifest.json")
        handoff = self.out_dir / "交接说明.txt"
        handoff.write_text(
            "业务教学录制材料交接\n"
            f"录制人：{str(self.recorder_name) if str(self.recorder_name).strip() else '未填写(旧版)'}\n"
            f"教学主题：{self.title}\n"
            f"会话目录：{self.out_dir.name}\n\n"
            "请发送本会话自动生成并校验的完整 ZIP；原材料目录会保留，不必手动压缩。\n"
            "先看 report.md，再用 timeline.html 回看；manifest.json 保存原始录制人姓名与主题。\n"
            "目录与 ZIP 的姓名/主题仅作安全短文件名，完整原文以 manifest.json 为准。\n"
            "如本机未转写且录有音频，把完整目录带到模型机，按「怎么补转录.txt」执行。\n"
            "旧材料没有录制人姓名时标为「未填写(旧版)」，不从标题或目录猜测。\n",
            encoding="utf-8")
        artifacts["handoff"] = str(handoff)
        # stop() already runs in the GUI's background stop worker. Do not spawn
        # another thread: the caller must see the verified archive or its error.
        self.state = "archiving"
        receipt = export_session(self.out_dir)
        artifacts["archive"] = receipt["archive"]
        artifacts["archive_error"] = receipt["archive_error"]
        res["meta"].update(receipt)
        self.state = "done"
        if receipt["archive_error"]:
            self.log(f"[warn] {receipt['archive_error']}；原材料保留在 {self.out_dir}")
        else:
            self.log(f"[done] 完整会话 ZIP 已校验生成：{receipt['archive']}；原材料保留在 {self.out_dir}")
        return {"manifest": res["meta"], "artifacts": artifacts,
                "api_endpoints": res["api_endpoints"], "n_sentences": res["n_sentences"],
                "needs_transcription": bool(has_audio and not transcript),
                "error": receipt["archive_error"]}
