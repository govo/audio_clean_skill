"""段落分析：让处理跟着歌曲走，而不是整首一刀切。

为什么需要
----------
一首现场歌不是均匀的：前奏安静、主歌中等、副歌爆发、间奏可能只剩贝斯。
同一组 EQ 用在所有段落上，结果必然是「副歌低频轰，主歌低频空」——
这不是参数没调好，而是**一个静态参数无法同时正确**。

所以按 1–4 秒粒度测出每段的电平与频段分布，再按「相对整首平均的偏离」
给每段一份小幅度带增益（默认 ±2.5dB 以内），渲染时变成一条时变 EQ 曲线。

设计约束
--------
* **不做 EQ 之外的事**：段落只调整 4 个频带的相对平衡，不改变降噪/压缩/响度，
  否则段与段之间会出现"忽轻忽响"，比不做更糟。
* **只做相对偏离**：整首本来就偏暗，不代表副歌要再暗一次。
  公式恒为 `-k × (本段占比 − 全曲占比)`，全曲平均处增益必然为 0。
* **有上限、有斜坡**：单段 ±max_db、相邻段步进 ≤1.5dB、边界 0.6s 平滑，
  避免"声音在跳"。
* **安静段落更保守**：安静段里提空气感等于放大嘶声，压低频又会让声音变薄。
"""

from __future__ import annotations

import numpy as np
from scipy import signal as ss

from . import dsp, media

# 4 个带：低频轰鸣 / 浑浊 / 主体清晰度 / 空气与嘶声
BAND_EDGES = (120.0, 400.0, 3000.0)
BAND_NAMES = ["<120Hz 低频", "120–400Hz 浑浊", "400–3kHz 主体", ">3kHz 空气"]
BAND_CENTERS = dsp.TONE_BAND_CENTERS


def _energy_db(psd: np.ndarray, f: np.ndarray, lo: float, hi: float) -> float:
    m = (f >= lo) & (f < hi)
    if not m.any():
        return -120.0
    return 10.0 * np.log10(float(psd[m].sum()) + 1e-30)


class Section:
    __slots__ = ("start", "end", "level_db", "centroid", "share_db", "kind", "gain_db")

    def __init__(self, start, end, level_db, centroid, share_db, kind="steady"):
        self.start = float(start)
        self.end = float(end)
        self.level_db = float(level_db)
        self.centroid = float(centroid)
        self.share_db = [float(x) for x in share_db]   # 4 个带的能量占比（dB）
        self.kind = kind
        self.gain_db = [0.0, 0.0, 0.0, 0.0]

    @property
    def dur(self) -> float:
        return max(self.end - self.start, 0.0)

    def as_dict(self) -> dict:
        return {
            "start_sec": round(self.start, 2), "end_sec": round(self.end, 2),
            "dur_sec": round(self.dur, 2), "level_db": round(self.level_db, 1),
            "centroid_hz": round(self.centroid),
            "kind": self.kind,
            "share_db": [round(x, 1) for x in self.share_db],
            "gain_db": [round(x, 2) for x in self.gain_db],
        }


