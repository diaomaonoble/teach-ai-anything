# 给 AI 的精准接手提示词（PROMPTS_FOR_AI）

> 适用对象：Claude Code、Antigravity、Hermes、Cursor、Codex 等任何 AI Agent。

---

## 场景一：一键安装「教 AI 一切」并完成环境体检

```text
请帮我部署开源项目 Teach AI Anything（网页教学录制器）：
- 仓库地址：https://github.com/diaomaonoble/teach-ai-anything

请按以下步骤执行：
1. 克隆仓库到本地，安装 `requirements.txt` 里的核心依赖（websocket-client、Pillow、pystray）。
2. 检查我电脑上是否已有 `ffmpeg` 和 Edge/Chrome；如果缺 ffmpeg 请帮我安装或告诉我最简安装方式。
3. 对 `src/` 下的 Python 文件跑一次 `python -m py_compile` 确认零语法错误。
4. 告诉我如何双击 `run_teach_ai.bat` 开始我的第一场「边做边说教 AI」录制。
```

---

## 场景二：把刚录好的教学包喂给 AI，让它直接学会并写出自动化脚本（核心杀手锏！）

```text
我刚刚用 Teach AI Anything 亲手演示了一遍一个网页工作流，录制产物在这个目录：
- 录制目录：<填 sessions/<时间戳> 目录路径>

请你完整读取里面的 `report.md`、`api_contract.json` 和 `field_dictionary.json`（必要时结合 `events.jsonl` 与 `transcript.json`）：
1. 用白话复述你学到的完整业务步骤（第几步在哪个页面点什么、填什么、触发了什么接口、拿到了什么字段）。
2. 严格区分「已从真实事件/响应确认的选择器与接口」和「存在动态 ID/不确定的地方」，绝不猜字段。
3. 基于这份教学包，帮我把这套流程封装成一个**可复用的自动化脚本或 Agent Skill**（优先走只读验收 / `--dry-run` 模式，确认无误后再执行真实写操作）。
4. 严禁把录制里可能出现的真实 Cookie、Token 或客户隐私数据硬编码进新脚本。
```

---

## 场景三：在性能机上给「只录了原声」的教学包补转录字幕

```text
请使用 Teach AI Anything 给我在轻薄本上录好的教学包 `<填会话目录>` 补跑本地语音转写并刷新报告：
1. 检查本机 `funasr` 与模型目录（环境变量 `FUNASR_MODELS_DIR`），确认可用后运行：
   python src/retranscribe.py "<会话目录>" <可选：逗号分隔的业务专有名词>
2. 跑完后核对目录内已生成 `transcript.json`，且 `report.md` 与 `timeline.html` 已更新为带句级时间戳讲解的完整版。
```
