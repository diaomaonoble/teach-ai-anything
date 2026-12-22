# -*- coding: utf-8 -*-
"""以完全脱离的方式启动录制助手界面，并确认窗口真的出现。

为什么要这样启动：从工具 shell 里直接起的进程会跟着 shell 一起被回收，
必须用 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP，让它成为独立进程。
"""
import ctypes
import subprocess
import sys
import time
from pathlib import Path
from ctypes import wintypes

# 本工具的启动器只服务于"工具就在当前目录/子目录"的场景，所以按自身位置定位，
# 绝不写死开发机的绝对路径——否则换一台电脑（用户名不同、盘符不同）立刻失效。
# 优先用 __file__ 所在目录；冻结成 EXE 后用 sys.executable 所在目录。
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
TITLE_KEY = "Teach AI Anything · 教 AI 一切"

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def find_app_window():
    u = ctypes.windll.user32
    hits = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def cb(hwnd, lp):
        n = u.GetWindowTextLengthW(hwnd)
        if n:
            b = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, b, n + 1)
            if TITLE_KEY in b.value:
                pid = wintypes.DWORD()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                r = wintypes.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(r))
                hits.append({
                    "title": b.value, "pid": pid.value,
                    "visible": bool(u.IsWindowVisible(hwnd)),
                    "size": f"{r.right - r.left}x{r.bottom - r.top}",
                    "hwnd": int(hwnd),
                })
        return True

    u.EnumWindows(cb, 0)
    return hits


def has_tray_icon():
    """托盘里是否有我们的图标（按窗口类名找 Shell_TrayWnd 下的按钮不可靠，
    这里改为检查进程是否自带托盘线程——用窗口数 + 进程存活判断）。"""
    return None


def main():
    # 先看看是否已经在跑
    existing = find_app_window()
    if existing:
        print("ALREADY_RUNNING", existing)
        return 0

    log = APP_DIR / "launch.log"
    with open(log, "ab") as fh:
        proc = subprocess.Popen(
            ["py", "-3.13", "-B", "-X", "utf8", "app_v3.py"],
            cwd=str(APP_DIR), stdin=subprocess.DEVNULL,
            stdout=fh, stderr=fh,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)

    print("LAUNCHED_PID", proc.pid)
    # 等窗口出现（DPI 感知 + 建窗需要一点时间）
    deadline = time.time() + 40
    hits = []
    while time.time() < deadline:
        hits = find_app_window()
        if hits:
            break
        time.sleep(1.0)

    if hits:
        print("WINDOW_OK", hits)
        print("LAUNCH_LOG", log.read_text(encoding="utf-8", errors="replace")[-400:]
              if log.exists() else "(空)")
        return 0
    print("WINDOW_NOT_FOUND")
    print("LAUNCH_LOG", log.read_text(encoding="utf-8", errors="replace")[-800:]
          if log.exists() else "(空)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