class Sections:
    """整首的段落画像 + 时变增益曲线。"""

    def __init__(self, sections, duration: float, win_sec: float, hop_sec: float):
        self.sections = sections
        self.duration = float(duration)
        self.win_sec = float(win_sec)
        self.hop_sec = float(hop_sec)

    def as_dict(self) -> dict:
        return {
            "window_sec": self.win_sec, "hop_sec": self.hop_sec,
            "count": len(self.sections),
            "bands": BAND_NAMES,
            "list": [s.as_dict() for s in self.sections],
        }

    # -- 逐段增益 ------------------------------------------------------
    def tone_gains(self, strength: float = 1.0, max_db: float = 2.5) -> list:
        """按「本段占比 − 全曲占比」定每段 4 带增益（相对偏离，不是绝对目标）。"""
        secs = self.sections
        if len(secs) < 2:
            return []
        total = sum(s.dur for s in secs) or 1.0
        overall = [0.0] * 4
        for b in range(4):
            acc = sum(s.dur * 10 ** (s.share_db[b] / 10.0) for s in secs) / total
            overall[b] = 10 * np.log10(max(acc, 1e-30))
        levels = sorted(s.level_db for s in secs)
        median = levels[len(levels) // 2]

        k = 0.38 * float(strength)
        prev = None
        for s in secs:
            g = []
            for b in range(4):
                dev = s.share_db[b] - overall[b]
                v = -k * dev
                v = float(np.clip(v, -max_db, max_db * 0.6))
                if s.kind == "quiet":
                    v = min(v, 0.5)                    # 安静段不提亮（会放大嘶声）
                    if b == 0:
                        v = max(v, -1.5)               # 也别把安静段削薄
                if s.kind == "loud" and b == 3:
                    v = min(v, 0.8)                    # 爆发段不要突然变亮
                g.append(round(v, 2))
            if prev is not None:                       # 相邻段步进限制，防"跳变"
                g = [round(float(np.clip(g[b], prev[b] - 1.5, prev[b] + 1.5)), 2)
                     for b in range(4)]
            s.gain_db = g
            prev = g

        if max(abs(v) for s in secs for v in s.gain_db) < 0.25:
            for s in secs:                             # 全都很小 → 不做，省一次 STFT
                s.gain_db = [0.0] * 4
            return []
        return [(s.start, s.end, list(s.gain_db)) for s in secs]

    # -- 渲染用：块内逐样本增益曲线 --------------------------------------
    def gains_for_block(self, dyn, n: int, start_sample: int, fs: int,
                        ramp_sec: float = 0.6) -> np.ndarray:
        return gains_for_block(dyn, n, start_sample, fs, ramp_sec)


# --------------------------------------------------------------------------
# 分析
# --------------------------------------------------------------------------
def _frame_stats(x: np.ndarray, fs: int):
    """单窗口测量：电平、4 带能量占比、频谱重心。"""
    x = x.astype(np.float64)
    rms = float(np.sqrt(np.mean(x * x) + 1e-20))
    level = 20.0 * np.log10(rms + 1e-12)
    nperseg = int(min(4096, max(1024, x.size // 2)))
    f, psd = ss.welch(x, fs=fs, nperseg=nperseg)
    total = float(psd.sum()) + 1e-30
    edges = [20.0] + list(BAND_EDGES) + [fs / 2.0]
    share = []
    for i in range(4):
        e = _energy_db(psd, f, edges[i], edges[i + 1])
        share.append(e - 10.0 * np.log10(total))
    cen = float((f * psd).sum() / total) if total > 0 else 0.0
    return level, cen, share


def analyze(path: str, win_sec: float = 2.0, hop_sec: float = 1.0,
            sr: int = 16000, max_sections: int = 24) -> Sections:
    """流式解码成 16k 单声道，按 window/hop 扫全程，再合并成段落。"""
    win_n = max(int(win_sec * sr), 2048)
    hop_n = max(int(hop_sec * sr), 512)
    levels, cents, shares, starts = [], [], [], []

    buf = np.zeros(0, dtype=np.float32)
    next_off = 0          # 下一个窗口在 buf 里的起点（相对）
    buf_base = 0          # buf[0] 对应的全局样本号
    total = 0

    # overlap_sec 必须 >0：iter_audio 用「块是否凑满」来判定收尾，
    # 传 0 会让第一块就被当成最后一块（曾因此只分析到前 8 秒）
    for block, _first, _last in media.iter_audio(path, sr, 1, chunk_sec=8.0,
                                                 overlap_sec=0.1):
        if block.shape[0] == 0:
            continue
        buf = np.concatenate([buf, block[:, 0]])
        total += block.shape[0]
        while next_off + win_n <= buf.shape[0]:
            seg = buf[next_off:next_off + win_n]
            lv, cen, sh = _frame_stats(seg, sr)
            levels.append(lv); cents.append(cen); shares.append(sh)
            starts.append((buf_base + next_off) / sr)
            next_off += hop_n
        keep = next_off
        if keep > 0:
            buf = buf[keep:]
            buf_base += keep
            next_off = 0

    if not levels:
        return Sections([], 0.0, win_sec, hop_sec)

    levels = np.array(levels)
    # 中值滤波去掉单个窗口的瞬态（镲片、鼓点），否则段边界全是鼓
    if levels.size >= 3:
        sm = levels.copy()
        for i in range(1, levels.size - 1):
            sm[i] = np.median(levels[i - 1:i + 2])
        levels = sm

    duration = total / float(sr)
    spans = _segment(levels, cents, starts, hop_sec, duration, max_sections)
    secs = []
    for a, b, i0, i1 in spans:
        w = slice(i0, i1)
        lv = float(10 * np.log10(np.mean(10 ** (levels[w] / 10.0)) + 1e-30))
        cen = float(np.mean(cents[w]))
        share = [float(10 * np.log10(np.mean(10 ** (np.array(shares)[w, b_] / 10.0)) + 1e-30))
                 for b_ in range(4)]
        secs.append(Section(a, b, lv, cen, share))
    _classify(secs)
    return Sections(secs, duration, win_sec, hop_sec)


def _segment(levels, cents, starts, hop, duration, max_sections):
    """切段：只认「持续的电平/音色变化」，不认单点突变。"""
    n = levels.size
    if n < 2:
        return [(0.0, duration, 0, n)]
    cents = np.asarray(cents, dtype=np.float64)
    # 边界候选：前后 2 个窗口均值差 > 3.5dB，或重心比 > 1.7（配器变了）
    cands = []
    for i in range(1, n - 1):
        before = levels[max(0, i - 2):i].mean()
        after = levels[i:min(n, i + 2)].mean()
        d_level = after - before
        c_before = cents[max(0, i - 2):i].mean()
        c_after = cents[i:min(n, i + 2)].mean()
        ratio = (c_after + 1.0) / (c_before + 1.0)
        if abs(d_level) > 2.5 or ratio > 1.4 or ratio < 0.72:
            cands.append((i, abs(d_level)))

    min_len = max(3, int(round(4.0 / hop)))
    bounds = []
    for i, _s in cands:
        if i < min_len:
            continue
        if i > n - min_len:
            continue
        if bounds and i - bounds[-1] < min_len:
            continue
        bounds.append(i)
    if len(bounds) > max_sections - 1:               # 太多段 → 留变化最大的
        keep = sorted(cands, key=lambda x: -x[1])[:max_sections - 1]
        bounds = sorted(i for i, _ in keep if i > min_len and i < n - min_len)

    edges = [0] + bounds + [n]
    spans = []
    t_at = lambda i: 0.0 if i == 0 else min(starts[i], duration)  # noqa: E731
    for a, b in zip(edges[:-1], edges[1:]):
        spans.append((t_at(a), duration if b >= n else t_at(b), a, b))
    return spans


def _classify(secs):
    if not secs:
        return
    lv = sorted(s.level_db for s in secs)
    med = lv[len(lv) // 2]
    for s in secs:
        if s.level_db < med - 8.0:
            s.kind = "quiet"
        elif s.level_db > med + 3.0:
            s.kind = "loud"
        else:
            s.kind = "steady"


def gains_for_block(dyn, n: int, start_sample: int, fs: int,
                    ramp_sec: float = 0.6) -> np.ndarray:
    """返回 (n, 4) 的带增益（dB），段边界用 smoothstep 过渡。

    注意：曲线在块的**前后各多算 ramp 时长**再切。否则每 20–30s 的块边界会把
    一个 0.6s 斜坡截断，听成"每 20 秒抖一下"。
    """
    if not dyn:
        return np.zeros((0, 4), dtype=np.float32)
    r = max(float(ramp_sec), 1e-3)
    ext = int(r * fs) + 2
    t = (start_sample - ext + np.arange(n + 2 * ext)) / float(fs)

    starts = np.array([d[0] for d in dyn], dtype=np.float64)
    gains = np.array([d[2] for d in dyn], dtype=np.float64)
    idx = np.clip(np.searchsorted(starts, t, side="right") - 1, 0, len(dyn) - 1)
    g = gains[idx]

    half = r / 2.0
    for kk in range(1, len(dyn)):
        b = starts[kk]
        m = np.abs(t - b) < half
        if not m.any():
            continue
        w = (t[m] - (b - half)) / r
        w = w * w * (3.0 - 2.0 * w)                   # smoothstep
        g[m] = gains[kk - 1] * (1.0 - w[:, None]) + gains[kk] * w[:, None]
    return g[ext:ext + n].astype(np.float32)
