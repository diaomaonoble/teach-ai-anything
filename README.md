# Teach AI Anything (教 AI 一切)

![Teach AI Anything — Show a Web Workflow Once, Auto-Compile an AI-Executable Playbook](./docs/preview_hero.png)

<!-- DIRECT_DOWNLOAD_START -->
## 📦 官方免 Git 直链下载（国内朋友可直接下载压缩包，带防篡改 SHA-256 校验）

- **Release 发布页**：https://github.com/diaomaonoble/teach-ai-anything/releases/tag/v1.0.0
- **压缩包直链（153 KB）**：https://github.com/diaomaonoble/teach-ai-anything/releases/download/v1.0.0/Teach-AI-Anything-v1.0.0.zip
- **校验文件直链**：https://github.com/diaomaonoble/teach-ai-anything/releases/download/v1.0.0/CHECKSUMS.sha256
- **整包 SHA-256**：`73CF35B40D41964EA2724FAD3FC9158AA30BD6BC57B93BED28BB15089FDE2679`

> **免折腾提示**：不需要会用 `git`！直接点上方压缩包直链下载（若网络访问 GitHub 较慢，可开代理或用常用下载器拉取），**落盘后先核对 SHA-256 严格等于 `73CF35B40D41964EA2724FAD3FC9158AA30BD6BC57B93BED28BB15089FDE2679`** 再解压；然后把整个解压目录交给你的本机 AI（Claude Code / Antigravity / Cursor / Codex / Hermes / Trae）并复制下方提示词即可全自动跑通！
<!-- DIRECT_DOWNLOAD_END -->

> **Stop spending 3 hours writing 5,000-word prompts to explain a web workflow.**  
> **Show it ONCE on screen while talking out loud — Teach AI Anything captures your clicks, hovers, DOM selectors, live XHR/Fetch APIs, response schemas, and millisecond-aligned voice narration, then compiles an AI-executable playbook automatically.**
>
> **别再费劲写几千字提示词教 AI 操作网页了——自己边演示边说一遍，它把点击、悬停、语音讲解、底层接口与字段字典全部毫秒对齐，直接把任何网页工作流「一键教会」Claude / Antigravity / Cursor / Hermes！**

```text
Human Demonstrates Once (Click + Hover + Talk Out Loud)
                        │
   ┌────────────────────┼────────────────────┐
   ▼                    ▼                    ▼
Isolated CDP Browser  4K-Crisp FFmpeg     Optional Deferred ASR
(Zero impact on your  (Single-process AV, (Record light on laptop,
 daily browser; multi  15fps CFR lock,     retranscribe on GPU PC
 tab auto-tracking)    mic loudnorm+limit) via 1-click script)
   │                    │                    │
   └────────────────────┼────────────────────┘
                        ▼
        Millisecond-Aligned AI Handoff Bundle
   ├── report.md            ← Give this directly to ANY AI Agent!
   ├── timeline.html        ← Interactive human review timeline
   ├── api_contract.json    ← Every API method, status, query & payload shape
   ├── field_dictionary.json← Auto-inferred response fields & types
   ├── events.jsonl         ← Full-fidelity raw interaction stream
   └── av.mp4 + transcript  ← Video + sentence-level timestamped transcript
```

## Why It Beats Screen Recordings & Plain Browser Recorders

| Pain Point | Typical Screen Recorder | Chrome DevTools Recorder | **Teach AI Anything** |
|---|---|---|---|
| Captures **WHY** you clicked (voice narration) | Video only (AI can't parse fast) | ❌ No audio | ✅ Millisecond-aligned voice ↔ click ↔ API |
| Captures hidden **XHR/Fetch APIs & field schemas** | ❌ Pixels only | ❌ DOM only | ✅ Full `api_contract.json` + `field_dictionary.json` |
| Works on **4K / 225% DPI** Windows laptops | Often blurry / downscaled | N/A | ✅ Per-Monitor V2 DPI-aware native resolution |
| Survives **long 1–2 hour sessions** | Breaks on sleep / misclick close | Fragile | ✅ Anti-sleep keepalive + tray protection + 15s watchdog |
| Works on **weak office laptops** | Heavy | Light | ✅ Deferred transcription handoff (`run_retranscribe.bat`) |
| Protects your **daily browser** | N/A | Shares profile | ✅ Dedicated isolated profile & PID-exact cleanup |

## Quick Start (Windows 10/11)

```bash
git clone https://github.com/diaomaonoble/teach-ai-anything.git
cd teach-ai-anything
pip install -r requirements.txt

# Launch the 3-step GUI (requires Edge/Chrome + ffmpeg in PATH)
run_teach_ai.bat
```

### 3-Step Workflow
1. **Open Demo Browser**: Launches an isolated Edge/Chrome window (never touches your personal browser). Navigate to ANY web app (ERP, SaaS dashboard, cloud console, admin panel, e-commerce backend) and log in.
2. **Test Mic & Pick Window**: One-click 3-second mic check (built-in highpass + loudnorm + limiter) and optional domain glossary keywords for sharper transcription.
3. **Demonstrate & Stop**: Operate naturally across multiple tabs while explaining out loud → Stop → Hand the generated `sessions/<timestamp>/report.md` + `api_contract.json` to your AI!

*(Optional: set `TEACH_AI_START_URL=https://your-app.com` to open your favorite site automatically, or `TEACH_AI_ALLOWED_HOSTS=app.example.com,api.example.com` to scope network capture strictly to specific domains.)*

> **录完之后怎么把材料喂给 AI 让它直接学会干活？** 直接复制 [PROMPTS_FOR_AI.md](./PROMPTS_FOR_AI.md) 里的黄金提示词！

## Honest Boundaries
- Captures browser-side DOM events and HTTP/XHR/Fetch traffic only (cannot see server-side internal SQL or backend cron jobs).
- Built-in privacy scrubber redacts GUIDs, emails, and phone numbers in labels, **but always review `sessions/` before sharing bundles externally** (especially if your screen showed sensitive business data).
- Tested on Windows 10/11 x64 with Chrome/Edge + FFmpeg.

## ⭐ 支持与交流

如果「边演示边说一遍就教会 AI」帮你省下了写几千字提示词的时间，欢迎顺手点一下右上角的 **⭐ Star** 收藏防走丢，也让更多正在折腾网页自动化的朋友看到！  
遇到适配问题或有新想法，欢迎随时提 [Issue](https://github.com/diaomaonoble/teach-ai-anything/issues) 或 PR。

## License
MIT
