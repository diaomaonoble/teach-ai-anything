# -*- coding: utf-8 -*-
"""材料定稿：把事件流 + 转写（可为空）落成给 AI 学的材料包。

抽出来单独一个模块，是为了让两条路径共用同一套产出：
  A) 录制机当场转写（业务人员电脑能跑模型）
  B) 录制机不转写，只出原声；带回来后用 补转录.bat 再定稿（retranscribe.py 调同一个函数）
两条路径产出的 report.md / timeline.html / 字段字典 / 接口契约 完全同构。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from analyze import (attach_speech, build_report_md, build_timeline_html,
                     collect_field_candidates, index_api)

LIMITS = [
    "所有时刻均为本机会话相对毫秒；音视频为单进程同容器编码，起始偏移见锚点。",
    "时间相邻不等于因果：报告只呈现先后与邻近，业务因果需业务人员确认。",
    "只能看到浏览器发出的请求；服务端内部 SQL/后台任务不可见。",
    "深录正文与请求原件独立归档并校验 SHA-256；预算不足或取回失败明确记缺口，预览不等于完整正文。",
    "没有ASR不等于没有讲解；未加载不等于全库；仅在声明范围内已记录。",
    "专用浏览器为独立身份，不含业务人员日常浏览器的登录态与扩展。",
]

DEMO_MODE_NOTE = ("★ 演示模式：起始网址是本地合成页，不是真实线上网站。"
                  "此会话仅用于验证录制链路，不可当作业务口径依据。")


def build_all(out_dir, meta, events, transcript, write_manifest=True):
    """写出全部材料文件，返回 artifacts 字典。"""
    out_dir = Path(out_dir)
    api = index_api(events, root=out_dir)
    fields = collect_field_candidates(events, root=out_dir)
    aligned = attach_speech(events, transcript, root=out_dir)

    av_file = "av.mp4" if (out_dir / "av.mp4").exists() else None
    meta = dict(meta)
    meta.setdefault("limitations", list(LIMITS))
    audit = None
    try:
        from coverage_audit import write_capture_audit
    except ModuleNotFoundError as exc:
        if exc.name != 'coverage_audit' or meta.get('capture_schema') == 'deep-v1' or 'capture_quality' in meta:
            raise  # Missing deep audit is a real dependency failure, never green.
    else:
        audit = write_capture_audit(out_dir, events, meta)
        meta['capture_quality'] = audit['summary']

    (out_dir / "report.md").write_text(
        build_report_md(meta, events, transcript, aligned, api, fields, root=out_dir), encoding="utf-8")
    (out_dir / "timeline.html").write_text(
        build_timeline_html(meta, events, transcript, aligned, av_file=av_file, root=out_dir), encoding="utf-8")
    (out_dir / "field_dictionary.json").write_text(json.dumps(
        {"response_fields": fields["response_fields"], "grid_headers": fields["grid_headers"],
         "form_labels": fields["form_labels"]}, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "api_contract.json").write_text(json.dumps(
        {"observed_at_local": meta.get("started_at_local"), "tabs": meta.get("tabs_seen"),
         "endpoints": api,
         "network_calls": sum(r['calls'] for r in api.values()),
         "batch_subcalls": sum(r.get('batch_calls', 0) for r in api.values()),
         "capture_quality": meta.get('capture_quality'),
         "note": "仅由本场声明范围内的真实请求/响应归纳；子调用不重复计入网络次数；未加载不等于全库；SQL不可见"},
        ensure_ascii=False, indent=1), encoding="utf-8")
    if write_manifest:
        (out_dir / "manifest.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    artifacts = {"report": str(out_dir / "report.md"),
                 "timeline": str(out_dir / "timeline.html"),
                 "field_dictionary": str(out_dir / "field_dictionary.json"),
                 "api_contract": str(out_dir / "api_contract.json")}
    if audit is not None:
        artifacts.update(audit.get('artifacts') or {})
        artifacts.update(capture_audit=str(out_dir/'capture_audit.json'),
                         capture_completeness=str(out_dir/'采集完整性.md'),
                         evidence_index=str(out_dir/'evidence_index.jsonl'))
    if av_file:
        artifacts["av"] = str(out_dir / "av.mp4")
    if transcript:
        artifacts["transcript"] = str(out_dir / "transcript.json")
    if (out_dir / "audio.wav").exists():
        artifacts["audio"] = str(out_dir / "audio.wav")
    return {"artifacts": artifacts, "api_endpoints": list(api),
            "n_sentences": (transcript or {}).get("n_sentences", 0), "meta": meta}
