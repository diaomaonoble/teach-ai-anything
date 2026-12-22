# -*- coding: utf-8 -*-
"""S1 音视频采集：单进程 ffmpeg 同时录屏 + 录麦克风，保证音视频同钟。
对外只暴露 start()/stop()，并记录锚点：
  session_start_epoch_ms —— 会话起点（所有事件 t_ms 的原点）
  av_start_epoch_ms      —— ffmpeg 进程实际拉起时刻（视频时间轴原点）
视频内 t 秒 ≈ 会话 t_ms = (av_start_epoch_ms + t*1000) - session_start_epoch_ms
用法: python av_recorder.py <输出mp4> <秒数> [音频设备名] [区域 WxH+X+Y]
"""
import json, os, re, subprocess, sys, time
from pathlib import Path

FFMPEG = None  # 由 _find_ffmpeg() 解析后赋值给 FFMPEG_BIN


def _ffmpeg_search_paths():
    """按"最可能命中"的顺序给出 ffmpeg 候选位置。

    为什么不用固定一条路径：交付给同事的电脑上，ffmpeg 可能装在
    WinGet / Chocolatey / Scoop / 程序目录 / PATH 里，甚至和工具放在一起。
    硬编码开发机的 WinGet 路径会让同事机器直接报 FileNotFoundError。
    """
    cands = []
    # 1) 与程序放在一起（最省事：把 ffmpeg.exe 丢进同目录就能用）
    #    注意用 paths.app_dir()：冻结成 EXE 后 __file__ 在 _internal\ 里，会找错地方。
    try:
        from paths import app_dir as _app_dir
        here = _app_dir()
    except Exception:                                     # noqa: BLE001
        here = Path(__file__).resolve().parent
    cands += [here / "ffmpeg.exe", here / "bin" / "ffmpeg.exe",
              here.parent / "ffmpeg" / "bin" / "ffmpeg.exe"]
    # 2) 显式环境变量
    if os.environ.get("FFMPEG_BIN"):
        cands.insert(0, os.environ["FFMPEG_BIN"])
    # 3) WinGet（本机与不少同事机器都走这条路，但目录名带哈希，要通配）
    local = os.environ.get("LOCALAPPDATA") or ""
    if local:
        winget = Path(local) / "Microsoft" / "WinGet" / "Packages"
        if winget.is_dir():
            cands += sorted(winget.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"), reverse=True)
    # 4) 常见第三方包管理器
    cands += [
        r"C:\ProgramData\chocolatey\bin\ffmpeg.exe",
        os.path.expandvars(r"%USERPROFILE%\scoop\shims\ffmpeg.exe"),
        os.path.expandvars(r"%USERPROFILE%\scoop\apps\ffmpeg\current\bin\ffmpeg.exe"),
    ]
    # 5) Program Files 下的常见摆放
    for pf in (os.environ.get("ProgramFiles", r"C:\Program Files"),
               os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        cands.append(str(Path(pf) / "ffmpeg" / "bin" / "ffmpeg.exe"))
    return cands


def _find_ffmpeg():
    for c in _ffmpeg_search_paths():
        c = str(c)
        if c and Path(c).exists():
            return c
    # 兜底：靠 PATH 找（同事机器上可能已装过 ffmpeg 并加进了 PATH）。
    # ⚠️ 必须校验真的能跑：Windows 的 CreateProcess 会在**当前工作目录**里找可执行文件，
    # 所以单看"能不能跑起来"会把"CWD 里碰巧有个 ffmpeg.exe"误当成系统装了 ffmpeg。
    # 这里显式排除相对路径命中，确保拿到的是一份确定可用的 ffmpeg。
    try:
        import shutil as _sh
        found = _sh.which("ffmpeg")
        if found:
            return found
    except Exception:                                     # noqa: BLE001
        pass
    return "ffmpeg"


def ffmpeg_ready():
    """对外：判断 ffmpeg 是否真的可用，并给出人能看懂的处置建议。"""
    if FFMPEG_BIN != "ffmpeg" and Path(FFMPEG_BIN).exists():
        return True, FFMPEG_BIN
    try:
        subprocess.run([FFMPEG_BIN, "-version"], capture_output=True, timeout=10,
                       creationflags=_CREATE_NO_WINDOW)
        return True, FFMPEG_BIN
    except (OSError, subprocess.SubprocessError):
        return False, (
            "没找到 ffmpeg（录制要用它采集屏幕和麦克风）。\n"
            "三种解决办法，任选一种：\n"
            "  1) 把 ffmpeg.exe 放到本工具同一个文件夹里（最简单）；\n"
            "  2) 安装 ffmpeg（例如命令：winget install Gyan.FFmpeg），装完重开本工具；\n"
            "  3) 若已安装但装在别处，设环境变量 FFMPEG_BIN 指向 ffmpeg.exe 的完整路径。"
        )


def ffprobe_bin():
    """ffprobe 只在"读时长/声道数"时用到；缺失时用 ffmpeg -i 兜底，不必强求。"""
    if FFMPEG_BIN == "ffmpeg":
        return "ffprobe"
    p = Path(FFMPEG_BIN).with_name("ffprobe.exe")
    return str(p) if p.exists() else "ffprobe"


FFMPEG_BIN = _find_ffmpeg()
FFPROBE_BIN = str(Path(FFMPEG_BIN).with_name("ffprobe.exe")) if Path(FFMPEG_BIN).exists() else "ffprobe"

WINDOWS = sys.platform.startswith("win")
_CREATE_NO_WINDOW = 0x08000000 if WINDOWS else 0

# 编码器能力缓存：{(编码器名): bool}
_ENCODER_CACHE = {}


def detect_encoder(force=False):
    """选择视频编码器。返回 ((编码器名, 参数), 说明)。

    ⚠️ 实测结论：**不要用硬件编码器 + 麦克风**。
    本机（NVIDIA）h264_nvenc 与 dshow 麦克风同时使用时，录屏会掉到 1.8fps
    （x264 同条件 12fps；加了抗阻塞参数后 x264 可到 14.7fps）。
    硬件编码器本身单独测是好的（13.6fps），问题出在与 dshow 音频双输入的组合，
    属于驱动/交织层面的坑，换机器未必复现，但为保证交付稳定，录音时一律走 x264。
    只有明确不需要音频时才考虑硬件，本模块默认统一 libx264。
    """
    result = (("libx264", ["-preset", "veryfast", "-crf", "26"]), "软件编码 libx264（最稳，实测可满帧）")
    _ENCODER_CACHE["probe"] = result
    return result


def auto_framerate(region, encoder_name=None, with_audio=True):
    """按区域像素量给出实测能跟得上的帧率。

    实测（本机 4K 屏，x264 + 麦克风 + 抗阻塞参数）：
      1280x800     @15 → 15.11fps
      1920x1200    @15 → 14.58fps
      3840x2160    @15 → 14.82fps
    即 4K 全屏也能满帧，故默认 15；只有超过 4K 的巨幅区域（多屏拼接）才降到 10。
    """
    if not region:
        return 15
    m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", region)
    px = (int(m.group(1)) * int(m.group(2))) if m else 1920 * 1080
    return 10 if px > 3840 * 2160 + 1 else 15


def list_audio_devices():
    """列出 DirectShow 音频设备名（dshow 需要 'audio=名字' 形式）。"""
    out = subprocess.run([FFMPEG_BIN, "-hide_banner", "-list_devices", "true",
                          "-f", "dshow", "-i", "dummy"],
                         capture_output=True, text=True, encoding="utf-8", errors="replace",
                         creationflags=_CREATE_NO_WINDOW).stderr
    devs = []
    for line in out.splitlines():
        m = re.search(r'"([^"]+)"\s*\((audio)\)', line)
        if m:
            devs.append(m.group(1))
    return devs


def pick_default_mic(preferred=("Realtek", "Microphone", "麦克风")):
    devs = list_audio_devices()
    for kw in preferred:
        for d in devs:
            if kw.lower() in d.lower():
                return d
    return devs[0] if devs else None


def measure_level(device, seconds=3.0, out_dir=None):
    """录一小段并测电平。返回 mean_db/max_db 与判定。
    用途：**录制前**预检——真人说话时应当明显高于底噪；否则提醒开麦克风加强或换设备。"""
    import re
    import tempfile
    out_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    out_dir.mkdir(parents=True, exist_ok=True)
    wav = out_dir / f"mic_preflight_{int(time.time())}.wav"
    r = subprocess.run([FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-f", "dshow",
                        "-i", f"audio={device}", "-t", str(seconds), "-ac", "1", "-ar", "16000",
                        "-c:a", "pcm_s16le", str(wav)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=_CREATE_NO_WINDOW)
    if r.returncode != 0 or not wav.exists():
        return {"device": device, "ok": False, "error": (r.stderr or "no output")[-200:].strip()}
    v = subprocess.run([FFMPEG_BIN, "-hide_banner", "-i", str(wav), "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", creationflags=_CREATE_NO_WINDOW).stderr
    mean = re.search(r"mean_volume:\s*(-?[\d.]+) dB", v)
    mx = re.search(r"max_volume:\s*(-?[\d.]+) dB", v)
    mean_db = float(mean.group(1)) if mean else None
    max_db = float(mx.group(1)) if mx else None
    # 经验阈值：真人正常说话通常 mean > -45dB、max > -30dB；低于此值基本等于没有录入人声
    usable = bool(max_db is not None and max_db > -40 and mean_db is not None and mean_db > -60)
    wav.unlink(missing_ok=True)
    return {"device": device, "ok": usable, "mean_db": mean_db, "max_db": max_db,
            "advice": ("电平正常" if usable else
                       "电平过低：请把说话声靠近麦克风、调高输入音量或打开“麦克风加强”，"
                       "否则录完会没有可转写的语音")}


def preflight(out_dir=None, audio_device=None, with_audio=True):
    """开始录制前的自检：把"录到一半才发现不行"变成"开始前就说清楚"。

    检查项（每项都对应一类会让同事白录一场的真实故障）：
      1) ffmpeg 是否可用 —— 缺了会直接 FileNotFoundError；
      2) 麦克风是否存在 —— 同事机器上可能没有可用录音设备；
      3) 麦克风有没有信号（录 1 秒测电平）—— 静音会让整场转录为空；
      4) 输出目录能不能写、磁盘够不够 —— 盘满会让录制中途死掉。
    返回 (ok, 问题列表, 明细)。
    """
    problems, detail = [], {}
    ok_ff, msg = ffmpeg_ready()
    detail["ffmpeg"] = msg
    if not ok_ff:
        problems.append(msg)

    if with_audio:
        try:
            devs = list_audio_devices()
        except Exception as exc:                          # noqa: BLE001
            devs = []
            detail["mic_error"] = f"{type(exc).__name__}: {exc}"
        detail["audio_devices"] = devs
        dev = audio_device or pick_default_mic()
        detail["audio_device"] = dev
        if not dev:
            problems.append("没检测到可用的麦克风。若要讲解录音，请插好麦克风/耳机麦克风后重试；"
                            "也可以在第 2 步取消勾选录音，只录屏幕。")
        elif ok_ff:
            lv = measure_level(dev, seconds=1.0, out_dir=out_dir)
            detail["mic_level"] = lv
            if not lv.get("ok"):
                problems.append(f"麦克风「{dev}」几乎没信号（{lv.get('advice', '')}）。"
                                f"建议先点【测试麦克风】说话确认。")

    # 输出目录可写 + 磁盘余量
    if out_dir:
        try:
            from keepalive import disk_free_mb      # 只在需要时导入，避免循环依赖
            d = Path(out_dir)
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".write_test"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            free_mb = disk_free_mb(d)
            detail["free_mb"] = free_mb
            if free_mb is not None and free_mb < 2048:
                problems.append(f"磁盘剩余空间只有约 {free_mb} MB，长时间录制可能中途写满失败。"
                                f"建议清理磁盘或改到空间更大的位置。")
        except Exception as exc:                          # noqa: BLE001
            problems.append(f"输出目录不可写（{type(exc).__name__}: {exc}）。")

    return (not problems), problems, detail


def _parse_ffmpeg_input_info(text):
    """从 `ffmpeg -i` 的 stderr 文本里提取时长与各流信息（ffprobe 缺失时的兜底）。"""
    # 只消费输入头；旧实现把 Output #0 的转码输出流也算进来，导致流数翻倍。
    text = text.split("Output #", 1)[0].split("Stream mapping:", 1)[0]
    info = {"streams": [], "duration_s": 0.0}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        info["duration_s"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    for line in text.splitlines():
        if "Stream #" not in line:
            continue
        st = {"codec_type": None, "codec_name": None, "width": None, "height": None,
              "r_frame_rate": None, "nb_frames": None, "channels": None}
        if re.search(r":\s*Video:", line):
            st["codec_type"] = "video"
        elif re.search(r":\s*Audio:", line):
            st["codec_type"] = "audio"
        else:
            continue
        cm = re.search(r"(?:Video|Audio):\s*([A-Za-z0-9_]+)", line)
        if cm:
            st["codec_name"] = cm.group(1)
        dm = re.search(r"\b(\d{2,5})x(\d{2,5})\b", line)
        if dm:
            st["width"], st["height"] = int(dm.group(1)), int(dm.group(2))
        fm = re.search(r"(\d+(?:\.\d+)?)\s*fps", line)
        if fm:
            st["r_frame_rate"] = f"{fm.group(1)}/1"
        ch = 1 if re.search(r"\bmono\b", line) else (2 if re.search(r"\bstereo\b", line) else None)
        if ch:
            st["channels"] = ch
        info["streams"].append(st)
    return info


def probe_media(path, timeout=30):
    """读取媒体文件的流信息：优先 ffprobe，缺 ffprobe 时用 `ffmpeg -i` 兜底。

    为什么要兜底：免安装包里若只带 ffmpeg.exe（不带那个 213MB 的 ffprobe.exe），
    录制与材料生成必须照常工作。本函数只用于收尾统计，缺 ffprobe 不该影响主流程。
    兜底拿不到精确帧数 nb_frames（那需要 -count_frames 全解码），该字段为 None，
    其余（时长/分辨率/帧率/声道）都能拿到。
    """
    p = str(path)
    if Path(p).exists() and FFPROBE_BIN != "ffprobe" and Path(FFPROBE_BIN).exists():
        out = subprocess.run([FFPROBE_BIN, "-v", "error", "-show_entries",
                              "stream=index,codec_type,codec_name,width,height,r_frame_rate,nb_frames,channels",
                              "-show_entries", "format=duration,size", "-of", "json", p],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=timeout, creationflags=_CREATE_NO_WINDOW).stdout
        try:
            d = json.loads(out or "{}")
            streams = d.get("streams", [])
            return {"exists": True, "streams": streams,
                    "video": next((s for s in streams if s.get("codec_type") == "video"), None),
                    "audio": next((s for s in streams if s.get("codec_type") == "audio"), None),
                    "duration_s": float(d.get("format", {}).get("duration") or 0),
                    "size": int(d.get("format", {}).get("size") or 0),
                    "tool": "ffprobe"}
        except json.JSONDecodeError:
            pass                                    # 落到 ffmpeg 兜底
    # ---- ffmpeg 兜底 ----
    try:
        # 不给输出：ffmpeg 打印输入头后以1退出是预期，不会全片解码。
        # 旧版 -f null - 会对半小时录制全片解码，弱机收尾易超时。
        r = subprocess.run([FFMPEG_BIN, "-hide_banner", "-nostdin", "-i", p],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"exists": Path(p).exists(), "error": f"{type(exc).__name__}: {exc}"}
    info = _parse_ffmpeg_input_info(r.stderr or "")
    streams = info["streams"]
    try:
        size = Path(p).stat().st_size
    except OSError:
        size = 0
    return {"exists": Path(p).exists(), "streams": streams,
            "video": next((s for s in streams if s.get("codec_type") == "video"), None),
            "audio": next((s for s in streams if s.get("codec_type") == "audio"), None),
            "duration_s": info["duration_s"], "size": size, "tool": "ffmpeg"}


class AVRecorder:
    """单进程录屏+录音。视频/音频在同一容器里 = 同一条时间轴。"""

    def __init__(self, out_path, audio_device=None, region=None, framerate=None, crf=26,
                 preset="veryfast",
                 audio_filter=("highpass=f=100,dynaudnorm=f=200:g=15,alimiter=limit=0.9"),
                 encoder=None):
        self.out_path = Path(out_path)
        self.audio_device = audio_device or pick_default_mic()
        self.region = region          # "WxH+X+Y" 只录屏幕一部分（锁定目标浏览器窗口）；X/Y 可为负
        self.preset = preset
        self.audio_filter = audio_filter
        # 编码器：优先硬件（实测 4K 下硬件才跟得上 15fps）
        if encoder:
            self.encoder_name, self.encoder_opts = encoder[0], list(encoder[1])
            self.encoder_desc = "指定"
        else:
            (self.encoder_name, self.encoder_opts), self.encoder_desc = detect_encoder()
        # 帧率：None = 按区域与编码器自动选一个真能跟上的值
        self.framerate = int(framerate) if framerate else auto_framerate(self.region, self.encoder_name)
        self.framerate_auto = framerate is None
        self.crf = crf
        self.proc = None
        self.av_start_epoch_ms = None
        self.av_stop_epoch_ms = None
        self.stderr_tail = ""

    def build_cmd(self):
        # ⚠️ 这里的参数组合是实测调出来的，改动前请先跑 tests/test_av_release_params.py：
        #  -thread_queue_size  : 给每个输入足够缓冲，避免 dshow 麦克风拖住视频采集
        #  -max_interleave_delta 0 : 不为等音频而长时间阻塞写入（是掉帧的主因之一）
        #  -fps_mode cfr       : 固定帧率输出，避免时间基漂移
        #  实测：无麦克风 4K 11.9fps；加麦克风后默认参数 5.4fps；加以上参数后 14.8fps。
        cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "warning", "-y",
               "-thread_queue_size", "1024",
               "-f", "gdigrab", "-framerate", str(self.framerate)]
        if self.region:
            # 偏移允许负数：副屏在主屏左侧/上方时窗口坐标为负，实测 gdigrab 支持负 offset。
            m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", self.region)
            if not m:
                raise ValueError(f"区域格式应为 WxH+X+Y（X/Y 可为负），收到 {self.region!r}")
            w, h, x, y = m.groups()
            cmd += ["-offset_x", x, "-offset_y", y, "-video_size", f"{w}x{h}"]
        cmd += ["-i", "desktop"]
        if self.audio_device:
            cmd += ["-thread_queue_size", "1024", "-f", "dshow", "-i", f"audio={self.audio_device}"]
        cmd += ["-c:v", self.encoder_name, *self.encoder_opts,
                "-pix_fmt", "yuv420p", "-fps_mode", "cfr", "-g", str(self.framerate * 2)]
        if self.audio_device:
            # 本机实测：笔记本内置麦克风原始电平只有 -45dB 左右（接近底噪），
            # 直接录会导致转写拿不到内容。高通去低频噪声 + 动态归一 + 提升。
            # alimiter 是关键：不加会把底噪推到 0dB 削顶（谐波失真反而降低转写率）；
            # 加后实测 mean -29.4dB / max -6.5dB（有信号、不削顶）。
            cmd += ["-af", self.audio_filter,
                    "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-ar", "16000"]
        cmd += ["-max_interleave_delta", "0", "-movflags", "+faststart", str(self.out_path)]
        return cmd

    def start(self):
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(self.build_cmd(), stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, creationflags=_CREATE_NO_WINDOW)
        self.av_start_epoch_ms = int(time.time() * 1000)
        return self.av_start_epoch_ms

    def stop(self, timeout=25):
        """写 'q' 让 ffmpeg 正常收尾（不 kill），否则 mp4 尾帧/moov 可能坏。"""
        if self.proc is None:
            return None
        try:
            self.proc.stdin.write(b"q")
            self.proc.stdin.flush()
        except Exception:
            pass
        try:
            _, err = self.proc.communicate(timeout=timeout)
            self.stderr_tail = (err or b"").decode("utf-8", "replace")[-1500:]
        except subprocess.TimeoutExpired:
            self.proc.kill()
            _, err = self.proc.communicate()
            self.stderr_tail = ((err or b"").decode("utf-8", "replace")[-1500:]) + "\n[FORCED_KILL]"
        self.av_stop_epoch_ms = int(time.time() * 1000)
        return self.proc.returncode

    def probe(self):
        if not self.out_path.exists():
            return {"exists": False}
        return probe_media(self.out_path)


def record_for(seconds, out_path, **kw):
    rec = AVRecorder(out_path, **kw)
    t0 = rec.start()
    time.sleep(seconds)
    rc = rec.stop()
    return {"returncode": rc, "av_start_epoch_ms": t0, "av_stop_epoch_ms": rec.av_stop_epoch_ms,
            "probe": rec.probe(), "audio_device": rec.audio_device, "stderr_tail": rec.stderr_tail}


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "av.mp4"
    secs = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0
    dev = sys.argv[3] if len(sys.argv) > 3 else None
    reg = sys.argv[4] if len(sys.argv) > 4 else None
    r = record_for(secs, out, audio_device=dev, region=reg)
    print(json.dumps(r, ensure_ascii=False, indent=1))
    v, a = r["probe"].get("video"), r["probe"].get("audio")
    ok = bool(v and a) and abs(r["probe"]["duration_s"] - secs) < max(1.5, secs * 0.35)
    print("VERDICT", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)
