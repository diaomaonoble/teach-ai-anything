# -*- coding: utf-8 -*-
"""S3 本地离线转写：FunASR GPU，输出**句级毫秒时间戳**（比 SRT 片段对齐更细）。
中文走 paraformer-zh + ct-punc + 热词；不联网、不上传音频。
说话人分离（cam++）默认**自动判断**：单一输入（一只话筒）就关掉——教学录制里
讲解就是一个人边操作边说，开分离只会报错并把句子切碎，句级时间戳并不需要它。
只有检测到多路输入时才启用。详见 `_count_inputs()`。
用法: python transcribe.py <音频或视频> <输出transcript.json> [热词逗号分隔]
"""
from __future__ import annotations

import json, os, re, subprocess, sys, time
from pathlib import Path

MODELS = Path(os.environ.get("FUNASR_MODELS_DIR", str(Path.home() / "ai_models" / "funasr")))
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def ffmpeg_bin():
    """定位 ffmpeg：优先包内同目录（便携交付时把 ffmpeg.exe 放一起即可），
    再环境变量、WinGet、常见安装位置，最后才靠 PATH。
    交付给他人时不要写死开发机路径。"""
    from paths import app_dir
    here = app_dir()
    cands = [os.environ.get("FFMPEG_BIN"),
             here / "ffmpeg.exe", here / "bin" / "ffmpeg.exe"]
    la = os.environ.get("LOCALAPPDATA") or ""
    if la:
        wp = Path(la) / "Microsoft" / "WinGet" / "Packages"
        if wp.is_dir():
            cands += sorted(wp.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True)
    cands += [r"C:\ProgramData\chocolatey\bin\ffmpeg.exe", "ffmpeg"]
    for c in cands:
        if c and str(c) == "ffmpeg":
            return "ffmpeg"
        if c and Path(str(c)).exists():
            return str(c)
    return "ffmpeg"


def to_wav16k(src: Path, dst: Path, force=False):
    if src.suffix.lower() == ".wav" and not force:
        return src
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                    "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)], check=True)
    return dst


def _dur_s(path: Path):
    # WAV直接读头，不启动额外程序；包内不带ffprobe时仍可转写。
    import wave
    if Path(path).suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as f:
                return f.getnframes() / f.getframerate()
        except (wave.Error, EOFError):
            pass
    from av_recorder import probe_media
    return float(probe_media(path).get("duration_s") or 0.0)


def _count_inputs(path: Path) -> int:
    """用 ffprobe 看音频里到底有几路输入（单声道话筒 = 1）。

    为什么要这么做：教学校验场景里，业务人员的讲解是在**网页里操作时说的**，
    机器上同时有操作声、环境音，甚至偶尔远处说话声。如果为了"分说话人"
    启用 cam++，会把同一场讲解切得七零八落，还会报
    "No timestamp found in ASR result. Speaker diarization relies on timestamps."
    （实测一次 114 秒录制报了 7 次），而句级时间戳本身并不需要它。
    所以默认策略：**单一输入就不分说话人**，只有明确多话筒时才启用。
    """
    import wave
    if Path(path).suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as f:
                return f.getnchannels()
        except (wave.Error, EOFError):
            pass
    from av_recorder import probe_media
    streams = probe_media(path).get("streams") or []
    return max([int(s.get("channels") or 1) for s in streams
                if s.get("codec_type") == "audio"] or [1])


def transcribe(wav: Path, hotwords=None, device="cuda:0", spk=None, log=print,
               merge_vad=False, merge_length_s=15, vad_max_single_segment_ms=30000):
    """merge_vad=False 是关键：默认 True 会把 VAD 段合并到 15s，
    导致整段讲解被合成一句，句级时间戳变粗（2026-11-11 实测）。

    spk=None 表示自动判断（单路输入不分说话人，见 _count_inputs）。
    """
    if spk is None:
        n_in = _count_inputs(wav)
        spk = n_in > 1
        log(f"[asr] 音频输入 {n_in} 路 → 说话人分离：{'开' if spk else '关'}")
    os.environ.setdefault("MODELSCOPE_CACHE", str(MODELS))
    from funasr import AutoModel
    t0 = time.time()
    kwargs = dict(model=str(MODELS / "paraformer-zh"),
                  vad_model=str(MODELS / "fsmn-vad"),
                  vad_kwargs={"max_single_segment_time": vad_max_single_segment_ms},
                  punc_model=str(MODELS / "ct-punc"),
                  device=device, disable_update=True)
    if spk:
        kwargs["spk_model"] = str(MODELS / "cam++")
    model = AutoModel(**kwargs)
    log(f"[asr] 模型加载 {time.time() - t0:.1f}s (device={device})")
    gen = dict(input=str(wav), batch_size_s=300, sentence_timestamp=True,
               merge_vad=merge_vad, merge_length_s=merge_length_s)
    if spk:
        gen["spk_model"] = True
    if hotwords:
        gen["hotword"] = hotwords
    t1 = time.time()
    res = model.generate(**gen)
    log(f"[asr] 转写 {time.time() - t1:.1f}s")
    sentences = []
    for seg in res:
        for it in seg.get("sentence_info", []) or []:
            text = (it.get("sentence") or "").strip()
            if not text:
                continue
            sentences.append({"start_ms": int(it.get("start", 0)), "end_ms": int(it.get("end", 0)),
                              "text": text, "speaker": it.get("spk")})
    sentences.sort(key=lambda s: s["start_ms"])
    full = (res[0].get("text", "") if res else "").strip()
    # model 字段要如实反映本次实际用了哪些模型，别写死 cam++（默认并不启用）
    used = ["paraformer-zh", "fsmn-vad", "ct-punc"] + (["cam++"] if spk else [])
    return {"sentences": sentences, "full_text": full, "n_sentences": len(sentences),
            "asr_seconds": round(time.time() - t1, 1), "model": "+".join(used),
            "speaker_diarization": bool(spk),
            "device": device, "hotwords": hotwords or ""}


def run(src, out_json, hotwords=None, device="cuda:0", spk=None, keep_wav=True, log=print):
    src = Path(src); out_json = Path(out_json)
    wav = to_wav16k(src, out_json.with_suffix(".16k.wav"))
    dur = _dur_s(wav)
    log(f"[in] {src.name} → {wav.name} ({dur:.2f}s)")
    r = transcribe(wav, hotwords=hotwords, device=device, spk=spk, log=log)
    r["source"] = str(src)
    r["audio"] = str(wav)
    r["audio_duration_s"] = round(dur, 3)
    bad = [s for s in r["sentences"] if s["end_ms"] < s["start_ms"] or s["end_ms"] > dur * 1000 + 1500]
    r["timestamp_anomalies"] = len(bad)
    r["coverage_ratio"] = round(sum(s["end_ms"] - s["start_ms"] for s in r["sentences"]) /
                                max(1.0, dur * 1000), 4)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"[out] {out_json} | 句数 {r['n_sentences']} | 时间戳异常 {r['timestamp_anomalies']} | 覆盖 {r['coverage_ratio']}")
    if not keep_wav:
        wav.unlink(missing_ok=True)
    return r


if __name__ == "__main__":
    src = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else str(Path(src).with_suffix("")) + "_transcript.json"
    hw = sys.argv[3] if len(sys.argv) > 3 else None
    r = run(src, out, hotwords=hw)
    print(json.dumps({k: r[k] for k in ("n_sentences", "audio_duration_s", "timestamp_anomalies",
                                        "coverage_ratio", "asr_seconds")}, ensure_ascii=False))
    print("前3句:", json.dumps(r["sentences"][:3], ensure_ascii=False))
