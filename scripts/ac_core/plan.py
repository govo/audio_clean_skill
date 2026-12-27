"""处理方案生成：把 Diagnosis 翻译成可执行的处理链，并给出每步的理由。

设计原则（来自 references/mixing-playbook.md）
--------------------------------------------
1. 减法优先：能用衰减解决的不做提升。
2. 窄 Q 修问题，宽 Q 做平衡。
3. 噪声大时不提亮高频（提亮 = 放大嘶声）。
4. 总增益受限：boost 累计 ≤ +6dB，cut 累计 ≤ -9dB（高切不算），避免"EQ 味"。
5. 每条决策必须留 rationale，报告里逐条列出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal as ss

from . import dsp
from .analyze import Diagnosis
from .dsp import EQNode
from .stems_analysis import INSTRUMENT_STEMS

# 人声轨单独压缩档位：threshold 参考现场分轨 vocals 的 RMS（-24 ~ -28 dBFS）
# makeup 补偿压缩损失并顺带抬起人声整体响度；与 --vocal-boost 叠加使用。
VOCAL_COMP_PRESETS: Dict[str, Optional[dict]] = {
    "off": None,
    "light": dict(threshold_db=-22.0, ratio=2.0, attack_ms=15.0,
                  release_ms=150.0, knee_db=6.0, makeup_db=2.5),
    "medium": dict(threshold_db=-26.0, ratio=3.0, attack_ms=10.0,
                   release_ms=120.0, knee_db=6.0, makeup_db=4.5),
    "strong": dict(threshold_db=-28.0, ratio=4.0, attack_ms=8.0,
                   release_ms=100.0, knee_db=6.0, makeup_db=6.0),
}

# 全曲段落电平均衡档位：按滑窗活跃电平做慢速增益骑行，消除前小后大 / 段落忽大忽小。
SECTION_LEVEL_PRESETS: Dict[str, Optional[dict]] = {
    "off": None,
    "gentle": dict(max_boost_db=2.5, max_cut_db=2.5, window_sec=4.0, smooth_sec=12.0),
    "medium": dict(max_boost_db=4.0, max_cut_db=4.0, window_sec=4.0, smooth_sec=10.0),
    "strong": dict(max_boost_db=6.0, max_cut_db=6.0, window_sec=4.0, smooth_sec=8.0),
}

# 人声音高修正档位（仅用户明确要求时启用）：只改 vocals 轨的基频曲线，保留共振峰/音色。
# strength = 修正掉音准偏差的比例；smooth_ms = 修正量平滑窗（越大越保留自然颤音/滑音）；
# hysteresis = 判定换音前的滞回（防在半个半音边界来回跳）。
VOCAL_PITCH_PRESETS: Dict[str, Optional[dict]] = {
    "off": None,
    "gentle": dict(strength=0.55, smooth_ms=90.0, note_smooth_ms=45.0, hysteresis=0.18),
    "medium": dict(strength=0.85, smooth_ms=35.0, note_smooth_ms=35.0, hysteresis=0.12),
    "strong": dict(strength=1.00, smooth_ms=10.0, note_smooth_ms=20.0, hysteresis=0.06),
}

# 人声轨自动电平均衡档位：按乐句电平做慢速增益骑行，只补/压整句电平差，
# 与 vocal_comp（音节级压缩）叠加使用。target_db 参考 vocals 轨经 gain_db 后的
# 句级电平（本工程实测活跃中位约 -21 dBFS）；静音低于 gate_db 时增益回 0dB。
VOCAL_LEVEL_PRESETS: Dict[str, Optional[dict]] = {
    "off": None,
    "gentle": dict(target_db=-21.0, max_boost_db=6.0, max_cut_db=2.0,
                   gate_db=-46.0, attack_ms=150.0, release_ms=700.0, smooth_ms=50.0),
    "medium": dict(target_db=-19.5, max_boost_db=12.0, max_cut_db=3.0,
                   gate_db=-46.0, attack_ms=120.0, release_ms=600.0, smooth_ms=40.0),
    "strong": dict(target_db=-18.5, max_boost_db=15.0, max_cut_db=3.5,
                   gate_db=-48.0, attack_ms=100.0, release_ms=500.0, smooth_ms=35.0),
}


@dataclass
class StemPlan:
    name: str
    eq: List[EQNode] = field(default_factory=list)
    denoise: float = 0.0
    hpf: float = 0.0
    gain_db: float = 0.0
    dynamic: List[Tuple[float, float, float, float]] = field(default_factory=list)
    hum_notches: List[Tuple[float, float]] = field(default_factory=list)  # 本轨独立的工频陷波
    rationale: List[str] = field(default_factory=list)
    issues: List[dict] = field(default_factory=list)   # 本轨实测问题（来自逐轨分析）
    evidence: List[str] = field(default_factory=list)  # 每条决策的数字依据

    def as_dict(self) -> dict:
        return {
            "eq": [n.as_dict() for n in self.eq],
            "denoise": round(self.denoise, 3),
            "hpf_hz": round(self.hpf, 1),
            "gain_db": round(self.gain_db, 2),
            "hum_notches": [{"freq_hz": round(f, 1), "depth_db": round(d, 1)}
                            for f, d in self.hum_notches],
            "issues": self.issues,
            "rationale": self.rationale,
        }


@dataclass
class ProcessPlan:
    eq: List[EQNode] = field(default_factory=list)
    dynamic: List[Tuple[float, float, float, float]] = field(default_factory=list)
    denoise: float = 0.0
    denoise_floor: float = 0.15
    hum_notches: List[Tuple[float, float]] = field(default_factory=list)  # (freq, depth_db)
    resonance_notches: List[Tuple[float, float, float]] = field(default_factory=list)  # (freq, q, depth)
    highpass: float = 0.0
    # 真·静音段：这段**既没有音乐也没有别的内容**（纯讲话/调试台面噪声），
    # 压掉不会损失任何东西。仍保留样本数，只把幅度归零。
    mute_regions: List[Tuple[float, float]] = field(default_factory=list)
    # 讲话段：这段有非演唱内容，但**底下有音乐/氛围**。只压 vocals 轨，
    # 其余轨原样保留 —— 这就是"去掉人声但不裁掉音乐"。
    voice_regions: List[Tuple[float, float]] = field(default_factory=list)
    voice_gate_db: float = -80.0
    target_lufs: float = -16.0
    gain_db: float = 0.0
    true_peak_limit: float = -1.5
    # 下扩展器：收紧尾音/压低底噪串音（时域动态处理，与谱门限降噪互补）
    expander_enable: bool = False
    expander_threshold_db: float = -42.0
    expander_ratio: float = 2.0
    expander_floor_db: float = -12.0
    # ---- 混音阶段的空间处理（**不属于母带**）----
    # 混响与立体声宽度是"把各轨拢成一首歌"的动作，属于混音；母带只做压缩/响度/真峰值。
    # 渲染链里的位置：所有清理与静音**之后**、母带之前。
    mix_space_enable: bool = False
    mix_reverb_wet_db: float = -24.0    # 混音 glue 混响湿声量（-24dB ≈ 4%，几乎听不出）
    mix_width: float = 0.12             # 混音立体声宽度（0 不变，>0 加宽）
    mix_strength: str = "light"         # light | medium | off
    # ---- 母带阶段（mastering）：母线压缩 + 响度定标 + 真峰值限幅，落在最终交付文件上 ----
    master_enable: bool = False
    master_comp: str = "light"          # off | light | medium（母线压缩档位）
    master_strength: str = "light"      # light | medium | off
    # True = 不提响度，目标响度以**清理后的实测值**为准（master off / 存档）。
    # 绝不能用清理前的原始响度当目标：降噪、EQ 削减、去混响、压人声都会改变能量。
    keep_source_loudness: bool = False
    # 仅对人声轨单独加的混响（湿声 dB，0 表示不加）；与母线 glue 分开
    vocal_reverb_wet_db: float = 0.0
    # 仅对人声轨单独施加的压缩（off/light/medium/strong 的具体参数，None = 不做）
    vocal_comp: Optional[dict] = None
    # 仅对人声轨施加的乐句级电平均衡（off/gentle/medium/strong 的具体参数，None = 不做）
    vocal_level: Optional[dict] = None
    # 仅对人声轨施加的音高修正（WORLD 声码器；None = 不做，只有用户明确要求才启用）
    pitch_correct: Optional[dict] = None
    # 全曲段落电平均衡（消除前小后大；None = 不做）
    section_level: Optional[dict] = None
    # 仅对人声轨施加的分段/字句级增益：[{start_sec, end_sec, gain_db, fade_ms}]
    vocal_region_boosts: List[dict] = field(default_factory=list)
    stems: Dict[str, StemPlan] = field(default_factory=dict)
    rationale: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    # 用户听感驱动的开关
    mono_bass_below: float = 0.0     # >0 时对该频率以下做单声道化
    dereverb: bool = False
    dereverb_amount: float = 0.35    # 去混响强度（0–0.6）；只作用于 300Hz 以上，保护低频主体
    force_stems: bool = False
    feedback: dict = field(default_factory=dict)
    # 录制背景（用户提供的素材来源信息）：指导决策并写进报告留痕
    context: dict = field(default_factory=dict)
    # 段落动态均衡（时变 EQ）：(start, end, [4 带增益 dB])，按歌曲走势变化
    dynamic_tone: List[Tuple[float, float, List[float]]] = field(default_factory=list)
    tone_strength: str = "auto"
    # 交付前自然度自检不通过时，已自动收敛到保真档
    fidelity_fallback: bool = False

    def ensure_tone_fidelity(self) -> None:
        """限制宽频 EQ 的总倾斜，防止把远/闷的录音硬改成亮/薄（听感像变了音高）。"""
        import numpy as np
        from . import dsp

        freqs = np.array([80, 110, 150, 200, 280, 450, 800, 1300, 2000, 3200, 5000, 7000], dtype=float)
        resp = dsp.eq_response_db(self.eq, 44100.0, freqs)
        lo = float(np.median(resp[(freqs >= 100) & (freqs <= 300)]))
        hi = float(np.median(resp[(freqs >= 1500) & (freqs <= 7000)]))
        tilt = hi - lo
        # 窄带陷波（q>=4）与高通是治病的，不参与音色倾斜收敛
        broad = [n for n in self.eq if n.kind not in ("highpass", "lowpass", "notch") and n.q < 4]
        if lo >= -2.5 and hi <= 2.0 and tilt <= 3.0:
            return
        k_lo = min(1.0, abs(-2.5) / max(abs(lo), 1e-6)) if lo < -2.5 else 1.0
        k_hi = min(1.0, 2.0 / max(hi, 1e-6)) if hi > 2.0 else 1.0
        k_tilt = min(1.0, 3.0 / max(tilt, 1e-6)) if tilt > 3.0 else 1.0
        k = min(k_lo, k_hi, k_tilt)
        for n in broad:
            n.gain_db = round(n.gain_db * k, 2)
        resp2 = dsp.eq_response_db(self.eq, 44100.0, freqs)
        lo2 = float(np.median(resp2[(freqs >= 100) & (freqs <= 300)]))
        hi2 = float(np.median(resp2[(freqs >= 1500) & (freqs <= 7000)]))
        self.rationale.append(
            f"音色保真护栏：静态 EQ 在 100–300Hz {lo:+.1f}dB / 1.5–7kHz {hi:+.1f}dB"
            f"（倾斜 {tilt:+.1f}dB）过激，等比收敛至 {lo2:+.1f}dB / {hi2:+.1f}dB，"
            "避免把原始音色改得发薄发尖")
        if self.dynamic_tone:
            max_db = max(abs(v) for _a, _b, g in self.dynamic_tone for v in g)
            if max_db > 1.0:
                s = 1.0 / max_db
                self.dynamic_tone = [(a, b, [round(v * s, 2) for v in g])
                                     for a, b, g in self.dynamic_tone]
                self.tone_strength = "gentle"
                self.rationale.append(
                    f"音色保真护栏：段落时变均衡单段 ±{max_db:.1f}dB 收敛至 ±1.0dB，"
                    "保留段落适应但避免整曲音色飘移")

    def apply_fidelity_fallback(self) -> None:
        """自然度自检失败后的保真档：收敛多层叠加的处理，保留用户要的均衡/压缩/响度。"""
        for n in self.eq:
            if n.kind not in ("highpass", "lowpass", "notch") and n.q < 4:
                n.gain_db = round(n.gain_db * 0.25, 2)
        self.dynamic_tone = []
        self.tone_strength = "off"
        self.denoise = round(self.denoise * 0.5, 3)
        self.expander_enable = False
        self.dereverb = False
        self.mix_space_enable = False
        self.master_comp = "light"
        self.master_strength = "light"
        self.fidelity_fallback = True
        self.warnings.append(
            "自然度自检未通过（音色/动态偏离原片过大）→ 已自动切到保真档："
            "收敛宽频 EQ、关闭时变均衡与扩展器、降噪减半、母线压缩改 light")

    def as_dict(self) -> dict:
        return {
            "chain": {
                "highpass_hz": round(self.highpass, 1),
                "denoise_strength": round(self.denoise, 3),
                "denoise_floor": round(self.denoise_floor, 3),
                "hum_notches": [{"freq_hz": round(f, 1), "depth_db": round(d, 1)} for f, d in self.hum_notches],
                "resonance_notches": [{"freq_hz": round(f, 1), "q": round(q, 1), "depth_db": round(d, 1)}
                                      for f, q, d in self.resonance_notches],
                "eq": [n.as_dict() for n in self.eq],
                "dynamic_eq": [{"lo_hz": lo, "hi_hz": hi, "threshold_db": thr, "max_reduce_db": red}
                               for lo, hi, thr, red in self.dynamic],
                "mute_regions": [{"start_sec": round(a, 2), "end_sec": round(b, 2)}
                                 for a, b in self.mute_regions],
                "voice_regions": [{"start_sec": round(a, 2), "end_sec": round(b, 2)}
                                  for a, b in self.voice_regions],
                "voice_gate_db": round(self.voice_gate_db, 1),
            },
            "loudness_target": {
                "target_lufs": self.target_lufs,
                "applied_gain_db": round(self.gain_db, 2),
                "true_peak_limit_dbtp": self.true_peak_limit,
                "keep_source_loudness": self.keep_source_loudness,
            },
            "spatial": {
                "mono_bass_below_hz": round(self.mono_bass_below, 1),
                "dereverb": self.dereverb,
                "dereverb_amount": round(self.dereverb_amount, 2),
                "dereverb_band_hz": 300.0,
            },
            "expander": {
                "enabled": self.expander_enable,
                "threshold_db": round(self.expander_threshold_db, 1),
                "ratio": round(self.expander_ratio, 2),
                "floor_db": round(self.expander_floor_db, 1),
            },
            "mix_space": {
                "enabled": self.mix_space_enable,
                "reverb_wet_db": round(self.mix_reverb_wet_db, 1),
                "stereo_width": round(self.mix_width, 2),
                "strength": self.mix_strength,
                "vocal_reverb_wet_db": round(self.vocal_reverb_wet_db, 1),
            },
            "vocal_comp": self.vocal_comp,
            "vocal_level": self.vocal_level,
            "vocal_pitch": self.pitch_correct,
            "section_level": self.section_level,
            "vocal_region_boosts": self.vocal_region_boosts,
            "master": {
                "enabled": self.master_enable,
                "comp": self.master_comp,
                "strength": self.master_strength,
                "true_peak_limit_dbtp": self.true_peak_limit,
                "note": "母带只做母线压缩 + 响度定标 + 真峰值限幅，落在最终交付文件上",
            },
            "dynamic_tone": {
                "strength": self.tone_strength,
                "band_centers_hz": [60.0, 230.0, 1200.0, 7000.0],
                "sections": [{"start_sec": round(a, 2), "end_sec": round(b, 2),
                              "gain_db": [round(v, 2) for v in g]}
                             for a, b, g in self.dynamic_tone],
            },
            "feedback": self.feedback,
            "context": self.context,
            "stems": {k: v.as_dict() for k, v in self.stems.items()},
            "rationale": self.rationale,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------

# 判定阈值：相对"全曲该组轨的 80 分位"
MUSIC_PRESENT_DB = -20.0   # （保留：相对判据，用于说明"音乐是否已经响起来"）
# 但"能不能整段归零"必须用**绝对**判据：音乐轻到 -40dB 也还是音乐，
# 拿相对 -20dB 当门槛会把轻声前奏整段抹掉——那正是用户禁止的"为了去人声裁掉音乐"。
MUSIC_PRESENT_ABS_DB = -65.0
AMBIENT_PRESENT_DB = -30.0
AMBIENT_PRESENT_ABS_DB = -60.0
# 这段到底有没有人在说话：轻声讲话比正常演唱低 20~30dB 是常态，
# 所以不能拿"演唱电平"当门槛；用「相对演唱 -40dB 以内」+「绝对电平还听得见」双条件。
VOICE_PRESENT_REL_DB = -40.0
VOICE_PRESENT_ABS_DB = -62.0


def region_content(stem_profiles: Optional[Dict[str, object]],
                   start: float, end: float, fps: float = 10.0,
                   trim_sec: float = 0.8
                   ) -> Optional[Dict[str, float]]:
    """这段区间里各组分"有多响"，返回 {"music","ambient","voice","ambient_abs"}。

    music 只看乐器轨（drums/bass/guitar/piano，不含 vocals）：讲话再响、掌声再响都不算音乐。
    这正是需求 2 的判据——"开头有伴奏但有人在说话"必须认成「有音乐，只去人声」，
    而不是「非演奏段，整段静音」。前三个是相对全曲的 dB，ambient_abs 是绝对 dBFS。

    乐器/环境按 `trim_sec` 去掉首尾再评估：music_span 的终点是"回溯 1.5s"给的，
    尾段开头其实还压着音乐的余音，不 trim 会一直判成"音乐还在"，理由就写错了。
    人声反过来要用全段——讲话常常就在第一秒。
    """
    if not stem_profiles:
        return None

    a = max(int(start * fps), 0)
    b = int(np.ceil(end * fps))
    ta = a + max(int(trim_sec * fps), 0)
    tb = b - max(int(trim_sec * fps), 0)
    if tb - ta < max(int(1.0 * fps), 3):     # 区间太短就别再 trim 了
        ta, tb = a, b

    def _stack(names) -> Optional[np.ndarray]:
        parts = []
        for n in names:
            pr = stem_profiles.get(n)
            if pr is None or getattr(pr, "near_silent", False):
                continue
            env = np.asarray(getattr(pr, "env", []) or [], dtype=np.float64)
            if env.size:
                parts.append(env)
        if not parts:
            return None
        m = min(len(x) for x in parts)
        acc = np.zeros(m, dtype=np.float64)
        for x in parts:
            acc += 10 ** (x[:m] / 10.0)
        return 10 * np.log10(acc + 1e-20)

    def _rel(stack: Optional[np.ndarray], lo: int, hi: int) -> Tuple[Optional[float], Optional[float]]:
        if stack is None or lo >= stack.size:
            return None, None
        seg = stack[lo:min(hi, stack.size)]
        if seg.size == 0:
            return None, None
        return (float(np.percentile(seg, 70)) - float(np.percentile(stack, 80)),
                float(np.percentile(seg, 70)))

    music_rel, music_abs = _rel(_stack(INSTRUMENT_STEMS), ta, tb)
    amb_rel, amb_abs = _rel(_stack(("other",)), ta, tb)
    voice_rel, voice_abs = _rel(_stack(("vocals",)), a, b)
    return {"music": music_rel if music_rel is not None else -120.0,
            "music_abs": music_abs if music_abs is not None else -120.0,
            "ambient": amb_rel if amb_rel is not None else -120.0,
            "ambient_abs": amb_abs if amb_abs is not None else -120.0,
            "voice": voice_rel if voice_rel is not None else -120.0,
            "voice_abs": voice_abs if voice_abs is not None else -120.0}
    return {"music": music_rel if music_rel is not None else -120.0,
            "ambient": amb_rel if amb_rel is not None else -120.0,
            "ambient_abs": amb_abs if amb_abs is not None else -120.0,
            "voice": voice_rel if voice_rel is not None else -120.0}


def _gate_or_mute(p: ProcessPlan, d: Diagnosis, stem_profiles, a: float, b: float,
                  why: str) -> str:
    """把一段"非演唱区间"落成动作：优先只压人声，只有确认空白才整段静音。

    顺序刻意从保守到激进：先问"这段到底有人在说吗"，再说"有没有东西会被误伤"。
    返回动作类型（'voice' / 'mute' / 'keep'），供调用方写 rationale。
    """
    c = region_content(stem_profiles, a, b)
    if c is None:
        # 没分轨 → 无法只压人声。绝不整段静音：里面可能正好有伴奏/掌声。
        p.rationale.append(
            f"{a:.2f}–{b:.2f}s {why}；未分轨，无法只去人声 → **本段原样保留**"
            f"（不做整段静音，避免把其中可能的音乐一起切掉）")
        return "keep"
    if c["voice"] < VOICE_PRESENT_REL_DB or c["voice_abs"] < VOICE_PRESENT_ABS_DB:
        # 人声轨在这段本来就不活跃：没有可去的东西，动它只会伤到别的声音。
        p.rationale.append(
            f"{a:.2f}–{b:.2f}s {why}，但人声轨在此段并不活跃"
            f"（{c['voice_abs']:.0f}dBFS / 相对 {c['voice']:+.0f}dB）→ **不做任何处理**")
        return "keep"
    if c["music_abs"] > MUSIC_PRESENT_ABS_DB:
        p.voice_regions.append((a, b))
        p.rationale.append(
            f"{a:.2f}–{b:.2f}s {why}，但乐器轨仍在响（{c['music_abs']:.0f}dBFS"
            f"，相对全曲 {c['music']:+.0f}dB）→ "
            f"**只压人声轨 {p.voice_gate_db:.0f}dB，音乐与其它声部原样保留**，长度不变")
        return "voice"
    if c["ambient_abs"] > AMBIENT_PRESENT_ABS_DB:
        p.voice_regions.append((a, b))
        p.rationale.append(
            f"{a:.2f}–{b:.2f}s {why}，无音乐但有可闻的环境声/掌声"
            f"（{c['ambient_abs']:.0f}dBFS）→ 只压人声轨，保留现场感")
        return "voice"
    p.mute_regions.append((a, b))
    p.rationale.append(
        f"{a:.2f}–{b:.2f}s {why}，且乐器与环境声都低于 "
        f"{MUSIC_PRESENT_ABS_DB:.0f}/{AMBIENT_PRESENT_ABS_DB:.0f}dBFS（没有内容可损失）→ "
        f"**整段归零但保留长度**")
    return "mute"


def build_plan(d: Diagnosis, profile: str = "band-live-video",
               target_lufs: Optional[float] = None,
               denoise_override: Optional[float] = None,
               mute_scope: str = "pre-roll",
               feedback=None,
               context=None,
               stem_profiles: Optional[Dict[str, object]] = None,
               tail_region: Optional[Tuple[float, float]] = None,
               tail_has_speech: bool = False,
               sections=None,
               tone: str = "auto",
               expander: Optional[str] = None,
               master: Optional[str] = None,
               master_comp: Optional[str] = None,
               destination: Optional[str] = None,
               vocal_boost_db: float = 0.0,
               vocal_reverb_wet_db: float = 0.0,
               vocal_comp: str = "off",
               vocal_level: str = "off",
               vocal_level_target_db: Optional[float] = None,
               pitch_correct: Optional[str] = None,
               pitch_key: Optional[str] = None,
               pitch_scale: str = "chromatic",
               section_level: str = "auto",
               vocal_region_boosts: Optional[List[dict]] = None,
               stem_region_boosts: Optional[List[dict]] = None) -> ProcessPlan:
    p = ProcessPlan()
    b = d.band_db
    base_denoise = denoise_override if denoise_override is not None else _denoise_from_snr(d)

    # 存档 / 不提响度：目标以**清理后的实测响度**为准。
    # 这里记下的只是计划值（用清理前的原始响度），真正的目标在渲染完成后
    # 由 audioclean.run_one 按裸流实测重定 —— 降噪、EQ 削减、去混响、压人声
    # 都会改变能量，拿清理前的值当目标必然偏离。
    p.keep_source_loudness = (profile == "archive" or destination == "archive")
    if target_lufs is not None:
        p.target_lufs = target_lufs
        p.keep_source_loudness = False      # 用户显式给了目标 → 不再"保持原响度"
    elif p.keep_source_loudness:
        p.target_lufs = round(d.lufs, 1)
    else:
        p.target_lufs = _default_lufs(profile, destination)

    # ---- 0) 录制背景：先记下素材从哪来，据此微调整条策略基调 ----
    # 背景不改变「客观测量」，但改变「该往哪使劲」：
    #   手机远距离直录 → 降噪要保守（别把本来就没的高频磨掉）、去混响要积极、母带 glue 关掉；
    #   纯内录 → 底噪基本没有，降噪/去混响都退让，专注频段平衡；
    #   现场拾音 → 天然有房间声，去混响只轻做。
    # 用户没提供背景时全部字段留空，引擎按实测兜底，绝不停下追问。
    if context is not None and not getattr(context, "empty", True):
        p.context = context.as_dict()
        _apply_context(p, d, context)

    # ---- 1) 卫兵级修正：高通 / hum / 共振 / 降噪 ----
    p.highpass, hp_reason = _decide_highpass(d)
    if hp_reason:
        p.rationale.append(hp_reason)

    # 用户对"嗡嗡声"的强度诉求（1.0 = 按实测该多深就多深；0.4 ≈ 只要一点点；
    # 0 = 用户明确说"别动嗡嗡声"，此时连工频陷波都关掉）
    # 注意：这里不能用 `x or 1.0` —— 0.0 是合法且重要的值（用户要求"别动嗡嗡声"），
    # 被 or 当成假值吞掉会让 off 档静默失效。
    _hum = getattr(feedback, "hum", 1.0) if feedback is not None else 1.0
    hum_scale = float(1.0 if _hum is None else _hum)
    hum_said = bool(getattr(feedback, "hum_mentioned", False))
    hum_off = hum_scale <= 0.01

    if d.has("HUM"):
        if hum_off:
            p.rationale.append("用户要求关闭嗡嗡声处理（报告面板把这一档关到 0）→ "
                               "**不做工频陷波**，保留原低频质感")
        else:
            hum = _hum_notches(d, hum_scale)
            p.hum_notches = hum
            if hum:
                depth_note = "" if hum_scale >= 0.95 else f"（按用户要求收敛到 {hum_scale:.2f} 倍深度）"
                p.rationale.append(
                    f"检测到 {int(d.hum['detected_base'])}Hz 工频哼声（突出度 "
                    f"{d.hum.get('prominence_%dhz' % int(d.hum['detected_base']), 0):.1f}dB），"
                    f"对 {len(hum)} 个谐波做窄带陷波，Q 取峰宽以保证不误伤乐器{depth_note}")
    else:
        p.rationale.append(
            f"50/60Hz 均无显著突出（{d.hum.get('prominence_50hz', 0):+.1f}/"
            f"{d.hum.get('prominence_60hz', 0):+.1f}dB），**不做工频陷波** —— "
            f"无差别陷波会挖掉贝斯基频")
        if hum_said and not hum_off:
            # 用户听到的"嗡嗡"不是工频，而是低频堆积造成的隆隆感。
            # 这里不硬套陷波，而是按实测找那个隆起，做温和宽 Q 收束。
            r = _rumble_rebalance(d, hum_scale)
            if r is not None:
                fc, g, q, ev = r
                if not any(50 <= n.freq <= 220 and n.gain_db < -1.0 for n in p.eq):
                    p.eq.append(EQNode("peaking", fc, g, q))
                    p.rationale.append(ev)

    for pk in d.noisy_peaks[:3]:
        depth = -min(max(pk["prominence_db"] * 0.6, 2.5), 7.0)
        q = min(max(pk["q"], 4.0), 14.0)
        p.resonance_notches.append((pk["freq_hz"], q, depth))
        p.rationale.append(
            f"{pk['freq_hz']:.0f}Hz 窄峰突出 {pk['prominence_db']:.1f}dB，"
            f"偏离音阶 {pk['cents_off']:.0f} 音分 → 判定为腔体/房间共振，做 Q={q:.0f} 温和陷波 {depth:.1f}dB")
    if d.narrow_peaks:
        names = ", ".join(f"{x['freq_hz']:.0f}Hz({x['note']})" for x in d.narrow_peaks[:4])
        p.rationale.append(
            f"{names} 等窄峰落在音阶上 → 视为乐器基频，**不做陷波**（否则直接挖掉音乐）")

    p.denoise = base_denoise
    # 录制背景对降噪强度的收敛（内录减半、手机直录 ×0.7），在自动强度算定之后应用
    if context is not None and not getattr(context, "empty", True):
        _ds = _context_denoise_scale(context)
        if _ds < 1.0:
            p.denoise = round(p.denoise * _ds, 3)
    if base_denoise > 0:
        why = (f"底噪 {d.noise_floor_db:.1f}dBFS、SNR {d.snr_db:.1f}dB"
               f" → 谱门限降噪强度 {base_denoise:.2f}（下限保护 {p.denoise_floor:.2f}，防金属味）")
        if base_denoise >= 0.7:
            why += "；注意：强度已偏高，若听感出现水声请下调"
            p.warnings.append("降噪强度 ≥0.7，可能产生金属味/水声")
        p.rationale.append(why)

    # ---- 1.5) 下扩展器：收紧尾音 / 压低底噪串音 ----
    # 触发条件：噪底偏高（SNR 不理想）说明房间底噪/串音可闻；或动态范围被压缩
    # （DR 低）说明安静段被"顶"上来了，尾音/喘息间隙里的杂音藏不住。
    # expander 把低于阈值的部分再按比例压低，让"停下来"的地方真的安静下来，
    # 而不是靠一刀切静音（那会连音乐的自然衰减一起掐掉）。
    # 优先级：CLI --expander > 用户 feedback 诉求 > 实测 SNR/DR 自动判断。
    if expander == "on":
        p.expander_enable = True
        p.expander_threshold_db = _expander_threshold_for(d)
        p.rationale.append(
            f"用户要求启用下扩展器（--expander on）→ 阈值 {p.expander_threshold_db:.0f}dB 以下"
            f"按 {p.expander_ratio:.1f}:1 压低（最多 {p.expander_floor_db:.0f}dB），收紧尾音/串音")
    elif expander == "off":
        p.expander_enable = False
        p.rationale.append("用户要求关闭下扩展器（--expander off）→ 保留原始尾音/氛围")
    else:
        _want_exp, _exp_note = _decide_expander(d, feedback)
        if _want_exp is not None:
            p.expander_enable = bool(_want_exp)
            if p.expander_enable:
                p.expander_threshold_db = _expander_threshold_for(d)
                p.rationale.append(_exp_note)
            else:
                p.rationale.append(_exp_note or "未启用下扩展器")

    # ---- 2) 频段平衡（宽 Q，小幅度）----
    # 用户明确说"嗡嗡声只要轻微压"时，自动平衡的低频三处削减收敛，
    # 把主导权交给上面 _rumble_rebalance 那一下，避免两头叠着降导致"处理过了"。
    low_scale = 1.0
    if hum_said and not hum_off and hum_scale < 0.95:
        low_scale = 0.45
        p.rationale.append(
            "用户只要「轻微压嗡嗡声」→ 收敛自动平衡里 110/280/450Hz 的低频削减，"
            "避免与压嗡嗡那一下叠加、把低频压得过狠")
    eq_nodes, eq_reasons, warnings = _balance_eq(d, low_scale=low_scale)
    p.eq.extend(eq_nodes)
    p.rationale.extend(eq_reasons)
    p.warnings.extend(warnings)

    # ---- 2b) 用户听感：作为一等输入参与决策 ----
    if feedback is not None and not feedback.empty:
        _apply_feedback(p, d, feedback)

    # 增益预算检查（放在听感调整之后，否则会把用户要求压回去）
    # 用户明确主诉时放宽预算：等比压缩会把"原本合适"的节点一起稀释，
    # 例如「太闷」加深了浑浊段，却连带把 110Hz 从 -2.1dB 稀释成 -1.6dB，
    # 结果低频治理反而变弱 —— 与用户意图相反。
    has_fb = feedback is not None and not feedback.empty
    boost_limit = 8.0 if has_fb else 6.0
    cut_limit = -12.0 if has_fb else -9.0
    boost = sum(n.gain_db for n in p.eq if n.gain_db > 0)
    cut = sum(n.gain_db for n in p.eq if n.gain_db < 0)
    if boost > boost_limit:
        k = boost_limit / boost
        for n in p.eq:
            if n.gain_db > 0:
                n.gain_db *= k
        p.warnings.append(
            f"提升总量 {boost:.1f}dB 超预算 +{boost_limit:.0f}dB，已等比压缩")
    if cut < cut_limit:
        k = abs(cut_limit) / abs(cut)
        for n in p.eq:
            if n.gain_db < 0:
                n.gain_db *= k
        p.warnings.append(
            f"衰减总量 {abs(cut):.1f}dB 超预算 {cut_limit:.0f}dB，已等比压缩")

    # ---- 3) 动态 EQ（间歇性刺耳 / 齿音）----
    if d.has("HARSH") and d.get_sev("HARSH") > 0.3:
        p.dynamic.append((2500.0, 5000.0, -20.0, -4.0))
        p.rationale.append("2-5kHz 偏多，做动态窄带衰减（仅在下压需求出现时起作用），避免静态削薄音色")
    if b.get("hiss_6k_14k", -99) > -70:
        p.dynamic.append((5500.0, 8500.0, -22.0, -3.0))
        p.rationale.append("5.5-8.5kHz 动态抑制，兼顾齿音与嘶声")

    # ---- 4) 结构：头/尾非演奏段静音（保留时长，不裁切）----
    flags = p.feedback.get("flags", {})
    keep_head = bool(flags.get("keep_preroll"))

    want_head = (mute_scope in ("pre-roll", "head-tail")) and not keep_head
    if flags.get("mute_head"):
        want_head = True
    if keep_head:
        want_head = False

    if not want_head:
        p.rationale.append("按用户要求保留开头内容，不做前置段静音")
    elif d.performance_start >= 0.5:
        a, bb = 0.0, max(d.performance_start - 0.12, 0.0)
        if bb > 0.03:
            _gate_or_mute(p, d, stem_profiles, a, bb, "判定为非演唱（开场说话/调试）")
    else:
        p.rationale.append("未检测到前置非演奏段，不做静音")

    # 尾段：必须"音乐已停 + 人声还在"才处理。
    # 只按总电平判会把响亮的掌声/讲话当成音乐继续，反而漏掉真正的结尾讲话。
    want_tail = (mute_scope == "head-tail") or bool(flags.get("mute_tail"))
    if want_tail:
        if tail_region and tail_region[1] - tail_region[0] >= 0.8:
            if tail_has_speech:
                # 鼓掌、残响、房间感都别动，只压人声。长度照样不变。
                _gate_or_mute(p, d, stem_profiles, tail_region[0], tail_region[1],
                              f"乐器已停但人声轨仍活跃（{tail_region[1]-tail_region[0]:.1f}s），判为结尾讲话")
            else:
                p.rationale.append(
                    f"结尾 {tail_region[0]:.1f}s 后乐器停止，但人声轨未持续活跃 → "
                    f"判定为自然收尾/掌声，**不静音**（保留现场氛围）")
        elif tail_region is None:
            p.warnings.append("用户要求去掉结尾讲话，但未能定位音乐结束点"
                              "（可能全曲都是音乐，或结尾一直有乐器）；未做尾段静音")

    # ---- 4.5) 混音空间 + 母带（两者职责必须分开，不许混在一处）----
    # 混音空间：极轻的混响与宽度，把分轨重混后"各轨各说各话"的听感重新拢成一首。
    #   量必须小到"关掉能听出差别、但说不清差在哪"，现场录音尤其不能加多。
    #   渲染链位置：所有清理与静音**之后**、母带之前（见 ac_core/pipeline.py）。
    # 母带：母线压缩 + 响度定标 + 真峰值限幅，落在最终交付文件上（见 ac_core/master.py）。
    # 优先级：CLI --master > feedback 诉求 > 默认轻量。
    _want_master = _decide_master(d, feedback, master, context)
    p.master_enable = bool(_want_master[0])
    p.master_strength = _want_master[1]
    if p.master_enable:
        p.mix_space_enable = True
        p.mix_strength = _want_master[1]
        if p.mix_strength == "medium":
            p.mix_reverb_wet_db = -18.0
            p.mix_width = 0.25
        else:
            p.mix_reverb_wet_db = -24.0
            p.mix_width = 0.12
        # 低 SNR / 机内麦：只收敛混响湿声，不关母带与响度统一
        if d.snr_db < 25 or (context is not None and getattr(context, "gear", "") in ("手机", "机内麦")):
            p.mix_reverb_wet_db = min(p.mix_reverb_wet_db, -28.0)
            p.mix_width = min(p.mix_width, 0.08)
        p.master_comp = "medium" if p.master_strength == "medium" else "light"
        if master_comp:                       # CLI 显式覆盖压缩档位
            p.master_comp = master_comp
        p.rationale.append(_want_master[2])
        p.rationale.append(
            f"混音空间：混响 {p.mix_reverb_wet_db:.0f}dB 湿声 + 立体声宽度 +{p.mix_width:.2f}"
            "（属于混音阶段，不进母带）")
        p.rationale.append(
            f"母带：母线压缩 {p.master_comp} + 响度定标 {p.target_lufs:.1f} LUFS + "
            f"真峰值限幅 {p.true_peak_limit:.1f} dBTP（在最终交付文件上完成）")
    else:
        # 不做母带 → 也不提高响度：目标以**清理后实测**为准
        p.mix_space_enable = False
        p.master_comp = "off"
        if target_lufs is None:
            p.keep_source_loudness = True
            p.target_lufs = round(d.lufs, 1)
        p.rationale.append(_want_master[2] or "只做清理、不做母带，也不提高响度")

    # ---- 5) 响度 ----
    # 注意：p.gain_db 只是**计划增益**，渲染链不再施加它。
    # 整体增益统一交给母带阶段（ac_core/master.py）在最终交付文件上做，
    # 这样增益不会散落在两处，母带也能基于定稿文件独立重跑。
    p.gain_db = p.target_lufs - d.lufs
    if abs(p.gain_db) > 0.4:
        p.rationale.append(
            f"响度 {d.lufs:.1f} LUFS → 目标 {p.target_lufs:.1f} LUFS，"
            f"计划整体增益 {p.gain_db:+.1f}dB（由母带阶段在交付文件上施加并闭环校正），"
            f"真峰值限幅 {p.true_peak_limit:.1f} dBTP")
    if d.clip_ratio > 1e-5:
        p.warnings.append(
            f"检测到削波（约 {d.clip_ratio * 1e6:.0f} ppm 样本）——源文件已失真；"
            f"本工具不做 de-clip 重建，只靠降低增益避免继续恶化")

    # ---- 6) 分轨策略 ----
    # 有逐轨分析结果 → 用实测证据定每轨处方；没有 → 退回角色模板（并要求调用方补分析）
    if stem_profiles:
        p.stems = plan_stems(stem_profiles, d, feedback, bus=p)
        p.rationale.append(
            "【逐轨分析】已对 "
            + "、".join(sorted(stem_profiles))
            + " 共 %d 轨分别测量频段/噪底/工频/低频占比，再逐轨定处方" % len(stem_profiles))
    else:
        p.stems = _stem_plans(d, profile)

    # ---- 7) 用户点名的声部加权 ----
    if feedback is not None and feedback.stem_gain:
        for name, gdb in feedback.stem_gain.items():
            if name in p.stems:
                p.stems[name].gain_db = round(p.stems[name].gain_db + gdb, 2)
                p.rationale.append(
                    f"用户点名 {name} → 重混时该轨电平 {gdb:+.1f}dB（其余轨按目标比例让位）")
            else:
                p.warnings.append(f"用户提到 {name}，但该声部不在 6 分轨模型中，已忽略电平加权")

    # ---- 8) 段落动态均衡：跟着歌曲走势走，而不是整首一刀切 ----
    # 一首现场歌不是均匀的：副歌低频爆发、主歌安静、间奏只剩贝斯。
    # 同一组静态 EQ 用在所有段落上，一定是「副歌轰、主歌空」。
    tone_mode = getattr(feedback, "tone", None) or tone or "auto"
    if sections is not None and tone_mode != "off":
        strength, max_db = TONE_PRESETS.get(tone_mode, TONE_PRESETS["auto"])
        dyn = sections.tone_gains(strength=strength, max_db=max_db)
        p.dynamic_tone = dyn
        p.tone_strength = tone_mode
        if dyn:
            sample = "；".join(
                f"{a:.0f}–{b:.0f}s " + "/".join(f"{v:+.1f}" for v in g) for a, b, g in dyn[:3])
            p.rationale.append(
                f"【段落动态】全曲切成 {len(dyn)} 段（1s 步长扫描），按各段相对整首的频段偏离做"
                f"时变均衡：单段 ≤±{max_db:.1f}dB、相邻段 ≤1.5dB 步进、边界 0.6s 斜坡。"
                f"前几段（低频/浑浊/主体/空气）：{sample}")
    elif sections is not None:
        p.rationale.append("用户要求关闭段落动态均衡 → 全曲用同一条静态曲线")

    # 只有"嗡嗡声档位"这类不带 matched 表达式的诉求时，_apply_feedback 不会被调用，
    # 但报告里仍要留下用户意图，否则两轮之间无法对照。
    if feedback is not None and not p.feedback:
        p.feedback = feedback.as_dict()

    # ---- 9) 人声单独突出 + 人声单独混响（仅 vocals 轨，不动乐器轨） ----
    if vocal_boost_db and "vocals" in p.stems:
        p.stems["vocals"].gain_db = round(p.stems["vocals"].gain_db + vocal_boost_db, 2)
        p.rationale.append(f"人声突出：vocals 轨电平额外 {vocal_boost_db:+.1f}dB（乐器轨不动）")
    if vocal_reverb_wet_db < 0:
        p.vocal_reverb_wet_db = round(vocal_reverb_wet_db, 1)
        p.rationale.append(
            f"人声单独混响：仅 vocals 轨加短 Schroeder 混响（湿声 {vocal_reverb_wet_db:.1f}dB），"
            "不糊乐器与底噪")
    comp = VOCAL_COMP_PRESETS.get(vocal_comp)
    if comp is not None:
        p.vocal_comp = dict(comp)
        p.rationale.append(
            f"人声单独压缩（{vocal_comp}）：仅 vocals 轨 {comp['ratio']:.1f}:1 压缩，"
            f"阈值 {comp['threshold_db']:.0f}dBFS、软膝 {comp['knee_db']:.0f}dB、"
            f"attack {comp['attack_ms']:.0f}ms / release {comp['release_ms']:.0f}ms、"
            f"makeup {comp['makeup_db']:+.1f}dB（收紧人声动态并抬响度，乐器轨不动）")

    sl_key = "medium" if section_level == "auto" else section_level
    sl = SECTION_LEVEL_PRESETS.get(sl_key)
    if sl is not None:
        p.section_level = dict(sl)
        p.rationale.append(
            f"全曲段落电平均衡（{sl_key}）：按 4s 滑窗把各段拉向活跃电平中位数，"
            f"增益限 ±{sl['max_boost_db']:.1f}dB 并长窗平滑，静音不抬底噪"
            "（消除前小后大，各乐器与人声整体前后一致）")

    lvl = VOCAL_LEVEL_PRESETS.get(vocal_level)
    if lvl is not None:
        p.vocal_level = dict(lvl)
        if vocal_level_target_db is not None:
            p.vocal_level["target_db"] = round(float(vocal_level_target_db), 2)
        p.rationale.append(
            f"人声单独电平均衡（{vocal_level}）：仅 vocals 轨按乐句电平做增益骑行，"
            f"目标 {lvl['target_db']:.1f}dBFS、最多提 {lvl['max_boost_db']:+.0f}dB / "
            f"压 {lvl['max_cut_db']:.1f}dB、跟踪 attack {lvl['attack_ms']:.0f}ms / "
            f"release {lvl['release_ms']:.0f}ms（补齐开头偏小的整句电平，静音不抬底噪，乐器轨不动）")

    # 人声音高修正：默认永远关闭，只有用户明确要求（--pitch-correct 或原话提到跑调/音准/修音）
    # 才启用；只作用 vocals 轨。CLI 显式给值优先于 --feedback。
    if pitch_correct is not None:
        _pitch_mode = str(pitch_correct).strip().lower()
    else:
        _pitch_mode = str(getattr(feedback, "pitch_correct", "off") or "off").lower()
    if _pitch_mode in ("on", "auto", "true", "1"):
        _pitch_mode = "medium"
    if _pitch_mode and _pitch_mode != "off":
        preset = VOCAL_PITCH_PRESETS.get(_pitch_mode)
        if preset is None:
            p.warnings.append(f"未知音高修正档位 {_pitch_mode!r}，已忽略")
        else:
            cfg = dict(preset)
            cfg["preset"] = _pitch_mode
            cfg["scale"] = (pitch_scale or "chromatic").lower()
            cfg["key"] = None
            cfg["max_shift_semitones"] = 1.0
            cfg["frame_period_ms"] = 5.0
            if cfg["scale"] == "chromatic":
                if pitch_key:
                    p.warnings.append(
                        f"指定了 --pitch-key {pitch_key} 但音阶为 chromatic（半音阶），已按半音阶吸附")
            else:
                try:
                    from .pitch import parse_key
                    pc = parse_key(pitch_key)
                except ValueError as e:
                    pc = None
                    p.warnings.append(f"{e}；音高修正退回半音阶吸附")
                if pc is None:
                    if pitch_key:
                        cfg["scale"] = "chromatic"
                    else:
                        p.warnings.append(
                            "--pitch-scale 选了 major/minor 但没给 --pitch-key（调性根音），"
                            "已退回半音阶吸附")
                        cfg["scale"] = "chromatic"
                else:
                    cfg["key"] = f"{pitch_key.strip()}"
            p.pitch_correct = cfg
            where = (f"{cfg['key']} {cfg['scale']} 音阶" if cfg["key"]
                     else "最近半音（十二平均律）")
            p.rationale.append(
                f"人声音高修正（{_pitch_mode}，WORLD 声码器）：仅 vocals 轨把基频吸附到{where}，"
                f"修正比例 {cfg['strength'] * 100:.0f}%、平滑窗 {cfg['smooth_ms']:.0f}ms、"
                "保留共振峰与音色、样本数不变；乐器轨完全不动")
            p.warnings.append(
                "音高修正会改变人声基频（用户明确要求才做）：若修后出现机械感/电子味，"
                "改用 gentle 档或减小修正比例；纯器乐或原唱故意走音/蓝调滑音请勿开启")

    # 人声/分轨局部（字句/乐句级）额外增益：用户点名某几个字/某一句还要更响。
    # 人声一律在 6 分轨的 vocals 轨（分轨塌陷由分轨阶段质检拦截并自动回退，不在这里兜底）；
    # 这里保留任意分轨入口（stem 缺省 vocals）只作进阶用途（如某段乐器独奏）。
    merged: List[dict] = []
    for r in (vocal_region_boosts or []):
        merged.append({**r, "stem": r.get("stem", "vocals")})
    for r in (stem_region_boosts or []):
        merged.append(dict(r))
    clean_by_stem: Dict[str, List[dict]] = {}
    for r in merged:
        stem = str(r.get("stem", "vocals"))
        if stem not in p.stems:
            p.warnings.append(f"局部提升指定的分轨 {stem} 不在本次混音分轨中，已忽略")
            continue
        a, b = float(r["start_sec"]), float(r["end_sec"])
        g = float(r["gain_db"])
        if b <= a or a < 0 or abs(g) < 1e-6:
            continue
        g = float(max(-12.0, min(12.0, g)))
        clean_by_stem.setdefault(stem, []).append(
            {"stem": stem, "start_sec": round(a, 3), "end_sec": round(b, 3),
             "gain_db": round(g, 2), "fade_ms": float(r.get("fade_ms", 60.0))})
    if clean_by_stem:
        p.vocal_region_boosts = [r for rs in clean_by_stem.values() for r in rs]
        for stem, rs in clean_by_stem.items():
            seg_desc = "、".join(f"{r['start_sec']:.2f}–{r['end_sec']:.2f}s {r['gain_db']:+.1f}dB"
                                 for r in rs)
            who = "人声轨道" if stem == "vocals" else f"{stem} 轨（该段含人声/主奏）"
            p.rationale.append(
                f"局部提升：仅 {who} 在 {seg_desc} 额外线性增益"
                f"（两端 raised-cosine 淡变防爆音，其余时段与其它轨完全不动）")

    p.ensure_tone_fidelity()
    return p


# --------------------------------------------------------------------------
# 用户听感 → 计划修正
# --------------------------------------------------------------------------

# 段落动态均衡的力度预设：strength 是相对偏离的换算系数，max_db 是单段上限
TONE_PRESETS = {
    "auto": (1.0, 2.5),
    "gentle": (0.6, 1.5),
    "strong": (1.6, 4.0),
    "off": (0.0, 0.0),
}


def _bucket(freq: float) -> str:
    if freq < 250:
        return "low"
    if freq < 800:
        return "mud"
    if freq < 6000:
        return "presence"
    return "air"


def _context_denoise_scale(rc) -> float:
    """按录制方式返回降噪强度缩放系数（1.0 = 不改，<1 = 收敛）。

    与 _apply_context 分开：降噪的自动强度 base_denoise 要到 build_plan 后面才算出来，
    所以这个系数先算好，再在赋值处应用。
    """
    method = rc.recording_method
    gear = rc.gear
    if method == "纯内录":
        return 0.5   # 内录底噪少，狠降会磨掉空气感
    if method == "手机直录" or gear in ("手机", "机内麦"):
        return 0.7   # 手机/机内麦底噪藏在压缩里，狠降易出水声
    return 1.0


def _apply_context(p: ProcessPlan, d: Diagnosis, rc) -> None:
    """把录制背景翻译成策略基调修正（在卫兵级修正之前调用，可影响降噪强度）。

    原则：背景只调「方向」和「力度」，不推翻客观测量。用户没说的字段一律不动，
    引擎仍以实测为准 —— 背景是「加分项」，不是「硬约束」。
    """
    method = rc.recording_method
    gear = rc.gear
    env = rc.environment
    purpose = rc.purpose
    distance = rc.distance
    ctype = rc.content_type

    reasons = []

    # 1) 降噪强度缩放系数：由 _context_denoise_scale 在降噪赋值处应用
    _ds = _context_denoise_scale(rc)
    if _ds < 1.0:
        reasons.append(
            f"{'纯内录' if method == '纯内录' else '手机/机内麦直录'} → 降噪强度 "
            f"×{_ds:.1f}（{'内录底噪少，狠降会磨掉空气感' if method == '纯内录' else '手机底噪藏在压缩里，狠降易出水声'}）")

    # 2) 去混响：远距离/空旷/现场 → 积极；内录 → 不做
    if method == "纯内录":
        # 内录没有房间反射问题
        p.dereverb = False
        reasons.append("纯内录 → 不做去混响（无房间反射可去）")
    elif (env and ("回声" in env or "空旷" in env)) or (
            distance == "远" and method == "现场拾音"):
        p.dereverb = True
        reasons.append("录制环境有回声 / 远距离拾音 → 启用去混响，压房间反射尾音")

    # 3) 低频单声道化：远距离/空旷环境低频散 → 收紧
    if env and ("空旷" in env or "回声" in env):
        p.mono_bass_below = 120.0
        reasons.append("空旷/回声环境 → 120Hz 以下单声道化，收紧低频方向感")

    # 4) 母带 glue 的倾向由 _decide_master 单独处理（它读 context，见其第 3 分支）

    # 5) 分轨倾向：现场演出/乐队 → 值得分轨（逐轨修复收益大）；会议/演讲/播客 → 不必
    if ctype in ("乐队现场", "排练"):
        p.force_stems = True
        reasons.append("乐队现场/排练 → 建议分轨后逐轨修复（各乐器频段冲突大，整体 EQ 顾此失彼）")

    # 6) 用途 → 响度目标微调（发布要更响、存档保持原样）
    if purpose == "发布" and p.target_lufs < -14.5 and d.snr_db >= 30:
        # 发布场景往上推一点响度，但要底噪够干净才敢推
        p.target_lufs = -14.0
        reasons.append("用途为「发布」→ 目标响度提到 -14 LUFS（底噪足够干净才推）")
    elif purpose == "存档" and p.target_lufs != d.lufs:
        p.target_lufs = round(d.lufs, 1)
        reasons.append("用途为「存档」→ 保持原始响度，不做整体增益")

    # 7) 开头/结尾结构提示：作为静音判定的强先验（真正判定仍靠分轨能量曲线）
    if rc.has_speech_intro and not p.mute_regions:
        # 不直接静音，而是在 rationale 里留证据，交由分轨判定兜底
        p.rationale.append("用户说明「开头有讲话/调试」→ 前置段判定时优先考虑只压人声")
    if rc.has_applause_tail:
        p.rationale.append("用户说明「结尾有掌声/讲话」→ 尾段判定时优先保留掌声氛围、只压人声")

    if reasons:
        p.rationale.append("【录制背景】" + "；".join(reasons))
    # 原始描述已由 build_plan 写入 p.context


def _apply_feedback(p: ProcessPlan, d: Diagnosis, fb) -> None:
    """把用户听感翻译成对计划的乘数修正（不叠加，避免双重处理爆表）。"""
    p.feedback = fb.as_dict()
    p.rationale.append("【用户听感】" + "；".join(f"{m['target']}←「{m['term']}」" for m in fb.matched))

    biases = {"low": fb.low, "mud": fb.mud, "presence": fb.presence, "air": fb.air}

    # 1) 已有节点按频段归类后乘系数
    for n in p.eq:
        if n.kind not in ("peaking", "lowshelf", "highshelf"):
            continue
        bias = biases[_bucket(n.freq)]
        if abs(bias - 1.0) > 0.01:
            n.gain_db = round(n.gain_db * bias, 2)

    # 1b) 低频加厚：用户说"低频薄/不够厚"时，把 250Hz 以下的削减正向抬起来，
    #     而不是在削减之上再叠一个孤立 +N 节点（那样两处打架，听感还是空）。
    #     做法：按各低频节点的削减占比，把 low_boost 的 dB 摊回去，抵消过度削减。
    if getattr(fb, "low_boost", 0.0) > 0:
        low_cut = [n for n in p.eq
                   if n.kind in ("peaking", "lowshelf") and n.freq <= 250 and n.gain_db < -0.05]
        if low_cut:
            total = sum(-n.gain_db for n in low_cut)
            budget = fb.low_boost
            for n in low_cut:
                n.gain_db = round(n.gain_db + budget * (-n.gain_db / total), 2)
            p.rationale.append(
                f"用户反馈「低频薄/不够厚」→ 把 {', '.join(f'{n.freq:.0f}Hz' for n in low_cut)} "
                f"的低频削减整体抬回 {fb.low_boost:.1f}dB（按占比分摊，抵消过度削减而非叠孤立提升）")
        else:
            # 没有低频削减节点 → 低频本来就没压，直接补一个宽 Q 正向节点
            g = round(min(fb.low_boost, 3.0), 2)
            p.eq.append(EQNode("peaking", 120.0, g, 0.9))
            p.rationale.append(
                f"用户反馈「低频薄/不够厚」且低频本无削减 → 新增 120Hz +{g:.1f}dB 宽幅加厚")

    # 2) 用户要求的方向上若没有节点，补一个（幅度受预算约束）
    def has_node(lo, hi, need_sign):
        return any(lo <= n.freq <= hi and n.gain_db * need_sign > 0.4 for n in p.eq)

    if fb.presence > 1.15 and not has_node(1000, 5000, +1):
        g = min((fb.presence - 1.0) * 3.0, 3.0)
        p.eq.append(EQNode("peaking", 3000.0, g, 0.9))
        p.rationale.append(f"用户要求更清晰 → 新增 3kHz +{g:.1f}dB 宽幅提升")
    if fb.low > 1.2 and not has_node(60, 250, -1):
        g = -min((fb.low - 1.0) * 4.0, 4.0)
        p.eq.append(EQNode("peaking", 120.0, g, 0.9))
        p.rationale.append(f"用户要求低频收敛 → 新增 120Hz {g:.1f}dB 宽幅衰减")
    if fb.air > 1.15 and not has_node(6000, 20000, +1):
        g = min((fb.air - 1.0) * 2.5, 2.5)
        p.eq.append(EQNode("highshelf", 12000.0, g))
        p.rationale.append(f"用户要求更通透 → 新增 12kHz 高架 +{g:.1f}dB")
        if d.snr_db < 30:
            p.warnings.append("底噪偏高（SNR 偏低），提升空气感可能放大嘶声，建议先试听再定")

    # 3) 降噪 / 响度 / 动态
    if abs(fb.denoise) > 0.01:
        old = p.denoise
        p.denoise = round(min(max(p.denoise + fb.denoise, 0.0), 0.85), 3)
        p.rationale.append(f"用户反馈底噪明显 → 降噪强度 {old:.2f} → {p.denoise:.2f}")
    if abs(fb.loudness_db) > 0.01:
        old = p.target_lufs
        p.target_lufs = round(p.target_lufs + fb.loudness_db, 1)
        p.rationale.append(f"用户对音量有要求 → 目标响度 {old:.1f} → {p.target_lufs:.1f} LUFS")
    if any(m["target"] == "dynamic_flag" for m in fb.matched):
        p.dynamic.append((2500.0, 5000.0, -18.0, -5.0))

    # 4) 硬开关
    p.dereverb = fb.dereverb
    if fb.dereverb:
        p.dereverb_amount = float(getattr(fb, "dereverb_amount", 0.35) or 0.35)
        p.rationale.append(
            f"用户反馈混响/反射偏多 → 启用去混响（强度 {p.dereverb_amount:.2f}，"
            f"只作用于 300Hz 以上：低频保留直达声与贝斯基频，"
            f"避免谱减把低频抽薄；T60 实测 0.36–0.47s，按「稍减」而非「抹干」处理）")
    if fb.mono_bass:
        p.mono_bass_below = 120.0
        p.rationale.append("用户反馈低频散 → 120Hz 以下单声道化，收紧低频并提高清晰度")
    p.force_stems = any(m["target"] == "force_stems" for m in fb.matched)
    if p.force_stems:
        p.rationale.append("用户要求「分开/有层次」→ 强制走 6 分轨 → 逐轨处理 → 重混流程")

    # 5) 报告面板的结构化调参：直接落成 EQ 节点
    #    不走乘数是有意为之 —— 用户拖的是「再 −2dB」，乘数会变成「原有节点 ×0.8」，
    #    节点不存在时收不到，节点很多时又被放大，两个都不符合"再动 2dB"。
    for spec in getattr(fb, "extra_eq", []) or []:
        n = EQNode(spec["kind"], spec["freq_hz"], spec["gain_db"], spec.get("q", 0.707))
        if abs(n.gain_db) < 0.05 and n.kind != "notch":
            continue
        p.eq.append(n)
        p.rationale.append(
            f"【报告调参】用户听完上一轮后要求 {n.describe()} —— "
            f"这是「相对上一轮」的净增减，不是在原方案上再乘一次系数")


def _default_lufs(profile: str, destination: Optional[str] = None) -> float:
    if destination == "social":
        return -14.0        # 发社交媒体：统一响度
    if destination == "teaching":
        return -16.0
    if destination == "archive":
        return -70.0        # 特殊：保持原响度
    return {
        "band-live-video": -14.0,
        "band-live-audio": -14.0,
        "rehearsal-room": -14.0,
        "gentle": -16.0,
        "archive": -70.0,
    }.get(profile, -14.0)


def _denoise_from_snr(d: Diagnosis) -> float:
    snr = d.snr_db
    if snr >= 45:
        return 0.15
    if snr >= 35:
        return 0.3
    if snr >= 25:
        return 0.45
    if snr >= 15:
        return 0.6
    return 0.7


def _decide_expander(d: Diagnosis, feedback) -> Tuple[Optional[bool], str]:
    """决定是否启用下扩展器，返回 (enable|None, rationale)。

    触发逻辑分三档：
    1. 用户明确要求（feedback 里 expander 诉求）→ 强制启用/关闭；
    2. 实测噪底偏高（SNR < 35dB）→ 启用，压低串音与尾音里的房间底噪；
    3. 动态范围被压缩（DR 低）→ 启用，把"被顶上去的安静段"重新沉下去。
    其余情况返回 None（不启用也不写理由，保持报告简洁）。
    """
    # 1) 用户诉求优先
    exp_req = getattr(feedback, "expander", None) if feedback is not None else None
    # 0.0 表示"没提过"，不是"要求关闭"——否则只要用户说了任何一句话，
    # 都会被误判成"关闭下扩展器"（真实踩过的坑）。
    if exp_req is not None and exp_req != 0:
        if exp_req < 0:
            return False, "用户要求关闭下扩展器 → 不启用，保留原始尾音/氛围"
        p = None
        # 允许 feedback 携带具体参数（预留扩展）
        return True, (f"用户反馈需收紧尾音/压低底噪串音 → 启用下扩展器"
                      f"（阈值 {getattr(feedback, 'expander_threshold', -42.0):.0f}dB）")

    # 2) 噪底偏高
    if d.snr_db < 35:
        thr = -42.0 if d.snr_db < 25 else -46.0
        return True, (
            f"底噪 {d.noise_floor_db:.1f}dBFS、SNR {d.snr_db:.1f}dB → 启用下扩展器，"
            f"阈值 {thr:.0f}dB 以下按 2:1 压低（最多 -12dB），"
            f"把乐器停顿间隙里的房间底噪/串音沉下去，而不是一刀切静音")

    # 3) 动态范围被压缩
    dr = getattr(d, "dynamic_range_db", None)
    if dr is not None and dr < 20:
        return True, (
            f"动态范围仅 {dr:.1f}dB，安静段被顶上来 → 启用下扩展器拉开动态，"
            f"让段落之间的对比更清晰")

    return None, ""


def _expander_threshold_for(d: Diagnosis) -> float:
    """按实测噪底/SNR 定扩展器阈值：噪底越脏，阈值设得越"浅"（越高），
    这样能压到更多的尾音串音，但不至于吃掉正常演奏的动态。"""
    snr = d.snr_db
    if snr < 20:
        return -40.0
    if snr < 25:
        return -42.0
    if snr < 35:
        return -46.0
    return -48.0


def _decide_master(d: Diagnosis, feedback, master_opt: Optional[str], context=None) -> Tuple[bool, str, str]:
    """决定是否启用母带（mastering）环节，返回 (enable, strength, rationale)。

    用户口径：**Master = 清理之后的母带处理（统一响度 + 提响度 + 极轻 glue）**。
    默认开启；只有用户明确说「不需要 / 只清理」才关闭，且关闭时不提响度。
    录制背景与低 SNR 只用于收敛 glue 湿声量，不再偷偷关掉母带与响度统一。
    """
    # 1) CLI 显式开关
    if master_opt == "off":
        return False, "off", "用户要求不做母带（--master off）→ 只清理、不提响度"
    if master_opt == "on":
        return True, "light", ("用户要求做母带（--master on）→ 清理后统一响度、适度提响度，"
                               "并加极轻 glue 与立体声宽度把整首歌拢成一体")
    if master_opt == "medium":
        return True, "medium", ("用户要求母带中等空间感（--master medium）→ 统一响度 + "
                                "glue 混响（-18dB 湿声）与更明显的立体声加宽")

    # 2) feedback 诉求
    want_master = getattr(feedback, "master", None) if feedback is not None else None
    if want_master is not None and want_master != 0:
        if want_master < 0:
            return False, "off", "用户要求不做母带/只清理 → 保留原响度，不提响度"
        strength = "medium" if want_master >= 2 else "light"
        return True, strength, ("用户反馈需要母带/响度统一 → 启用母带处理（"
                                + ("-18dB" if strength == "medium" else "-24dB") + " 湿声 glue）")

    # 3) 默认：做母带（除用户说不需要）。低 SNR / 机内麦只收敛 glue，不关响度统一。
    return True, "light", ("默认母带：清理后统一响度并适度提响度 + 极轻 glue 与立体声宽度"
                           "（除非用户明确说只清理、不要 Master）")



def _decide_highpass(d: Diagnosis) -> Tuple[float, str]:
    b = d.band_db
    sub = b.get("sub_20_40", -99)
    low = b.get("low_40_80", -99)
    if sub > -55 or d.has("RUMBLE"):
        # 有低 B 贝斯时降到 28Hz，避免削掉 31Hz 基频
        f = 28.0 if low > -45 else 32.0
        return f, (f"20-40Hz 电平 {sub:.1f}dB 偏高（含隆隆/风声），"
                   f"加 {f:.0f}Hz 高通 12dB/oct；下限保留以护住低音贝斯基频")
    if sub > -70:
        return 32.0, f"加 32Hz 高通，清掉无音乐信息的次声（{sub:.1f}dB）"
    return 0.0, ""


def _hum_notches(d: Diagnosis, scale: float = 1.0) -> List[Tuple[float, float]]:
    """工频陷波。scale<1 表示用户只想要"一点点"，此时只削最突出的谐波且深度收敛。"""
    base = int(d.hum.get("detected_base", 0))
    if not base:
        return []
    out: List[Tuple[float, float]] = []
    gentle = scale < 0.95
    min_prom = 6.0 if gentle else 3.0
    max_k = 4 if gentle else 6
    for k in range(1, max_k + 1):
        fc = base * k
        if fc > 2000:
            break
        prom = d.hum.get(f"h{k}_{fc:.0f}hz", 0.0)
        if prom >= min_prom:
            depth = -min(12 + prom * 1.5, 30.0)
            if gentle:
                depth = max(depth * max(scale, 0.35), -14.0)
            out.append((float(fc), round(depth, 1)))
    return out


def _rumble_rebalance(d: Diagnosis, scale: float) -> Optional[Tuple[float, float, float, str]]:
    """用户说"嗡嗡"但实测没有工频哼声 → 找真正的低频隆起，做温和收束。

    这种情况在乐队现场很常见：听起来"嗡"的其实是 80–150Hz 的堆积（PA 低频 + 房间增益），
    不是 50/60Hz 电源哼声。硬套工频陷波会挖掉贝斯基频，所以改为按实测隆起做宽 Q 收束。
    """
    ref = [lv for c, lv in d.third_octave if 300.0 <= c <= 900.0]
    cands = [(c, lv) for c, lv in d.third_octave if 50.0 <= c <= 220.0]
    if not ref or not cands:
        return None
    ref_lv = float(np.median(ref))
    c, lv = max(cands, key=lambda t: t[1] - ref_lv)
    dev = lv - ref_lv
    if dev < 3.0:
        return None
    base = -min(1.0 + dev * 0.35, 3.0)
    g = round(base * max(scale, 0.25), 2)
    ev = (f"用户提到「嗡嗡声」，但实测 50/60Hz 无工频突出；真正隆起在 {c:.0f}Hz"
          f"（比 300–900Hz 高 {dev:.1f}dB）→ 在 {c:.0f}Hz 做 Q0.9 温和收束 {g:.1f}dB，"
          f"**不做工频陷波**（无差别陷波会挖掉贝斯基频）")
    return float(c), g, 0.9, ev


def _balance_eq(d: Diagnosis, low_scale: float = 1.0) -> Tuple[List[EQNode], List[str], List[str]]:
    """规则驱动的平衡 EQ。每条都有明确依据，不做"目标曲线倒推"。

    low_scale 用于「用户明确说嗡嗡声只要轻微压」时收敛低频三处自动削减：
    用户已经知道问题在哪、只动那一处，自动平衡就不该再重手压低频，否则两头叠着降、
    听起来就是"处理过了"。low_scale 只作用于 110/280/450Hz 这三处宽 Q 衰减，
    不影响 _rumble_rebalance 那一下"压嗡嗡"，也不影响中高频补临场感。
    """
    nodes: List[EQNode] = []
    reasons: List[str] = []
    warns: List[str] = []
    b = d.band_db
    snr = d.snr_db

    low = b.get("low_80_150", -99)
    core = b.get("core_600_1k5", -99)
    low_over = low - core

    # 低频堆积
    if d.has("LOW_MUD"):
        sev = d.get_sev("LOW_MUD")
        g = -min(1.5 + sev * 3.0, 4.5) * low_scale
        nodes.append(EQNode("peaking", 110.0, g, 0.85))
        reasons.append(
            f"80-150Hz 比 600-1500Hz 高 {low_over:.1f}dB → 110Hz 宽 Q 衰减 {g:.1f}dB "
            f"（Q0.85 覆盖整个低频「包」，不是点挖）"
            + ("；因用户只要轻微压嗡嗡，此处收敛" if low_scale < 0.95 else ""))

    # 浑浊
    if d.has("MUD"):
        sev = d.get_sev("MUD")
        g = -min(1.5 + sev * 2.5, 4.0) * low_scale
        nodes.append(EQNode("peaking", 280.0, g, 1.0))
        reasons.append(f"150-300Hz 堆积 → 280Hz 衰减 {g:.1f}dB（Q1.0 宽幅，消除「蒙毯子」感）")

    # 桶声
    box = b.get("box_300_600", -99) - core
    if box > 3:
        g = -min(1.0 + (box - 3) * 0.6, 3.0) * low_scale
        nodes.append(EQNode("peaking", 450.0, g, 2.0))
        reasons.append(f"300-600Hz 高出中频 {box:.1f}dB → 450Hz 衰减 {g:.1f}dB（Q2.0，处理箱体/鼻音）")

    # 中高频缺失
    if d.has("DULL"):
        sev = d.get_sev("DULL")
        core_deficit = core - low
        # 噪声大时提升要保守（提亮=放大嘶声）
        limit = 3.0 if snr >= 30 else (1.8 if snr >= 20 else 1.0)
        g1 = min(1.0 + sev * 2.0, limit)
        nodes.append(EQNode("peaking", 1300.0, g1, 0.8))
        nodes.append(EQNode("peaking", 3200.0, g1 * 0.8, 0.9))
        reasons.append(
            f"600-1500Hz 比 40-80Hz 低 {abs(core_deficit):.1f}dB（声音发闷发远）→ "
            f"1.3kHz +{g1:.1f}dB、3.2kHz +{g1*0.8:.1f}dB 宽幅提升以恢复「临场感」"
            + ("；因 SNR 偏低已压低提升量，防止连嘶声一起提起来" if snr < 30 else ""))

    # 高频空气（只在底噪干净时）
    if b.get("air_gt14k", -99) < -80 and d.high_ratio < -18:
        if snr >= 38:
            nodes.append(EQNode("highshelf", 11000.0, 1.5))
            reasons.append("14kHz 以上几乎为空且底噪干净 → 11kHz 高架 +1.5dB 补空气感")
        else:
            warns.append("高频不足但底噪偏高，未做空气感提升（否则会放大嘶声）")

    # 整体倾斜校正（当重心过低且不是单一频段问题时）
    if d.centroid < 500 and d.has("DISTANT"):
        nodes.append(EQNode("lowshelf", 180.0, -1.5))
        reasons.append(f"频谱重心仅 {d.centroid:.0f}Hz，整体过于「向下」 → 180Hz 低架 -1.5dB 做倾斜校正")

    # 去累赘节点
    nodes = [n for n in nodes if abs(n.gain_db) >= 0.5]
    return nodes, reasons, warns


# --------------------------------------------------------------------------
# 分轨策略
# --------------------------------------------------------------------------

_STEM_BASE = {
    # stem: (hpf, eq[(freq, gain, q)], denoise_factor, gain_db, 说明)
    "drums":  (30.0, [(110.0, 1.0, 0.9), (420.0, -1.5, 1.6), (4000.0, 0.8, 0.9)], 0.6, 0.0,
               "保瞬态；收紧 400Hz 箱声，轻微提 4k 鼓皮击打"),
    "bass":   (28.0, [(150.0, -1.0, 0.9), (380.0, -1.5, 1.0), (1000.0, 1.2, 0.9)], 0.4, 0.0,
               "护住基频；削 380Hz 浑浊，提 1kHz 补指法定",
               ),
    "guitar": (70.0, [(400.0, -1.5, 1.1), (3000.0, -1.0, 1.4), (7000.0, -0.8, 0.8)], 0.5, 0.0,
               "中频去糊；3k 稍减防刺；7k 轻收毛刺"),
    "piano":  (45.0, [(280.0, -1.2, 1.0), (2500.0, 0.6, 0.9)], 0.5, 0.0,
               "低频让位给贝斯；2.5k 提清晰度"),
    "vocals": (90.0, [(300.0, -1.5, 1.0), (3200.0, 1.2, 0.9), (7000.0, -1.0, 1.2)], 0.55, 1.0,
               "200-400 去闷；3.2k 站到前面；7k 抑制齿音"),
    "other":  (200.0, [(600.0, -2.0, 1.0)], 0.7, -14.0,
               "观众/房间/掌声 → 大幅压低保底，维持少量现场感"),
}

_STEM_ALIAS = {
    "vocals": "vocals", "vocal": "vocals",
    "drums": "drums", "drum": "drums",
    "bass": "bass",
    "guitar": "guitar", "guitars": "guitar",
    "piano": "piano", "keys": "piano", "keyboard": "piano",
    "other": "other", "noise": "other",
}

# 角色护栏：只约束"不许越界"，不决定幅度。
# 幅度由逐轨实测偏离量算出来（见 plan_stems），所以同一首歌换一轨、
# 换一首歌，处方都会自己变，而不是套同一张表。
ROLE_GUARD = {
    "drums":  {"hpf": (30.0, 60.0),   "boost": 2.0, "cut": -4.5, "level": 0.0},
    "bass":   {"hpf": (25.0, 50.0),   "boost": 2.5, "cut": -4.5, "level": 0.0},
    "guitar": {"hpf": (70.0, 150.0),  "boost": 2.5, "cut": -4.0, "level": 0.0},
    "piano":  {"hpf": (40.0, 100.0),  "boost": 2.5, "cut": -4.0, "level": 0.0},
    "vocals": {"hpf": (80.0, 160.0),  "boost": 3.0, "cut": -4.0, "level": 1.0},
    "other":  {"hpf": (100.0, 220.0), "boost": 1.0, "cut": -6.0, "level": -14.0},
}


def _denoise_for_snr(snr: float) -> float:
    if snr >= 45:
        return 0.15
    if snr >= 35:
        return 0.3
    if snr >= 25:
        return 0.45
    if snr >= 15:
        return 0.6
    return 0.7


def _self_balance_eq(p, name: str, guard: dict, low_mud: bool,
                     max_cut_nodes: int = 3) -> Tuple[List[EQNode], List[str]]:
    """用「本轨自身频谱趋势」当参照，找出它自己过于隆起/凹陷的频段。

    为什么不用绝对目标曲线：不同乐器、不同编曲的合理频谱差异极大，
    一条"万能目标曲线"只会把正常音色也拉平。相对自身趋势的偏离，
    才真正对应"这一轨听起来某个频段冲出来了"。
    """
    bands = getattr(p, "bands3", None) or []
    if len(bands) < 8:
        return [], []
    centers = np.array([c for c, _ in bands], dtype=np.float64)
    lv = np.array([v for _, v in bands], dtype=np.float64)
    if not np.all(np.isfinite(lv)):
        return [], []
    # 边界必须镜像填充：medfilt 默认补零，会把最靠边几个频段的"趋势"拉低，
    # 于是 40Hz/16kHz 这种端点永远显示"高出趋势 10dB+",被误当成隆起去削。
    trend = ss.medfilt(np.pad(lv, 2, mode="edge"), 5)[2:-2]
    dev = lv - trend

    nodes: List[EQNode] = []
    ev: List[str] = []

    cuts = 0
    for i in np.argsort(dev)[::-1]:
        if cuts >= max_cut_nodes or dev[i] < 4.5:
            break
        c = float(centers[i])
        g = max(-min((dev[i] - 4.5) * 0.45, 2.8), guard["cut"])
        if g > -0.6:
            continue
        nodes.append(EQNode("peaking", round(c, 0), round(g, 2), 1.1))
        ev.append(f"{c:.0f}Hz 比本轨自身频谱趋势高 {dev[i]:.1f}dB → 宽 Q 收 {g:.1f}dB")
        cuts += 1

    boosts = 0
    for i in np.argsort(dev):
        if boosts >= 2 or dev[i] > -5.0:
            break
        c = float(centers[i])
        if c < guard["hpf"][0] * 1.4:
            continue                      # 角色不该有能量的低频段，不补
        if low_mud and c < 160:
            continue                      # 全曲低频已堆积，再补就是雪上加霜
        if p.snr_db < 25 and c > 4000:
            continue                      # 底噪脏时补高频 = 放大嘶声
        g = min((-dev[i] - 5.0) * 0.30, 1.8, guard["boost"])
        if g < 0.5:
            continue
        nodes.append(EQNode("peaking", round(c, 0), round(g, 2), 1.0))
        ev.append(f"{c:.0f}Hz 比本轨自身频谱趋势低 {-dev[i]:.1f}dB → 补 {g:.1f}dB")
        boosts += 1

    return nodes, ev


def _stem_hum_notches(p, scale: float) -> List[Tuple[float, float]]:
    base = int(p.hum.get("detected_base", 0) or 0)
    if not base:
        return []
    gentle = scale < 0.95
    min_prom = 6.0 if gentle else 4.0
    max_k = 4 if gentle else 6
    out: List[Tuple[float, float]] = []
    for k in range(1, max_k + 1):
        fc = base * k
        if fc > 2000:
            break
        prom = p.hum.get(f"h{k}_{fc:.0f}hz", 0.0)
        if prom >= min_prom:
            depth = -min(10 + prom * 1.4, 26.0)
            if gentle:
                depth = max(depth * max(scale, 0.35), -12.0)
            out.append((float(fc), round(depth, 1)))
    if not out:
        # 总分够了但分谐波都不高（哼声较散）→ 至少削最突出的那个，别只报不治
        best_k = max(range(1, max_k + 1),
                     key=lambda k: p.hum.get(f"h{k}_{base*k:.0f}hz", 0.0))
        prom = p.hum.get(f"h{best_k}_{base*best_k:.0f}hz", 0.0)
        if prom > 2.0:
            out.append((float(base * best_k),
                        round(-min(4.0 + prom, 10.0) * (max(scale, 0.4)), 1)))
    return out


def _dedupe_eq(nodes: List[EQNode]) -> List[EQNode]:
    """同一频点重复的节点合并成更深的那个（跨 1/3 倍频程视为同点）。"""
    out: List[EQNode] = []
    for n in sorted(nodes, key=lambda x: x.gain_db):
        dup = next((o for o in out if abs(np.log2(max(o.freq, 1) / max(n.freq, 1))) < 1 / 3.0), None)
        if dup is None:
            out.append(n)
        elif n.gain_db < dup.gain_db:
            dup.gain_db = n.gain_db
    return out


def _deconflict_with_bus(sp: StemPlan, bus: Optional["ProcessPlan"]) -> None:
    """同一频点若总线已经在做（幅度 ≥2dB），分轨层只补"本轨特有的那一点"。

    否则同一首歌 6 轨各削 3dB + 总线再削 3dB = 中低频被挖掉 6dB 以上，
    听感会从"浑"直接变成"空"。
    """
    if bus is None or not bus.eq:
        return
    for n in sp.eq:
        hit = next((b for b in bus.eq
                    if abs(np.log2(max(b.freq, 1) / max(n.freq, 1))) < 0.5
                    and b.gain_db * n.gain_db > 0), None)
        if hit is None or abs(hit.gain_db) < 2.0:
            continue
        old = n.gain_db
        n.gain_db = round(n.gain_db * 0.35, 2)
        sp.evidence.append(
            f"{n.freq:.0f}Hz 与总线同向节点（{hit.gain_db:+.1f}dB）重叠 → "
            f"分轨层只补本轨特有部分 {old:+.1f} → {n.gain_db:+.1f}dB")


def plan_stems(profiles: Dict[str, object], d: Diagnosis,
               feedback=None, bus: Optional[ProcessPlan] = None) -> Dict[str, StemPlan]:
    """逐轨定处方：先看这一轨实测出了什么问题，再按角色护栏收口。

    顺序很重要——先测量、后决策。角色表（ROLE_GUARD）只回答
    "这轨允许改多少"，不回答"改哪里"，后者全部来自实测。
    """
    plans: Dict[str, StemPlan] = {}
    fb_gain = dict(getattr(feedback, "stem_gain", {}) or {}) if feedback is not None else {}
    # 注意：这里不能用 `x or 1.0` —— 0.0 是合法且重要的值（用户要求"别动嗡嗡声"），
    # 被 or 当成假值吞掉会让 off 档静默失效。
    _hum = getattr(feedback, "hum", 1.0) if feedback is not None else 1.0
    hum_scale = float(1.0 if _hum is None else _hum)
    low_mud = d.has("LOW_MUD")

    for name, p in profiles.items():
        guard = ROLE_GUARD.get(name, ROLE_GUARD["other"])
        sp = StemPlan(name=name)
        sp.issues = [dict(i) for i in p.issues]
        codes = {i["code"] for i in p.issues}

        # ---- 1) 电平 ----
        lvl = float(guard["level"])
        if "NEAR_SILENT" in codes:
            lvl = -30.0
            sp.rationale.append(
                "近乎空白（分轨幻觉或该乐器未出现）→ 电平压到 -30dB，不让它往混音里灌噪声")
            sp.gain_db = round(float(np.clip(lvl + fb_gain.get(name, 0.0), -40.0, 6.0)), 2)
            plans[name] = sp
            continue
        if name == "other":
            if p.lf_share_db > -6 and p.centroid < 500:
                lvl -= 6.0
                sp.rationale.append(
                    f"低频占比 {p.lf_share_db:.1f}dB、重心 {p.centroid:.0f}Hz → 以房间隆隆/观众声为主，额外压低 6dB")
            else:
                lvl += 4.0   # 还有音乐内容（弦乐/管乐/观众合唱），别压太狠
                sp.rationale.append(
                    f"重心 {p.centroid:.0f}Hz、低频占比 {p.lf_share_db:.1f}dB → 含实际音乐内容，电平只轻压")
        lvl += fb_gain.get(name, 0.0)
        sp.gain_db = round(float(np.clip(lvl, -30.0, 6.0)), 2)

        # ---- 2) 高通 ----
        hpf = float(guard["hpf"][0])
        if "LF_RUMBLE" in codes:
            sev = next(i["sev"] for i in p.issues if i["code"] == "LF_RUMBLE")
            hpf = max(hpf, min(guard["hpf"][1], guard["hpf"][0] * (1.4 + 0.6 * sev)))
            sp.rationale.append(
                f"20–40Hz 相对中频偏高 → 高通抬到 {hpf:.0f}Hz（角色安全上限 {guard['hpf'][1]:.0f}Hz）")
        sp.hpf = round(hpf, 1)

        # ---- 3) 自平衡 EQ（幅度来自实测偏离）----
        eq, ev = _self_balance_eq(p, name, guard, low_mud)
        sp.eq.extend(eq)
        sp.evidence.extend(ev)

        # ---- 4) 问题驱动动作 ----
        for i in p.issues:
            code, sev, e = i["code"], i["sev"], i["evidence"]
            if code == "MUD":
                g = max(-min(1.0 + sev * 2.6, 3.2), guard["cut"])
                sp.eq.append(EQNode("peaking", 260.0, round(g, 2), 1.0))
                sp.evidence.append(f"【浑浊】{e} → 260Hz 宽 Q 收 {g:.1f}dB")
            elif code == "HARSH":
                sp.dynamic.append((2500.0, 5000.0, -18.0, -5.0))
                sp.evidence.append(f"【偏刺】{e} → 2.5–5kHz 动态衰减（只压峰值，不削整体音色）")
            elif code == "DULL":
                cap = 1.5 if p.snr_db < 25 else guard["boost"]
                g = min(1.0 + sev * 1.3, cap)
                sp.eq.append(EQNode("peaking", 2600.0, round(g, 2), 0.9))
                sp.evidence.append(f"【发闷】{e} → 2.6kHz 补 {g:.1f}dB 找回细节")
            elif code == "LF_RUMBLE":
                g = max(-min(1.5 + sev * 2.0, 3.5), guard["cut"])
                fc = max(45.0, round(sp.hpf * 1.15, 0))
                sp.eq.append(EQNode("peaking", float(fc), round(g, 2), 0.8))
                sp.evidence.append(f"【低频隆隆】{e} → {fc:.0f}Hz 再收 {g:.1f}dB")
            elif code == "HUM":
                notch = _stem_hum_notches(p, hum_scale)
                sp.hum_notches.extend(notch)
                if notch:
                    sp.evidence.append(
                        f"【工频】{e} → 本轨独立陷波 {len(notch)} 点，只处理这一轨，"
                        f"不灌到不存在的轨上")

        sp.eq = _dedupe_eq(sp.eq)
        _deconflict_with_bus(sp, bus)

        # ---- 5) 降噪（按本轨自身 SNR，而不是全曲 SNR）----
        sp.denoise = round(min(0.7, _denoise_for_snr(p.snr_db)), 2)
        sp.evidence.append(
            f"本轨 SNR {p.snr_db:.1f}dB（噪底 {p.floor_db:.1f}dBFS）→ 降噪强度 {sp.denoise:.2f}")

        plans[name] = sp
    return plans


def _stem_plans(d: Diagnosis, profile: str) -> Dict[str, StemPlan]:
    """按整体诊断结论微调各 stem 的处方（分轨后逐轨修复）。"""
    plans: Dict[str, StemPlan] = {}
    for name, (hpf, eqs, dfac, gain, note) in _STEM_BASE.items():
        sp = StemPlan(name=name)
        sp.hpf = hpf
        sp.gain_db = gain
        sp.denoise = round(min(0.75, 0.25 + 0.5 * dfac), 2)
        sp.rationale.append(note)
        for f, g, q in eqs:
            nodes_gain = g
            # 全局低频堆积严重时：本就在减的加倍，本在加的收住
            # （底鼓 110Hz +1dB punch 会加剧整体"轰"，必须让位给总线平衡）
            if d.has("LOW_MUD") and f < 160:
                nodes_gain = g * 1.6 if g < 0 else g * 0.35
            # 中高频缺失时，人声/钢琴的提升略增
            if d.has("DULL") and f > 1000 and g > 0:
                nodes_gain = g * 1.3
            sp.eq.append(EQNode("peaking", f, nodes_gain, q))
        if d.has("HUM"):
            sp.rationale.append("继承全局工频陷波（分轨后各轨独立处理，谐波残留更少）")
        plans[name] = sp
    return plans
