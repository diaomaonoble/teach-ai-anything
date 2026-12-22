# -*- coding: utf-8 -*-
"""Human-readable Windows-safe recording paths, independent of recording/UI code.

Only the path is shortened/sanitized. Keep the original recorder_name and title
in the session manifest; never reconstruct identity from a directory name.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import unicodedata

_DEVICE = re.compile(r"^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?$", re.I)
_ILLEGAL = re.compile(r'[<>:"/\\|?*]')


def _units(text):
    """Windows path limits count UTF-16 code units, not Unicode code points."""
    return len(text.encode("utf-16-le")) // 2


def safe_component(value, max_units=42, fallback="未命名"):
    """Sanitize one component; truncate without splitting a Unicode character."""
    if max_units < 1:
        raise ValueError("路径分段长度必须大于零")
    text = str(value) if value is not None else ""
    text = "".join("_" if unicodedata.category(ch) in ("Cc", "Cf", "Cs") else ch for ch in text)
    text = _ILLEGAL.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(" .")
    text = re.sub(r"_+", "_", text)
    if not text or not text.strip("_. "):
        text = fallback
    # Reserve the prefix before shortening, and recheck after shortening: a
    # longer harmless input can otherwise truncate to a device name (CON...).
    if _DEVICE.fullmatch(text):
        text = "_" + text
    chars, used = [], 0
    for ch in text:
        size = 2 if ord(ch) > 0xFFFF else 1
        if used + size > max_units:
            break
        chars.append(ch)
        used += size
    text = "".join(chars).rstrip(" .") or "_"
    if _DEVICE.fullmatch(text):
        text = "_" + text[:-1]
    return text


def make_recording_dir(root, title, name):
    """Create a unique 业务教学_姓名_主题_时间戳 directory and return its Path.

    New recordings require a nonblank name. Atomic mkdir handles same-second
    and concurrent calls without ever reusing or overwriting an existing one.
    Bounds leave room for the existing exporter's ZIP/staging suffixes and
    supplementary-transcription filenames even without Windows long paths.
    """
    if name is None or not str(name).strip():
        raise ValueError("请填写录制人姓名")
    root = Path(root).resolve()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    limit = min(88, 220 - _units(str(root)) - 1)
    fixed = _units("业务教学___" + stamp) + 7  # Reserve _999999 collision suffix.
    available = limit - fixed
    if available < 6:
        raise ValueError("录制根目录路径过长，请选择较短目录")
    name_budget = min(18, max(1, available // 3))
    recorder = safe_component(name, max_units=name_budget, fallback="录制人")
    topic = safe_component(title, max_units=available - name_budget, fallback="未命名教学")
    stem = f"业务教学_{recorder}_{topic}_{stamp}"
    root.mkdir(parents=True, exist_ok=True)
    for number in range(1, 1_000_000):
        candidate = root / (stem if number == 1 else f"{stem}_{number:02d}")
        try:
            candidate.mkdir()  # exist_ok=False is the no-overwrite guarantee.
        except FileExistsError:
            continue
        return candidate
    raise FileExistsError("同一时间戳的录制目录过多，请稍后重试")
