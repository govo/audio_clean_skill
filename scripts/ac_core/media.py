"""媒体 IO：探测、流式解码、流式写回、视频回封、长度校验。

设计要点
--------
* 全程 f32 单精度、48kHz（视频）或原采样率（纯音频优先保持）。
* 流式解码/写盘，1 小时素材内存恒定（~30s 块）。
* 输出样本数严格等于输入解码样本数 —— 长度契约由「计数」保证，不靠容器时长猜。
* 视频一律 `-c:v copy`，画面零重编码。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Iterator, List, Optional

import numpy as np

AUDIO_EXT = {".wav", ".flac", ".mp3", ".aac", ".m4a", ".ogg", ".opus", ".aif", ".aiff", ".wma", ".ape"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".webm", ".flv", ".ts", ".mts", ".m2ts", ".3gp"}
ALL_EXT = AUDIO_EXT | VIDEO_EXT


class MediaError(RuntimeError):
    pass


@dataclass
class MediaInfo:
    path: str
    is_video: bool
    duration: float
    sample_rate: int
    channels: int
    audio_codec: str = ""
    video_codec: str = ""
    width: int = 0
    height: int = 0
    fps: float = 0.0
    bit_rate: int = 0
    container: str = ""
    raw: dict = field(default_factory=dict)

    @property
    def ext(self) -> str:
        return os.path.splitext(self.path)[1].lower()

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "is_video": self.is_video,
            "duration_sec": round(self.duration, 3),
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "audio_codec": self.audio_codec,
            "video_codec": self.video_codec,
            "resolution": f"{self.width}x{self.height}" if self.width else None,
            "fps": round(self.fps, 3) if self.fps else None,
            "container": self.container,
        }


def which(binary: str) -> Optional[str]:
    return shutil.which(binary)


def ensure_ffmpeg() -> str:
    p = which("ffmpeg")
    if not p:
        raise MediaError("找不到 ffmpeg。请先安装：brew install ffmpeg")
    return p


def _ffprobe_json(path: str) -> dict:
    exe = which("ffprobe") or "ffprobe"
    cmd = [exe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise MediaError(f"ffprobe 读取失败：{out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def probe(path: str) -> MediaInfo:
    if not os.path.isfile(path):
        raise MediaError(f"文件不存在：{path}")
    d = _ffprobe_json(path)
    streams = d.get("streams", [])
    fmt = d.get("format", {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    v = next((s for s in streams if s.get("codec_type") == "video"
              and s.get("disposition", {}).get("attached_pic", 0) == 0), None)
    if a is None:
        raise MediaError(f"没有音频流：{path}")

    def _dur(st, fallback):
        for key in ("duration", "duration_ts"):
            if key in st and st[key] not in (None, "N/A"):
                try:
                    val = float(st[key])
                    if key == "duration_ts":
                        val = val * float(st.get("time_base", "1/1000").split("/")[1]) \
                            if "/" in str(st.get("time_base", "")) else val / 1000.0
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return fallback

    dur = 0.0
    try:
        dur = float(fmt.get("duration", 0) or 0)
    except (TypeError, ValueError):
        pass
    dur = _dur(a, dur) or dur

    fps = 0.0
    if v is not None:
        try:
            num, den = v.get("avg_frame_rate", "0/1").split("/")
            fps = float(num) / float(den) if float(den) else 0.0
        except (ValueError, ZeroDivisionError):
            fps = 0.0

    return MediaInfo(
        path=path,
        is_video=v is not None,
        duration=dur,
        sample_rate=int(a.get("sample_rate", 48000)),
        channels=int(a.get("channels", 2)),
        audio_codec=a.get("codec_name", ""),
        video_codec=(v or {}).get("codec_name", ""),
        width=int((v or {}).get("width", 0) or 0),
        height=int((v or {}).get("height", 0) or 0),
        fps=fps,
        bit_rate=int(fmt.get("bit_rate", 0) or 0),
        container=fmt.get("format_name", ""),
        raw=d,
    )


# --------------------------------------------------------------------------
# 流式解码
# --------------------------------------------------------------------------

def iter_audio(path: str, sample_rate: int, channels: int,
               chunk_sec: float = 30.0, overlap_sec: float = 0.25,
               start_sec: float = 0.0) -> Iterator[tuple]:
    """流式解码为 f32 块。

    yield (array[n, ch], is_first, is_last)
    块与块之间带 overlap_sec 的重叠（返回给调用方用于上下文，不重复写盘）。
    """
    ensure_ffmpeg()
    sr = sample_rate
    ch = channels
    frame_bytes = 4 * ch
    chunk_frames = int(chunk_sec * sr)
    ov_frames = int(overlap_sec * sr)

    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += ["-i", path, "-map", "0:a:0", "-vn",
            "-f", "f32le", "-acodec", "pcm_f32le",
            "-ar", str(sr), "-ac", str(ch), "-"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    carry = np.zeros((0, ch), dtype=np.float32)
    first = True
    try:
        while True:
            buf = proc.stdout.read((chunk_frames + ov_frames) * frame_bytes)
            if not buf:
                break
            usable = len(buf) - (len(buf) % frame_bytes)
            if usable <= 0:
                break
            data = np.frombuffer(buf[:usable], dtype=np.float32)
            block = data.reshape(-1, ch).copy()
            if carry.size:
                block = np.concatenate([carry, block], axis=0)

            if block.shape[0] <= chunk_frames:
                # 不足一整块 → 收尾
                yield block, first, True
                carry = np.zeros((0, ch), dtype=np.float32)
                first = False
                break
            yield block[:chunk_frames], first, False
            first = False
            carry = block[chunk_frames:]

        if carry.shape[0] > 0:
            yield carry, first, True
            first = False
        if first:
            yield np.zeros((0, ch), dtype=np.float32), True, True
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        err = proc.stderr.read().decode("utf-8", "ignore")
        proc.wait()
        # 消费方提前停止会产生 Broken pipe，这不是错误
        if proc.returncode not in (0, None) and "Broken pipe" not in err and err.strip():
            raise MediaError(f"解码失败：{err.strip()[:400]}")


# --------------------------------------------------------------------------
# 写回
# --------------------------------------------------------------------------

class RawWriter:
    """流式写 f32le 裸流，最后交给 ffmpeg 封装。"""

    def __init__(self, path: str, channels: int):
        self.path = path
        self.channels = channels
        self.samples = 0
        self._fh = open(path, "wb")

    def write(self, block: np.ndarray):
        if block.size == 0:
            return
        arr = np.ascontiguousarray(block.astype(np.float32, copy=False))
        self._fh.write(arr.tobytes())
        self.samples += arr.shape[0]

    def close(self):
        self._fh.flush()
        self._fh.close()


def encode_from_raw(raw_path: str, sample_rate: int, channels: int, out_path: str,
                    fmt: str = "wav", codec: str = "pcm_s24le", bitrate: str = "",
                    filters: Optional[str] = None,
                    out_sample_rate: Optional[int] = None) -> None:
    """raw f32le → 目标音频文件。纯音频不加 `-shortest`（否则会截短）。"""
    ensure_ffmpeg()
    cmd = ["ffmpeg", "-v", "error", "-y", "-nostdin",
           "-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", raw_path,
           "-c:a", codec]
    if out_sample_rate and out_sample_rate != sample_rate:
        cmd += ["-ar", str(out_sample_rate)]
    if bitrate:
        cmd += ["-b:a", bitrate]
    if filters:
        cmd += ["-af", filters]
    cmd += [out_path]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise MediaError(f"编码失败：{out.stderr.strip()[:400]}")


def mux_video(src: str, raw_path: str, out_path: str, sample_rate: int = 48000,
              channels: int = 2, codec: str = "aac", bitrate: str = "256k",
              filters: Optional[str] = None,
              in_sample_rate: Optional[int] = None) -> None:
    """把处理后的音轨贴回原视频，画面 `copy`。

    以视频流长度为准：音频 apad 后由 -shortest 截齐，保证容器时长与输入一致。
    """
    ensure_ffmpeg()
    fs_in = in_sample_rate or sample_rate
    cmd = ["ffmpeg", "-v", "error", "-y", "-nostdin",
           "-i", src,
           "-f", "f32le", "-ar", str(fs_in), "-ac", str(channels), "-i", raw_path,
           "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "copy",
           "-c:a", codec, "-b:a", bitrate, "-ar", str(sample_rate)]
    af = []
    if filters:
        af.append(filters)
    af.append("apad")  # 补齐，让 -shortest 从视频侧截断
    cmd += ["-af", ",".join(af)]
    cmd += ["-shortest", "-movflags", "+faststart", out_path]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise MediaError(f"视频回封失败：{out.stderr.strip()[:400]}")


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------

def duration_of(path: str) -> float:
    return probe(path).duration


def compare_length(src: str, dst: str) -> dict:
    a, b = probe(src), probe(dst)
    delta = b.duration - a.duration
    tol = 1.0 / (a.fps or 30.0) + 0.002 if a.is_video else 0.020
    return {
        "src_duration": round(a.duration, 4),
        "dst_duration": round(b.duration, 4),
        "delta_sec": round(delta, 4),
        "tolerance_sec": round(tol, 4),
        "ok": abs(delta) <= tol,
        "video_stream_preserved": (a.is_video == b.is_video) and (
            not a.is_video or (a.video_codec == b.video_codec
                               and a.width == b.width and a.height == b.height)),
        "src_video": f"{a.video_codec} {a.width}x{a.height}@{round(a.fps,2)}" if a.is_video else None,
        "dst_video": f"{b.video_codec} {b.width}x{b.height}@{round(b.fps,2)}" if b.is_video else None,
    }


def measure_loudness(path: str) -> dict:
    """用 ffmpeg 的 ebur128 测真实响度（BS.1770 参考实现）。

    自算 LUFS 只能作为 fallback：K-weighting 近似 + 门限实现差异会带来 1-3LU 偏差，
    足以让"目标 -16 LUFS"变成 -13 或 -19。交付精度必须用参考实现。
    """
    import re
    exe = which("ffmpeg")
    if not exe:
        return {}
    cmd = [exe, "-hide_banner", "-nostats", "-i", path,
           "-af", "ebur128=peak=true", "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    txt = out.stderr
    res: dict = {}
    parts = txt.split("Integrated loudness:")
    if len(parts) > 1:
        seg = parts[1][:300]
        m = re.search(r"I:\s*(-?\d+\.?\d*)", seg)
        if m:
            res["lufs"] = float(m.group(1))
        m = re.search(r"LRA:\s*(-?\d+\.?\d*)", seg)
        if m:
            res["lra"] = float(m.group(1))
    m = re.search(r"Peak:\s*(-?\d+\.?\d*) dBFS", txt)
    if m:
        res["true_peak_dbfs"] = float(m.group(1))
    return res


def measure_raw_loudness(raw_path: str, sample_rate: int, channels: int) -> dict:
    """测裸 f32 流的响度（用 ffmpeg ebur128 参考实现）。

    EQ / 降噪会改变整体能量（削低频 = 变轻，提中高 = 变重），
    一次算好的增益必然有 1-3dB 偏差；用它做第二遍校正。
    """
    import re
    exe = which("ffmpeg")
    if not exe:
        return {}
    cmd = [exe, "-hide_banner", "-nostats",
           "-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", raw_path,
           "-af", "ebur128=peak=true", "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    txt = out.stderr
    res: dict = {}
    parts = txt.split("Integrated loudness:")
    if len(parts) > 1:
        m = re.search(r"I:\s*(-?\d+\.?\d*)", parts[1][:300])
        if m:
            res["lufs"] = float(m.group(1))
    m = re.search(r"Peak:\s*(-?\d+\.?\d*) dBFS", txt)
    if m:
        res["true_peak_dbfs"] = float(m.group(1))
    return res


def scan_inputs(target: str, recursive: bool = True) -> List[str]:
    """文件或目录 → 待处理文件列表（按扩展名过滤，稳定排序）。"""
    if os.path.isfile(target):
        return [target]
    if not os.path.isdir(target):
        raise MediaError(f"路径不存在：{target}")
    found: List[str] = []
    if recursive:
        for root, _dirs, files in os.walk(target):
            for f in sorted(files):
                if os.path.splitext(f)[1].lower() in ALL_EXT:
                    found.append(os.path.join(root, f))
    else:
        for f in sorted(os.listdir(target)):
            p = os.path.join(target, f)
            if os.path.isfile(p) and os.path.splitext(f)[1].lower() in ALL_EXT:
                found.append(p)
    # 跳过本工具自身产物
    found = [p for p in found if "_clean." not in os.path.basename(p)
             and os.sep + "_stems" + os.sep not in p]
    return found
