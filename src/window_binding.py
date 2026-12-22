# -*- coding: utf-8 -*-
"""Win32 PID/HWND 绑定；只读枚举 + 限时定位，不按窗口标题猜浏览器身份。

调用者必须在创建 GUI / 读取像素坐标前声明 DPI 感知（app_v3 已执行）。
定位只触碰传入的 PID/HWND：单次前置、有限闪烁、DWM 边框限时还原；从不设置 topmost。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from dataclasses import dataclass
import threading

PRIMARY_LABEL = '（主屏整屏）'


class WindowUnavailable(RuntimeError):
    """目标不可安全录制；调用者必须提示，禁止回落到桌面。"""


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    rect: tuple[int, int, int, int]
    minimized: bool = False
    visible: bool = True


@dataclass(frozen=True)
class WindowChoice:
    label: str
    window: WindowInfo | None
    bound: bool = False


def build_window_choices(windows, browser_pid=None):
    """绑定组置顶；每个 HWND 单独一项，即使标题、尺寸完全一致。"""
    owned = [w for w in windows if browser_pid and w.pid == browser_pid]
    others = [w for w in windows if not browser_pid or w.pid != browser_pid]
    choices = []
    if browser_pid and not owned:
        missing = WindowInfo(0, browser_pid, '', (0, 0, 0, 0), visible=False)
        choices.append(WindowChoice(
            f'★ 本次录制浏览器（未找到窗口，请刷新） [PID {browser_pid}]', missing, True))
    for w in owned:
        choices.append(_choice(w, bound=True))
    choices.append(WindowChoice(PRIMARY_LABEL, None))
    choices.extend(_choice(w) for w in others)
    return choices


def _choice(w, bound=False):
    width, height = w.rect[2]-w.rect[0], w.rect[3]-w.rect[1]
    prefix = '★ 本次录制浏览器 · ' if bound else ''
    state = '（已最小化，先定位恢复）' if w.minimized else ''
    return WindowChoice(
        f'{prefix}{w.title}{state} [{width}×{height}] [PID {w.pid} / HWND {w.hwnd:X}]', w, bound)


class _FlashInfo(ctypes.Structure):
    _fields_ = [('cbSize', wt.UINT), ('hwnd', wt.HWND), ('dwFlags', wt.DWORD),
                ('uCount', wt.UINT), ('dwTimeout', wt.DWORD)]


class NativeWindowAPI:
    def __init__(self):
        self.user32 = u = ctypes.WinDLL('user32', use_last_error=True)
        self.callback_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        signatures = {
            'IsWindow': ([wt.HWND], wt.BOOL),
            'IsWindowVisible': ([wt.HWND], wt.BOOL),
            'IsIconic': ([wt.HWND], wt.BOOL),
            'GetWindowTextLengthW': ([wt.HWND], ctypes.c_int),
            'GetWindowTextW': ([wt.HWND, wt.LPWSTR, ctypes.c_int], ctypes.c_int),
            'GetWindowRect': ([wt.HWND, ctypes.POINTER(wt.RECT)], wt.BOOL),
            'GetWindowThreadProcessId': ([wt.HWND, ctypes.POINTER(wt.DWORD)], wt.DWORD),
            'EnumWindows': ([self.callback_type, wt.LPARAM], wt.BOOL),
            'SetForegroundWindow': ([wt.HWND], wt.BOOL),
            'GetForegroundWindow': ([], wt.HWND),
            'SetWindowPos': ([wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, ctypes.c_int, wt.UINT], wt.BOOL),
            'ShowWindow': ([wt.HWND, ctypes.c_int], wt.BOOL),
            'FlashWindowEx': ([ctypes.POINTER(_FlashInfo)], wt.BOOL),
            'GetWindowLongPtrW': ([wt.HWND, ctypes.c_int], ctypes.c_ssize_t),
        }
        for name, (args, result) in signatures.items():
            func = getattr(u, name)
            func.argtypes, func.restype = args, result
        self.dwm = ctypes.WinDLL('dwmapi')
        for name in ('DwmGetWindowAttribute', 'DwmSetWindowAttribute'):
            func = getattr(self.dwm, name)
            func.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
            func.restype = ctypes.c_long

    def inspect(self, hwnd):
        u = self.user32
        if not hwnd or not u.IsWindow(hwnd):
            return None
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = wt.RECT()
        if not pid.value or not u.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        buf = ctypes.create_unicode_buffer(u.GetWindowTextLengthW(hwnd)+1)
        u.GetWindowTextW(hwnd, buf, len(buf))
        return WindowInfo(int(hwnd), pid.value, buf.value.strip(),
                          (rect.left, rect.top, rect.right, rect.bottom),
                          bool(u.IsIconic(hwnd)), bool(u.IsWindowVisible(hwnd)))

    def enumerate(self):
        result = []
        @self.callback_type
        def visit(hwnd, _):
            w = self.inspect(hwnd)
            if w and w.visible and w.title:
                width, height = w.rect[2]-w.rect[0], w.rect[3]-w.rect[1]
                if w.minimized or (width >= 200 and height >= 120):
                    result.append(w)
            return True
        if not self.user32.EnumWindows(visit, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        return result

    def is_topmost(self, hwnd):
        return bool(self.user32.GetWindowLongPtrW(hwnd, -20) & 8)

    def read_border(self, hwnd):
        color = wt.DWORD()
        hr = self.dwm.DwmGetWindowAttribute(hwnd, 34, ctypes.byref(color), ctypes.sizeof(color))
        return color.value if hr == 0 else None  # Win10/无 DWM 时退回有限 FlashWindowEx

    def write_border(self, hwnd, color):
        value = wt.DWORD(color)
        return self.dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(value), ctypes.sizeof(value)) == 0

    def flash(self, hwnd, stop=False):
        info = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 0 if stop else 3, 0 if stop else 3, 160)
        self.user32.FlashWindowEx(ctypes.byref(info))

    def bring_forward(self, window):
        if window.minimized:
            self.user32.ShowWindow(window.hwnd, 9)  # SW_RESTORE，只应由用户主动定位触发
        # HWND_TOP（不是 TOPMOST），NOACTIVATE；只尝试一次前置，不 attach 输入线程/强抢焦点。
        self.user32.SetWindowPos(window.hwnd, 0, 0, 0, 0, 0, 0x0013)
        self.user32.SetForegroundWindow(window.hwnd)
        return self.user32.GetForegroundWindow() == window.hwnd


def enumerate_windows():
    return NativeWindowAPI().enumerate()


def inspect_window(hwnd):
    return NativeWindowAPI().inspect(hwnd)


def validate_window(expected, current):
    if not expected.hwnd:
        raise WindowUnavailable('未找到本次录制浏览器窗口，请刷新或重新打开演示浏览器。')
    if current is None:
        raise WindowUnavailable('选定窗口已失踪或关闭；不会改录主屏，请重新选择。')
    if current.pid != expected.pid:
        raise WindowUnavailable('窗口 HWND 的 PID 归属已改变；不会录制其他进程。')
    if current.minimized:
        raise WindowUnavailable('选定窗口已最小化；请点“定位 / 高亮”恢复窗口后再录制。')
    if not current.visible:
        raise WindowUnavailable('选定窗口已隐藏；请恢复窗口后再录制。')
    l, t, r, b = current.rect
    if l <= -30000 or t <= -30000 or r-l < 2 or b-t < 2:
        raise WindowUnavailable('选定窗口没有可用的物理像素区域。')
    return current


def capture_window(expected, reader=None):
    return validate_window(expected, (reader or inspect_window)(expected.hwnd))


def window_region(window):
    l, t, r, b = window.rect
    width, height = r-l, b-t
    return f'{width-width%2}x{height-height%2}+{l}+{t}'


class WindowHighlight:
    """有限期视觉状态租约；计时线程恢复原始边框/闪烁，不改配置/注册表。"""
    def __init__(self, window, duration_ms=1300, api=None):
        self.api = api or NativeWindowAPI()
        self.window = window
        self.active = False
        self.border_changed = False
        self.foreground = False
        self.restore_error = ''
        self._lock = threading.Lock()
        self._timer = None
        current = self.api.inspect(window.hwnd)
        if current is None or current.pid != window.pid or not window.hwnd:
            raise WindowUnavailable('绑定浏览器窗口已失踪或 PID 已改变；未定位其他窗口。')
        self._old_border = self.api.read_border(window.hwnd)
        self.active = True
        try:
            self.foreground = self.api.bring_forward(current)
            if self._old_border is not None:
                self.border_changed = self.api.write_border(window.hwnd, 0x002E10C8)
            self.api.flash(window.hwnd)
            self._timer = threading.Timer(max(100, min(3000, duration_ms))/1000, self.cancel)
            self._timer.daemon = True
            self._timer.start()
        except Exception:
            self.cancel()
            raise

    def cancel(self):
        with self._lock:
            if not self.active:
                return
            if self._timer:
                self._timer.cancel()
            try:
                current = self.api.inspect(self.window.hwnd)
                if current and current.pid == self.window.pid:
                    if self.border_changed and not self.api.write_border(self.window.hwnd, self._old_border):
                        self.restore_error = 'DWM 边框自动还原失败'
                    self.api.flash(self.window.hwnd, stop=True)
            except Exception as exc:
                self.restore_error = str(exc)
            finally:
                self.active = False


def locate_window(window, duration_ms=1300):
    return WindowHighlight(window, duration_ms)
