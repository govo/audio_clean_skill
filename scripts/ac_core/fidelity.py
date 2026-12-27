"""成品自然度 / 音色保真自检。

清理链可能把「远、闷」的素材层层叠成「亮、薄、平」，听感上像变了音高或速度，
而传统的时长与速度校验查不出来。本模块在交付前对比源与成品的频谱重心、
频带倾斜与对数谱形状，超限即判为「处理过度、不自然」，由调用方降档重做。
"""

from __future__ import annotations

import subprocess
from typing import Dict, List

import numpy as np
from scipy import signal as ss

from . import media

FS = 44100
N_PERSEG = 16384
SAMPLE_SEC = 1.0
N_BLOCKS = 24


def _read_mono(path: str) -> np.ndarray:
    cmd = [media.which("ffmpeg"), "-v", "error", "-i", path,
           "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", str(FS), "-"]
    r = subprocess.run(cmd, capture_output=True, check=True)
    return np.frombuffer(r.stdout, dtype="<f4")


def _sampled(x: np.ndarray) -> np.ndarray:
    n = len(x)
    if n <= N_BLOCKS * int(SAMPLE_SEC * FS):
        return x.astype(np.float64)
    b = int(SAMPLE_SEC * FS)
    starts = np.linspace(0, max(0, n - b), N_BLOCKS).astype(int)
    return np.concatenate([x[s:s + b].astype(np.float64) for s in starts])


def check_naturalness(src: str, out: str) -> Dict:
    """返回 {ok, metrics, reasons}；阈值以「不改动音色」为基准，留足正常清理余量。"""
    a = _sampled(_read_mono(src))
    b = _sampled(_read_mono(out))
    if len(a) < N_PERSEG or len(b) < N_PERSEG:
        return {"ok": True, "skipped": True, "metrics": {}, "reasons": []}

    nfft = min(N_PERSEG, 1 << int(np.floor(np.log2(min(len(a), len(b))))))
    f, pxx = ss.welch(a, fs=FS, nperseg=nfft)
    _, pyy = ss.welch(b, fs=FS, nperseg=nfft)
    _, pxy = ss.csd(a, b, fs=FS, nperseg=nfft)
    gain = 10.0 * np.log10(np.abs(pxy) / np.maximum(pxx, 1e-18) + 1e-12)

    cen_a = float((f * pxx).sum() / (pxx.sum() + 1e-18))
    cen_b = float((f * pyy).sum() / (pyy.sum() + 1e-18))
    cen_ratio = cen_b / max(cen_a, 1.0)

    m_lo = (f >= 100) & (f < 300)
    m_hi = (f >= 2000) & (f < 8000)
    tilt_db = float(np.median(gain[m_hi]) - np.median(gain[m_lo]))

    m_sp = (f >= 100) & (f <= 10000)
    spec_corr = float(np.corrcoef(10*np.log10(pxx[m_sp] + 1e-14),
                                 10*np.log10(pyy[m_sp] + 1e-14))[0, 1])

    metrics = {
        "centroid_src_hz": round(cen_a, 1),
        "centroid_out_hz": round(cen_b, 1),
        "centroid_ratio": round(cen_ratio, 3),
        "tilt_db": round(tilt_db, 2),
        "log_spec_corr": round(spec_corr, 4),
    }
    reasons: List[str] = []
    # 重心对低频能量极敏感：去掉 50Hz 哼声/隆隆本身就会让重心上移 10–30%，
    # 因此只有在「重心大移」且「高频相对低频确实被抬起」时才判音色被改坏。
    if not (0.70 <= cen_ratio <= 1.45):
        reasons.append(f"频谱重心偏移过大（{cen_a:.0f}→{cen_b:.0f}Hz，"
                       f"×{cen_ratio:.2f}）→ 音色被大幅提亮/压暗")
    elif cen_ratio > 1.33 and tilt_db > 2.0:
        reasons.append(f"频谱重心上移 ×{cen_ratio:.2f} 且高频相对低频抬升 "
                       f"{tilt_db:+.1f}dB → 音色发薄发尖")
    if tilt_db > 3.5:
        reasons.append(f"高频相对低频抬升 {tilt_db:+.1f}dB（上限 +3.5dB）→ 声音发薄发尖")
    if tilt_db < -4.5:
        reasons.append(f"高频相对低频衰减 {tilt_db:+.1f}dB → 声音发闷失真")
    if spec_corr < 0.96:
        reasons.append(f"对数谱相关仅 {spec_corr:.3f} → 谐波结构改变过大")

    return {"ok": not reasons, "metrics": metrics, "reasons": reasons}
