# -*- coding: utf-8 -*-
"""仅首次创建固定中文桌面快捷方式，无安装/注册表/持久配置改动。"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

APP_NAME = "业务教学录制助手"


def desktop_directory():
    """用KnownFolder读真实桌面，兼容OneDrive/域重定向，不猜USERPROFILE/Desktop。"""
    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]
    folder = GUID.from_buffer_copy(uuid.UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le)
    shell = ctypes.WinDLL("shell32")
    get = shell.SHGetKnownFolderPath
    get.argtypes = [ctypes.POINTER(GUID), wintypes.DWORD, wintypes.HANDLE,
                    ctypes.POINTER(ctypes.c_void_p)]
    get.restype = ctypes.c_long
    pointer = ctypes.c_void_p()
    result = get(ctypes.byref(folder), 0, None, ctypes.byref(pointer))
    if result != 0:
        raise OSError(f"无法读取桌面位置 HRESULT={result:#x}")
    try:
        return Path(ctypes.wstring_at(pointer))
    finally:
        free = ctypes.WinDLL("ole32").CoTaskMemFree
        free.argtypes = [ctypes.c_void_p]
        free(pointer)


def _powershell(script):
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    ps = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                            capture_output=True, timeout=20,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        # 诊断不包含用户口令；这是本地快捷方式，不执行目标应用。
        error = result.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"Windows快捷方式创建失败({result.returncode})：{error[-240:]}")
    return result.stdout


def _quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def _write_shortcut(target, shortcut):
    # 文件名固定且原子发布：同时双击也不会生成“副本(2)”或覆盖别人已有快捷方式。
    fd, name = tempfile.mkstemp(prefix=".recorder-", suffix=".lnk", dir=shortcut.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        temporary.unlink()
        script = ("$ErrorActionPreference='Stop';"
                  "$w=New-Object -ComObject WScript.Shell;"
                  f"$s=$w.CreateShortcut({_quote(temporary)});"
                  f"$s.TargetPath={_quote(target)};"
                  f"$s.WorkingDirectory={_quote(target.parent)};"
                  f"$s.IconLocation={_quote(str(target)+',0')};"
                  f"$s.Description={_quote(APP_NAME+'：录完把压缩包发给分析人员')};"
                  "$s.Save();")
        _powershell(script)
        if not temporary.is_file() or temporary.stat().st_size < 50:
            raise RuntimeError("Windows未生成有效快捷方式文件")
        try:
            # Windows rename不能覆盖已存在文件；避免重建/改写现有快捷方式。
            os.rename(temporary, shortcut)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def ensure_desktop_shortcut(executable=None, desktop=None, writer=None):
    """源码/自检不建；冻结GUI首次启动创建。失败返回诊断但不阻止录制。"""
    if executable is None and not getattr(sys, "frozen", False):
        return {"status": "skipped", "reason": "source_mode"}
    try:
        target = Path(executable or sys.executable).resolve()
        if not target.is_file():
            raise FileNotFoundError("程序文件不存在，不创建失效快捷方式")
        folder = Path(desktop) if desktop is not None else desktop_directory()
        if not folder.is_dir():
            raise FileNotFoundError("桌面目录不存在")
        shortcut = folder / (APP_NAME + ".lnk")
        if shortcut.exists():
            return {"status": "exists", "shortcut": str(shortcut)}
        (writer or _write_shortcut)(target, shortcut)
        if not shortcut.is_file():
            raise RuntimeError("快捷方式未落盘")
        return {"status": "created", "shortcut": str(shortcut)}
    except Exception as exc:
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
