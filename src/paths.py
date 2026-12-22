# -*- coding: utf-8 -*-
"""统一的"本程序目录"定位（源码运行 与 冻结EXE 都对）。

为什么必须单独有这么一个模块：
  冻结成 EXE 后（PyInstaller onedir），`__file__` 指向解包出来的
  `_internal\\` 内部，**不是**用户看到的那一层目录。于是
  "找同目录的 ffmpeg.exe / 把 sessions 建在 exe 旁边" 全都会找错地方——
  在开发机上因为 PATH 里本来就有 ffmpeg 而看不出问题，
  到同事电脑上就变成"明明包里带了 ffmpeg 却说找不到"。
  凡是需要"程序实际所在目录"的代码，都从这里取。
"""
from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """程序实际所在的目录。

    - 冻结EXE：exe 所在目录（用户看到的那一层）
    - 源码运行：本文件所在目录
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_beside(name: str) -> str | None:
    """在程序目录（及其 bin/ 子目录）里找一个随包文件，返回完整路径或 None。"""
    here = app_dir()
    for cand in (here / name, here / "bin" / name):
        if cand.exists():
            return str(cand)
    return None


def selftest_report_path() -> Path:
    """自检报告写到程序目录，便于同事直接把文件发回来。"""
    return app_dir() / "自检报告.txt"
