# -*- coding: utf-8 -*-
"""系统托盘（可选功能）。

设计原则：**托盘是增值项，不是必需项。**
交付给别人的电脑可能没有 pystray/Pillow，所以：
  - 导入失败时 tray_available() 返回 False，界面上把托盘开关置灰，其余功能照常；
  - 托盘菜单项通过回调交给界面执行，托盘只负责显示状态与转发点击；
  - 不在托盘里做任何隐蔽操作，所有动作与界面按钮一致。

托盘提供的三项：
  1. 显示/隐藏主窗口（录制中把窗口收起来不影响录制）
  2. 结束录制并生成材料
  3. 退出（若在录制会先确认）
图标为程序内绘制的红色圆点，不依赖外部图片文件。
"""
from __future__ import annotations

import threading

_IMPORT_ERROR = None
try:
    import pystray
    from PIL import Image, ImageDraw
    _TRAY_OK = True
except Exception as exc:                               # noqa: BLE001
    pystray = None
    _TRAY_OK = False
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

ICON_SIZE = 64


def tray_available():
    """托盘是否可用（缺 pystray/Pillow 时为 False，界面据此置灰开关）。"""
    return _TRAY_OK


def tray_unavailable_reason():
    return _IMPORT_ERROR


def make_icon_image(recording=False):
    """画一个简单的图标：红色圆点（录制中为实心亮红，空闲为空心深红）。"""
    img = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = 8
    box = (pad, pad, ICON_SIZE - pad, ICON_SIZE - pad)
    if recording:
        d.ellipse(box, fill=(200, 16, 46, 255))
        d.ellipse((pad + 14, pad + 14, ICON_SIZE - pad - 14, ICON_SIZE - pad - 14),
                  fill=(255, 255, 255, 255))
    else:
        d.ellipse(box, outline=(140, 14, 30, 255), width=6)
        d.ellipse((pad + 16, pad + 16, ICON_SIZE - pad - 16, ICON_SIZE - pad - 16),
                  fill=(140, 14, 30, 255))
    return img


class TrayController:
    """把托盘封装成一个可控对象；所有动作通过 ui 回调执行（保证与界面一致）。"""

    def __init__(self, ui, log=print):
        self.ui = ui                    # 需实现 root、show_window/hide_window/stop/quit_app
        self.log = log
        self.icon = None
        self._recording = False
        self._thread = None

    def start(self):
        if not _TRAY_OK:
            self.log(f"[warn] 托盘不可用（{_IMPORT_ERROR}），界面其余功能不受影响")
            return False
        try:
            menu = pystray.Menu(
                pystray.MenuItem("显示主窗口", lambda *_: self._dispatch("show_window"), default=True),
                pystray.MenuItem("隐藏主窗口", lambda *_: self._dispatch("hide_window")),
                pystray.Menu.SEPARATOR,
                # 动作项文字固定，不随状态改名（否则看起来像状态标签而不是可点动作）；
                # 未录制时置灰表示不可用。
                pystray.MenuItem("结束录制并生成材料", lambda *_: self._dispatch("stop"),
                                 enabled=lambda item: self._recording),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda item: self._status_label(), None, enabled=False),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出程序", lambda *_: self._dispatch("quit_app")),
            )
            self.icon = pystray.Icon("teach_ai_recorder", make_icon_image(False),
                                     "Teach AI Anything · 教 AI 一切", menu)
            self._thread = threading.Thread(target=self.icon.run, name="tray", daemon=True)
            self._thread.start()
            self.log("[托盘] 已启动（关闭窗口会最小化到托盘，录制不中断）")
            return True
        except Exception as exc:                       # noqa: BLE001
            self.log(f"[warn] 托盘启动失败：{type(exc).__name__}: {exc}")
            self.icon = None
            return False

    def _dispatch(self, method):
        """pystray runs off the Tk thread; never execute UI actions there."""
        import threading as _threading
        def invoke():
            try:
                getattr(self.ui, method)()
            except Exception as exc:
                from tkinter import messagebox
                text = f"托盘操作失败（{method}）：{type(exc).__name__}: {exc}"
                self.log(text)
                self.ui.v_status.set(text)
                messagebox.showerror("托盘操作失败", text, parent=self.ui.root)
        # Direct calls from Tk (including accessibility/test callers) are
        # already safe; real tray callbacks are always delivered with after.
        if _threading.current_thread() is _threading.main_thread():
            invoke()
            return
        try:
            self.ui.root.after(0, invoke)
        except Exception as exc:
            text = f"托盘操作无法交给主窗口（{method}）：{type(exc).__name__}: {exc}"
            self.notify(text)
            # The Tk loop may be gone, so even the UI log can fail. Surface
            # that scheduling error instead of silently dropping the action.
            try:
                self.log(text)
            finally:
                raise RuntimeError(text) from exc

    def _status_label(self):
        return "状态：正在录制 · 已收进托盘" if self._recording else "状态：空闲"

    def set_recording(self, recording: bool):
        """录制状态变化时更新图标、提示文字与菜单可用性。"""
        self._recording = bool(recording)
        if not self.icon:
            return
        try:
            self.icon.icon = make_icon_image(self._recording)
            self.icon.title = ("Teach AI Anything · 教 AI 一切 · 正在录制"
                               if self._recording else "Teach AI Anything · 教 AI 一切 · 空闲")
            self.icon.update_menu()
        except Exception:                              # noqa: BLE001
            pass

    def notify(self, msg, title="Teach AI Anything"):
        if not self.icon:
            return
        try:
            self.icon.notify(msg, title)
        except Exception:                              # noqa: BLE001
            pass

    def stop(self):
        if self.icon:
            try:
                self.icon.stop()
            except Exception:                          # noqa: BLE001
                pass
            self.icon = None
