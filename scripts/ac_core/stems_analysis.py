"""分轨后逐轨分析：先分离，再决定每轨怎么修。

为什么必须逐轨分析
----------------
同一段「80–120Hz 堆积」，落在不同轨里是完全不同的东西：

  * bass 轨  → 那是贝斯基频，动它就是挖掉乐器
  * drums 轨 → 那是底鼓鼓腔，可以收一点让低频变紧
  * other 轨 → 那是房间/PA 的隆隆声，应该直接衰减

用一张固定表套 6 轨，必然「该修的没修、不该修的修了」。
所以本模块只做测量与判定，不做处理；处理幅度由实测偏离量决定。

顺带解决另一半需求：头尾说话
--------------------------
单看总混音电平判断不了「结尾是不是有人在说话」——掌声的音量往往比演唱还大。
但分轨能量曲线能区分：

  音乐停了 + 人声还在 = 结尾在讲话        → 该静音
  音乐在   + 人声在   = 正常演唱          → 不动
  音乐停了 + 全都很静 = 自然收尾          → 不动（保留氛围）

这就是「先分轨再分析」在结构处理上的实际价值。

测量口径
--------
一次流式扫描拿到全部轨的频段/重心/活跃度/低频占比，
再用两小段（最响 20s / 最静 10s）分别做高分辨率 hum 与噪底估计。
比 6 次完整 diagnose 快得多，也不会因为分轨文件的重采样差异互相错位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import dsp, media
from .analyze import _detect_hum

# 分轨角色：哪些是"乐器"（用于判断音乐是否还在），哪些不该计入
INSTRUMENT_STEMS = ("drums", "bass", "guitar", "piano")

BANDS: Dict[str, Tuple[float, float]] = {
    "sub_20_40": (20, 40),
    "low_40_80": (40, 80),
    "low_80_150": (80, 150),
    "mud_150_300": (150, 300),
    "box_300_600": (300, 600),
    "core_600_1k5": (600, 1500),
    "pres_1k5_5k": (1500, 5000),
    "hiss_6k_14k": (6000, 14000),
}

# 各角色"正常存在"的最低频：低于它的能量基本是噪声/串音，不是乐器本体
ROLE_FLOOR_HZ = {
    "drums": 32.0,      # 底鼓 40Hz 起，留一点余量
    "bass": 30.0,       # 五弦低 B = 30.9Hz
    "guitar": 70.0,     # 标准调弦低 E = 82Hz
    "piano": 45.0,
    "vocals": 80.0,     # 男低音 82Hz
    "other": 120.0,     # 观众/房间，低频几乎全是隆隆声
}


@dataclass
class StemProfile:
    name: str
    duration: float = 0.0
    rms_db: float = -120.0          # 整轨 RMS
    peak_db: float = -120.0
    active_db: float = -120.0       # 活跃段典型电平（帧 RMS 的 70 分位）
    floor_db: float = -120.0        # 噪底（谱积分）
    snr_db: float = 0.0
    active_ratio: float = 0.0       # 高于「活跃电平 -30dB」的时长占比
    centroid: float = 0.0
    band_db: Dict[str, float] = field(default_factory=dict)
    bands3: List[Tuple[float, float]] = field(default_factory=list)   # (center, level)
    lf_share_db: float = -99.0      # <80Hz 能量占总能量（dB）
    hum: Dict[str, float] = field(default_factory=dict)
    energy_share_db: float = -99.0  # 在本曲 6 轨总能量中的占比
    env: List[float] = field(default_factory=list)   # 0.1s 帧 RMS(dB)，用于结构判断
    env_fps: float = 10.0
    noise_prof: Optional[np.ndarray] = None          # 该轨自己的噪声幅度轮廓（降噪用）
    near_silent: bool = False
    issues: List[dict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def env_db(self) -> np.ndarray:
        return np.array(self.env, dtype=np.float64) if self.env else np.zeros(0)

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "rms_db": round(self.rms_db, 1),
            "peak_db": round(self.peak_db, 1),
            "active_db": round(self.active_db, 1),
            "noise_floor_db": round(self.floor_db, 1),
            "snr_db": round(self.snr_db, 1),
            "active_ratio": round(self.active_ratio, 3),
            "centroid_hz": round(self.centroid, 0),
            "lf_lt80_share_db": round(self.lf_share_db, 1),
            "energy_share_db": round(self.energy_share_db, 1),
            "hum_base_hz": round(self.hum.get("detected_base", 0), 0),
            "hum_score": round(self.hum.get("score", 0.0), 1),
            "near_silent": self.near_silent,
            "bands": {k: round(v, 1) for k, v in self.band_db.items()},
            "issues": self.issues,
            "notes": self.notes,
        }


# --------------------------------------------------------------------------
# 单帧电平 / 频段
# --------------------------------------------------------------------------

def _window_bounds(env: np.ndarray, win_frames: int, mode: str) -> float:
    """在帧电平曲线上找最响/最静的一个窗口，返回起始秒。"""
    if env.size <= win_frames:
        return 0.0
    c = np.concatenate([[0.0], np.cumsum(env)])
    sums = c[win_frames:] - c[:-win_frames]
    idx = int(np.argmax(sums) if mode == "loud" else np.argmin(sums))
    return idx / 10.0


def _read_window(path: str, sr: int, ch: int, start_sec: float, dur_sec: float) -> np.ndarray:
    """读一小段，返回 interleaved float32。"""
    parts: List[np.ndarray] = []
    get = 0.0
    for b, _f, _l in media.iter_audio(path, sr, ch, chunk_sec=dur_sec, start_sec=start_sec):
        if b.shape[0]:
            parts.append(b)
            get += b.shape[0] / sr
        if get >= dur_sec:
            break
    if not parts:
        return np.zeros((0, ch), dtype=np.float32)
    return np.concatenate(parts, axis=0)[: int(dur_sec * sr)]


# --------------------------------------------------------------------------
# 主分析
# --------------------------------------------------------------------------

def analyze_stems(stems: Dict[str, str], sr: int, ch: int,
                  frame_sec: float = 0.1, chunk_sec: float = 20.0,
                  mix=None, verbose: bool = False) -> Dict[str, StemProfile]:
    """一次流式扫描 + 两次定点取样，产出逐轨画像。

    mix 传整曲 Diagnosis 时，逐轨判定会以"整曲同一比值"为基准，
    只挑出这一轨真正自己的问题，避免 6 轨重复处理同一个全局缺陷。
    """
    names = sorted(stems)
    protos = {n: StemProfile(name=n) for n in names}
    psd_acc: Dict[str, List[Tuple[float, np.ndarray]]] = {n: [] for n in names}
    rms2: Dict[str, float] = {n: 0.0 for n in names}
    peak: Dict[str, float] = {n: 0.0 for n in names}
    freqs: Optional[np.ndarray] = None
    total_frames = 0

    iters = {n: media.iter_audio(p, sr, ch, chunk_sec=chunk_sec) for n, p in stems.items()}
    while True:
        exhausted = False
        for n in names:
            try:
                b, _f, _l = next(iters[n])
            except StopIteration:
                exhausted = True
                continue
            if b.shape[0] == 0:
                exhausted = True
                continue
            m = b.mean(axis=1).astype(np.float64)
            nps = min(8192, max(1024, b.shape[0] // 4))
            f, P = dsp.long_term_psd(m, sr, nperseg=nps)
            if freqs is None:
                freqs = f
            if f.size == freqs.size:
                psd_acc[n].append((b.shape[0] / sr, P))
            else:
                psd_acc[n].append((b.shape[0] / sr, np.interp(freqs, f, P)))
            rms2[n] += float(np.sum(m ** 2))
            peak[n] = max(peak[n], float(np.max(np.abs(b))))
            protos[n].env.extend(dsp.frame_rms_db(m, sr, frame_sec).tolist())
        if exhausted:
            break
    if freqs is None:
        raise media.MediaError("逐轨分析失败：没有可解码的分轨音频")

    total_frames = min((len(protos[n].env) for n in names), default=0)
    total_energy = 0.0
    for n in names:
        p = protos[n]
        p.env = p.env[:total_frames]
        env = np.array(p.env, dtype=np.float64) if p.env else np.array([-120.0])
        p.duration = total_frames / (1.0 / frame_sec) if frame_sec > 0 else 0.0
        p.rms_db = 10 * np.log10(rms2[n] / max(total_frames * int(round(sr * frame_sec)), 1) + 1e-20)
        p.peak_db = 20 * np.log10(peak[n] + 1e-20)
        p.active_db = float(np.percentile(env, 70))
        p.active_ratio = float(np.mean(env > (p.active_db - 30.0)))
        p.near_silent = bool(p.peak_db < -62.0 or p.active_ratio < 0.01)

        w = np.array([x[0] for x in psd_acc[n]], dtype=np.float64)
        P = np.average(np.array([x[1] for x in psd_acc[n]]), axis=0, weights=w)
        P = np.maximum(P, 1e-20)
        p.band_db = {k: dsp.band_level_db(freqs, P, lo, hi) for k, (lo, hi) in BANDS.items()}
        p.centroid = float(np.sum(freqs * P) / np.sum(P))
        p.lf_share_db = float(10 * np.log10(
            (np.sum(P[(freqs >= 20) & (freqs < 80)]) + 1e-20) / (np.sum(P) + 1e-20)))

        centers = []
        for lo, hi in dsp.third_octave_bands(40, 16000):
            centers.append(((lo + hi) / 2, dsp.band_level_db(freqs, P, lo, hi)))
        p.bands3 = centers
        p.energy_share_db = float(10 * np.log10(np.mean(P) + 1e-20))
        total_energy += float(np.mean(P))

    # 能量占比（相对整曲 6 轨）
    for n in names:
        protos[n].energy_share_db = float(protos[n].energy_share_db
                                          - (10 * np.log10(total_energy / len(names) + 1e-20)))

    # 定点取样：高分辨率 hum + 噪底
    for n in names:
        p = protos[n]
        path = stems[n]
        win = max(int(20 / frame_sec), 1) if frame_sec > 0 else 200
        loud_at = _window_bounds(p.env_db(), win, "loud")

        seg = _read_window(path, sr, ch, loud_at, 20.0)
        if seg.shape[0] > sr:
            mid = seg.mean(axis=1).astype(np.float64)
            fh, ph = dsp.highres_psd(mid, sr)
            p.hum = _detect_hum(fh, ph)
            # 该轨自己的窄峰（只看 250Hz 以上，低频交给低频占比判据）
            peaks = _detect_peaks(fh, ph)
            for pk in peaks:
                if pk["promusical"]:
                    p.notes.append(
                        f"{pk['freq_hz']:.0f}Hz 窄峰落在音阶上（{pk['note']}），"
                        f"是该轨乐器基频/泛音，不做陷波")

        qwin = max(int(10 / frame_sec), 1) if frame_sec > 0 else 100
        quiet_at = _window_bounds(p.env_db(), qwin, "quiet")
        qseg = _read_window(path, sr, ch, quiet_at, 10.0)
        if qseg.shape[0] > int(0.5 * sr):
            qmid = qseg.mean(axis=1).astype(np.float64)
            p.noise_prof = dsp.noise_profile(qmid, sr)
            p.floor_db = dsp.noise_floor_db_psd(qmid, sr)
        else:
            p.noise_prof = None
            p.floor_db = -120.0
        p.snr_db = p.active_db - p.floor_db

        _classify(p, sr, mix=mix)

    if verbose:
        for n in names:
            p = protos[n]
            print(f"  [{n:<7}] rms={p.rms_db:7.1f} active={p.active_db:7.1f} "
                  f"floor={p.floor_db:7.1f} snr={p.snr_db:5.1f} "
                  f"cent={p.centroid:5.0f} lf={p.lf_share_db:6.1f} "
                  f"lf<80={p.lf_share_db:5.1f}dB hum={p.hum.get('detected_base', 0):.0f}Hz "
                  f"{'NEAR-SILENT' if p.near_silent else ''}")
    return protos


def _detect_peaks(f: np.ndarray, P: np.ndarray, fmin: float = 250.0) -> List[dict]:
    """与 analyze._detect_narrow_peaks 同口径，但只需判断"是否音阶"。"""
    from scipy import signal as ss

    PdB = 10 * np.log10(P + 1e-20)
    m = (f >= fmin) & (f <= 8000)
    if not m.any():
        return []
    fr, Pr = f[m], PdB[m]
    k = min(201, max(11, (fr.size // 6) * 2 + 1))
    pad = k // 2
    dev = Pr - ss.medfilt(np.pad(Pr, pad, mode="edge"), k)[pad:-pad]
    out: List[dict] = []
    seen: List[float] = []
    for i in np.argsort(dev)[::-1]:
        if dev[i] < 6.0 or len(out) >= 6:
            break
        if any(abs(fr[i] - s) < 12 for s in seen):
            continue
        seen.append(float(fr[i]))
        note, _oct, cents = dsp.hz_to_note(float(fr[i]))
        out.append({
            "freq_hz": float(fr[i]),
            "prominence_db": float(dev[i]),
            "cents_off": float(cents),
            "note": note,
            "promusical": dsp.is_musical_peak(float(fr[i])),
        })
    return out


def _classify(p: StemProfile, sr: int, mix=None) -> None:
    """把测量结果翻译成"这轨哪里有问题"，每条带数字依据。

    分工原则：整体频段形状（浑、刺、闷、倾斜）属于**总线**的职责；
    分轨层只回答"这一轨自己有什么毛病"，因为同一首曲子里 6 轨同时
    去修同一个全局缺陷，等于修了 6 遍。
    """
    b = p.band_db
    mix_b = getattr(mix, "band_db", None) if mix is not None else None

    if p.near_silent:
        p.issues.append({"code": "NEAR_SILENT", "sev": 1.0,
                         "evidence": f"峰值仅 {p.peak_db:.1f}dBFS、活跃占比 {p.active_ratio*100:.0f}%",
                         "note": "该轨几乎没有内容（分轨模型幻觉或乐器未出现），重混时大幅降低"})
        return

    # 低频：低于该角色正常下限的能量 = 隆隆声/串音，不是乐器本体。
    # 判据用「<80Hz 能量占本轨总能量的比例」，而不是「某频段比另一频段高多少」——
    # 后者在整轨几乎空白时会失效：两边都是噪底（-119 vs -118）也能算出"只低 1dB"，
    # 于是把静音轨误判成低频隆隆，进而给它加高通/衰减。
    if p.name in ("vocals", "guitar", "piano", "other") and p.lf_share_db > -12.0:
        sev = float(min((p.lf_share_db + 12.0) / 10.0, 1.0))
        p.issues.append({
            "code": "LF_RUMBLE", "sev": sev,
            "evidence": f"<80Hz 能量占本轨总能量 {p.lf_share_db:.1f}dB（该角色本不该有这么多低频）",
            "note": "该轨低频是隆隆声/串音，可以放心高通与衰减"})

    # 注意：这里**故意不做**「浑浊/刺耳/发闷」判定。
    # 那三条是"整体形状"判断，整曲的中频里混着所有乐器，任何单轨的
    # 比值都会天然比整曲高，拿它当基准必然 6 轨全报"刺"。
    # 这类问题由总线统一处理（只做一次），分轨层改由"本轨自身频谱趋势偏离"
    # 来抓本轨特有的隆起（见 plan._self_balance_eq）。
    # 只有在没有整曲参考（mix=None）时，才退回绝对阈值兜底。
    if mix_b is None:
        mud = b.get("mud_150_300", -99) - b.get("core_600_1k5", -99)
        if mud > 5:
            p.issues.append({"code": "MUD", "sev": float(min((mud - 5) / 12.0, 1.0)),
                             "evidence": f"150–300Hz 高出中频 {mud:.1f}dB",
                             "note": "该轨中低频堆积，做宽 Q 衰减"})
        harsh = b.get("pres_1k5_5k", -99) - b.get("core_600_1k5", -99)
        if harsh > 3:
            p.issues.append({"code": "HARSH", "sev": float(min((harsh - 3) / 8.0, 1.0)),
                             "evidence": f"1.5–5kHz 高出中频 {harsh:.1f}dB",
                             "note": "该轨偏刺，做窄带衰减"})
        if p.name in ("guitar", "piano", "vocals") and p.centroid < 250:
            p.issues.append({"code": "DULL", "sev": float(min((250 - p.centroid) / 150.0, 1.0)),
                             "evidence": f"频谱重心仅 {p.centroid:.0f}Hz",
                             "note": "该轨缺中高频细节"})

    # 工频哼声（逐轨判，避免把只在某一轨存在的哼声灌到全曲）
    base = int(p.hum.get("detected_base", 0) or 0)
    if base and p.hum.get("score", 0) >= 9:
        prom = p.hum.get(f"prominence_{base}hz", 0.0)
        p.issues.append({"code": "HUM", "sev": min(p.hum["score"] / 40.0, 1.0),
                         "evidence": f"{base}Hz 谐波突出度和 {p.hum['score']:.1f}"
                                     f"（基频 {prom:+.1f}dB）",
                         "note": "该轨存在工频哼声，只在本轨做窄带陷波"})


# --------------------------------------------------------------------------
# 结构：用分轨能量曲线判断「音乐是否结束、结尾是否在讲话」
# --------------------------------------------------------------------------

def _frames_of(sec: float, fps: float) -> int:
    return int(max(sec * fps, 0))


def music_span(profiles: Dict[str, StemProfile], duration: float,
               rel_db: float = -14.0, hold_sec: float = 1.5,
               fps: float = 10.0) -> Tuple[Optional[float], Optional[float]]:
    """乐器轨的联合活跃区间 → (音乐起点, 音乐终点)。

    只统计「乐器」轨，排除 vocals（讲话也是人声）与 other（掌声、观众）。
    这样掌声/讲话再响，也不会被误判成音乐还在继续。
    """
    avail = [profiles[n] for n in INSTRUMENT_STEMS if n in profiles and not profiles[n].near_silent]
    if not avail:
        return None, None
    n = min(len(p.env) for p in avail)
    if n < 20:
        return None, None
    # 线性功率求和再回 dB：music 是"任一乐器在响"即算在响，功率和更贴近听感
    acc = np.zeros(n, dtype=np.float64)
    for p in avail:
        acc += 10 ** (np.array(p.env[:n]) / 10.0)
    inst = 10 * np.log10(acc + 1e-20)

    ref = float(np.percentile(inst, 80))
    thresh = ref + rel_db
    hold = max(_frames_of(hold_sec, fps), 3)
    active = inst > thresh

    start: Optional[float] = None
    run = 0
    for i in range(n):
        if active[i]:
            run += 1
            if run >= hold:
                start = (i - hold + 1) / fps
                break
        else:
            run = 0
    end: Optional[float] = None
    run = 0
    for i in range(n - 1, -1, -1):
        if active[i]:
            run += 1
            if run >= hold:
                end = (i + hold) / fps
                break
        else:
            run = 0
    if start is None or end is None or end <= start:
        return None, None
    return start, min(end, duration)


def speech_ratio(prof: StemProfile, start: float, end: float,
                 fps: float = 10.0, rel_db: float = -12.0) -> float:
    """某区间内该轨"活跃"的时长占比（用于判断这段是不是有讲话）。"""
    a, b = _frames_of(start, fps), _frames_of(end, fps)
    env = np.array(prof.env, dtype=np.float64)
    if b <= a or env.size == 0:
        return 0.0
    seg = env[a:min(b, env.size)]
    if seg.size == 0:
        return 0.0
    ref = float(np.percentile(env, 75))
    return float(np.mean(seg > ref + rel_db))


def tail_is_speech(profiles: Dict[str, StemProfile], tail_start: float,
                   duration: float, min_ratio: float = 0.12) -> Tuple[bool, float]:
    """结尾段是否「有人在讲话」——判据是 vocals 轨在乐器停下后仍活跃。"""
    p = profiles.get("vocals")
    if p is None or p.near_silent:
        return False, 0.0
    r = speech_ratio(p, tail_start, duration)
    # other 轨（掌声/环境）也活跃说明是自然收尾，不是讲话
    o = profiles.get("other")
    if o is not None and not o.near_silent:
        orat = speech_ratio(o, tail_start, duration, rel_db=-8.0)
        if orat > 0.45 and r < 0.35:
            return False, r
    return r >= min_ratio, r
