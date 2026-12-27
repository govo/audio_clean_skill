"""母带阶段（mastering）—— 全项目唯一的母带实现。

职责边界（硬规则，违反即流程错误）
----------------------------------
母带**只允许动整体**：母线压缩、整体增益（响度定标）、真峰值限幅、最终编码。

禁止在母带里做：
  · 降噪 / 陷波 / 去混响 / 静音 / 压人声 —— 修复类动作必须在清理阶段完成，
    放到母带会把本该保留的内容一起削掉；
  · 混响 / 立体声加宽 —— 空间类动作属于**混音**阶段（见 references/mixing-playbook.md §4）。

测量与限幅必须落在**最终交付文件**上：母带是最后一道 DSP，交付后不允许再有任何
增益或限幅。因此本模块的输入是「已定稿的音频文件」，输出就是交付文件本身
（纯音频或已封装的视频），闭环复测只认这个输出文件。

为什么不用 loudnorm
-------------------
`loudnorm` 在目标响度受真峰值限制时会回退到动态模式，动态范围会被压扁；
现场录音天然 LRA 15–25，被压到 6–11 就丢了"现场"。这里用
「线性增益 + 过采样真峰值限幅」：增益是常数，动态只在峰值处被削，
LRA 基本不动。

真峰值
------
`alimiter` 是采样峰值限幅，直接用保证不了 inter-sample 峰值。这里先把信号
过采样 4 倍再限幅、再降回目标采样率，近似真峰值限幅；`latency=true` 补偿
lookahead 延迟，输出相对输入不产生时间偏移。限幅后仍在**输出文件**上复测真峰值，
超标就收紧限幅重编（闭环），最终由调用方按 ok 决定是否交付。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import media

# acompressor 的 threshold 是**线性幅度**（0.000976563–1），不是 dB。
# 写成 "-14dB" 会被解析成 -14 再被钳到下限（约 -60dB），压缩器就变成全程压。
COMP_PRESETS: Dict[str, Optional[dict]] = {
    "off": None,
    # 极轻：只把最响的段落往下收一点，动态基本不动
    "light": dict(threshold_db=-18.0, ratio=1.5, attack_ms=30.0, release_ms=200.0, knee=2.0),
    "medium": dict(threshold_db=-20.0, ratio=2.0, attack_ms=20.0, release_ms=150.0, knee=2.0),
}

# 有损编码会带来峰值过冲，母带阶段先留余量
LOSSY_CODECS = {"aac", "libopus", "libmp3lame", "libvorbis", "libfdk_aac"}


@dataclass
class MasterSpec:
    """母带参数。默认值 = 现场录音的保守母带。"""

    target_lufs: float = -14.0
    true_peak_dbtp: float = -1.5
    comp: str = "light"                    # off | light | medium
    comp_params: Optional[dict] = None     # 显式覆盖压缩参数（threshold_db/ratio/attack_ms/release_ms/knee）
    lossy_headroom_db: Optional[float] = None   # None = 有损编码自动留 0.5dB
    max_gain_db: float = 12.0              # 单次整体增益上限，防止把噪声一起放大
    lufs_tol: float = 0.6                  # 交付容差（LU）
    tp_tol: float = 0.15                   # 真峰值容差（dB）
    oversample: int = 4                    # 限幅前的过采样倍数（1 = 关闭）
    max_rounds: int = 5                    # 闭环最多重编次数

    def headroom_for(self, codec: str) -> float:
        if self.lossy_headroom_db is not None:
            return float(self.lossy_headroom_db)
        return 0.5 if codec in LOSSY_CODECS else 0.0

    def as_dict(self) -> dict:
        return {
            "target_lufs": self.target_lufs,
            "true_peak_dbtp": self.true_peak_dbtp,
            "comp": self.comp,
            "comp_params": self.comp_params or COMP_PRESETS.get(self.comp),
            "oversample": self.oversample,
            "max_gain_db": self.max_gain_db,
            "lufs_tol": self.lufs_tol,
            "tp_tol": self.tp_tol,
        }


def _lin(db: float) -> float:
    return float(10 ** (db / 20.0))


def build_chain(spec: MasterSpec, gain_db: float, limit_dbtp: float, out_sr: int) -> str:
    """母带滤镜链：压缩 → 增益 → 过采样 → 限幅 → 降回目标采样率。

    顺序不可颠倒：
      · 压缩必须在增益**之前**：增益放在压缩前会改变压缩器的触发行为，
        闭环每补一次增益，压缩量就跟着变一次，永远收敛不了；
      · 限幅必须在最后：限幅只削峰值，不再引入任何增益。
    """
    parts: List[str] = []

    comp = spec.comp_params or COMP_PRESETS.get(spec.comp)
    if comp:
        parts.append(
            f"acompressor=threshold={_lin(comp['threshold_db']):.6f}"
            f":ratio={comp['ratio']}:attack={comp['attack_ms']}"
            f":release={comp['release_ms']}:knee={comp['knee']}"
            f":makeup=1:detection=rms")

    if abs(gain_db) > 0.01:
        parts.append(f"volume={gain_db:.2f}dB")

    # alimiter 的 limit 取值范围 0.0625–1（-24dB ~ 0dB）
    lin_limit = min(max(_lin(limit_dbtp), 0.0625), 1.0)
    limiter = (f"alimiter=limit={lin_limit:.6f}:attack=0.5:release=50"
               f":level=false:latency=true")
    if spec.oversample > 1:
        osr = min(int(out_sr) * int(spec.oversample), 192000)
        parts.append(f"aresample={osr}:resampler=soxr")
        parts.append(limiter)
        parts.append(f"aresample={int(out_sr)}:resampler=soxr")
    else:
        parts.append(limiter)

    return ",".join(parts)


def codec_for(path: str, video: bool = False,
              audio_codec: str = "aac", audio_bitrate: str = "256k") -> tuple:
    """按输出扩展名决定编码器与码率。"""
    if video:
        codec = audio_codec if audio_codec in ("aac", "libopus", "mp3") else "aac"
        return codec, audio_bitrate
    ext = os.path.splitext(path)[1].lower()
    if ext == ".mp3":
        return "libmp3lame", "320k"
    if ext == ".flac":
        return "flac", ""
    return "pcm_s24le", ""


def _encode(src: str, dst: str, chain: str, *, sample_rate: int, channels: int,
            codec: str, bitrate: str, video: Optional[str]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-nostdin"]
    if video:
        cmd += ["-i", video, "-i", src, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"]
    else:
        cmd += ["-i", src]
    cmd += ["-af", chain, "-c:a", codec, "-ar", str(sample_rate), "-ac", str(channels)]
    if bitrate:
        cmd += ["-b:a", bitrate]
    if video:
        # 音频略短时用 apad 补齐，由视频侧截断 —— 画面与时长都不动
        cmd += ["-shortest", "-movflags", "+faststart"]
    cmd += [dst]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise media.MediaError(f"母带编码失败：{out.stderr.strip()[:400]}")


def run_master(src: str, dst: str, spec: MasterSpec, *,
               sample_rate: Optional[int] = None,
               channels: Optional[int] = None,
               codec: Optional[str] = None,
               bitrate: str = "",
               video: Optional[str] = None,
               extra_gain_db: float = 0.0,
               log: Optional[Callable[[str], None]] = None) -> dict:
    """对已定稿音频做母带，输出即交付文件。返回实测与判定结果。

    闭环（每轮都重新编码，测量只认输出文件）：
      1. 测输入响度 → 算线性增益（受 max_gain_db 约束）；
      2. 编码 → 测输出 LUFS / 真峰值；
      3. LUFS 偏差 > 0.3 LU → 补增益；真峰值超限 → 收紧限幅；两者都收敛即停。
    """
    def _say(msg: str) -> None:
        if log:
            log(msg)

    info = media.probe(src)
    sr = int(sample_rate or info.sample_rate)
    ch = int(channels or info.channels)
    if codec is None:
        codec, bitrate = codec_for(dst, video=bool(video))

    headroom = spec.headroom_for(codec)
    limit = float(spec.true_peak_dbtp) - headroom

    m_in = media.measure_loudness(src) or {}
    lufs_in = m_in.get("lufs")
    if lufs_in is None:
        raise media.MediaError("无法测量输入响度（ffmpeg ebur128 不可用），母带已中止")

    gain = float(spec.target_lufs) - float(lufs_in) + float(extra_gain_db)
    gain = max(-spec.max_gain_db, min(spec.max_gain_db, gain))
    if abs(float(spec.target_lufs) - float(lufs_in)) > spec.max_gain_db:
        _say(f"⚠ 需要的增益超过 ±{spec.max_gain_db:.0f}dB，已截断（避免把底噪一起放大）")

    attempts: List[dict] = []
    chain = ""
    m_out: dict = {}
    used_limit = limit
    prev_params = None
    for rnd in range(max(1, int(spec.max_rounds))):
        used_limit = limit
        chain = build_chain(spec, gain, limit, sr)
        _encode(src, dst, chain, sample_rate=sr, channels=ch, codec=codec,
                bitrate=bitrate, video=video)
        m_out = media.measure_loudness(dst) or {}
        lufs = m_out.get("lufs")
        tp = m_out.get("true_peak_dbfs")
        if lufs is None or tp is None:
            raise media.MediaError("母带后无法测量输出响度/峰值，已中止")
        err = float(spec.target_lufs) - float(lufs)
        tp_over = float(tp) - float(spec.true_peak_dbtp)
        params = (round(gain, 3), round(limit, 3))
        attempts.append({"round": rnd + 1, "gain_db": round(gain, 2),
                         "limit_dbtp": round(limit, 2), "lufs": float(lufs),
                         "true_peak_dbfs": float(tp), "lra": m_out.get("lra")})
        _say(f"母带第 {rnd + 1} 轮：增益 {gain:+.2f}dB / 限幅 {limit:.2f}dBTP → "
             f"{lufs:.1f} LUFS · {tp:.1f} dBTP")

        lufs_ok = abs(err) <= 0.3
        tp_ok = tp_over <= spec.tp_tol
        if lufs_ok and tp_ok:
            break
        new_gain = gain if lufs_ok else max(-spec.max_gain_db,
                                            min(spec.max_gain_db, gain + err))
        new_limit = limit if tp_ok else limit - (tp_over + 0.1)
        if (round(new_gain, 3), round(new_limit, 3)) == params:
            # 增益被上限钳住或限幅已到 0dBFS：再怎么重编也不会变，提前收手
            _say("参数已到边界（增益上限 / 限幅已到底），停止闭环")
            break
        if prev_params is not None and (round(new_gain, 3), round(new_limit, 3)) == prev_params:
            _say("参数开始来回振荡，停止闭环")
            break
        prev_params = params
        gain, limit = new_gain, new_limit

    lufs = float(m_out["lufs"])
    tp = float(m_out["true_peak_dbfs"])
    ok_lufs = abs(float(spec.target_lufs) - lufs) <= spec.lufs_tol
    ok_tp = tp <= float(spec.true_peak_dbtp) + spec.tp_tol
    return {
        "ok": bool(ok_lufs and ok_tp),
        "ok_lufs": bool(ok_lufs),
        "ok_true_peak": bool(ok_tp),
        "target_lufs": float(spec.target_lufs),
        "true_peak_limit_dbtp": round(float(spec.true_peak_dbtp), 2),
        "applied_limit_dbtp": round(used_limit, 2),
        "lossy_headroom_db": round(headroom, 2),
        "gain_db": round(gain, 2),
        "lufs_in": float(lufs_in),
        "true_peak_in_dbfs": m_in.get("true_peak_dbfs"),
        "lufs": lufs,
        "true_peak_dbfs": tp,
        "lra": m_out.get("lra"),
        "chain": chain,
        "codec": codec,
        "attempts": attempts,
        "spec": spec.as_dict(),
        "source": src,
        "output": dst,
    }
