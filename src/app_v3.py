# -*- coding: utf-8 -*-
"""Teach AI Anything · 教 AI 一切 · 界面（白色主题，三步流程）

DPI 关键点（高分屏不糊的前提）：
  必须在创建任何窗口之前把进程设为「每显示器 DPI 感知」，否则 Windows 会把整个界面
  按缩放比例位图拉伸，界面发虚、录屏也会被记成更小的逻辑分辨率。
  设好之后 Tk 的 scaling 会自动跟随真实 DPI，字号用「点」就自然清晰；
  但 padding/size 这类像素值不会自动缩放，统一用 S() 乘缩放比。

另含「本机是否转写」适配开关：业务人员电脑跑不动模型就选「否」，
只带原声回去，在性能机运行 补转录.bat 补出文本。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import BooleanVar, StringVar, Tk, filedialog, messagebox, ttk

from keepalive import PreventSleep, RecordingWatchdog, disk_free_mb
from tray import TrayController, tray_available, tray_unavailable_reason
from window_binding import (PRIMARY_LABEL, WindowChoice, WindowUnavailable,
                            build_window_choices, enumerate_windows, inspect_window,
                            locate_window, validate_window, window_region)

def app_dir():
    """本工具所在的"实体"目录（见 paths.py 的说明）。

    ⚠️ 冻结成 EXE 后 `__file__` 指向 PyInstaller 解包出来的 _internal\\ 里，
    **不是** exe 所在目录；必须用 sys.executable，否则随包的 ffmpeg.exe、
    sessions 目录都会定位错（开发机上因 PATH 里有 ffmpeg 而看不出问题）。
    """
    from paths import app_dir as _app_dir
    return _app_dir()


APP_DIR = app_dir()
DEFAULT_ROOT = APP_DIR / "sessions"

# 单实例：再次双击启动器不再开第二个程序，而是把已运行的窗口叫回来。
# 为什么需要：Win11 会把新托盘图标默认收进「隐藏的图标」抽屉，用户从任务栏
# 看不到图标时，会以为关窗口后程序没了；这条退路让他们随时能把窗口叫回来。
IPC_HOST = "127.0.0.1"
IPC_PORT = 19333                                   # 首选端口；兼容旧代码引用
IPC_PORTS = (19333, 19334, 19335, 19336, 19337)    # 候选端口，逐个试绑，避免冲突
IPC_SHOW = b"SHOW\n"
IPC_PONG = b"RECORDER"                             # 握手回执：用来区分"自己人"与"别人的程序"
DEFAULT_START_URL = os.environ.get("TEACH_AI_START_URL", "about:blank")
PROFILE_DIR = APP_DIR / "_rec_browser_profile"
PORT = 9333


# ---------------------------------------------------------------- DPI 感知
def enable_dpi_awareness():
    """必须在 Tk() 之前调用。返回实际生效的模式，便于界面/日志显示。"""
    try:
        # -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2（Win10 1703+，最佳）
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per_monitor_v2"
    except Exception:                                     # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)     # PROCESS_PER_MONITOR_DPI_AWARE
        return "per_monitor"
    except Exception:                                     # noqa: BLE001
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()          # 系统级（较早系统）
        return "system"
    except Exception:                                     # noqa: BLE001
        pass
    return "none"


DPI_MODE = enable_dpi_awareness()


def system_dpi():
    u = ctypes.windll.user32
    dc = u.GetDC(0)
    try:
        return ctypes.windll.gdi32.GetDeviceCaps(dc, 88)   # LOGPIXELSX
    finally:
        u.ReleaseDC(0, dc)


SCALE = max(1.0, system_dpi() / 96.0)


def S(px: float) -> int:
    """把设计像素换算成当前 DPI 下的真实像素（padding/size 用）。"""
    return int(round(px * SCALE))


def primary_monitor_region():
    """主显示器的物理像素区域，形如 3840x2160+0+0（多显示器时不要用整个虚拟桌面）。"""
    u = ctypes.windll.user32
    w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    if w <= 0 or h <= 0:
        return None
    return f"{w - w % 2}x{h - h % 2}+0+0"


def virtual_desktop_info():
    u = ctypes.windll.user32
    return {
        "monitors": u.GetSystemMetrics(80),
        "virtual": (u.GetSystemMetrics(78), u.GetSystemMetrics(79)),
        "virtual_origin": (u.GetSystemMetrics(76), u.GetSystemMetrics(77)),
        "primary": (u.GetSystemMetrics(0), u.GetSystemMetrics(1)),
    }


# ---------------------------------------------------------------- 主题（清晰步骤配色）
# 柔和玫瑰色做品牌主色；红色只留给「正在录制」，绿色只表示「已完成/可以发送」，
# 演示者扫一眼颜色就知道现在处在哪一步，不用读字。
BG = "#F7F4F6"          # 页面底（暖灰）
CARD = "#FFFFFF"        # 卡片
BORDER = "#E7E1E5"
FG = "#1F2328"          # 主文字
FG_DIM = "#6B6470"      # 次要文字
ACCENT = "#B4416E"      # 品牌玫瑰色（步骤编号 / 主按钮）
ACCENT_DARK = "#93325A"
ACCENT_BG = "#FBEFF4"   # 浅玫瑰底
REC = "#D92D20"         # 录制中
REC_BG = "#FEF3F2"
OK = "#12805C"
OK_DARK = "#0B6347"
OK_BG = "#ECFDF3"
WARN = "#B54708"
WARN_BG = "#FFF6E5"
IDLE_BG = "#F2EFF1"
BTN_BG = "#F6F1F4"
LOG_ALT = "#FAFAFB"

FONT = ("Microsoft YaHei UI", 11)
FONT_B = ("Microsoft YaHei UI", 11, "bold")
FONT_H = ("Microsoft YaHei UI", 17, "bold")
FONT_CARD = ("Microsoft YaHei UI", 12, "bold")
FONT_BIG = ("Microsoft YaHei UI", 13, "bold")
FONT_SMALL = ("Microsoft YaHei UI", 10)
FONT_MONO = ("Consolas", 22, "bold")
FONT_LOG = ("Microsoft YaHei UI", 9)

# 常见网页操作主题示例；下拉可选，也能自己输入。
COMMON_TOPICS = (
    "新建记录与表单填写", "筛选查询与导出报表", "审批流与状态变更", "批量导入与数据核对",
    "后台配置与权限管理", "多标签页跨系统录入", "工单流转与回复", "日常数据巡检",
)
# 转写热词：可填写你的行业专有名词，帮助语音转文字更准。
DEFAULT_HOTWORDS = ("仪表盘,筛选条件,导出报表,审批流,状态字段,列表页,详情页,弹窗,提交,保存,分页,接口,工作台")

# 右侧录制控制台的几种状态：(横幅文字, 文字色, 底色)
PHASES = {
    "idle": ("还没开始录制", FG_DIM, IDLE_BG),
    "starting": ("正在准备采集，请稍候…", WARN, WARN_BG),
    "recording": ("●  正在录制", REC, REC_BG),
    "processing": ("正在整理材料，请稍候…", WARN, WARN_BG),
    "done": ("✔  录好了！还差最后一步", OK, OK_BG),
    "warn": ("⚠  已打包，采集完整性需先查看", WARN, WARN_BG),
    "failed": ("⚠  没能生成压缩包", WARN, WARN_BG),
}
IDLE_TIP = "录完会自动打包好，按这里的提示发给分析人员就行，不用自己压缩文件。"
TIPS_TEXT = "讲字段时把鼠标悬停在字段上即可，无需转圈"
ADV_CLOSED = "⚙ 高级设置与材料详情（一般不用改）"
ADV_OPEN = "▾ 收起高级设置"
RECORDING_TIP = ("正在录制。请切到系统窗口，边操作边讲解；本窗口可以最小化。"
                 "讲完回来点“结束录制并打包”。")


def list_windows():
    """兼容旧接口 [(标题, rect)]，不再把同名窗口去重。UI 使用有 PID/HWND 的枚举。"""
    return [(w.title, w.rect) for w in enumerate_windows() if not w.minimized]


class RecordApp:
    def __init__(self, root: Tk):
        self.root = root
        root.title("业务教学录制助手")
        root.configure(bg=BG)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w = min(S(1000), sw - S(40))
        h = min(S(680), sh - S(56))
        root.geometry(f"{w}x{h}+{max(0, (sw-w)//2)}+{max(0, (sh-h)//3)}")
        root.minsize(min(S(820), w), min(S(540), h))

        self.browser = None
        self.runner = None
        self.out_dir: Path | None = None
        self.windows = []
        self.window_choices = []
        self._window_browser_pid = None
        self._window_highlight = None
        self._recording_window = None
        self._recording_window_warning = ""
        self.archive_path: Path | None = None
        self._recording_recorder_name = ""
        self._is_starting = False
        self._start_thread = None
        self._start_results = queue.Queue()
        self._start_generation = 0
        self._start_poll_id = None
        self._live_poll_id = None
        self._live_capture_notice = ""
        self._live_display_error = ""
        self._capture_stop_pending = None
        self._capture_stop_poll_id = None
        self._advanced_open = False
        self.pump_stop = threading.Event()
        self._started = 0.0
        self.sleep_guard = PreventSleep(log=self.logline)
        self.watchdog = None
        self.tray = None
        self.ipc_sock = None
        self.ipc_port = None
        self.browser_port = PORT        # 打开浏览器时会换成实际可用端口
        self._really_quit = False
        self._quit_pending = False
        self._stop_thread = None
        self._stop_results = queue.Queue()
        self._log_messages = queue.Queue()

        self._mic_ok = False
        self._mic_device = None
        self._mic_generation = 0
        self._mic_ok_generation = None
        self._mic_pending = None
        self._mic_results = queue.Queue()
        self._mic_poll_id = None
        self._phase = "idle"
        self._blink = False
        self._grown_by = 0
        self.v_title = StringVar(value="")
        self.v_recorder_name = StringVar(value="")
        self.v_delivery = StringVar(value=IDLE_TIP)
        self.v_url = StringVar(value=DEFAULT_START_URL)
        self.v_root = StringVar(value=str(DEFAULT_ROOT))
        self.v_win = StringVar(value="（主屏整屏）")
        self.v_mic = StringVar()
        self.v_hot = StringVar(value=DEFAULT_HOTWORDS)
        self.v_rec = BooleanVar(value=True)
        self.v_vals = BooleanVar(value=True)
        self.v_bodies = BooleanVar(value=True)
        self.v_local_asr = BooleanVar(value=False)
        self.v_tray = BooleanVar(value=True)
        self.v_clock = StringVar(value="00:00:00")
        self.v_miccheck = StringVar(value="未测试")
        self.v_status = StringVar(value="准备就绪。")
        self.v_stats = StringVar(value="")

        self._style()
        self._build()
        self._fit_height_to_content()
        self._refresh_steps()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.refresh_mics()
        self.refresh_windows()
        self._set_ready_status()
        self.root.after(400, self.tick)
        self._live_poll_id = self.root.after(400, self.pump)
        self.root.after(300, self.start_tray_if_wanted)
        self.start_ipc()

    # ---------------- 托盘 ----------------

    def start_tray_if_wanted(self):
        """启动托盘（不可用时自动跳过，不影响录制）。"""
        if not self.v_tray.get():
            return
        self.tray = TrayController(self, log=self.logline)
        if not self.tray.start():
            self.v_tray.set(False)
            self.cb_tray.configure(state="disabled")
            self.logline(f"托盘不可用（{tray_unavailable_reason()}），"
                         f"已自动关闭该选项；录制与其他功能不受影响。")
        else:
            self.btn_tray.configure(text="收进托盘",
                                    command=self.hide_window)
            # 实测（本机 Win11）：新托盘图标默认被收进「隐藏的图标」抽屉，
            # 任务栏上看不见。所以必须告诉用户怎么找回来，并给出备用入口。
            self.logline("托盘已启用：录制中关窗口会收进托盘、不停止录制。"
                         "Windows 11 可能把图标收进「隐藏的图标」抽屉（点任务栏的 ^ 或在"
                         "任务栏设置里固定）；找不到时，重新双击桌面“业务教学录制助手”图标即可把窗口叫回来。")

    def show_window(self):
        def _do():
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        self.root.after(0, _do)

    # ---------------- 单实例：把已运行的窗口叫回来 ----------------

    def start_ipc(self, ports=(19333, 19334, 19335, 19336, 19337)) -> bool:
        """在若干候选端口里找一个能用的，监听"把窗口叫回来"的请求。

        为什么不能只绑一个固定端口：
          1) 同事电脑上 19333 可能被别的软件占着（端口冲突很常见）；
          2) 更糟的是"端口被占"和"已有实例在跑"这两种情况**从绑定失败上分不出来**——
             旧写法一律当成"已有实例"，于是进程静默退出，用户看到的就是"双击没反应"。
        所以改成：先逐个端口试着绑；只有真的连上并握手成功，才算"已有实例"。
        """
        self.ipc_sock = None
        for port in ports:
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind((IPC_HOST, port))
                srv.listen(4)
                self.ipc_sock = srv
                self.ipc_port = port
                break
            except OSError:
                continue
        if not self.ipc_sock:
            self.ipc_port = None
            return False

        def _serve():
            while not self._really_quit:
                try:
                    conn, _ = srv.accept()
                    # 注意：回执必须在 with 块内发，否则 socket 已关闭，客户端收到空包，
                    # 会误判成"不是自己人"从而重复开窗口。
                    with conn:
                        try:
                            data = conn.recv(64)
                            if data.strip().upper() == b"SHOW":
                                conn.sendall(IPC_PONG)      # 先回执，证明"是自己人"
                                self.show_window()
                        except OSError:
                            pass
                except OSError:
                    break
                except Exception:                          # noqa: BLE001
                    continue

        threading.Thread(target=_serve, name="ipc", daemon=True).start()
        return True

    def stop_ipc(self):
        if getattr(self, "ipc_sock", None):
            try:
                self.ipc_sock.close()
            except Exception:                              # noqa: BLE001
                pass
            self.ipc_sock = None

    def hide_window(self):
        def _do():
            self.root.withdraw()
            playing = bool(self.runner and self.runner.state == "recording")
            self.logline(f"已收进托盘，程序仍在后台{'录制' if playing else '运行'}；"
                         f"双击托盘图标可重新打开窗口。")
            if self.tray:
                self.tray.notify("已收进托盘，录制继续" if playing else "已收进托盘")
        self.root.after(0, _do)

    # ---------------- 保活 ----------------

    def start_keepalive(self):
        """录制开始时：阻止睡眠 + 启动自检 + 托盘切到「录制中」。

        这三件事集中在一处，避免状态漂移（曾出现「托盘显示录制中但已停止」）。
        """
        self.sleep_guard.start()
        proc_getter = (lambda: self.runner.av.proc
                       if (self.runner and self.runner.av) else None)
        self.watchdog = RecordingWatchdog(
            proc_getter, self.out_dir, int(time.time() * 1000),
            interval=15.0, min_free_mb=800, log=self.logline).start()
        if self.tray:
            self.tray.set_recording(True)

    def stop_keepalive(self):
        """录制结束：恢复睡眠策略 + 停自检 + 托盘切回「空闲」。"""
        self.sleep_guard.stop()
        if self.tray:
            self.tray.set_recording(False)
        info = None
        if self.watchdog:
            self.watchdog.stop()
            info = self.watchdog.summary()
            self.watchdog = None
        return info

    def _set_ready_status(self):
        try:
            from rec_browser import find_browser
            name = find_browser().split("\\")[-1]
        except Exception as exc:                          # noqa: BLE001
            self.v_status.set(f"未找到 Chrome / Edge：{exc}")
            self.btn_open.configure(state="disabled")
            return
        v = virtual_desktop_info()
        tip = "按 1 → 2 → 3 的顺序来：填好姓名，打开系统登录、试一下麦克风，就可以开始录了。"
        if v["monitors"] > 1:
            tip += " 你有多块屏幕，请确认“录哪里”选的是系统窗口。"
        self.v_status.set(tip)

    # ---------------- 主题 ----------------

    def _style(self):
        st = ttk.Style(self.root)
        try:
            st.theme_use("clam")
        except Exception:                                 # noqa: BLE001
            pass
        line = "#D9CFD5"
        st.configure(".", background=BG, foreground=FG, font=FONT, bordercolor=line,
                     lightcolor=BG, darkcolor=BG, focuscolor=ACCENT, troughcolor=BG)
        st.configure("TFrame", background=BG)
        st.configure("Card.TFrame", background=CARD)
        st.configure("TLabel", background=BG, foreground=FG, font=FONT)
        st.configure("Card.TLabel", background=CARD, foreground=FG, font=FONT)
        st.configure("Field.TLabel", background=CARD, foreground=FG, font=FONT_B)
        st.configure("Dim.TLabel", background=CARD, foreground=FG_DIM, font=FONT)
        st.configure("Hint.TLabel", background=CARD, foreground=FG_DIM, font=FONT_SMALL)
        st.configure("Sub.TLabel", background=BG, foreground=FG_DIM, font=FONT)
        st.configure("Status.TLabel", background=BG, foreground=FG_DIM, font=FONT_SMALL)
        st.configure("CardTitle.TLabel", background=CARD, foreground=FG, font=FONT_CARD)
        st.configure("Step.TLabel", background=CARD, foreground=FG, font=FONT)
        st.configure("Clock.TLabel", background=CARD, foreground=FG, font=FONT_MONO)

        def button(name, bg, fg, font, pad, active, border=None, disabled_bg="#F1EDF0",
                   disabled_fg="#A9A1A7"):
            outlined = border is not None and border != bg
            border = border or bg
            st.configure(name, background=bg, foreground=fg, font=font, padding=pad,
                         bordercolor=border, lightcolor=bg, darkcolor=bg,
                         relief="solid" if outlined else "flat", borderwidth=1,
                         anchor="center")
            st.map(name,
                   background=[("disabled", disabled_bg), ("pressed", active), ("active", active)],
                   lightcolor=[("disabled", disabled_bg), ("pressed", active), ("active", active)],
                   darkcolor=[("disabled", disabled_bg), ("pressed", active), ("active", active)],
                   bordercolor=[("disabled", "#E6E0E4")],
                   foreground=[("disabled", disabled_fg)])

        small, big = (S(12), S(6)), (S(16), S(10))
        button("TButton", BTN_BG, FG, FONT_B, small, "#FBF4F7", border=line)
        button("Soft.TButton", ACCENT_BG, ACCENT_DARK, FONT_B, small, "#F6DCE7", border="#EBC3D4")
        button("Big.TButton", BTN_BG, FG, FONT_BIG, big, "#FBF4F7", border=line)
        button("Accent.TButton", ACCENT, "#FFFFFF", FONT_BIG, big, ACCENT_DARK,
               disabled_bg="#EAD7DF", disabled_fg="#FFFFFF")
        button("Stop.TButton", BTN_BG, REC, FONT_BIG, big, REC_BG, border="#F1B8B2")
        button("StopActive.TButton", REC, "#FFFFFF", FONT_BIG, big, "#B42318")
        button("Send.TButton", OK, "#FFFFFF", FONT_BIG, big, OK_DARK)
        button("Link.TButton", BG, FG_DIM, FONT_SMALL, (S(6), S(3)), "#EFE9ED", border=BG)

        field = dict(fieldbackground="#FFFFFF", foreground=FG, bordercolor=line,
                     lightcolor="#FFFFFF", darkcolor="#FFFFFF", padding=(S(6), S(4)),
                     arrowcolor=FG_DIM, insertcolor=FG)
        st.configure("TEntry", **field)
        st.configure("TCombobox", **field)
        focus = [("focus", ACCENT)]
        st.map("TEntry", bordercolor=focus, lightcolor=focus,
               fieldbackground=[("disabled", "#F3F0F2")], foreground=[("disabled", FG_DIM)])
        st.map("TCombobox", bordercolor=focus, lightcolor=focus,
               fieldbackground=[("disabled", "#F3F0F2"), ("readonly", "#FFFFFF")],
               foreground=[("disabled", FG_DIM)],
               selectbackground=[("readonly", "#FFFFFF")],
               selectforeground=[("readonly", FG)],
               background=[("active", ACCENT_BG)])
        self.root.option_add("*TCombobox*Listbox.font", FONT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT_BG)
        self.root.option_add("*TCombobox*Listbox.selectForeground", FG)
        # clam 的勾选框/箭头按固定像素画，高分屏上会小得看不清，这里按 DPI 放大。
        st.configure("TRadiobutton", background=BG, foreground=FG, font=FONT,
                     indicatorsize=S(13), indicatormargin=(0, 0, S(6), 0))
        st.map("TRadiobutton", background=[("active", BG)])
        st.configure("TCheckbutton", background=BG, foreground=FG, font=FONT,
                     indicatorsize=S(13), indicatormargin=(0, 0, S(6), 0))
        st.configure("TCombobox", arrowsize=S(12))
        st.configure("TScrollbar", arrowsize=S(12))
        st.map("TCheckbutton", background=[("active", BG)])
        st.configure("Treeview", background="#FFFFFF", fieldbackground="#FFFFFF",
                     foreground=FG, font=FONT_LOG, rowheight=S(20), bordercolor=BORDER)
        st.configure("Treeview.Heading", font=FONT_B, background=IDLE_BG, foreground=FG)
        st.configure("TLabelframe", background=CARD, bordercolor=BORDER)
        st.configure("TSeparator", background=BORDER)

    def _card(self, parent, number, title):
        """白色卡片：细边框 + 编号徽标 + 标题 + 右侧进度标签。"""
        outer = tk.Frame(parent, bg=CARD, highlightthickness=1, bd=0,
                         highlightbackground=BORDER, highlightcolor=BORDER)
        inner = ttk.Frame(outer, style="Card.TFrame", padding=(S(14), S(10), S(14), S(12)))
        inner.pack(fill="both", expand=True)
        head = ttk.Frame(inner, style="Card.TFrame")
        head.pack(fill="x", pady=(0, S(8)))
        num = tk.Label(head, text=number, bg=ACCENT, fg="#FFFFFF", font=FONT_B,
                       width=2, bd=0, padx=0, pady=0)
        num.pack(side="left")
        ttk.Label(head, text=title, style="CardTitle.TLabel").pack(side="left", padx=(S(8), 0))
        badge = tk.Label(head, text="", bg=CARD, fg=FG_DIM, font=FONT_SMALL,
                         padx=S(8), pady=S(1), bd=0)
        badge.pack(side="right")
        return inner, outer, num, badge

    def _build(self):
        # ---- 顶栏：名字 + 一句话说明 + 当前状态胶囊 ----
        head = tk.Frame(self.root, bg=ACCENT)
        head.pack(fill="x")
        hin = tk.Frame(head, bg=ACCENT)
        hin.pack(fill="x", padx=S(18), pady=S(10))
        tk.Label(hin, text="业务教学录制助手", bg=ACCENT, fg="#FFFFFF", font=FONT_H
                 ).pack(side="left")
        tk.Label(hin, text="像教新员工一样操作系统同时讲解，后台会录制声音、屏幕和网页操作",
                 bg=ACCENT, fg="#F7DCE7", font=FONT, wraplength=S(430), justify="left"
                 ).pack(side="left", padx=(S(14), 0), pady=(S(4), 0))
        self.lb_phase_pill = tk.Label(hin, text="准备中", bg="#FFFFFF", fg=ACCENT_DARK,
                                      font=FONT_B, padx=S(12), pady=S(2), bd=0)
        self.lb_phase_pill.pack(side="right")

        body = ttk.Frame(self.root, padding=(S(16), S(12), S(16), S(8)))
        body.pack(fill="both", expand=True)
        cols = ttk.Frame(body)
        cols.pack(fill="x")
        cols.columnconfigure(0, weight=11, uniform="cols")
        cols.columnconfigure(1, weight=9, uniform="cols")
        left = ttk.Frame(cols)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, S(12)))

        # ---- 第 1 步：姓名 + 主题 ----
        c1, w1, self.step1_num, self.step1_badge = self._card(left, "1", "填写姓名和本次主题")
        w1.pack(fill="x")
        f1 = ttk.Frame(c1, style="Card.TFrame")
        f1.pack(fill="x")
        f1.columnconfigure(1, weight=1)
        ttk.Label(f1, text="你的姓名", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        self.entry_recorder_name = ttk.Entry(f1, textvariable=self.v_recorder_name, width=16,
                                             font=FONT)
        self.entry_recorder_name.grid(row=0, column=1, sticky="w", padx=(S(10), 0))
        ttk.Label(f1, text="本次讲什么", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", pady=(S(8), 0))
        self.entry_title = ttk.Combobox(f1, textvariable=self.v_title, values=COMMON_TOPICS,
                                        height=len(COMMON_TOPICS), font=FONT)
        self.entry_title.grid(row=1, column=1, sticky="ew", padx=(S(10), 0), pady=(S(8), 0))
        ttk.Label(f1, text="点右边小箭头选常用主题，也可以直接输入", style="Hint.TLabel").grid(
            row=2, column=1, sticky="w", padx=(S(10), 0), pady=(S(3), 0))
        self.entry_recorder_name.bind("<Return>", lambda e: self.entry_title.focus_set())

        # ---- 第 2 步：登录系统 + 麦克风 + 录哪里 ----
        c2, w2, self.step2_num, self.step2_badge = self._card(left, "2", "登录系统 · 试麦克风")
        w2.pack(fill="x", pady=(S(10), 0))
        r2 = ttk.Frame(c2, style="Card.TFrame")
        r2.pack(fill="x")
        self.btn_open = ttk.Button(r2, text="打开系统登录页", style="Soft.TButton",
                                   command=self.open_browser)
        self.btn_open.pack(side="left")
        self.btn_locate = ttk.Button(r2, text="找回录制窗口", command=self.locate_browser_window,
                                     state="disabled")
        self.btn_locate.pack(side="left", padx=(S(8), 0))
        ttk.Label(c2, text="会弹出一个浏览器，在里面登录好就行。", style="Hint.TLabel"
                  ).pack(anchor="w", pady=(S(4), S(8)))
        g = ttk.Frame(c2, style="Card.TFrame")
        g.pack(fill="x")
        g.columnconfigure(1, weight=1)
        ttk.Label(g, text="麦克风", style="Field.TLabel").grid(row=0, column=0, sticky="w")
        self.cb_mic = ttk.Combobox(g, textvariable=self.v_mic, state="readonly", width=10,
                                   font=FONT)
        self.cb_mic.grid(row=0, column=1, sticky="ew", padx=(S(10), S(6)))
        self.cb_mic.bind("<<ComboboxSelected>>", self._mic_changed)
        self.btn_mic_test = ttk.Button(g, text="试麦 3 秒", command=self.test_mic)
        self.btn_mic_test.grid(row=0, column=2, sticky="w")
        self.lb_mic = ttk.Label(g, textvariable=self.v_miccheck, style="Dim.TLabel")
        self.lb_mic.grid(row=0, column=3, sticky="w", padx=(S(8), 0))
        ttk.Label(g, text="录哪里", style="Field.TLabel").grid(
            row=1, column=0, sticky="w", pady=(S(8), 0))
        self.cb_win = ttk.Combobox(g, textvariable=self.v_win, state="readonly", width=10,
                                   font=FONT)
        self.cb_win.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(S(10), S(6)),
                         pady=(S(8), 0))
        self.btn_refresh_windows = ttk.Button(g, text="刷新", command=self.refresh_windows)
        self.btn_refresh_windows.grid(row=1, column=3, sticky="w", padx=(S(8), 0),
                                      pady=(S(8), 0))

        # ---- 第 3 步：录制控制台 ----
        c3, w3, self.step3_num, self.step3_badge = self._card(cols, "3", "开始录制 · 录完发送")
        w3.grid(row=0, column=1, sticky="nsew")
        self.lb_banner = tk.Label(c3, text="", font=FONT_BIG, anchor="w",
                                  padx=S(12), pady=S(6), bd=0)
        self.lb_banner.pack(fill="x")
        rclock = ttk.Frame(c3, style="Card.TFrame")
        rclock.pack(fill="x", pady=(S(4), S(4)))
        ttk.Label(rclock, text="已录", style="Dim.TLabel").pack(side="left", anchor="s",
                                                              pady=(0, S(7)))
        self.lb_clock = ttk.Label(rclock, textvariable=self.v_clock, style="Clock.TLabel")
        self.lb_clock.pack(side="left", padx=(S(8), 0))
        self.btn_start = ttk.Button(c3, text="▶  开始录制", style="Accent.TButton",
                                    command=self.start)
        self.btn_start.pack(fill="x")
        self.btn_stop = ttk.Button(c3, text="■  结束录制并打包", style="Stop.TButton",
                                   command=self.stop, state="disabled")
        self.btn_stop.pack(fill="x", pady=(S(6), 0))
        self.lb_delivery = ttk.Label(c3, textvariable=self.v_delivery, style="Step.TLabel",
                                     wraplength=S(320), justify="left")
        self.lb_delivery.pack(fill="x", pady=(S(8), S(6)))
        self.btn_archive = ttk.Button(c3, text="找到要发送的压缩包", style="Big.TButton",
                                      command=self.locate_archive, state="disabled")
        self.btn_archive.pack(fill="x")
        c3.bind("<Configure>", lambda e: self.lb_delivery.configure(
            wraplength=max(S(160), e.width - S(30))))

        # ---- 录制小贴士 ----
        self.lb_tips = tk.Label(body, text=TIPS_TEXT, bg=ACCENT_BG, fg=ACCENT_DARK, font=FONT,
                                anchor="w", justify="left", padx=S(14), pady=S(8), bd=0,
                                wraplength=S(900))
        self.lb_tips.pack(fill="x", pady=(S(10), 0))
        self.lb_tips.bind("<Configure>", lambda e: self.lb_tips.configure(
            wraplength=max(S(200), e.width - S(30))))

        # ---- 底栏：状态一行 + 高级设置入口 ----
        foot = ttk.Frame(body)
        foot.pack(fill="x", pady=(S(8), S(2)))
        self.btn_advanced = ttk.Button(foot, text=ADV_CLOSED, style="Link.TButton",
                                       command=self.toggle_advanced)
        self.btn_advanced.pack(side="right", anchor="n")
        self.lb_status = ttk.Label(foot, textvariable=self.v_status, style="Status.TLabel",
                                   wraplength=S(600), justify="left")
        self.lb_status.pack(side="left", fill="x", expand=True, anchor="w")
        self._wrap_labels = (self.lb_status,)
        foot.bind("<Configure>", lambda e: self.lb_status.configure(
            wraplength=max(S(180), e.width - self.btn_advanced.winfo_width() - S(20))))

        # 高级内容单独滚动；展开也不挤走姓名、录制和交接按钮。
        self.advanced_frame = ttk.Frame(body)
        canvas = tk.Canvas(self.advanced_frame, background=BG, highlightthickness=0,
                           height=S(130), yscrollincrement=S(18))
        self.advanced_canvas = canvas
        scroll = ttk.Scrollbar(self.advanced_frame, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y"); canvas.pack(side="left", fill="both", expand=True)
        advanced = ttk.Frame(canvas, padding=(S(6), S(6)))
        item = canvas.create_window((0, 0), window=advanced, anchor="nw")
        advanced.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))
        ttk.Label(advanced, text="以下设置一般不用改；有疑问请先问分析人员。",
                  style="Sub.TLabel").pack(anchor="w", pady=(0, S(4)))
        rurl = ttk.Frame(advanced); rurl.pack(fill="x")
        ttk.Label(rurl, text="登录网址").pack(side="left")
        ttk.Entry(rurl, textvariable=self.v_url).pack(side="left", fill="x", expand=True, padx=S(6))
        rroot = ttk.Frame(advanced); rroot.pack(fill="x", pady=S(4))
        ttk.Label(rroot, text="保存位置").pack(side="left")
        ttk.Entry(rroot, textvariable=self.v_root).pack(side="left", fill="x", expand=True, padx=S(6))
        ttk.Button(rroot, text="选择…", command=self.choose_root).pack(side="left")
        rhot = ttk.Frame(advanced); rhot.pack(fill="x", pady=S(4))
        ttk.Label(rhot, text="业务名词").pack(side="left")
        ttk.Entry(rhot, textvariable=self.v_hot).pack(side="left", fill="x", expand=True, padx=S(6))
        r6 = ttk.Frame(advanced); r6.pack(fill="x", pady=S(4))
        ttk.Label(r6, text="本机转文字").pack(side="left")
        ttk.Radiobutton(r6, text="否（推荐，交给分析人员处理）",
                        variable=self.v_local_asr, value=False).pack(side="left", padx=S(6))
        ttk.Radiobutton(r6, text="是（已装模型）", variable=self.v_local_asr, value=True).pack(side="left")
        r8 = ttk.Frame(advanced); r8.pack(fill="x", pady=S(4))
        ttk.Checkbutton(r8, text="录屏 + 录音", variable=self.v_rec).pack(side="left")
        ttk.Checkbutton(r8, text="记录输入框内容", variable=self.v_vals).pack(side="left", padx=S(12))
        ttk.Checkbutton(r8, text="记录请求 / 响应正文", variable=self.v_bodies).pack(side="left")
        r10 = ttk.Frame(advanced); r10.pack(fill="x", pady=S(4))
        self.cb_tray = ttk.Checkbutton(r10, text="关窗口时收进托盘，继续录制", variable=self.v_tray)
        self.cb_tray.pack(side="left")
        self.btn_tray = ttk.Button(r10, text="收进托盘", command=self.hide_window)
        self.btn_tray.pack(side="left", padx=S(8))
        r9 = ttk.Frame(advanced); r9.pack(fill="x", pady=S(4))
        self.btn_dir = ttk.Button(r9, text="打开材料文件夹", command=self.open_dir, state="disabled")
        self.btn_dir.pack(side="left")
        self.btn_md = ttk.Button(r9, text="看报告", command=lambda: self.open_file("report.md"), state="disabled")
        self.btn_md.pack(side="left", padx=S(6))
        self.btn_tl = ttk.Button(r9, text="看视频时间线", command=lambda: self.open_file("timeline.html"), state="disabled")
        self.btn_tl.pack(side="left", padx=S(6))
        ttk.Label(advanced, textvariable=self.v_stats, style="Sub.TLabel",
                  wraplength=S(760), justify="left").pack(anchor="w")
        self.log_frame = ttk.Frame(advanced)
        self.log_frame.pack(fill="x", pady=S(4))
        self.tree = ttk.Treeview(self.log_frame, columns=("t", "k", "d"), show="headings", height=5)
        for k, title, width in (("t", "时刻", S(70)), ("k", "类型", S(110)), ("d", "摘要", S(620))):
            self.tree.heading(k, text=title); self.tree.column(k, width=width, anchor="w")
        log_scroll = ttk.Scrollbar(self.log_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="x", expand=True)
        # Private bindtag before class bindings; never hijack main controls.
        tag = "RecorderDetailsWheel_" + str(id(self))
        for event_name in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind_class(tag, event_name, self._scroll_details)
        def bind_children(widget):
            widget.bindtags((tag,) + widget.bindtags())
            for child in widget.winfo_children():
                bind_children(child)
        bind_children(self.advanced_frame)

        self.v_recorder_name.trace_add("write", self._refresh_steps)
        self.v_mic.trace_add("write", self._mic_changed)
        self._set_phase("idle")

    # ---------------- 界面状态（只改外观，不碰录制逻辑） ----------------

    def _fit_height_to_content(self):
        """默认窗口高度贴合内容，不在底部留一大片空白；屏幕小时不超出屏幕。"""
        try:
            self.root.update_idletasks()
            sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            w = max(self.root.winfo_width(), S(820))
            w = min(w, sw - S(40))
            h = min(max(self.root.winfo_reqheight() + S(4), S(540)), sh - S(56))
            self.root.geometry(f"{w}x{h}+{max(0, (sw-w)//2)}+{max(0, (sh-h)//3)}")
        except Exception:                                 # noqa: BLE001
            pass

    def _browser_alive(self):
        proc = getattr(getattr(self, "browser", None), "proc", None)
        try:
            return proc is not None and proc.poll() is None
        except Exception:                                 # noqa: BLE001
            return False

    def _mark_step(self, num, badge, number, done, text, tone="todo"):
        if done:
            num.configure(text="✔", bg=OK)
            badge.configure(text=text, fg=OK, bg=OK_BG)
        else:
            num.configure(text=number, bg=ACCENT)
            colors = {"todo": (FG_DIM, IDLE_BG), "rec": (REC, REC_BG), "warn": (WARN, WARN_BG)}
            fg, bg = colors.get(tone, colors["todo"])
            badge.configure(text=text, fg=fg, bg=bg if text else CARD)

    def _refresh_steps(self, *_):
        if not hasattr(self, "step1_badge"):
            return
        try:
            name_ok = bool(self.v_recorder_name.get().strip())
            self._mark_step(self.step1_num, self.step1_badge, "1", name_ok,
                            "✔ 已填好" if name_ok else "姓名必填")
            browser_ok, mic_ok = self._browser_alive(), self._mic_ready()
            if browser_ok and mic_ok:
                self._mark_step(self.step2_num, self.step2_badge, "2", True, "✔ 已就绪")
            else:
                todo = "还差试麦" if browser_ok else ("还差登录" if mic_ok else "待完成")
                self._mark_step(self.step2_num, self.step2_badge, "2", False, todo)
            phase = self._phase
            if phase == "done":
                self._mark_step(self.step3_num, self.step3_badge, "3", True, "✔ 已录完")
            else:
                text, tone = {"recording": ("录制中", "rec"), "processing": ("整理中", "warn"),
                              "starting": ("准备中", "warn"), "warn": ("先看完整性", "warn"),
                              "failed": ("需处理", "warn")}.get(phase, ("", "todo"))
                self._mark_step(self.step3_num, self.step3_badge, "3", False, text, tone)
        except Exception:                                 # noqa: BLE001
            pass

    def _set_phase(self, phase):
        """右侧控制台、顶栏胶囊、按钮主次随录制阶段切换。"""
        self._phase = phase
        if not hasattr(self, "lb_banner"):
            return
        text, fg, bg = PHASES[phase]
        self.lb_banner.configure(text=text, fg=fg, bg=bg)
        pill_text, pill_fg = {"idle": ("准备中", ACCENT_DARK), "recording": ("●  录制中", REC),
                              "starting": ("准备采集…", WARN), "warn": ("有缺口 / 待核验", WARN),
                              "processing": ("整理中…", WARN), "done": ("✔ 已完成", OK),
                              "failed": ("需处理", WARN)}[phase]
        self.lb_phase_pill.configure(text=pill_text, fg=pill_fg)
        self.btn_stop.configure(style="StopActive.TButton" if phase == "recording"
                                else "Stop.TButton")
        again = phase in ("done", "warn", "failed")
        self.btn_start.configure(text="▶  再录一段" if again else "▶  开始录制",
                                 style="Big.TButton" if phase == "done" else "Accent.TButton")
        self.btn_archive.configure(style="Send.TButton" if phase == "done" else "Big.TButton")
        self.root.title(("● 录制中 - " if phase == "recording" else "") + "业务教学录制助手")
        self._refresh_steps()

    def _mic_ready(self):
        return (self._mic_ok and self._mic_device == self.v_mic.get()
                and self._mic_ok_generation == self._mic_generation)

    def _mic_controls(self):
        busy = self._is_busy()
        self.cb_mic.configure(state="disabled" if busy else "readonly")
        self.btn_mic_test.configure(state="disabled" if busy or self._mic_pending else "normal")

    def _mic_changed(self, *_):
        # Invalidate even A -> B -> A, and even programmatic StringVar changes.
        self._mic_generation += 1
        self._mic_pending = None
        self._mic_ok = False
        self._mic_device = None
        self._mic_ok_generation = None
        self.v_miccheck.set("还没试")
        self.lb_mic.configure(foreground=FG_DIM)
        self._mic_controls()
        self._refresh_steps()

    def _scroll_details(self, event):
        """Route wheel to the log first, then the outer page at its boundary."""
        if not self._advanced_open or not self.advanced_frame.winfo_ismapped():
            return None
        delta = getattr(event, "delta", 0)
        number = getattr(event, "num", None)
        if number in (4, 5):
            units = -3 if number == 4 else 3
        elif delta:
            # Precision touchpads can send +/-30 instead of +/-120.
            units = (-1 if delta > 0 else 1) * max(1, int(abs(delta) / 120) * 3)
        else:
            return None
        widget = event.widget
        while widget is not None and widget is not self.advanced_frame:
            if widget is self.log_frame:
                before = self.tree.yview()
                self.tree.yview_scroll(units, "units")
                if self.tree.yview() != before:
                    return "break"
                break
            widget = getattr(widget, "master", None)
        canvas = self.advanced_canvas
        first, last = canvas.yview()
        if (units < 0 and first > 0) or (units > 0 and last < 1):
            canvas.yview_scroll(units, "units")
        return "break"

    def toggle_advanced(self):
        self._advanced_open = not self._advanced_open
        if self._advanced_open:
            self.advanced_frame.pack(fill="both", expand=True, pady=(S(4), 0))
            self.btn_advanced.configure(text=ADV_OPEN)
            self._resize_for_advanced(S(230))
        else:
            self.advanced_frame.pack_forget()
            self.btn_advanced.configure(text=ADV_CLOSED)
            self._resize_for_advanced(-self._grown_by)

    def _resize_for_advanced(self, delta):
        """展开高级区时窗口向下长高一些（屏幕放得下才长），收起时还原；最大化时不动。"""
        try:
            if not delta or self.root.state() == "zoomed":
                if delta < 0:
                    self._grown_by = 0
                return
            self.root.update_idletasks()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            x, y = self.root.winfo_x(), self.root.winfo_y()
            limit = self.root.winfo_screenheight() - S(56)
            new_h = max(self.root.minsize()[1], min(h + delta, limit))
            if delta > 0:
                self._grown_by = max(0, new_h - h)
            else:
                self._grown_by = 0
            if new_h != h:
                y = max(0, min(y, limit - new_h))
                self.root.geometry(f"{w}x{new_h}+{x}+{y}")
        except Exception:                                 # noqa: BLE001
            pass

    # ---------------- 第 1 步 ----------------

    def open_browser(self):
        if self.browser and self.browser.is_running():
            self.locate_browser_window()
            return
        self.v_status.set("正在打开浏览器，请稍候…")
        self.root.update_idletasks()
        try:
            from rec_browser import RecordBrowser, clear_profile_browser_lock, pick_free_port
            clear_profile_browser_lock(PROFILE_DIR)
            self.browser_port = pick_free_port(PORT)      # 自动避开被占端口
            self.browser = RecordBrowser(
                PROFILE_DIR, start_url=self.v_url.get().strip() or DEFAULT_START_URL,
                port=self.browser_port,
                log=lambda m: self.root.after(0, self.v_status.set, str(m)))
            ver = self.browser.launch()
            self.v_status.set("浏览器已打开：请在弹出的窗口里登录系统，登录好后回到这里试麦、开始录制。")
            self.refresh_windows()
            self.root.after(800, self.refresh_windows)
            self._refresh_steps()
        except Exception as exc:                          # noqa: BLE001
            self.browser = None
            messagebox.showerror("打不开浏览器",
                                 f"{exc}\n\n可以试试：关掉之前没关的录制浏览器窗口后再点一次；"
                                 f"或确认电脑装了 Chrome / Edge。仍不行请联系分析人员。")
            self.v_status.set("打开浏览器失败，请看弹窗提示。")
            self._refresh_steps()

    # ---------------- 第 2 步 ----------------

    def refresh_windows(self):
        try:
            old_label = self.v_win.get()
            old = next((c for c in self.window_choices if c.label == old_label), None)
            proc = getattr(self.browser, "proc", None)
            pid = getattr(proc, "pid", None)
            self.windows = enumerate_windows()
            choices = build_window_choices(self.windows, pid)
            # 新浏览器强制选 ★ 项，不被合法的旧“主屏”选项挡住。
            if pid and pid != self._window_browser_pid:
                selected = next(c for c in choices if c.bound)
            elif old and old.window:
                selected = next((c for c in choices if c.window and
                                 (c.window.hwnd, c.window.pid) == (old.window.hwnd, old.window.pid)), None)
                if selected is None and old.bound and not old.window.hwnd:
                    selected = next((c for c in choices if c.bound), None)
                if selected is None:
                    prefix = "★ 本次录制浏览器" if old.bound else old.window.title
                    selected = WindowChoice(
                        f"{prefix}（未找到原窗口 / 已失踪） [PID {old.window.pid} / HWND {old.window.hwnd:X}]",
                        old.window, old.bound)
                    if old.bound:
                        choices.insert(0, selected)
                    else:
                        choices.append(selected)
            else:
                selected = next((c for c in choices if c.label == old_label), choices[0])
            self.window_choices = choices
            self._window_browser_pid = pid
            self.cb_win["values"] = [c.label for c in choices]
            self.v_win.set(selected.label)
            self.btn_locate.configure(state="normal" if pid else "disabled")
        except Exception as exc:                          # noqa: BLE001
            self.v_status.set(f"读取窗口列表失败：{exc}")

    def locate_browser_window(self):
        """只定位本次 Popen PID 的窗口，不猜任意 Chrome/Edge。"""
        self.refresh_windows()
        selected = next((c for c in self.window_choices if c.label == self.v_win.get() and c.bound), None)
        target = selected or next((c for c in self.window_choices if c.bound), None)
        if target is None or not target.window or not target.window.hwnd:
            messagebox.showwarning("找不到录制用的浏览器",
                                   "还没找到录制用的浏览器窗口。请先点“打开系统登录页”，或点“刷新”再试。")
            return
        try:
            if self._window_highlight:
                self._window_highlight.cancel()
            self._window_highlight = locate_window(target.window)
            if self._window_highlight.foreground:
                self.v_status.set("已把录制用的浏览器窗口调到最前面（边框会闪一下）。")
            else:
                self.v_status.set("已尝试把录制用的浏览器调到前面；如果没看到，请在任务栏上点它。")
        except Exception as exc:
            messagebox.showwarning("定位窗口失败", str(exc))

    def refresh_mics(self):
        try:
            from av_recorder import list_audio_devices, pick_default_mic
            self.cb_mic["values"] = list_audio_devices()
            d = pick_default_mic()
            if d:
                self.v_mic.set(d)
        except Exception as exc:                          # noqa: BLE001
            self.v_status.set(f"读取麦克风失败：{exc}")

    def test_mic(self):
        if self._really_quit or self._is_busy():
            return
        dev = self.v_mic.get()
        if not dev:
            messagebox.showwarning("先选麦克风", "请先在“麦克风”里选一个设备。")
            return
        self._mic_changed()
        generation = self._mic_generation
        self._mic_pending = (generation, dev)
        self.v_miccheck.set("请说话…")
        self.lb_mic.configure(foreground=ACCENT)
        self.btn_mic_test.configure(state="disabled")

        def work():
            try:
                from av_recorder import measure_level
                r = measure_level(dev, seconds=3)
            except Exception as exc:                      # noqa: BLE001
                r = {"error": str(exc)}

            # A probe may finish after the window closed. Never call Tcl here.
            self._mic_results.put((generation, dev, r))
        threading.Thread(target=work, daemon=True).start()
        if self._mic_poll_id is None:
            self._mic_poll_id = self.root.after(0, self._poll_mic_results)

    def _poll_mic_results(self):
        self._mic_poll_id = None
        if self._really_quit:
            return
        while True:
            try:
                generation, dev, result = self._mic_results.get_nowait()
            except queue.Empty:
                break
            if (self._mic_pending != (generation, dev) or generation != self._mic_generation
                    or dev != self.v_mic.get() or self._is_busy()):
                continue
            self._mic_pending = None
            self._mic_ok = bool(result.get("ok") and not result.get("error"))
            self._mic_device = dev if self._mic_ok else None
            self._mic_ok_generation = generation if self._mic_ok else None
            if result.get("error"):
                self.v_miccheck.set("没录到")
                self.lb_mic.configure(foreground=WARN)
                self.v_status.set(f"试麦失败：{str(result['error'])[:120]}。请换一个麦克风，"
                                  f"或检查耳机/麦克风是否插好、是否被静音。")
            elif self._mic_ok:
                self.v_miccheck.set("✔ 声音正常")
                self.lb_mic.configure(foreground=OK)
            else:
                self.v_miccheck.set("声音偏小")
                self.lb_mic.configure(foreground=WARN)
                self.v_status.set("试麦声音偏小：请靠近麦克风、说话大声一点再试一次。")
            self._mic_controls()
            self._refresh_steps()
        if self._mic_pending:
            self._mic_poll_id = self.root.after(50, self._poll_mic_results)

    def choose_root(self):
        p = filedialog.askdirectory(initialdir=self.v_root.get() or str(APP_DIR))
        if p:
            self.v_root.set(p)

    # ---------------- 第 3 步 ----------------

    def region(self):
        """开始前按 HWND 重读物理矩形，不使用列表刷新时的旧坐标。"""
        label = self.v_win.get()
        if label == PRIMARY_LABEL:
            self._recording_window = None
            return primary_monitor_region()
        choice = next((c for c in self.window_choices if c.label == label), None)
        if not choice or not choice.window:
            raise WindowUnavailable("选定窗口已失踪；请刷新并重新选择，不会改录主屏。")
        window = validate_window(choice.window, inspect_window(choice.window.hwnd))
        self._recording_window = window
        return window_region(window)

    def check_recording_window(self):
        """gdigrab 是固定区域：移动/关闭/最小化时停止，避免静默录错地方。"""
        window = self._recording_window
        if not window or self._recording_window_warning:
            return
        try:
            current = validate_window(window, inspect_window(window.hwnd))
            if current.rect != window.rect:
                raise WindowUnavailable("录制窗口已移动或改变大小，固定录屏区域不再匹配。")
        except Exception as exc:
            self._recording_window_warning = str(exc)
            self.stop()
            messagebox.showwarning("已停止录制，防止录错区域",
                                   f"{exc}\n已停止并保留当前材料；恢复窗口后可重新开始录制。")

    def start(self):
        if self.runner is not None or self._is_busy():
            return
        recorder_name = self.v_recorder_name.get().strip()
        if not recorder_name:
            messagebox.showwarning("请先填写姓名", "请先在第 1 步填写你的姓名，再开始录制。")
            self.entry_recorder_name.focus_set()
            return
        self._is_starting = True
        self._start_generation += 1
        self._start_thread = None
        self._mic_changed()  # Any in-flight probe belongs to preparation, not this session.
        self._main_recording_controls(True)
        try:
            self._start_recording(recorder_name)
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror("无法开始录制", str(exc))
        finally:
            # A real readiness worker owns this attempt until it has EXITED,
            # not merely until its result has been put into the queue.
            if self._start_thread is None:
                self._is_starting = False
                self._main_recording_controls(False)
                self._mic_controls()
                if self._quit_pending:
                    self.quit_app()

    def _main_recording_controls(self, busy):
        for widget in (self.entry_recorder_name, self.entry_title, self.btn_start,
                       self.btn_open, self.btn_refresh_windows):
            widget.configure(state="disabled" if busy else "normal")
        self.cb_win.configure(state="disabled" if busy else "readonly")
        self.btn_locate.configure(state="disabled" if busy or not getattr(self.browser, "proc", None)
                                  else "normal")
        if busy:
            self.btn_stop.configure(state="disabled")

    def _start_recording(self, recorder_name):
        from lesson_identity import make_recording_dir
        # Keep preflight and recorder bound to one immutable device snapshot.
        audio_device = self.v_mic.get() or None
        title = self.v_title.get().strip() or "业务教学"
        # 跳过第 1 步时也先绑定浏览器，再确定录屏区域。
        if not self.browser or not self.browser.is_running():
            self.open_browser()
            if not self.browser:
                return
        try:
            self._recording_window = None
            capture_region = self.region() if self.v_rec.get() else None
        except WindowUnavailable as exc:
            messagebox.showwarning("录制窗口不可用", str(exc))
            return
        try:
            out = make_recording_dir(self.v_root.get(), title, recorder_name)
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror("保存位置不可用", str(exc)); return


        # 录制前自检：把"录了半天才发现不行"提前到开始前说清楚。
        # 只对硬故障拦住；麦克风信号弱这类给一次"仍要继续"的选择，不粗暴禁止。
        try:
            from av_recorder import preflight
            ok, problems, detail = preflight(
                out_dir=out, audio_device=audio_device, with_audio=self.v_rec.get())
            if problems:
                self.logline("[自检] " + "；".join(problems))
                if not ok:
                    # 分出"必须拦"（ffmpeg 缺失/目录不可写）与"可继续但会白录"（麦克风没信号）
                    hard = any(("ffmpeg" in p or "不可写" in p or "磁盘" in p) for p in problems)
                    text = "\n\n".join(problems)
                    if hard:
                        messagebox.showerror("开始录制前自检出问题", text)
                        return
                    if not messagebox.askyesno(
                            "开始录制前提醒",
                            f"{text}\n\n仍要继续录制吗？（继续的话，录完可能没有可用的讲解语音）"):
                        return
            else:
                self.logline(f"[自检] 通过（麦克风：{detail.get('audio_device') or '未启用录音'}）")
        except Exception as exc:                          # noqa: BLE001
            self.logline(f"[自检] 跳过（{type(exc).__name__}: {exc}）")

        try:
            from session_browser import BrowserSessionRunner
            # 麦克风预检可能耗时数秒；就在启动采集前再次按 HWND 验证/读取，避免旧坐标。
            capture_region = self.region() if self.v_rec.get() else None
            runner = BrowserSessionRunner(
                out, title=title, recorder_name=recorder_name,
                record_av=self.v_rec.get(), audio_device=audio_device,
                region=capture_region, include_values=self.v_vals.get(),
                capture_bodies=self.v_bodies.get(), hotwords=self.v_hot.get(),
                local_transcribe=self.v_local_asr.get(),
                start_url=self.v_url.get().strip() or DEFAULT_START_URL,
                profile_dir=PROFILE_DIR,
                # 复用已打开浏览器的实际端口（自动避开了被占端口）
                browser_port=self.browser_port,
                browser=self.browser if (self.browser and self.browser.is_running()) else None,
                log=self.logline)
        except Exception as exc:                          # noqa: BLE001
            messagebox.showerror("无法开始录制", str(exc)); return
        self.runner = runner
        self.out_dir = out
        self._recording_recorder_name = recorder_name
        self._recording_window_warning = ""
        self._live_capture_notice = ""
        self._live_display_error = ""
        self.archive_path = None
        self.btn_archive.configure(state="disabled")
        for button in (self.btn_dir, self.btn_md, self.btn_tl):
            button.configure(state="disabled")
        self.v_delivery.set("正在等待采集就绪，请稍候。现在还没有开始正式教学录制。")
        self.v_status.set("正在准备采集；就绪后会显示“正在录制”。")
        self._set_phase("starting")
        self._main_recording_controls(True)  # Preparation/window refresh may have changed controls.
        generation = self._start_generation
        results = self._start_results

        def work():
            # Immutable constructor snapshots above; no Tk/root/variable access.
            try:
                runner.start()
                exc = None
            except Exception as error:                    # noqa: BLE001
                exc = error
            results.put((generation, runner, exc))

        self._start_thread = threading.Thread(target=work, name="recording-start", daemon=False)
        try:
            self._start_thread.start()
        except Exception:
            self._start_thread = None
            self.runner = None
            self._set_phase("failed")
            raise
        self._start_poll_id = self.root.after(0, self._poll_start_work)

    def _poll_start_work(self):
        self._start_poll_id = None
        if self._really_quit:
            return
        if self._start_thread.is_alive():
            self._start_poll_id = self.root.after(50, self._poll_start_work)
            return
        while True:
            try:
                generation, runner, exc = self._start_results.get_nowait()
            except queue.Empty:
                self.v_status.set("启动线程已退出但未返回结果；材料保留，暂不能开始新录制。")
                return  # Fail closed without completion evidence.
            if generation == self._start_generation and runner is self.runner:
                break
        self._is_starting = False
        self._drain_logs()
        if exc:
            if self._capture_thread_alive():
                self._after_stop(None, exc)
                return
            self._close_failed_event_file()
            self.runner = None
            self._recording_window = None
            self._set_phase("failed")
            self.v_status.set(f"无法开始录制：{exc}。已有材料保留在：{self.out_dir}")
            self.v_delivery.set("采集未就绪，本次未开始正式录制。请看错误提示后重试。")
            self._main_recording_controls(False)
            self._mic_controls()
            messagebox.showerror("无法开始录制", str(exc))
            if self._quit_pending:
                self.quit_app()
            return
        self.v_delivery.set(RECORDING_TIP)
        self.v_clock.set("00:00:00")
        self._set_phase("recording")
        self.btn_stop.configure(state="normal")
        self._started = time.time()
        self.start_keepalive()
        self.v_status.set(f"录制人：{self._recording_recorder_name}。正在录制，请直接在弹出的系统窗口里操作并讲解。")
        self._mic_controls()
        self.pump_stop.clear()
        if self._quit_pending:
            self.stop()  # A pending close waits for readiness, then really finalizes.

    def pump(self):
        """Main-thread, bounded UI preview drain. Never touch durable events here."""
        if self._live_poll_id is not None:
            self.root.after_cancel(self._live_poll_id)
            self._live_poll_id = None
        if self._really_quit:
            return
        r = self.runner
        if r and r.state == "recording" and self._phase == "recording":
            try:
                previews = r.take_live_events(limit=200)
                for event in previews:
                    self.add_event(event)
                    if event.get("kind") in ("capture_gap", "capture_error", "error", "api_body_failed"):
                        self._live_capture_notice = "采集异常已记录；录制仍在继续，分析人员需先看采集完整性.md。"
                gaps = r.capture_gap_count
                if gaps:
                    self._live_capture_notice = (f"已发现{gaps}项采集缺口；录制仍在继续，"
                                                 "分析人员需先看采集完整性.md。")
                if self._live_capture_notice:
                    # Keep this in the always-visible handoff area, not the
                    # hidden log and not the exact, unchanged teaching tip.
                    self.v_delivery.set(RECORDING_TIP + "\n采集提示：" + self._live_capture_notice)
            except Exception as exc:                      # noqa: BLE001
                notice = f"实时摘要展示异常：{exc}（不等于原始采集丢失）。"
                if notice != self._live_display_error:
                    self.logline(notice)
                    self._live_display_error = notice
                self.v_delivery.set(RECORDING_TIP + "\n" + notice)
        self._live_poll_id = self.root.after(400, self.pump)

    def add_event(self, e):
        k = e.get("kind", "?")
        if k == "ui_action":
            d = e.get("descriptor") or {}
            name = (d.get("text") or d.get("label_text") or d.get("aria_label")
                    or d.get("placeholder") or "")
            det = f"{e.get('type')} 「{name}」 {d.get('selector') or ''}"
            if e.get("value"):
                det += f"　值=「{str(e['value'])[:30]}」"
        elif k == "api_request":
            det = f"{e.get('method')} {e.get('path')}"
        elif k == "api_response":
            det = f"← {e.get('status')} {e.get('mime_type')}"
        elif k == "api_body":
            det = f"正文 {e.get('body_bytes')} 字节"
        elif k == "tab_attached":
            det = f"纳入标签页 {str(e.get('url'))[:64]}"
        elif k == "navigation":
            det = f"跳转 → {str(e.get('url'))[:64]}"
        else:
            det = json.dumps({x: y for x, y in e.items() if x not in ("kind", "t_ms")},
                             ensure_ascii=False)[:110]
        self.tree.insert("", "end", values=(f"{e.get('t_ms',0)/1000:.2f}s", k, str(det)[:180]))
        kids = self.tree.get_children()
        if len(kids) > 300:
            self.tree.delete(kids[0])
        c = self.runner.live_counts if self.runner else {}
        self.v_stats.set(f"操作 {c.get('ui_action',0)}　请求 {c.get('api_request',0)}　"
                         f"响应 {c.get('api_response',0)}　正文 {c.get('api_body',0)}　"
                         f"标签页 {len(self.runner.tabs) if self.runner else 0}")

    def stop(self):
        if (self._is_starting or not self.runner or self.runner.state != "recording" or self._phase == "processing"
                or (self._stop_thread is not None and self._stop_thread.is_alive())):
            return
        self.pump_stop.set()
        self.btn_stop.configure(state="disabled")
        self.v_delivery.set("正在整理材料并打包，一般几十秒。请不要关闭本程序，也不要关电脑。")
        self.v_status.set("正在停止并整理材料，请稍候…"
                          + ("（正在本机转写，可能要几分钟）" if self.v_local_asr.get() else ""))
        self._set_phase("processing")
        self.root.update_idletasks()
        self._mic_changed()
        self._stop_thread = threading.Thread(target=self._stop_work, name="recording-finalize", daemon=False)
        self._stop_thread.start()
        self.root.after(0, self._poll_stop_work)

    def _stop_work(self):
        try:
            res = self.runner.stop()
            result = (res, None)
        except Exception as exc:                          # noqa: BLE001
            result = (None, exc)
        # Only the Tk thread delivers the completion. No worker accesses Tcl.
        self._stop_results.put(result)

    def _poll_stop_work(self):
        if self._really_quit:
            return
        if self._stop_thread.is_alive():
            self.root.after(50, self._poll_stop_work)
            return
        try:
            res, exc = self._stop_results.get_nowait()
        except queue.Empty:
            self.v_status.set("整理线程已退出但未返回结果；材料已保留，请联系分析人员。")
            return  # Fail closed: do not destroy a window without completion evidence.
        self._after_stop(res, exc)

    def _capture_thread_alive(self):
        capture = getattr(self.runner, "capture", None)
        worker = getattr(capture, "thread", None)
        return worker is not None and worker.is_alive()

    def _close_failed_event_file(self):
        # Only callers that have established capture-thread termination may
        # close this handle. Never cut off a writer after a stop timeout.
        fh = getattr(self.runner, "_fh", None)
        if fh is not None and not fh.closed:
            try:
                fh.flush()
                fh.close()
            except Exception as exc:                      # noqa: BLE001
                self.logline(f"原始事件文件关闭失败，已有材料保留：{exc}")

    def _poll_capture_stopped(self):
        self._capture_stop_poll_id = None
        if self._really_quit or self._capture_stop_pending is None:
            return
        if self._capture_thread_alive():
            self._capture_stop_poll_id = self.root.after(100, self._poll_capture_stopped)
            return
        res, exc = self._capture_stop_pending
        self._capture_stop_pending = None
        self._close_failed_event_file()
        self._after_stop(res, exc)

    def _after_stop(self, res, exc):
        if self._capture_thread_alive():
            self._capture_stop_pending = (res, exc or RuntimeError("采集线程未结束，不能确认材料已安全停止"))
            self._main_recording_controls(True)
            self._set_phase("processing")
            self._mic_controls()
            self.v_status.set("采集尚未安全停止，正在等待，原材料保留")
            self.v_delivery.set("采集尚未安全停止，正在等待，原材料保留。请不要关闭本程序或电脑。")
            if self._capture_stop_poll_id is None:
                self._capture_stop_poll_id = self.root.after(100, self._poll_capture_stopped)
            return
        keep = self.stop_keepalive()
        self._drain_logs()  # Earlier worker logs must not replace the final handoff summary later.
        self.archive_path = None
        self.btn_archive.configure(state="disabled")
        if self.out_dir and self.out_dir.is_dir():
            self.btn_dir.configure(state="normal")
        manifest = (res or {}).get("manifest") or (res or {}).get("meta") or {}
        quality = manifest.get("capture_quality") or {}
        quality_status = quality.get("status", "legacy_unverified")
        gap_count = quality.get("gap_count", 0)
        quality_warning = quality_status != "complete_within_scope" or gap_count != 0
        recorder_name = (getattr(self, "_recording_recorder_name", "")
                         or manifest.get("recorder_name") or "未填写")
        if exc:
            messagebox.showerror("整理材料出错", str(exc))
            self._close_failed_event_file()
            self.v_status.set(f"录制人：{recorder_name}。已停止，但材料整理失败：{exc}\n"
                              f"已有文件保留在材料文件夹：{self.out_dir}")
            delivery = "未生成可发送的压缩包。请先联系分析人员协助，已有材料已保留。"
        else:
            artifacts = res.get("artifacts") or {}
            archive = artifacts.get("archive")
            archive_error = artifacts.get("archive_error")
            if archive and not archive_error and Path(archive).is_file():
                self.archive_path = Path(archive).resolve()
                self.btn_archive.configure(state="normal")
                if quality_warning:
                    delivery = (f"材料已打包，但有{gap_count}项采集缺口，分析人员先看采集完整性.md。\n"
                                + ("采集完整性未核验。" if quality_status == "legacy_unverified" else "")
                                + "请把这个压缩包发给分析人员；点下面按钮找到要发送的文件。")
                else:
                    delivery = ("请把这个压缩包发给分析人员。\n点下面绿色按钮，弹出的文件夹里"
                                "已经选中的那个文件就是要发的（文件名里有你的名字）。")
                handoff = f"\n压缩包：{self.archive_path}"
            else:
                reason = archive_error or ("返回的 ZIP 文件不存在" if archive else "未生成交接 ZIP")
                delivery = "未生成可发送的压缩包。请联系分析人员协助，材料文件夹已保留。"
                handoff = f"\n压缩包不可用：{reason}；材料文件夹完整保留：{self.out_dir}"
            if self.archive_path and quality_warning:
                self.v_status.set(f"录制人：{recorder_name}。材料已打包，但有{gap_count}项采集缺口，"
                                  "分析人员先看采集完整性.md。"
                                  + ("采集完整性未核验。" if quality_status == "legacy_unverified" else "") + handoff)
            else:
                self.v_status.set(f"录制人：{recorder_name}。本次材料已整理完成。" + handoff)
            details = (f"材料文件夹：{self.out_dir}\n时长 {manifest.get('duration_s', 0)} 秒，"
                       f"讲解 {res.get('n_sentences', 0)} 句，接口 {len(res.get('api_endpoints') or [])} 个。")
            if res.get("needs_transcription"):
                details += " 本机未转文字，分析人员可使用材料里的补转录工具。"
            if manifest.get("asr_note"):
                details += " " + str(manifest["asr_note"])
            if keep and keep.get("warnings"):
                details += " 自检提示：" + "；".join(keep["warnings"][:2])
            if self._recording_window_warning:
                details += " 窗口保护已触发：" + self._recording_window_warning
            self.v_stats.set(details)
            for button in (self.btn_dir, self.btn_md, self.btn_tl):
                button.configure(state="normal")
            if self.tray:
                self.tray.notify(("材料已打包，采集有缺口 / 待核验，请先看采集完整性.md" if quality_warning
                                  else "录制完成，请把压缩包发给分析人员") if self.archive_path
                                 else "录制已停止，压缩包生成失败，请联系分析人员")
        if hasattr(self, "v_delivery"):
            self.v_delivery.set(delivery)
        self._set_phase(("warn" if quality_warning else "done") if self.archive_path else "failed")
        for attr in ("entry_recorder_name", "entry_title"):
            if hasattr(self, attr):
                getattr(self, attr).configure(state="normal")
        self.btn_start.configure(state="normal")
        self.btn_open.configure(state="normal")
        self.cb_win.configure(state="readonly")
        self.btn_refresh_windows.configure(state="normal")
        self.btn_locate.configure(state="normal" if getattr(self.browser, "proc", None) else "disabled")
        self._recording_window = None
        self.runner = None
        self._mic_controls()
        if self._quit_pending:
            self.quit_app()

    # ---------------- 收尾 ----------------

    def logline(self, msg):
        # 采集器的技术诊断只进高级详情，不覆盖新手的当前步骤/交接提醒。
        # Runner.stop also logs from the worker; Tcl is main-thread only.
        self._log_messages.put(str(msg))

    def open_dir(self):
        if self.out_dir and self.out_dir.exists():
            os.startfile(str(self.out_dir))                # noqa: S606

    def locate_archive(self):
        """只选中已存在的本次 ZIP；压缩由后台 runner.stop 执行，不在 Tk 主线程做。"""
        if self.archive_path and self.archive_path.is_file():
            try:
                subprocess.Popen(["explorer.exe", "/select,", str(self.archive_path.resolve())])
            except OSError as exc:
                messagebox.showerror("无法定位交接压缩包", str(exc))
        else:
            self.btn_archive.configure(state="disabled")
            messagebox.showwarning("压缩包不存在", f"交接 ZIP 已不存在；材料文件夹仍保留：{self.out_dir}")

    def open_file(self, name):
        if self.out_dir and (self.out_dir / name).exists():
            os.startfile(str(self.out_dir / name))         # noqa: S606
        else:
            messagebox.showinfo("尚未生成", f"{name} 不在本次材料目录里。")

    def _drain_logs(self):
        while True:
            try:
                self.v_stats.set(self._log_messages.get_nowait())
            except queue.Empty:
                break

    def tick(self):
        self._drain_logs()
        if self.runner and self.runner.state == "recording" and self._phase == "recording":
            s = int(time.time() - self._started)
            self.v_clock.set(f"{s//3600:02d}:{s%3600//60:02d}:{s%60:02d}")
            self.check_recording_window()
            if self._phase == "recording" and hasattr(self, "lb_banner"):
                self._blink = not self._blink        # 横幅轻微闪烁，一眼看出“还在录”
                self.lb_banner.configure(fg=REC if self._blink else "#EE8B83")
        elif self._phase == "idle":
            self._refresh_steps()                    # 浏览器被手动关掉时，第 2 步标记跟着变
        self.root.after(500, self.tick)

    def _is_busy(self):
        """Startup, capture and all real runner finalization states protect exit."""
        worker = getattr(self, "_stop_thread", None)
        starter = getattr(self, "_start_thread", None)
        return bool(getattr(self, "_is_starting", False)
                    or getattr(self, "_phase", "idle") == "processing"
                    or (starter is not None and starter.is_alive())
                    or (worker is not None and worker.is_alive())
                    or self._capture_thread_alive()
                    or (self.runner and self.runner.state in (
                        "starting", "recording", "stopping", "transcribing",
                        "analyzing", "processing", "archiving")))

    def _defer_exit(self):
        if not self._is_busy():
            return False
        if (not self._is_starting and self.runner and self.runner.state == "recording"
                and self._phase != "processing"):
            if not self._quit_pending and not messagebox.askyesno(
                    "正在录制", "还在录制。退出会先停止并生成材料，继续？"):
                return True
            self._quit_pending = True
            self.stop()
        else:
            self._quit_pending = True
            if self._is_starting:
                self.v_status.set("正在等待采集就绪；完成启动或失败收尾后会自动退出。请不要关电脑。")
            elif self._capture_stop_pending is not None:
                self.v_status.set("采集尚未安全停止，正在等待，原材料保留")
            else:
                self.v_status.set("正在整理材料，完成后会自动退出。请不要关电脑。")
        return True

    def on_close(self):
        """托盘可用则隐藏；否则和显式退出共用真实完成保护，不按秒猜。"""
        if self.tray and self.tray.icon:
            self.hide_window()
            return
        if self._defer_exit():
            return
        self.quit_app()

    def quit_app(self):
        """真正退出：确保录制收尾、材料落地、保活策略恢复。"""
        if self._really_quit or self._defer_exit():
            return
        self._mic_changed()
        if self._mic_poll_id is not None:
            self.root.after_cancel(self._mic_poll_id)
            self._mic_poll_id = None
        self.stop_keepalive()
        self.stop_ipc()
        if self._window_highlight:
            self._window_highlight.cancel()
        if self.browser and self.browser.is_running():
            self.browser.close()
        if self.tray:
            self.tray.stop()
        self._really_quit = True
        # Destroying Tk widgets does not remove Tcl's pending after scripts.
        for callback in self.root.tk.call("after", "info"):
            self.root.after_cancel(callback)
        self.root.destroy()


def request_show_existing():
    """请正在运行的实例把窗口叫回来；返回 (是否找到实例, 实际端口)。

    关键：只有"连得上 + 握手成功"才算找到实例。
    Windows 上任何程序都能占住一个端口，光凭"连得上"会把别人的程序误认成自己人，
    结果本进程静默退出、窗口永远不出现（同事机器上就表现为"双击没反应"）。
    """
    for port in IPC_PORTS:
        try:
            with socket.create_connection((IPC_HOST, port), timeout=1.2) as s:
                s.sendall(IPC_SHOW)
                if s.recv(16).strip().upper() == IPC_PONG:
                    return True, port
        except OSError:
            continue
    return False, None


def selftest():
    """完整UTF-8报告写文件；windowed EXE没有控制台也可读。"""
    import platform
    from paths import selftest_report_path
    lines = ["业务教学录制助手 · 自检报告", "=" * 50]
    def line(key, value):
        lines.append(f"{key}: {value}")
    line("运行方式", "冻结EXE" if getattr(sys, "frozen", False) else "源码运行")
    line("程序目录", APP_DIR)
    line("系统", f"{platform.system()} {platform.release()} {platform.machine()}")
    try:
        from av_recorder import FFMPEG_BIN, ffmpeg_ready, list_audio_devices
        ok, note = ffmpeg_ready()
        line("ffmpeg", ("可用 → " + str(FFMPEG_BIN)) if ok else "不可用：" + str(note))
        devs = list_audio_devices()
        line("录音设备", f"{len(devs)}个：" + "、".join(devs))
    except Exception as exc:
        line("ffmpeg/录音设备", f"检查失败：{exc}")
    try:
        from rec_browser import find_browser
        line("浏览器", "找到 → " + find_browser())
    except Exception as exc:
        line("浏览器", f"未找到：{exc}")
    try:
        DEFAULT_ROOT.mkdir(parents=True, exist_ok=True)
        probe = DEFAULT_ROOT / ".write_test"
        probe.write_bytes(b"ok"); probe.unlink(missing_ok=True)
        line("材料目录", f"可写 → {DEFAULT_ROOT}")
        line("磁盘余量", f"{disk_free_mb(DEFAULT_ROOT)/1024:.1f} GB")
    except Exception as exc:
        line("材料目录", f"不可写：{exc}")
    line("托盘图标", "可用" if tray_available() else tray_unavailable_reason())
    report = selftest_report_path()
    try:
        report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        return 1
    if sys.stdout is not None:
        print("\n".join(lines))
        print(f"自检报告：{report}")
    return 0


def main():
    if "--verify-portable" in sys.argv:
        index = sys.argv.index("--verify-portable")
        if index + 1 >= len(sys.argv):
            return 2
        import portable_acceptance
        return portable_acceptance.run(sys.argv[index + 1])
    if "--selftest" in sys.argv or "/selftest" in sys.argv:
        return selftest()
    # 已有实例在跑？把它叫回前台即可；否则开一个新窗口。
    found, port = request_show_existing()
    if found:
        print(f"已有实例在运行（端口 {port}），已把它叫回前台（未新开窗口）。")
        return 0
    root = Tk()
    app = RecordApp(root)
    if "--no-shortcut" not in sys.argv:
        try:
            from desktop_shortcut import ensure_desktop_shortcut
            shortcut = ensure_desktop_shortcut()
            if shortcut.get("status") == "failed":
                app.logline("桌面快捷方式未创建，不影响录制：" + str(shortcut.get("error", "未知原因")))
            elif shortcut.get("status") == "created":
                app.v_status.set("桌面已创建“业务教学录制助手”快捷方式，下次可从桌面打开。先填写姓名开始吧。")
        except Exception as exc:
            app.logline(f"桌面快捷方式未创建，不影响录制：{exc}")
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
