# -*- coding: utf-8 -*-
"""补转录：把录制机带回来的会话目录，在本机（或任意有模型的机器）补出转写并定稿材料。

用法：
  python retranscribe.py <会话目录> [热词逗号分隔]
  python retranscribe.py <会话目录> --device cuda:0
自动识别会话目录里的 av.mp4 / audio.wav / audio.m4a，生成 transcript.json，
再重新生成 report.md / timeline.html（与录制机当场转写的产物完全同构）。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def find_audio(d: Path):
    for name in ("av.mp4", "audio.wav", "audio.m4a", "audio.mp3"):
        p = d / name
        if p.exists() and p.stat().st_size > 1000:
            return p
    return None


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    d = Path(argv[1]).resolve()
    if not d.is_dir():
        print(f"[err] 不是目录：{d}")
        return 2
    device = "cuda:0"
    hotwords = None
    rest = argv[2:]
    for i, a in enumerate(rest):
        if a == "--device" and i + 1 < len(rest):
            device = rest[i + 1]
        elif a == "--cpu":
            device = "cpu"
        elif not a.startswith("--") and hotwords is None:
            hotwords = a

    man_path = d / "manifest.json"
    if not man_path.exists():
        print(f"[err] 目录里没有 manifest.json，可能不是本工具产出的会话目录：{d}")
        return 2
    meta = json.loads(man_path.read_text(encoding="utf-8"))

    src = find_audio(d)
    if not src:
        print(f"[err] 目录里找不到音视频文件（av.mp4 / audio.wav）：{d}")
        return 2

    # 热词优先取用户传入，其次取录制时记下的
    hotwords = hotwords or meta.get("hotwords") or None
    if meta.get("hotwords"):
        print(f"[in] 已从 manifest 读到录制时的业务名词：{meta['hotwords']}")
    print(f"[in] 会话目录：{d}")
    print(f"[in] 音频：{src.name}  设备：{device}  热词：{hotwords}")

    from transcribe import run as transcribe_run
    t0 = time.time()
    transcript = transcribe_run(src, d / "transcript.json", hotwords=hotwords, device=device)
    print(f"[asr] {transcript['n_sentences']} 句，用时 {time.time() - t0:.1f}s")

    # 重新定稿材料（report/timeline 会带上讲解）
    from evidence_view import EventStream
    events = EventStream(d / "events.jsonl") if (d / "events.jsonl").exists() else []

    meta["transcribed_on_recording_machine"] = bool(meta.get("transcribed_on_recording_machine"))
    meta["transcribed_offline"] = True
    meta["asr_note"] = (f"离线补转录：{transcript['model']}（{transcript['device']}）"
                        f"{transcript['n_sentences']} 句，用时 {transcript['asr_seconds']}s，"
                        f"时间戳异常 {transcript['timestamp_anomalies']} 处")
    meta["offline_transcribe_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    import finalize
    res = finalize.build_all(d, meta, events, transcript)
    print("[done] 已重新生成材料：")
    for k, v in res["artifacts"].items():
        print(f"   {k}: {v}")
    print(f"[done] 讲解句 {res['n_sentences']} 句；接口 {len(res['api_endpoints'])} 个")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
