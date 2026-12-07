"""素材诊断：在动手之前先量清楚"哪里不对劲、有多严重"。

输出一个 Diagnosis，驱动 plan.py 生成处理方案；同时是报告的数据来源。

重要设计（血泪经验）
--------------------
1. **hum 只在检测到才处理**。真实样例 50Hz 突出度 +0.3dB，属于"没有哼声"，
   若无脑加 50Hz 陷波，会直接把贝斯基频挖空。
2. **窄峰必须先排除音阶频率**。87Hz(E2)、195Hz(G3)、247Hz(B3) 这类峰是乐器基频，
   当成房间驻波去做 notch 等于把音乐剪掉。
3. **削波 / 过响**是现场录像常见问题（实测 -9.8 LUFS、0dBFS），要单独标记。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal as ss

from . import dsp, media
from .dsp import EPS


@dataclass
class Issue:
    code: str
    severity: float          # 0-1
    evidence: Dict[str, float]
    note: str = ""

    def as_dict(self) -> dict:
        return {"code": self.code, "severity": round(self.severity, 3),
                "evidence": {k: round(v, 2) for k, v in self.evidence.items()},
                "note": self.note}


@dataclass
class Diagnosis:
    info: media.MediaInfo
    sample_rate: int
    channels: int
    lufs: float = -70.0
    lufs_calculated: float = -70.0   # 自算值（仅诊断用）
    true_peak: float = -120.0
    lra: float = 0.0
    band_db: Dict[str, float] = field(default_factory=dict)
    third_octave: List[Tuple[float, float]] = field(default_factory=list)
    centroid: float = 0.0
    rolloff85: float = 0.0
    low_ratio: float = 0.0        # <150Hz 能量占比（dB 相对总能量）
    mid_ratio: float = 0.0        # 500-2000
    high_ratio: float = 0.0       # >6000
    hum: Dict[str, float] = field(default_factory=dict)
    narrow_peaks: List[dict] = field(default_factory=list)
    noisy_peaks: List[dict] = field(default_factory=list)
    noise_floor_db: float = -120.0
    snr_db: float = 0.0
    clip_ratio: float = 0.0
    stereo_corr: float = 1.0
    side_mid_db: float = -99.0
    performance_start: float = 0.0
    quiet_tail: Optional[float] = None
    issues: List[Issue] = field(default_factory=list)
    noise_prof: Optional[np.ndarray] = None
    duration: float = 0.0

    def issue(self, code: str) -> Optional[Issue]:
        return next((i for i in self.issues if i.code == code), None)

    def has(self, code: str) -> bool:
        return self.issue(code) is not None

    def get_sev(self, code: str) -> float:
        i = self.issue(code)
        return i.severity if i else 0.0

    def as_dict(self) -> dict:
        d = {
            "media": self.info.as_dict(),
            "loudness": {
                "lufs_integrated": round(self.lufs, 2),
                "true_peak_dbfs": round(self.true_peak, 2),
                "lra_lu": round(self.lra, 2),
            },
            "spectrum": {
                "centroid_hz": round(self.centroid, 1),
                "rolloff85_hz": round(self.rolloff85, 1),
                "low_lt150_ratio_db": round(self.low_ratio, 2),
                "mid_500_2k_ratio_db": round(self.mid_ratio, 2),
                "high_gt6k_ratio_db": round(self.high_ratio, 2),
                "bands": {k: round(v, 2) for k, v in self.band_db.items()},
            },
            "hum": {k: round(v, 2) for k, v in self.hum.items()},
            "narrow_peaks": self.narrow_peaks,
            "noise": {
                "floor_dbfs": round(self.noise_floor_db, 2),
                "snr_db": round(self.snr_db, 2),
            },
            "stereo": {
                "lr_corr": round(self.stereo_corr, 3),
                "side_mid_db": round(self.side_mid_db, 2),
            },
            "structure": {
                "performance_start_sec": round(self.performance_start, 2),
                "quiet_tail_sec": round(self.quiet_tail, 2) if self.quiet_tail else None,
            },
            "clipping": {"ratio": round(self.clip_ratio, 6)},
            "issues": [i.as_dict() for i in self.issues],
        }
        return d


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def diagnose(path: str, sample_rate: int = 48000, chunk_sec: float = 30.0,
             verbose: bool = True) -> Diagnosis:
    info = media.probe(path)
    sr = sample_rate if info.is_video else min(max(info.sample_rate, 8000), 96000)
    ch = info.channels if info.channels <= 2 else 2

    diag = Diagnosis(info=info, sample_rate=sr, channels=ch, duration=info.duration)

    chunk_psds: List[Tuple[float, np.ndarray]] = []
    chunk_rms: List[Tuple[float, float]] = []
    block_powers: List[float] = []
    frame_db_all: List[np.ndarray] = []
    clip_count = 0
    total_samples = 0
    peak = 0.0
    sum_l2 = sum_r2 = sum_lr = 0.0
    freqs: Optional[np.ndarray] = None

    for block, _first, _last in media.iter_audio(path, sr, ch, chunk_sec=chunk_sec):
        if block.shape[0] == 0:
            continue
        total_samples += block.shape[0]
        n = block.shape[0]
        clip_count += int(np.sum(np.abs(block) >= 0.999))
        peak = max(peak, float(np.max(np.abs(block))))
        mid = block.mean(axis=1).astype(np.float64)

        # PSD（按时长加权累积）
        nperseg = min(8192, max(1024, n // 4))
        f, P = dsp.long_term_psd(mid, sr, nperseg=nperseg)
        if freqs is None:
            freqs = f
            chunk_psds.append((n / sr, P))
        elif f.size == freqs.size:
            chunk_psds.append((n / sr, P))
        else:
            chunk_psds.append((n / sr, np.interp(freqs, f, P)))

        # 帧 RMS 与短时响度
        frame_db_all.append(dsp.frame_rms_db(block, sr, 0.1))
        chunk_rms.append((n / sr, float(np.sqrt(np.mean(mid ** 2)) + EPS)))

        # K-weight 后的 400ms 块响度（供 LUFS/LRA）
        kw = dsp._k_weight(block.astype(np.float64), sr)
        blk = int(0.4 * sr)
        if kw.shape[0] >= blk:
            step = max(blk // 4, 1)
            for i in range(0, kw.shape[0] - blk + 1, step):
                block_powers.append(float(np.mean(np.mean(kw[i:i + blk] ** 2, axis=1))))

        # 立体声相关性（流式累加）
        if block.shape[1] >= 2:
            L, R = block[:, 0].astype(np.float64), block[:, 1].astype(np.float64)
            sum_l2 += float(np.sum(L ** 2))
            sum_r2 += float(np.sum(R ** 2))
            sum_lr += float(np.sum(L * R))

    if freqs is None or not chunk_psds:
        raise media.MediaError(f"未能解码出有效音频：{path}")

    # 全局 PSD：按时长加权
    weights = np.array([w for w, _ in chunk_psds])
    P_global = np.average(np.array([p for _, p in chunk_psds]), axis=0, weights=weights)
    P_global = np.maximum(P_global, EPS)

    # 响度
    if block_powers:
        pw = np.array(block_powers)
        lufs_all = -0.691 + 10 * np.log10(pw + EPS)
        keep = lufs_all > -70
        if keep.any():
            rel = -0.691 + 10 * np.log10(pw[keep].mean() + EPS) - 10
            keep2 = lufs_all > max(rel, -70)
            diag.lufs = float(-0.691 + 10 * np.log10(pw[keep2].mean() + EPS)) if keep2.any() else diag.lufs
            if keep2.sum() > 2:
                lo, hi = np.percentile(lufs_all[keep2], [10, 95])
                diag.lra = float(hi - lo)
    diag.true_peak = 20 * np.log10(peak + EPS)
    diag.clip_ratio = clip_count / max(total_samples * ch, 1)

    # 频段
    diag.third_octave = [
        (round((a + b) / 2, 0), round(dsp.band_level_db(freqs, P_global, a, b), 2))
        for a, b in dsp.third_octave_bands(25, 16000)
    ]
    named = {
        "sub_20_40": (20, 40), "low_40_80": (40, 80), "low_80_150": (80, 150),
        "mud_150_300": (150, 300), "box_300_600": (300, 600),
        "core_600_1k5": (600, 1500), "presence_1k5_5k": (1500, 5000),
        "harsh_2k_5k": (2000, 5000), "hiss_6k_14k": (6000, 14000),
        "air_gt14k": (14000, 20000),
    }
    diag.band_db = {k: dsp.band_level_db(freqs, P_global, a, b) for k, (a, b) in named.items()}

    total_p = float(np.mean(P_global) + EPS)
    def _ratio(lo, hi):
        m = (freqs >= lo) & (freqs < hi)
        return float(10 * np.log10(np.mean(P_global[m]) / total_p + EPS)) if m.any() else -99.0
    diag.low_ratio = _ratio(20, 150)
    diag.mid_ratio = _ratio(500, 2000)
    diag.high_ratio = _ratio(6000, 20000)
    diag.centroid = float(np.sum(freqs * P_global) / np.sum(P_global))
    csum = np.cumsum(P_global)
    diag.rolloff85 = float(freqs[np.searchsorted(csum, 0.85 * csum[-1])])

    # 立体声
    if sum_l2 > 0 and sum_r2 > 0:
        diag.stereo_corr = float(sum_lr / np.sqrt(sum_l2 * sum_r2))
        diag.side_mid_db = float(10 * np.log10(max(1 - diag.stereo_corr, 1e-6) + EPS))

    # 噪声地板 / SNR —— 用谱域最小统计的 PSD 积分，而不是帧 RMS 百分位。
    # 全程演奏的现场录音没有真静音段，帧 RMS 的 5 百分位只是"最轻的演奏"，
    # 会把噪底高估 20dB、SNR 低估十几 dB，进而让降噪强度被错误推高。
    diag.noise_prof, diag.noise_floor_db, f_hi, P_hi = _estimate_noise(
        path, sr, ch, chunk_rms, chunk_sec)
    frame_db = np.concatenate(frame_db_all) if frame_db_all else np.array([-120.0])
    perf_ref = float(np.median(frame_db[frame_db > np.percentile(frame_db, 60)])) \
        if np.any(frame_db > np.percentile(frame_db, 60)) else float(np.median(frame_db))
    diag.snr_db = perf_ref - diag.noise_floor_db

    # hum / 窄峰 —— 必须用高分辨率谱（1.5Hz/bin），否则窄峰整段落在 bin 之间
    f_hr = f_hi if (f_hi is not None and f_hi.size > 10) else freqs
    P_hr = P_hi if (P_hi is not None and P_hi.size == f_hr.size) else P_global
    diag.hum = _detect_hum(f_hr, P_hr)
    peaks = _detect_narrow_peaks(f_hr, P_hr)
    diag.narrow_peaks = [p for p in peaks if p["musical"]]
    diag.noisy_peaks = [p for p in peaks if not p["musical"]]

    # 结构
    full = _decode_structure(path, sr, ch)
    diag.performance_start = dsp.find_performance_start(full, sr)
    diag.quiet_tail = dsp.find_quiet_tail(full, sr)

    diag.issues = _build_issues(diag)

    # 用 ffmpeg ebur128 校准响度（自算值仅作 fallback）。
    # 这一步直接决定最终增益，误差 2LU 会让交付响度明显偏离目标。
    ref = media.measure_loudness(path)
    if ref.get("lufs") is not None:
        diag.lufs_calculated = diag.lufs
        diag.lufs = float(ref["lufs"])
    if ref.get("true_peak_dbfs") is not None:
        diag.true_peak = float(ref["true_peak_dbfs"])
    if ref.get("lra") is not None:
        diag.lra = float(ref["lra"])
    # 响度变化后，过响判定需重算
    diag.issues = [i for i in diag.issues if i.code != "OVER_LOUD"]
    if diag.lufs > -12:
        diag.issues.append(Issue("OVER_LOUD", min((diag.lufs + 12) / 8.0, 1.0),
                                 {"lufs": diag.lufs},
                                 f"整体响度 {diag.lufs:.1f} LUFS，高于常见交付标准"))

    if verbose:
        _print_summary(diag)
    return diag


def _decode_structure(path: str, sr: int, ch: int) -> np.ndarray:
    """只解 mono 做结构分析（省内存）。"""
    parts = []
    for block, _f, _l in media.iter_audio(path, sr, 1, chunk_sec=60.0):
        if block.shape[0]:
            parts.append(block[:, 0].astype(np.float32))
    return np.concatenate(parts) if parts else np.zeros(1, dtype=np.float32)


def _detect_hum(freqs: np.ndarray, P: np.ndarray) -> Dict[str, float]:
    """判定 50/60Hz 工频哼声：基频及其谐波相对邻域的突出度。

    freqs 必须是高分辨率谱（≈1.5Hz/bin 或更细），否则窗口里没有 bin。
    """
    PdB = 10 * np.log10(P + EPS)
    df = float(freqs[1] - freqs[0]) if freqs.size > 1 else 1.0
    tol = max(1.5, 2.0 * df)
    res: Dict[str, float] = {}
    best = (0.0, 0.0)

    def prominence(fc: float) -> float:
        m = (freqs >= fc - tol) & (freqs <= fc + tol)
        if not m.any():
            return 0.0
        pk = float(np.max(PdB[m]))
        nb = (freqs >= fc - 20) & (freqs <= fc + 20)
        bg = float(np.median(PdB[nb])) if nb.any() else pk
        return pk - bg

    for base in (50.0, 60.0):
        p1 = prominence(base)
        score = 0.0
        detail = {1: p1}
        for k in range(2, 7):
            fc = base * k
            if fc > 2000:
                break
            pr = prominence(fc)
            detail[k] = pr
            if pr > 3.0:
                score += pr * 1.0
        if p1 > 2.0:
            score += p1 * 0.8
        res[f"prominence_{int(base)}hz"] = max(p1, 0.0)
        res[f"score_{int(base)}hz"] = score
        if score > best[1]:
            best = (base, score)

    # 需基频自身站得住 + 谐波总分够高，才认定为工频哼声
    detected = best[0] if (best[1] >= 6.0 and res.get(f"prominence_{int(best[0])}hz", 0) >= 3.0) else 0.0
    res["detected_base"] = detected
    res["score"] = best[1]

    if detected:
        base = int(detected)
        for k in range(1, 7):
            fc = base * k
            if fc > 2000:
                break
            res[f"h{k}_{fc:.0f}hz"] = prominence(fc)
    return res


def _detect_narrow_peaks(freqs: np.ndarray, P: np.ndarray,
                         f_lo: float = 40.0, f_hi: float = 400.0,
                         min_prom_db: float = 5.0) -> List[dict]:
    """找 40-400Hz 的窄峰，并标注是否落在音阶上（决定能否做陷波）。"""
    PdB = 10 * np.log10(P + EPS)
    m = (freqs >= f_lo) & (freqs <= f_hi)
    if m.sum() < 12:
        return []
    fr, pr = freqs[m], PdB[m]
    k = 31 if pr.size > 31 else (pr.size // 2 * 2 + 1)
    bg = ss.medfilt(pr, kernel_size=k)
    dev = pr - bg
    peaks: List[dict] = []
    used: List[float] = []
    for i in np.argsort(dev)[::-1]:
        if dev[i] < min_prom_db or len(peaks) >= 8:
            break
        f0 = float(fr[i])
        if any(abs(f0 - u) < max(3.0, f0 * 0.03) for u in used):
            continue
        used.append(f0)
        note, octv, cents = dsp.hz_to_note(f0)
        # 估计 -3dB 带宽 → Q
        half = 10 ** ((pr[i] - 3) / 10)
        idx = np.arange(pr.size)
        left = idx[(idx < i) & (10 ** (pr / 10) < half)]
        right = idx[(idx > i) & (10 ** (pr / 10) < half)]
        bw = f0 * 0.1
        if left.size and right.size:
            bw = max(abs(fr[right[0]] - fr[left[-1]]), 1.0)
        peaks.append({
            "freq_hz": round(f0, 2),
            "prominence_db": round(float(dev[i]), 2),
            "q": round(float(f0 / bw), 1),
            "note": note,
            "cents_off": round(float(cents), 1),
            "musical": bool(cents <= 40.0),
        })
    return peaks


def _estimate_noise(path: str, sr: int, ch: int,
                    chunk_rms: List[Tuple[float, float]], chunk_sec: float):
    """在最安静区间上取 (gate 用噪声轮廓, 噪底 dBFS)。

    音乐持续时用低分位最小统计兜底，不依赖"必须存在静音段"。
    """
    if not chunk_rms:
        return None, -120.0, None, None
    quietest = min(r for _, r in chunk_rms)
    start = 0.0
    acc = 0.0
    for dur, rms in chunk_rms:
        if rms <= quietest + 1e-9:
            start = acc
            break
        acc += dur
    target_len = min(max(6.0, chunk_sec), 30.0)
    seg = None
    for block, _f, _l in media.iter_audio(path, sr, ch, chunk_sec=target_len, start_sec=start):
        seg = block
        break
    if seg is None or seg.shape[0] < int(0.5 * sr):
        for block, _f, _l in media.iter_audio(path, sr, ch, chunk_sec=min(30.0, chunk_sec)):
            mid = block.mean(axis=1).astype(np.float64) if block.ndim > 1 else block
            prof, floor = dsp.noise_stats(mid, sr)
            fh, ph = dsp.highres_psd(mid, sr)
            return prof, floor, fh, ph
        return None, -120.0, None, None
    mid = seg.mean(axis=1).astype(np.float64)
    prof, floor = dsp.noise_stats(mid, sr)
    fh, ph = dsp.highres_psd(mid, sr)
    # 该段若有音乐内容，hi-res 谱仍能暴露工频窄峰（它是稳态的）
    return prof, floor, fh, ph


def _build_issues(d: Diagnosis) -> List[Issue]:
    out: List[Issue] = []
    b = d.band_db

    # 工频哼声
    if d.hum.get("detected_base", 0) > 0:
        base = int(d.hum["detected_base"])
        score = d.hum.get("score", 0.0)
        out.append(Issue("HUM", min(score / 40.0, 1.0),
                         {"base_hz": base, "score": score},
                         f"{base}Hz 工频哼声，谐波总分 {score:.0f}"))

    # 次声 / 隆隆
    if b.get("sub_20_40", -99) > -60:
        out.append(Issue("RUMBLE", min((b["sub_20_40"] + 60) / 30.0, 1.0),
                         {"sub_20_40_db": b["sub_20_40"]}, "20-40Hz 存在可闻隆隆声"))

    # 低频堆积（相对中频）
    low_over = b.get("low_80_150", -99) - b.get("core_600_1k5", -99)
    if low_over > 12:
        out.append(Issue("LOW_MUD", min((low_over - 12) / 20.0, 1.0),
                         {"low_minus_core_db": low_over}, "80-150Hz 相对中频高出过多，低频糊住整体"))

    # 浑浊 / 桶声
    mud = b.get("mud_150_300", -99) - b.get("core_600_1k5", -99)
    if mud > 6:
        out.append(Issue("MUD", min((mud - 6) / 12.0, 1.0),
                         {"mud_minus_core_db": mud}, "150-300Hz 堆积，听感浑浊"))

    # 中高频缺失（闷、远）—— 主判据用频谱重心，相对判据只作补充。
    # 低频与中频一起塌下去时，二者"相对差"并不大，单看差值会漏诊；
    # 而 centroid/rolloff 低是远距离拾音最稳的指纹。
    dull_rel = b.get("core_600_1k5", -99) - b.get("low_40_80", -99)
    dull_abs = d.centroid < 800 and d.rolloff85 < 1200
    if dull_abs or dull_rel < -10:
        if d.centroid < 500:
            sev = 1.0
        elif d.centroid < 800:
            sev = 0.7
        else:
            sev = min((-10 - dull_rel) / 20.0 + 0.2, 0.9)
        out.append(Issue("DULL", sev,
                         {"core_minus_low_db": dull_rel, "centroid_hz": d.centroid,
                          "rolloff85_hz": d.rolloff85},
                         "频谱重心极低、中高频缺失，声音发闷、像隔墙（远距离拾音特征）"))

    # 刺耳
    harsh = b.get("harsh_2k_5k", -99) - b.get("core_600_1k5", -99)
    if harsh > 2:
        out.append(Issue("HARSH", min(harsh / 8.0, 1.0),
                         {"harsh_minus_core_db": harsh}, "2-5kHz 偏多，长时间听易疲劳"))

    # 嘶声
    if b.get("hiss_6k_14k", -99) > -75 and d.snr_db < 30:
        out.append(Issue("HISS", 0.5, {"hiss_db": b["hiss_6k_14k"], "snr_db": d.snr_db},
                         "6-14kHz 存在宽带嘶声"))

    # 房间驻波 / 非音阶窄峰
    if d.noisy_peaks:
        top = d.noisy_peaks[0]
        out.append(Issue("RESONANCE", min(top["prominence_db"] / 12.0, 1.0),
                         {"freq_hz": top["freq_hz"], "prominence_db": top["prominence_db"]},
                         f"{top['freq_hz']:.0f}Hz 非音阶窄峰（疑似房间/乐器腔体共振）"))

    # 前导非演奏段
    if d.performance_start >= 1.0:
        out.append(Issue("PRE_ROLL", min(d.performance_start / 20.0, 1.0),
                         {"start_sec": d.performance_start},
                         f"开头 {d.performance_start:.1f}s 为非演奏内容（说话/调试），建议静音"))

    # 削波 / 过响
    if d.clip_ratio > 0.00001:
        out.append(Issue("CLIPPING", min(d.clip_ratio * 1000, 1.0),
                         {"ratio": d.clip_ratio}, "检测到削波样本"))
    if d.lufs > -12:
        out.append(Issue("OVER_LOUD", min((d.lufs + 12) / 8.0, 1.0),
                         {"lufs": d.lufs}, f"整体响度 {d.lufs:.1f} LUFS，高于常见交付标准"))

    # 远距离/混响感（中心频率低 + 高频缺失）
    if d.rolloff85 < 1200 and d.high_ratio < -20:
        out.append(Issue("DISTANT", 0.6,
                         {"rolloff85_hz": d.rolloff85, "high_ratio_db": d.high_ratio},
                         "频谱重心很低、高频缺失，符合远距离拾音特征（声音发远）"))
    return out


def _print_summary(d: Diagnosis):
    def line(t):
        print(t)
    line("─" * 64)
    line(f"素材：{os.path.basename(d.info.path)}  "
         f"{d.duration:.1f}s  {d.sample_rate}Hz x{d.channels}  "
         f"{'视频' if d.info.is_video else '音频'}")
    line(f"响度：{d.lufs:.1f} LUFS / TP {d.true_peak:.1f} dBFS / LRA {d.lra:.1f} LU")
    line(f"频谱：重心 {d.centroid:.0f}Hz / rolloff85 {d.rolloff85:.0f}Hz / "
         f"低频占比 {d.low_ratio:+.1f}dB")
    line(f"噪声：地板 {d.noise_floor_db:.1f}dBFS / SNR {d.snr_db:.1f}dB")
    line(f"结构：演奏起点 {d.performance_start:.2f}s"
         + (f" / 安静结尾 {d.quiet_tail:.1f}s" if d.quiet_tail else ""))
    line("检出问题：")
    if not d.issues:
        line("  （无）")
    for i in d.issues:
        line(f"  • {i.code:<12} sev={i.severity:.2f}  {i.note}")
    line("─" * 64)
