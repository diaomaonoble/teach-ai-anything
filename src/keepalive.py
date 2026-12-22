# -*- coding: utf-8 -*-
"""长时间录制的保活与自检。

长时间录制最常见的猝死原因（本机实测与常识）：
  1. 系统自动睡眠/休眠/熄屏 → 录屏停摆，音视频对不上甚至中断
  2. 磁盘写满 → ffmpeg 报错退出，mp4 尾帧损坏
  3. ffmpeg 进程被意外结束（任务管理器误关、崩溃）→ 界面还以为在录
  4. 界面被误关 → 录制随之结束

本模块只做三件事：
  * PreventSleep  —— 录制期间阻止系统睡眠/熄屏（纯 ctypes，零依赖）
  * RecordingWatchdog —— 周期性检查 ffmpeg 进程与磁盘空间，异常写进日志
  * 不做任何网络或注册表改动。
"""
from __future__ import annotations

import ctypes
import shutil
import threading
import time
from pathlib import Path

WINDOWS = False
try:
    WINDOWS = ctypes.windll is not None            # noqa: B009
except AttributeError:
    WINDOWS = False

# SetThreadExecutionState 标志
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040


class PreventSleep:
    """录制期间阻止系统睡眠与熄屏。

    为什么必须做：长时间录制时，Windows 到点会睡眠/关屏，
    gdigrab 抓不到帧（或画面黑），录出来的视频后半段就是废的。
    退出时恢复默认，绝不长期改系统设置。
    """

    def __init__(self, keep_display=True, log=print):
        self.keep_display = keep_display
        self.log = log
        self.active = False

    def start(self):
        if not WINDOWS:
            return False
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        if self.keep_display:
            flags |= ES_DISPLAY_REQUIRED
        try:
            prev = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            self.active = bool(prev)
            if self.active:
                self.log("[保活] 已阻止系统睡眠"
                         + ("与熄屏" if self.keep_display else "")
                         + "（录制结束自动恢复）")
            else:
                self.log("[warn] 阻止睡眠失败（SetThreadExecutionState 返回 0）")
            return self.active
        except Exception as exc:                       # noqa: BLE001
            self.log(f"[warn] 阻止睡眠异常：{type(exc).__name__}: {exc}")
            return False

    def stop(self):
        if not WINDOWS or not self.active:
            return
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            self.active = False
            self.log("[保活] 已恢复系统睡眠策略")
        except Exception:                              # noqa: BLE001
            pass


def disk_free_mb(path) -> float:
    try:
        return shutil.disk_usage(str(Path(path))).free / 1048576
    except Exception:                                  # noqa: BLE001
        return -1.0


class RecordingWatchdog:
    """录制期间自检：ffmpeg 还活着吗？磁盘还够吗？文件还在长吗？

    只在录制时运行，异常/警告通过 log 回调抛给界面。不主动杀任何进程。
    """

    def __init__(self, get_proc, out_dir, session_start_ms,
                 interval=15.0, min_free_mb=800, log=print):
        self.get_proc = get_proc            # () -> subprocess.Popen | None
        self.out_dir = Path(out_dir)
        self.session_start_ms = session_start_ms
        self.interval = interval
        self.min_free_mb = min_free_mb
        self.log = log
        self.stop_event = threading.Event()
        self.thread = None
        self.warnings = []
        self.checks = 0
        self._last_size = -1
        self._last_size_change_ts = None

    def start(self):
        self.thread = threading.Thread(target=self._run, name="rec-watchdog", daemon=True)
        self.thread.start()
        return self

    def stop(self, timeout=5):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=timeout)

    def _warn(self, msg):
        self.warnings.append(msg)
        self.log(f"[保活] {msg}")

    def _run(self):
        # 等 ffmpeg 真正开始写文件
        self.stop_event.wait(3.0)
        while not self.stop_event.is_set():
            try:
                self.checks += 1
                proc = self.get_proc()
                if proc is None:
                    return                          # 没在录了
                if proc.poll() is not None:
                    self._warn(f"录制进程已退出（returncode={proc.returncode}），"
                               f"可能被系统或任务管理器结束，请检查录像是否完整")
                    return

                free = disk_free_mb(self.out_dir)
                if 0 <= free < self.min_free_mb:
                    self._warn(f"磁盘剩余仅 {free:.0f} MB，长时间录制可能写满导致中断")

                # 文件大小是否还在增长（视频文件应在持续变大）
                files = sorted(self.out_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime)
                if files:
                    size = files[-1].stat().st_size
                    now = time.time()
                    if size != self._last_size:
                        self._last_size = size
                        self._last_size_change_ts = now
                    elif self._last_size_change_ts and now - self._last_size_change_ts > 60:
                        self._warn("录像文件超过 60 秒没有增大，可能画面无变化或"
                                   "采集已卡住，请留意")
                        self._last_size_change_ts = now      # 避免反复刷屏
            except Exception as exc:                   # noqa: BLE001
                self._warn(f"自检异常：{type(exc).__name__}: {exc}")
            self.stop_event.wait(self.interval)

    def summary(self):
        return {"checks": self.checks, "warnings": list(self.warnings)}
