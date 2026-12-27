"""DSP 基础件：滤波器、EQ 链、谱门限降噪、动态 EQ、VAD、响度、限幅、静音。

约定
----
* 输入 ndarray 形状 (n_samples, n_channels)，float32/float64。
* 立体声相关处理（降噪掩码、动态 EQ）一律由 Mid 信号估计，**同一掩码作用于所有声道**，
  保证 L/R 相干性不被破坏（否则声场会"塌"、出现相位怪异）。
* 所有函数返回与输入等长的数组，长度契约在函数级也成立。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Sequence, Tuple

import numpy as np
from scipy import signal as ss

EPS = 1e-12


# --------------------------------------------------------------------------
# Biquad / EQ
# --------------------------------------------------------------------------

@dataclass
class EQNode:
    """一个 EQ 节点。kind: highpass|lowpass|peaking|notch|highshelf|lowshelf"""
    kind: str
    freq: float
    gain_db: float = 0.0
    q: float = 0.707

    def as_dict(self) -> dict:
        d = {"type": self.kind, "freq_hz": round(self.freq, 1)}
        if self.kind in ("peaking", "highshelf", "lowshelf", "notch"):
            d["gain_db"] = round(self.gain_db, 2)
        if self.kind in ("peaking", "notch"):
            d["q"] = round(self.q, 2)
        return d

    def describe(self) -> str:
        g = f"{self.gain_db:+.1f}dB" if self.kind != "highpass" else ""
        q = f" Q={self.q:.2f}" if self.kind in ("peaking", "notch") else ""
        return f"{self.kind} {self.freq:.0f}Hz {g}{q}"


def _biquad(kind: str, fs: float, f0: float, gain_db: float, q: float) -> np.ndarray:
    f0 = float(np.clip(f0, 10.0, fs * 0.49))
    q = float(max(q, 0.1))
    w0 = 2 * np.pi * f0 / fs
    cw, sw = np.cos(w0), np.sin(w0)
    A = 10 ** (gain_db / 40.0)
    alpha = sw / (2 * q)

    if kind == "peaking":
        b = [1 + alpha * A, -2 * cw, 1 - alpha * A]
        a = [1 + alpha / A, -2 * cw, 1 - alpha / A]
    elif kind == "notch":
        b = [1, -2 * cw, 1]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "highshelf":
        sq = 2 * np.sqrt(A) * alpha
        b = [A * ((A + 1) + (A - 1) * cw + sq),
             -2 * A * ((A - 1) + (A + 1) * cw),
             A * ((A + 1) + (A - 1) * cw - sq)]
        a = [(A + 1) - (A - 1) * cw + sq,
             2 * ((A - 1) - (A + 1) * cw),
             (A + 1) - (A - 1) * cw - sq]
    elif kind == "lowshelf":
        sq = 2 * np.sqrt(A) * alpha
        b = [A * ((A + 1) - (A - 1) * cw + sq),
             2 * A * ((A - 1) - (A + 1) * cw),
             A * ((A + 1) - (A - 1) * cw - sq)]
        a = [(A + 1) + (A - 1) * cw + sq,
             -2 * ((A - 1) + (A + 1) * cw),
             (A + 1) + (A - 1) * cw - sq]
    else:
        raise ValueError(f"未知 EQ 类型：{kind}")

    b = np.array(b, dtype=np.float64) / a[0]
    a = np.array(a, dtype=np.float64) / a[0]
    # scipy sos 格式：[b0, b1, b2, a0(=1), a1, a2]
    return np.concatenate([b, a])[None, :]


def build_sos(nodes: Sequence[EQNode], fs: float) -> np.ndarray:
    """把 EQ 节点串成 sos 矩阵；highpass/lowpass 用 Butterworth（12dB/oct）。"""
    sections: List[np.ndarray] = []
    for n in nodes:
        if n.kind in ("highpass", "lowpass"):
            f = float(np.clip(n.freq, 10.0, fs * 0.49))
            sos = ss.butter(2, f, btype=n.kind, fs=fs, output="sos")
            sections.append(sos)
        else:
            sections.append(_biquad(n.kind, fs, n.freq, n.gain_db, n.q))
    if not sections:
        return np.zeros((0, 6))
    return np.vstack([s if s.ndim == 2 else s[None, :] for s in sections])


def make_zi(sos: np.ndarray, n_channels: int) -> np.ndarray:
    if sos.size == 0:
        return np.zeros((0, 2, n_channels))
    zi = np.zeros((sos.shape[0], 2, n_channels), dtype=np.float64)
    return zi


def apply_sos(x: np.ndarray, sos: np.ndarray, zi: np.ndarray | None = None):
    """零相位不可行（实时链式），用前向滤波 + 状态延续，块间无缝。"""
    if sos.size == 0:
        return x, zi if zi is not None else make_zi(sos, x.shape[1])
    if zi is None:
        zi = make_zi(sos, x.shape[1])
    y, zo = ss.sosfilt(sos, x, axis=0, zi=zi)
    return y.astype(np.float32, copy=False), zo


def eq_response_db(nodes: Sequence[EQNode], fs: float, freqs: np.ndarray) -> np.ndarray:
    """计算 EQ 链的频率响应（用于报告里的曲线图/表格）。"""
    sos = build_sos(nodes, fs)
    if sos.size == 0:
        return np.zeros_like(freqs)
    w, h = ss.sosfreqz(sos, worN=freqs, fs=fs)
    return 20 * np.log10(np.abs(h) + EPS)


# --------------------------------------------------------------------------
# STFT / 谱门限降噪
# --------------------------------------------------------------------------

def _stft_params(n: int, nperseg: int, hop: int) -> tuple:
    """短块时同步收敛 nperseg/hop，避免 noverlap >= nperseg 报错。"""
    if n < 8:
        return max(n, 2), 1
    nperseg = min(int(nperseg), n)
    hop = min(int(hop), max(1, nperseg // 2))
    return nperseg, hop


def _stft(x: np.ndarray, nperseg: int = 2048, hop: int = 512):
    nperseg, hop = _stft_params(len(x), nperseg, hop)
    f, t, Z = ss.stft(x, nperseg=nperseg, noverlap=nperseg - hop,
                      window="hann", padded=True, boundary="zeros")
    return f, t, Z


def _istft(Z: np.ndarray, nperseg: int, hop: int, length: int) -> np.ndarray:
    nperseg, hop = _stft_params(length, nperseg, hop)
    _, y = ss.istft(Z, nperseg=nperseg, noverlap=nperseg - hop,
                    window="hann", input_onesided=True, boundary=True)
    if y.shape[0] < length:
        y = np.pad(y, (0, length - y.shape[0]))
    return y[:length]


def noise_profile(mid: np.ndarray, fs: float, nperseg: int = 2048) -> np.ndarray:
    """噪声幅度谱估计：每 bin 取时间维低分位（最小统计），抗音乐干扰。

    返回值只用于 spectral_gate 里的 **信噪比**（同一 STFT 标度下比较），
    其绝对量级没有意义 —— 噪底的 dBFS 请用 noise_floor_db_psd()。
    """
    if mid.size < nperseg * 4:
        return np.zeros(nperseg // 2 + 1)
    _, _, Z = _stft(mid, nperseg=nperseg, hop=nperseg // 2)
    mag = np.abs(Z)
    # 20 百分位 ≈ 只统计"最安静的那些帧"，音乐持续时仍能抓到噪声底
    prof = np.percentile(mag, 20, axis=1)
    # 频率方向轻度平滑，避免掩码出现梳齿
    prof = ss.medfilt(prof, kernel_size=3) if prof.size > 8 else prof
    return prof


def noise_floor_db_psd(mid: np.ndarray, fs: float, nperseg: int = 4096) -> float:
    """真实噪声地板（dBFS）：逐 bin 取时间低分位得到噪声 PSD，再积分。

    为什么不用帧 RMS 百分位：全程都在演奏的现场录音没有真正静音段，
    最轻的那几秒仍然是演奏，会把噪底高估 20dB 以上（进而低估 SNR）。
    为什么不用 STFT 幅度换算：窗/标度归一化容易差几十 dB；PSD（density）
    积分是物理量，Σ(PSD)·Δf 直接等于均方值，无需猜系数。
    """
    if mid.size < nperseg * 2:
        return -120.0
    f, _t, S = ss.spectrogram(mid.astype(np.float64), fs, nperseg=nperseg,
                              noverlap=nperseg // 2, mode="psd", scaling="density")
    psd = np.percentile(S, 10, axis=1)
    df = float(f[1] - f[0]) if f.size > 1 else 1.0
    power = float(np.sum(psd) * df)
    return float(10 * np.log10(power + EPS))


def highres_psd(mid: np.ndarray, fs: float, nperseg: int = 32768):
    """高分辨率 PSD，专供工频谐波与窄峰检测。

    为什么必须单独算：一般分析用 nperseg=8192（48k 下 5.86Hz/bin），
    50±1.2Hz 的窗口里可能一个 bin 都没有，150Hz 谐波也整段落在 bin 之间 ——
    结果是"加了 30dB 的哼声也检测不到"。32768 给到 1.46Hz/bin，才看得见窄峰。
    """
    n = min(nperseg, max(len(mid) // 2, 2048))
    n = int(2 ** np.floor(np.log2(n)))
    f, P = ss.welch(mid.astype(np.float64), fs, nperseg=n,
                    noverlap=n // 2, average="median")
    return f, P


def noise_stats(mid: np.ndarray, fs: float) -> tuple:
    """返回 (gate 用噪声幅度轮廓, 噪底 dBFS)。"""
    return noise_profile(mid, fs), noise_floor_db_psd(mid, fs)


def spectral_gate(x: np.ndarray, fs: float, prof: np.ndarray,
                  strength: float = 0.5, floor: float = 0.15,
                  nperseg: int = 2048, hop: int = 512) -> np.ndarray:
    """基于噪声轮廓的软掩码降噪（Wiener 型，带过减与下限保护）。

    strength 0 → 不处理；1 → 激进。>0.7 易出现金属味，默认 0.5。
    """
    if strength <= 0 or prof.size == 0:
        return x
    n_ch = x.shape[1]
    mid = x.mean(axis=1).astype(np.float64)
    _, _, Z = _stft(mid, nperseg=nperseg, hop=hop)
    mag = np.abs(Z)
    if prof.size != mag.shape[0]:
        return x

    over = 1.5 + 0.5 * strength
    n_pow = (prof[:, None] * over) ** 2
    s_pow = mag ** 2
    gain = np.clip((s_pow - strength * n_pow) / (s_pow + EPS), floor, 1.0)
    # 时频平滑：先频率 3 点，再时间一阶递归，减少"音乐噪声"
    gain = ss.medfilt(gain, kernel_size=(3, 1))
    g_smooth = np.empty_like(gain)
    acc = gain[:, 0]
    a = 0.6
    for i in range(gain.shape[1]):
        acc = a * acc + (1 - a) * gain[:, i]
        g_smooth[:, i] = acc
    g_final = np.maximum(gain, g_smooth)  # 保底不回退太多，保住瞬态

    out = np.empty_like(x)
    for c in range(n_ch):
        _, _, Zc = _stft(x[:, c].astype(np.float64), nperseg=nperseg, hop=hop)
        if Zc.shape != g_final.shape:
            out[:, c] = x[:, c]
            continue
        out[:, c] = _istft(Zc * g_final, nperseg, hop, x.shape[0]).astype(np.float32)
    return out


# --------------------------------------------------------------------------
# 下扩展器（downward expander）：包络跟随 + 软膝，收紧尾音/压低底噪串音
# --------------------------------------------------------------------------
# 与谱门限降噪（spectral_gate）的区别：
#   * spectral_gate 在**频域**按噪声轮廓做掩码，对付的是"持续的宽带底噪"；
#   * expander 在**时域**按整体电平做增益，低于阈值时按 ratio 把信号进一步压低，
#     对付的是"乐器停下来的尾音残响 / 段落间漏进来的串音 / 话筒常开的房间底噪"。
#     它比一刀切的静音更"音乐"——声音是慢慢收进去的，不是被掐掉。
# 实现上刻意用**平滑包络 + 逐样本增益**，而不是 STFT：expander 的时间常数
# 必须精确到毫秒（attack 几 ms、release 几十~几百 ms），STFT 的 hop 粒度不够，
# 且逐样本增益天然保证块间连续、等长、无相位问题。

class ExpanderState:
    """跨块延续的包络状态（attack/release 各自一个一阶平滑器，标量）。
    用电平均值驱动，同一增益作用于所有声道，保证 L/R 包络同步。"""

    def __init__(self, n_channels: int):
        # 包络是标量（电平均值驱动），但保留 n_channels 语义以对齐接口
        self.env_att = 0.0
        self.env_rel = 0.0

    def reset(self) -> None:
        self.env_att = 0.0
        self.env_rel = 0.0


def _attack_release_coeffs(fs: float, attack_ms: float, release_ms: float):
    """attack/release 时间常数 → 一阶平滑系数（每样本）。"""
    at = max(attack_ms, 0.05)
    rel = max(release_ms, 1.0)
    return float(np.exp(-1.0 / (at * fs / 1000.0))), \
           float(np.exp(-1.0 / (rel * fs / 1000.0)))


def expander(x: np.ndarray, fs: float, state: ExpanderState | None = None,
             threshold_db: float = -40.0, ratio: float = 2.0,
             floor_db: float = -12.0, attack_ms: float = 5.0,
             release_ms: float = 180.0, soft_knee_db: float = 6.0) -> np.ndarray:
    """下扩展器：低于阈值时按 ratio 压低，高于阈值时线性通过（可轻微增强动态）。

    参数
    ----
    threshold_db : 阈值（dBFS，相对满幅）。低于它的信号会被扩展压低。
    ratio        : 扩展比。ratio=1 相当于什么都不做；ratio=2 表示阈值以下
                   每低 1dB，输出额外再低 1dB（斜率 1/ratio）。
    floor_db     : 最大衰减量（dB），避免把"几乎静音"压到 -120dB 产生不自然。
    attack_ms    : 起音时间（信号回到阈值以上时增益恢复的速度）。
    release_ms   : 释放时间（信号掉到阈值以下时增益压下的速度）。
    soft_knee_db : 软膝宽度，避免阈值附近增益突变产生咔哒。

    返回与输入等长的 ndarray（长度契约在函数级成立）。
    """
    if ratio <= 1.0 or floor_db >= 0.0:
        return x
    n_ch = x.shape[1]
    if state is None:
        state = ExpanderState(n_ch)

    # 用各声道均值的电平做增益曲线，同一增益作用于所有声道 —— 与降噪一致的约定，
    # 保证立体声的 L/R 包络同步，不破坏声像。
    mono = x.mean(axis=1)
    att_a, rel_a = _attack_release_coeffs(fs, attack_ms, release_ms)

    g_min = float(10 ** (floor_db / 20.0))
    half = soft_knee_db * 0.5
    out = np.empty_like(x)
    env_att = state.env_att
    env_rel = state.env_rel

    for i in range(x.shape[0]):
        # 瞬时电平（dBFS）
        lv = float(20.0 * np.log10(abs(mono[i]) + 1e-12))
        # 包络：attack（快速跟踪上升）与 release（慢速保留下降）分别平滑，
        # 取较大者，避免"响了又立刻掉"造成抽吸。
        env_att = att_a * env_att + (1.0 - att_a) * lv
        env_rel = rel_a * env_rel + (1.0 - rel_a) * lv
        env = max(env_att, env_rel)

        # 增益曲线：阈值以上 = 0dB；阈值以下按 1/ratio 斜率压，软膝过渡
        over = env - threshold_db
        if over >= half:
            gain_db = 0.0
        elif over <= -half:
            gain_db = max((over + half) * (1.0 - 1.0 / ratio), floor_db)
        else:
            # 软膝区：从 0 平滑滑向扩展斜率
            k = (half - over) / soft_knee_db          # 0..1，越深入越低
            target = max((-half) * (1.0 - 1.0 / ratio), floor_db)
            gain_db = target * (k * k * (3.0 - 2.0 * k))  # smoothstep

        g = 10 ** (gain_db / 20.0)
        g = max(g, g_min)
        out[i] = x[i] * g

    state.env_att = env_att
    state.env_rel = env_rel
    return out


class VocalCompState:
    """人声压缩器跨块延续的电平包络状态（dB，标量，L/R 共用不破坏声像）。"""

    def __init__(self):
        self.env_db = -60.0

    def reset(self) -> None:
        self.env_db = -60.0


def vocal_compressor(x: np.ndarray, fs: float, state: VocalCompState | None = None,
                     threshold_db: float = -22.0, ratio: float = 3.0,
                     attack_ms: float = 10.0, release_ms: float = 120.0,
                     knee_db: float = 6.0, makeup_db: float = 0.0,
                     hop_ms: float = 1.0) -> np.ndarray:
    """人声轨专用压缩器：压住忽大忽小的唱声，再用 makeup 把整体响度顶起来。

    与 expander 相反，它压的是**阈值以上**的响亮部分（ratio:1），
    因此能把人声 LRA 收紧、让轻声句和强声句都听得清；只作用于 vocals 轨，
    鼓/贝斯/吉他的动态完全不动。

    实现：每 1ms 用 RMS 估电平 → attack/release 平滑包络（跨块延续）→
    软膝压缩曲线 → 线性插值回样本，保证块间连续、等长、无阶梯咔哒。
    """
    if ratio <= 1.0 or x.shape[0] == 0:
        return x
    if state is None:
        state = VocalCompState()

    n = x.shape[0]
    hop = max(1, int(round(fs * hop_ms / 1000.0)))
    n_cells = (n + hop - 1) // hop
    mono = x.mean(axis=1)
    att_a, rel_a = _attack_release_coeffs(fs, attack_ms, release_ms)
    att_h, rel_h = att_a ** hop, rel_a ** hop

    env = float(state.env_db)
    half = max(knee_db * 0.5, 0.5)
    slope = 1.0 - 1.0 / ratio
    gains = np.empty(n_cells, dtype=np.float32)
    for c in range(n_cells):
        seg = mono[c * hop: min((c + 1) * hop, n)]
        rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        lv = 20.0 * np.log10(rms + 1e-12)
        a = att_h if lv > env else rel_h
        env = a * env + (1.0 - a) * lv
        over = env - threshold_db
        if over >= half:
            red = over * slope
        elif over <= -half:
            red = 0.0
        else:
            t = (over + half) / (2.0 * half)
            red = (half * slope) * (t * t * (3.0 - 2.0 * t))  # smoothstep 软膝
        gains[c] = 10 ** ((makeup_db - red) / 20.0)

    state.env_db = env
    positions = (np.arange(n, dtype=np.float32) + 0.5) / hop - 0.5
    g = np.interp(positions, np.arange(n_cells, dtype=np.float32), gains).astype(np.float32)
    return (x * g[:, None]).astype(np.float32)


class VocalLevelState:
    """人声自动电平均衡器跨块延续的状态（dB，标量，L/R 共用不破坏声像）。"""

    def __init__(self):
        self.env_db = -120.0   # 慢跟踪的句级电平（dBFS）
        self.gain_db = 0.0     # 已平滑的当前施加增益（dB）

    def reset(self) -> None:
        self.env_db = -120.0
        self.gain_db = 0.0


def vocal_leveler(x: np.ndarray, fs: float, state: VocalLevelState | None = None,
                  target_db: float = -19.5, max_boost_db: float = 12.0,
                  max_cut_db: float = 3.0, gate_db: float = -46.0,
                  attack_ms: float = 120.0, release_ms: float = 600.0,
                  smooth_ms: float = 40.0, hop_ms: float = 10.0) -> np.ndarray:
    """人声轨自动电平均衡（增益骑行）：按乐句电平把忽大忽小的人声拉向同一目标。

    与 vocal_compressor 的分工：压缩器管**音节/峰值级**动态（快 attack/release），
    本函数管**乐句/段落级**平衡（慢包络 + 慢增益）——专门解决"开头第一句特别小声、
    后面正常"这类整句电平不齐；同样只作用于 vocals 轨，乐器动态完全不动。

    实现：每 10ms 用 RMS 估短时电平 → 慢 attack/release 跟踪句级电平 →
    目标增益 = target_db − 句级电平，夹在 [−max_cut_db, +max_boost_db]，
    句间静音（句级电平低于 gate_db）目标增益回到 0dB，不抬底噪 →
    增益再做 smooth_ms 短平滑 → 线性插值回样本；跨块状态延续、等长、无阶梯。
    """
    if x.shape[0] == 0:
        return x
    if state is None:
        state = VocalLevelState()

    n = x.shape[0]
    hop = max(1, int(round(fs * hop_ms / 1000.0)))
    n_cells = (n + hop - 1) // hop
    mono = x.mean(axis=1)
    att_a, rel_a = _attack_release_coeffs(fs, attack_ms, release_ms)
    att_h, rel_h = att_a ** hop, rel_a ** hop
    sm_a, _ = _attack_release_coeffs(fs, smooth_ms, smooth_ms)
    sm_h = sm_a ** hop

    env = float(state.env_db)
    gain = float(state.gain_db)
    gains = np.empty(n_cells, dtype=np.float32)
    for c in range(n_cells):
        seg = mono[c * hop: min((c + 1) * hop, n)]
        rms = float(np.sqrt(np.mean(seg * seg) + 1e-12))
        lv = 20.0 * np.log10(rms + 1e-12)
        a = att_h if lv > env else rel_h
        env = a * env + (1.0 - a) * lv
        if env < gate_db:
            target_gain = 0.0
        else:
            target_gain = float(np.clip(target_db - env, -max_cut_db, max_boost_db))
        gain = sm_h * gain + (1.0 - sm_h) * target_gain
        gains[c] = 10 ** (gain / 20.0)

    state.env_db = env
    state.gain_db = gain
    positions = (np.arange(n, dtype=np.float32) + 0.5) / hop - 0.5
    g = np.interp(positions, np.arange(n_cells, dtype=np.float32), gains).astype(np.float32)
    return (x * g[:, None]).astype(np.float32)


def region_gain(x: np.ndarray, fs: float, regions: list[dict],
                start_sample: int = 0, fade_ms: float = 60.0) -> np.ndarray:
    """按时间段做线性增益（仅用于人声轨的局部乐句/字句提升）。

    regions: [{"start_sec": a, "end_sec": b, "gain_db": g, "fade_ms": f(可省)}]。
    用全局样本偏移 start_sample 定位，块不重叠、逐样本决定增益 → 跨块天然连续、
    等长、无阶梯；每段两端用 raised-cosine 淡变（默认 60ms）避免爆音。
    段内是纯线性增益（不引入压缩/失真），段外乘 1.0 完全不动。
    """
    if not regions or x.shape[0] == 0:
        return x
    n = x.shape[0]
    t0 = start_sample / float(fs)
    t = (start_sample + np.arange(n, dtype=np.float64)) / float(fs)
    t_end = t0 + n / float(fs)
    total = np.ones(n, dtype=np.float64)
    for r in regions:
        ta = float(r["start_sec"])
        tb = float(r["end_sec"])
        if tb <= t0 or ta >= t_end:
            continue
        db = float(r["gain_db"])
        if abs(db) < 1e-6:
            continue
        f = max(0.0, float(r.get("fade_ms", fade_ms)) / 1000.0)
        w = np.zeros(n, dtype=np.float64)
        w[(t >= ta) & (t <= tb)] = 1.0
        if f > 0:
            rise = (t >= ta) & (t < ta + f)
            if np.any(rise):
                w[rise] = 0.5 - 0.5 * np.cos(np.pi * (t[rise] - ta) / f)
            fall = (t > tb - f) & (t <= tb)
            if np.any(fall):
                w[fall] = 0.5 + 0.5 * np.cos(np.pi * (t[fall] - (tb - f)) / f)
        total *= 1.0 + (10.0 ** (db / 20.0) - 1.0) * w
    return (x * total[:, None]).astype(np.float32)


# --------------------------------------------------------------------------
# 母带（mastering）：轻量 glue 混响 + 立体声宽度
# --------------------------------------------------------------------------
# 为什么现场录音要"加"混响：远距离拾音的问题不是"没有混响"，而是"混响是房间的、
# 糊的、散的"。去混响（dereverb）去掉的是这种脏尾巴；而母带 glue 混响加的是
# **极轻、极短、被高频低通压过的**一点空间，让分轨重混后"各轨各说各话"的感觉重新
# 黏成一首歌。量必须小到"关掉能听出差别、但说不清差在哪"。
# 实现用 Schroeder 混响器（梳状+全通）：参数少、稳定、块间状态可延续，逐样本等长。

class ReverbState:
    """跨块延续的混响器内部延迟线状态。"""

    def __init__(self, n_channels: int):
        self.buffers: list[list[np.ndarray]] = []   # [ch][line] -> 环形缓冲
        self.ptr: list[list[int]] = []
        self.lowpass: list[float] = []              # 每声道高频阻尼的一阶低通状态
        self.n_ch = n_channels

    def reset(self) -> None:
        self.buffers = []
        self.ptr = []
        self.lowpass = []


def _reverb_lines(fs: float):
    """梳状+全通延迟线的参数（秒），Schroeder 经典配比，RT 约 0.6–0.8s。"""
    comb_delays = [0.0297, 0.0371, 0.0411, 0.0437]
    comb_gains = [0.78, 0.76, 0.74, 0.72]
    allpass_delays = [0.0050, 0.0017]
    allpass_gains = [0.7, 0.7]
    return comb_delays, comb_gains, allpass_delays, allpass_gains


def _ensure_reverb_state(state: ReverbState, fs: float, n_ch: int):
    if state.buffers:
        return
    comb_delays, _, allpass_delays, _ = _reverb_lines(fs)
    state.buffers = []
    state.ptr = []
    state.lowpass = [0.0] * n_ch
    for _c in range(n_ch):
        ch_lines = []
        ch_ptr = []
        for d in list(comb_delays) + list(allpass_delays):
            n = max(int(d * fs), 1)
            ch_lines.append(np.zeros(n, dtype=np.float64))
            ch_ptr.append(0)
        state.buffers.append(ch_lines)
        state.ptr.append(ch_ptr)


def glue_reverb(x: np.ndarray, fs: float, state: ReverbState | None = None,
                wet_db: float = -24.0, damp_freq: float = 4500.0) -> np.ndarray:
    """轻量母线混响（Schroeder），wet_db 控制湿声量（-24dB ≈ 4%，几乎听不出）。

    返回等长 ndarray。高频经一阶低通压暗（damp_freq），避免"数字感的金属尾"。
    混响只加在 wet 路径上，dry 原样通过 —— 湿声是**加法**，不会动原始动态。
    """
    n_ch = x.shape[1]
    if state is None:
        state = ReverbState(n_ch)
    _ensure_reverb_state(state, fs, n_ch)

    comb_delays, comb_gains, allpass_delays, allpass_gains = _reverb_lines(fs)
    n_comb = len(comb_delays)
    wet_gain = float(10 ** (wet_db / 20.0))
    # 高频阻尼：一阶低通系数
    damp = float(np.exp(-2 * np.pi * damp_freq / fs))

    out = np.empty_like(x)
    for c in range(n_ch):
        sig = x[:, c].astype(np.float64)
        lines = state.buffers[c]
        ptr = state.ptr[c]
        lowpass_state = state.lowpass[c]
        for i in range(x.shape[0]):
            s = float(sig[i])
            # 梳状滤波
            comb_out = 0.0
            for j in range(n_comb):
                buf = lines[j]
                p = ptr[j]
                delayed = buf[p]
                buf[p] = s + comb_gains[j] * delayed
                ptr[j] = (p + 1) % buf.shape[0]
                comb_out += delayed
            # 全通滤波
            ap = comb_out * (1.0 / n_comb)
            for j in range(n_comb, n_comb + len(allpass_delays)):
                buf = lines[j]
                p = ptr[j]
                delayed = buf[p]
                g = allpass_gains[j - n_comb]
                buf[p] = ap + g * delayed
                ptr[j] = (p + 1) % buf.shape[0]
                ap = delayed - g * ap
            # 高频阻尼
            lowpass_state += damp * (ap - lowpass_state)
            out[i, c] = sig[i] + wet_gain * lowpass_state
        state.lowpass[c] = lowpass_state

    return out.astype(np.float32)


def stereo_width(x: np.ndarray, width: float = 0.15) -> np.ndarray:
    """Mid/Side 立体声宽度：width>0 加宽、<0 收窄，0 不变，1 约等于满 Side。

    只放大/衰减 Side（L-R）分量，Mid 不动，保 L/R 相干与单声道兼容。
    单声道输入（1ch）原样返回。幅度用 tanh 软限幅防止 Side 放大后超 0dBFS。
    """
    if x.shape[1] < 2 or abs(width) < 1e-6:
        return x
    mid = (x[:, 0] + x[:, 1]) * 0.5
    side = (x[:, 0] - x[:, 1]) * 0.5
    g = float(10 ** (width * 6.0 / 20.0))   # width 1 → +6dB Side（温和）
    side = side * g
    side = np.tanh(side)                     # 软限幅防溢出
    L = mid + side
    R = mid - side
    return np.stack([L, R], axis=1).astype(np.float32)


# --------------------------------------------------------------------------
# 动态 EQ（STFT 域时变增益）
# --------------------------------------------------------------------------

def dynamic_eq(x: np.ndarray, fs: float, f_lo: float, f_hi: float,
                threshold_db: float = -24.0, max_reduce_db: float = -5.0,
                nperseg: int = 1024, hop: int = 256) -> np.ndarray:
    """对 f_lo–f_hi 内的窄带做包络驱动衰减（de-harsh / de-ess）。

    用 STFT 域增益而非时变 biquad：系数时变会导致不稳定与相位抖动。
    """
    if max_reduce_db >= 0:
        return x
    n_ch = x.shape[1]
    mid = x.mean(axis=1).astype(np.float64)
    f, _, Z = _stft(mid, nperseg=nperseg, hop=hop)
    band = (f >= f_lo) & (f <= f_hi)
    if not band.any():
        return x

    band_mag = np.abs(Z[band]).mean(axis=0)          # 时间序列：频段能量
    ref = np.percentile(band_mag, 95) + EPS
    env_db = 20 * np.log10(band_mag / ref + EPS)      # 相对该频段的"最响"水平
    # 软膝：超过阈值部分按比例下压，最多 max_reduce_db
    excess = np.clip((env_db - threshold_db) / 12.0, 0, 1)
    reduce = max_reduce_db * excess                   # 负数 dB
    g_time = 10 ** (reduce / 20.0)
    # 时间方向平滑，避免抽吸
    g_time = ss.lfilter([0.25], [1, -0.75], g_time)
    g_time = np.clip(g_time, 10 ** (max_reduce_db / 20.0), 1.0)

    out = np.empty_like(x)
    for c in range(n_ch):
        _, _, Zc = _stft(x[:, c].astype(np.float64), nperseg=nperseg, hop=hop)
        if Zc.shape[1] != g_time.size:
            out[:, c] = x[:, c]
            continue
        G = np.ones_like(Zc)
        G[band, :] = g_time[None, :]
        out[:, c] = _istft(Zc * G, nperseg, hop, x.shape[0]).astype(np.float32)
    return out


# --------------------------------------------------------------------------
# 静音（不裁切）
# --------------------------------------------------------------------------

def mute_regions(x: np.ndarray, fs: float, regions: Iterable[Tuple[float, float]],
                 fade_ms: float = 8.0, target_db: float = -120.0) -> np.ndarray:
    """把指定时间段（秒）压到 target_db（默认 -120dB ≈ 归零），带淡入淡出避免咔哒。

    **长度不变** —— 这是硬契约：去掉内容不等于剪掉时间轴。
    target_db 用来做"压住但留一点"（如只把讲话压到 -30dB 留现场感）。
    """
    out = x.copy()
    n = x.shape[0]
    fade = max(int(fade_ms * fs / 1000), 1)
    g = float(10 ** (max(target_db, -120.0) / 20.0))
    for a, b in regions:
        i0 = max(int(a * fs), 0)
        i1 = min(int(b * fs), n)
        if i1 <= i0:
            continue
        out[i0:i1] *= g
        fa = min(fade, i0)  # 前淡入：进入该段前把增益从 1 滑到 g
        if fa > 0:
            ramp = np.linspace(1, g, fa, dtype=np.float32)[:, None]
            out[i0 - fa:i0] *= ramp
        fb = min(fade, n - i1)
        if fb > 0:
            ramp = np.linspace(g, 1, fb, dtype=np.float32)[:, None]
            out[i1:i1 + fb] *= ramp
    return out


def fade_edges(x: np.ndarray, fs: float, ms: float = 5.0) -> np.ndarray:
    n = max(int(ms * fs / 1000), 1)
    if x.shape[0] < 2 * n:
        return x
    x[:n] *= np.linspace(0, 1, n, dtype=np.float32)[:, None]
    x[-n:] *= np.linspace(1, 0, n, dtype=np.float32)[:, None]
    return x


# --------------------------------------------------------------------------
# 响度（BS.1770-4 估算）
# --------------------------------------------------------------------------

def _k_weight(x: np.ndarray, fs: float) -> np.ndarray:
    """K-weighting：+4dB@1.5k 高架 + 38Hz 高通（BS.1770 RLB 级近似，误差 <0.3LU）。"""
    shelf = _biquad("highshelf", fs, 1500.0, 4.0, 0.7071)
    hp_sos = ss.butter(2, 38.0, btype="highpass", fs=fs, output="sos")
    sos = np.vstack([shelf, hp_sos])
    return ss.sosfilt(sos, x, axis=0)


def lufs_integrated(x: np.ndarray, fs: float) -> float:
    """积分响度 LUFS（BS.1770-4 门限：绝对 -70、相对 -10 LU）。"""
    if x.shape[0] == 0:
        return -70.0
    y = _k_weight(x.astype(np.float64), fs)
    block = int(0.4 * fs)
    step = max(block // 4, 1)
    if y.shape[0] < block:
        return -70.0
    ms = []
    for i in range(0, y.shape[0] - block + 1, step):
        seg = y[i:i + block]
        ms.append(np.mean(seg ** 2, axis=0))
    ms = np.array(ms)                                   # (n_blocks, ch)
    power = ms.mean(axis=1)                             # 立体声：各声道等权
    lufs = -0.691 + 10 * np.log10(power + EPS)
    keep = lufs > -70.0
    if not keep.any():
        return -70.0
    rel = -0.691 + 10 * np.log10(power[keep].mean() + EPS) - 10.0
    keep2 = lufs > max(rel, -70.0)
    if not keep2.any():
        keep2 = keep
    return float(-0.691 + 10 * np.log10(power[keep2].mean() + EPS))


def true_peak_dbfs(x: np.ndarray, fs: float, oversample: int = 4) -> float:
    """True Peak 估计（4× 过采样，接近 BS.1770 附录）。"""
    if x.shape[0] == 0:
        return -120.0
    peak = 0.0
    for c in range(x.shape[1]):
        up = ss.resample_poly(x[:, c].astype(np.float64), oversample, 1)
        peak = max(peak, float(np.max(np.abs(up))))
    return 20 * np.log10(peak + EPS)


def gain_to(x: np.ndarray, delta_db: float) -> np.ndarray:
    return (x * (10 ** (delta_db / 20.0))).astype(np.float32)


# --------------------------------------------------------------------------
# VAD / 结构分析
# --------------------------------------------------------------------------

def frame_rms_db(x: np.ndarray, fs: float, frame_sec: float = 0.1) -> np.ndarray:
    mid = x.mean(axis=1) if x.ndim > 1 else x
    n = max(int(frame_sec * fs), 1)
    frames = len(mid) // n
    if frames == 0:
        return np.array([-120.0])
    r = mid[:frames * n].reshape(frames, n)
    rms = np.sqrt(np.mean(r.astype(np.float64) ** 2, axis=1))
    return 20 * np.log10(rms + EPS)


def find_performance_start(x: np.ndarray, fs: float, search_sec: float = 180.0,
                           hold_sec: float = 3.0, rel_db: float = -8.0) -> float:
    """找"正式演奏"起点：首个持续 ≥hold_sec 且电平接近演出水平的时刻。

    返回秒；若开场即演奏则返回 0。
    """
    rms = frame_rms_db(x, fs, 0.1)
    if rms.size == 0:
        return 0.0
    # 参考电平：取较响的 40% 帧的中位数，代表"演出水平"
    ref = float(np.median(rms[rms > np.percentile(rms, 60)])) if np.any(rms > np.percentile(rms, 60)) else float(np.median(rms))
    thresh = ref + rel_db
    limit = min(int(search_sec / 0.1), rms.size)
    hold = max(int(hold_sec / 0.1), 3)
    run = 0
    for i in range(limit):
        if rms[i] > thresh:
            run += 1
            if run >= hold:
                return max((i - hold + 1) * 0.1, 0.0)
        else:
            run = 0
    return 0.0


def find_quiet_tail(x: np.ndarray, fs: float, rel_db: float = -20.0,
                    hold_sec: float = 1.5) -> float | None:
    """找结尾"安静下来"的起点（掌声/淡出/停止）。返回秒或 None。"""
    rms = frame_rms_db(x, fs, 0.1)
    if rms.size < 10:
        return None
    ref = float(np.median(rms[rms > np.percentile(rms, 60)]))
    thresh = ref + rel_db
    hold = max(int(hold_sec / 0.1), 3)
    run = 0
    for i in range(rms.size - 1, -1, -1):
        if rms[i] < thresh:
            run += 1
            if run >= hold:
                return (i + run) * 0.1
        else:
            run = 0
    return None


# --------------------------------------------------------------------------
# 分析辅助
# --------------------------------------------------------------------------

def long_term_psd(mid: np.ndarray, fs: float, nperseg: int = 8192) -> Tuple[np.ndarray, np.ndarray]:
    nperseg = min(nperseg, max(len(mid) // 2, 256))
    f, P = ss.welch(mid.astype(np.float64), fs, nperseg=nperseg,
                    noverlap=nperseg // 2, average="median")
    return f, P


def band_level_db(f: np.ndarray, P: np.ndarray, lo: float, hi: float) -> float:
    m = (f >= lo) & (f < hi)
    if not m.any():
        return -np.inf
    return float(10 * np.log10(np.mean(P[m]) + EPS))


def third_octave_bands(f_lo: float = 20.0, f_hi: float = 20000.0) -> List[Tuple[float, float]]:
    centers = []
    c = 25.0
    while c <= f_hi:
        if c >= f_lo:
            centers.append(c)
        c *= 2 ** (1 / 3)
    out = []
    for c in centers:
        out.append((c / 2 ** (1 / 6), c * 2 ** (1 / 6)))
    return out


NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def hz_to_note(freq: float) -> Tuple[str, int, float]:
    """频率 → (音名, 八度, 偏离音分的绝对值)。用于判定"窄峰是不是乐器基频"。"""
    if freq <= 0:
        return ("-", 0, 999.0)
    midi = 69 + 12 * np.log2(freq / 440.0)
    nearest = int(round(midi))
    cents = abs((midi - nearest) * 100)
    name = NOTE_NAMES[nearest % 12]
    octave = nearest // 12 - 1
    return (f"{name}{octave}", octave, cents)


def is_musical_peak(freq: float, tol_cents: float = 40.0) -> bool:
    """窄峰是否落在十二平均律音高上（40 音分内）→ 视为乐器基频/泛音。

    实测样例中 87Hz(E2)/195Hz(G3)/247Hz(B3) 全是音阶频率，
    若按"房间驻波"陷波会直接挖掉音乐，必须排除。
    """
    _, _, cents = hz_to_note(freq)
    return cents <= tol_cents


# --------------------------------------------------------------------------
# 段落动态均衡（时变 EQ）：跟着歌曲走势走，秒级粒度
# --------------------------------------------------------------------------
# 为什么不用"分频 + 增益"或"逐段换滤波器"：
#   * 分频重组会引入分频器相位旋转，峰值可能被抬升，还得管滤波器状态跨块延续；
#   * 逐段重置 biquad 状态会在段边界产生瞬态，靠 40ms 交叉淡化也只能遮掩。
# STFT 域只改幅度、不动相位，天然无瞬态；块与块之间用反射填充保证连续，
# 与已有的谱门限降噪共用同一套做法，稳定可预期。

# 4 个带，覆盖"低频轰鸣 / 浑浊 / 主体清晰度 / 空气与嘶声"
TONE_BAND_CENTERS = (60.0, 230.0, 1200.0, 7000.0)


def time_varying_tone(x: np.ndarray, fs: int, gains_db: np.ndarray,
                      centers=TONE_BAND_CENTERS,
                      nperseg: int = 2048, hop: int = 512) -> np.ndarray:
    """按样本级的 4 带增益曲线做时变均衡。

    gains_db : (n_samples, 4) 的目标带增益（dB），已由调用方做好斜坡平滑。
    频率轴用对数插值把这 4 个带的增益铺满整个频谱，得到每帧一条平滑的 EQ 曲线。
    """
    n = x.shape[0]
    if n == 0 or gains_db.shape[1] != len(centers):
        return x
    nperseg = min(nperseg, 1 << int(np.floor(np.log2(max(n, 64)))))
    hop = max(nperseg // 4, 64)

    pad = min(int(0.3 * fs), n)
    if pad > 0:
        head = x[1:pad + 1][::-1] if n > pad else np.repeat(x[:1], pad, axis=0)
        tail = x[-pad - 1:-1][::-1] if n > pad else np.repeat(x[-1:], pad, axis=0)
        padded = np.concatenate([head, x, tail], axis=0)
    else:
        padded = x

    f, _t, Z = _stft(padded[:, 0].astype(np.float64), nperseg, hop)
    f = f * fs          # _stft 返回的是归一化频率（0–0.5），换算成 Hz
    nframes = Z.shape[1]

    # 帧中心对应的样本位置（相对原始块）
    idx = (np.arange(nframes) * hop + nperseg // 2 - pad).clip(0, n - 1)
    g = gains_db[idx]                       # (nframes, 4) dB

    # 4 个带中心 → 全部频点的插值权重（只算一次）
    logf = np.log2(np.maximum(f, 1.0))
    lc = np.log2(np.array(centers, dtype=np.float64))
    W = np.zeros((f.size, len(centers)))
    for i, lf_ in enumerate(logf):
        if lf_ <= lc[0]:
            W[i, 0] = 1.0
        elif lf_ >= lc[-1]:
            W[i, -1] = 1.0
        else:
            j = int(np.searchsorted(lc, lf_) - 1)
            w = (lf_ - lc[j]) / (lc[j + 1] - lc[j])
            W[i, j] = 1.0 - w
            W[i, j + 1] = w

    G = 10.0 ** ((g @ W.T) / 20.0)          # (nframes, bins) 线性增益
    out = np.empty_like(x)
    for c in range(x.shape[1]):
        _fc, _tc, Zc = _stft(padded[:, c].astype(np.float64), nperseg, hop)
        y = _istft(Zc * G.T, nperseg, hop, padded.shape[0])
        out[:, c] = (y[pad:pad + n] if pad else y[:n]).astype(np.float32)
    return out


def tone_curve_db(freqs: np.ndarray, gains_db, centers=TONE_BAND_CENTERS) -> np.ndarray:
    """把 4 带增益换算成整条频谱响应（报告画曲线包络用）。"""
    logf = np.log2(np.maximum(np.asarray(freqs, dtype=np.float64), 1.0))
    lc = np.log2(np.array(centers, dtype=np.float64))
    g = np.asarray(gains_db, dtype=np.float64)
    idx = np.searchsorted(lc, logf) - 1
    idx = np.clip(idx, 0, len(lc) - 2)
    w = np.clip((logf - lc[idx]) / (lc[idx + 1] - lc[idx]), 0.0, 1.0)
    return g[idx] * (1 - w) + g[idx + 1] * w


def level_sections(raw_path: str, fs: float, channels: int,
                   max_boost_db: float = 4.0, max_cut_db: float = 4.0,
                   window_sec: float = 4.0, smooth_sec: float = 10.0,
                   gate_db: float = -48.0) -> dict:
    """全曲段落电平均衡（慢速增益骑行，消除前小后大 / 段落忽大忽小）。

    按 window_sec 滑窗估单声道 RMS，向活跃段中位数拉齐并限制在
    [−max_cut_db, +max_boost_db]，再用长 Hann 核平滑后线性插值回样本；
    低于 gate_db 的静音段增益恒为 0dB，不抬底噪。等长、等速、原地写回 f32 裸流。
    """
    x = np.fromfile(raw_path, dtype="<f4").reshape(-1, channels).astype(np.float32)
    n = x.shape[0]
    if n < int(0.5 * fs):
        return {"applied": False, "reason": "too_short"}
    win = max(1, int(round(window_sec * fs)))
    hop = max(1, win // 4)
    nwin = max(1, (n - win) // hop + 1)
    mono = x.mean(axis=1).astype(np.float64)
    cs = np.concatenate([[0.0], np.cumsum(mono * mono)])
    starts = np.arange(nwin, dtype=np.int64) * hop
    ends = np.minimum(starts + win, n)
    lv = 10.0 * np.log10((cs[ends] - cs[starts]) / np.maximum(ends - starts, 1) + 1e-14)
    active = lv > gate_db
    if active.sum() < 3:
        return {"applied": False, "reason": "no_active_audio"}
    target = float(np.median(lv[active]))
    g = np.clip(target - lv, -max_cut_db, max_boost_db)
    g[~active] = 0.0
    half = max(1, int(round(smooth_sec / hop)))
    k = np.hanning(2 * half + 1)
    g = np.convolve(np.pad(g, (half, half), mode="edge"), k, mode="valid") / k.sum()
    pos = np.minimum(starts + win * 0.5, n - 1).astype(np.float64)
    curve = np.interp(np.arange(n, dtype=np.float64), pos, g).astype(np.float32)
    spread_before = float(np.percentile(lv[active], 90) - np.percentile(lv[active], 10))
    lv_after = lv + g
    spread_after = float(np.percentile(lv_after[active], 90) - np.percentile(lv_after[active], 10))
    x *= (10.0 ** (curve / 20.0))[:, None]
    x.astype("<f4").tofile(raw_path)
    return {"applied": True, "target_db": round(target, 2),
            "max_boost_db": max_boost_db, "max_cut_db": max_cut_db,
            "gain_range_db": [round(float(curve.min()), 2), round(float(curve.max()), 2)],
            "active_spread_p90_p10_before_db": round(spread_before, 2),
            "active_spread_p90_p10_after_db": round(spread_after, 2)}
