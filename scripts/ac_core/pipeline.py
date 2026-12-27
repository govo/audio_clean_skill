"""处理管线：把 ProcessPlan 落到样本上，输出等长音频 / 视频。

处理顺序（与 references/mixing-playbook.md §4 一致）
--------------------------------------------------
    gate(降噪, 用原始噪声轮廓) → 去混响 → 下扩展器 → HPF/hum/共振陷波 → 平衡 EQ
    → 动态 EQ → 段落动态均衡(时变 EQ) → M/S 低频单声道化
    → 静音（头尾/整段归零）
    → 混音空间（极轻混响 + 立体声宽度）
    → 〔母带阶段，见 ac_core/master.py〕母线压缩 → 响度定标 → 真峰值限幅 → 编码

两条不可颠倒的边界：
  1. **静音必须在空间处理之前**：混响延迟线一旦吃进头尾讲话，它的尾巴
     （RT 约 0.6–0.8s）会漏进相邻的演奏段 —— 等于空间处理吃到了没清理完的信号。
  2. **渲染链不做整体增益、不做限幅**：那是母带阶段的事，且必须落在最终交付文件上。
     渲染产物是"已定稿的混音"，母带可以基于它独立重跑（换响度目标不必重跑分轨）。

为什么 gate 在 EQ 之前：噪声轮廓是从**原始**信号测出来的。若先 EQ 再 gate，
被提升过的频段在 mask 里已经"更响"，会误判为信号而放过噪声；
被衰减过的频段又会被过度压制。先 gate 保证 mask 与 prof 严格对应。

长度契约：逐样本流式处理，不增删样本；静音用零填充；视频回封以视频时长对齐。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal as ss

from . import dsp, master, media
from .analyze import Diagnosis
from .sections import gains_for_block
from .dsp import EQNode
from .plan import ProcessPlan, StemPlan


@dataclass
class RunOptions:
    use_stems: str = "auto"          # auto | off | force
    stems_weight: float = 0.85       # 分轨层权重（余下留给原始混合，防幻觉）
    extract: List[str] = field(default_factory=list)
    keep_temp: bool = False
    verbose: bool = True
    denoise_override: Optional[float] = None


class _ChainCtx:
    """跨块延续的滤波状态。

    分两条链，职责必须分开（否则分轨路径会丢处理）：
      guard  卫兵级：高通 / 工频陷波 / 共振陷波 —— 录制环境造成，所有轨和保底层都要做
      tone   音色级：平衡 EQ（Tier0 用）/ 分轨各自的乐器 EQ
    """

    def __init__(self, plan: ProcessPlan, diag: Diagnosis, fs: int, ch: int,
                 tone_eq: Optional[List[EQNode]] = None):
        self.fs = fs
        self.ch = ch
        self.plan = plan

        guard: List[EQNode] = []
        if plan.highpass > 0:
            guard.append(EQNode("highpass", plan.highpass))
        for f, _depth in plan.hum_notches:
            guard.append(EQNode("notch", f, q=_notch_q(f, fs)))
        for f, q, depth in plan.resonance_notches:
            guard.append(EQNode("peaking", f, depth, q))

        self.guard_sos = dsp.build_sos(guard, fs)
        self.guard_zi = dsp.make_zi(self.guard_sos, ch)

        tone_nodes = list(tone_eq if tone_eq is not None else plan.eq)
        self.tone_sos = dsp.build_sos(tone_nodes, fs)
        self.tone_zi = dsp.make_zi(self.tone_sos, ch)

        # 合并链（Tier0 一次过）
        self.sos = np.vstack([self.guard_sos, self.tone_sos]) \
            if self.guard_sos.size and self.tone_sos.size else (
                self.guard_sos if self.guard_sos.size else self.tone_sos)
        self.zi = dsp.make_zi(self.sos, ch)

        self.mono_lp_sos = (dsp.build_sos([EQNode("lowpass", plan.mono_bass_below)], fs)
                            if plan.mono_bass_below > 0 else None)
        self.mono_lp_zi = dsp.make_zi(self.mono_lp_sos, ch) if self.mono_lp_sos is not None else None

        # 下扩展器：包络状态跨块延续（否则块边界会"重新从 0 起步"产生抽吸）
        self.expander_state = dsp.ExpanderState(ch) if plan.expander_enable else None

        # 混音空间（混响）：延迟线状态跨块延续
        self.reverb_state = dsp.ReverbState(ch) if plan.mix_space_enable else None


def _notch_q(freq: float, fs: int) -> float:
    """陷波 Q：频率越低越窄（低频 bin 密），上限 30 防止过度挖空。"""
    return float(np.clip(freq * 0.5, 8.0, 30.0))


# --------------------------------------------------------------------------
# 单块处理
# --------------------------------------------------------------------------

def _gate_padded(block: np.ndarray, fs: int, prof: np.ndarray, strength: float,
                 floor: float) -> np.ndarray:
    """块内降噪：前后反射填充，避免块边界的 STFT 不连续。"""
    pad = min(int(0.3 * fs), max(block.shape[0] // 4, 1))
    if pad < 256 or block.shape[0] < 4096:
        return dsp.spectral_gate(block, fs, prof, strength=strength, floor=floor)
    head = block[1:pad + 1][::-1]
    tail = block[-pad - 1:-1][::-1]
    padded = np.concatenate([head, block, tail], axis=0)
    out = dsp.spectral_gate(padded, fs, prof, strength=strength, floor=floor)
    return out[pad:pad + block.shape[0]]


def _mono_bass(x: np.ndarray, ctx: _ChainCtx) -> np.ndarray:
    """120Hz 以下单声道化：低频无方向感，合并 Mid 更干净且不损失信息。"""
    if ctx.mono_lp_sos is None or x.shape[1] < 2:
        return x
    low, ctx.mono_lp_zi = dsp.apply_sos(x, ctx.mono_lp_sos, ctx.mono_lp_zi)
    mid_low = low.mean(axis=1, keepdims=True)
    return (x - low + mid_low).astype(np.float32)


def process_block(block: np.ndarray, ctx: _ChainCtx, prof: Optional[np.ndarray],
                  start_sample: int, gain: float) -> np.ndarray:
    fs, plan = ctx.fs, ctx.plan
    y = block.astype(np.float32, copy=True)

    # 1) 降噪（原始噪声轮廓，必须最先做）
    if prof is not None and plan.denoise > 0:
        y = _gate_padded(y, fs, prof, plan.denoise, plan.denoise_floor)

    if plan.dereverb:
        y = _dereverb(y, fs, amount=plan.dereverb_amount)

    # 1.5) 下扩展器：压低尾音/底噪串音（在 EQ 之前，让阈值建立在原始电平上）
    if ctx.expander_state is not None and plan.expander_enable:
        y = dsp.expander(
            y, fs, ctx.expander_state,
            threshold_db=plan.expander_threshold_db,
            ratio=plan.expander_ratio,
            floor_db=plan.expander_floor_db)

    # 2) EQ 链（高通 / hum / 共振 / 平衡）
    if ctx.sos.size:
        y, ctx.zi = dsp.apply_sos(y, ctx.sos, ctx.zi)

    # 3) 动态 EQ
    for lo, hi, thr, red in plan.dynamic:
        y = dsp.dynamic_eq(y, fs, lo, hi, thr, red)

    # 3b) 段落动态均衡（跟着歌曲走势，秒级粒度）
    y = _tone_tv(y, fs, plan.dynamic_tone, start_sample)

    # 4) 低频单声道化
    if plan.mono_bass_below > 0:
        y = _mono_bass(y, ctx)

    # 5) 静音（按全局样本位置，带淡变）
    #    **必须在空间处理之前**：混响延迟线一旦吃进头尾讲话/调试声，
    #    它的尾巴（RT 约 0.6–0.8s）会漏进相邻的演奏段，等于"母带/空间处理
    #    吃到了没清理完的信号"。先静音，延迟线里就只有该留的内容。
    y = _apply_block_mute(y, fs, plan, start_sample)

    # 6) 混音空间：极轻混响 + 立体声宽度（属于混音，不属于母带）
    if ctx.reverb_state is not None and plan.mix_space_enable:
        y = dsp.glue_reverb(y, fs, ctx.reverb_state, wet_db=plan.mix_reverb_wet_db)
        if plan.mix_width > 0:
            y = dsp.stereo_width(y, width=plan.mix_width)

    # 7) 恒定增益：默认不施加（gain=0）。整体增益统一由母带阶段在交付文件上做，
    #    避免"渲染里补一次、编码时再补一次"两处增益互相干扰。
    if abs(gain) > 1e-6:
        y = (y * (10 ** (gain / 20.0))).astype(np.float32)
    return y


def _dereverb(x: np.ndarray, fs: int, amount: float = 0.35,
              band_lo: float = 300.0, band_hi: float = 9000.0) -> np.ndarray:
    """轻度去混响：用慢包络（约 250ms）估计尾音并做部分谱减。

    两个关键约束（不这样做就会"去混响=变薄变闷"）：
    1. **只用中高频**：房间反射在 300Hz 以上最明显，低频主要是直达声与贝斯基频；
       全频段谱减会把低频一起抽薄，听起来"空洞"。250–500Hz 做斜坡过渡。
    2. **两声道共用一个掩码**：掩码从 Mid 估计、同时作用于 L/R，
       不各自独立算，避免左右尾音衰减不一致导致声像漂移。

    诚实的局限：单声道谱域去混响只能削"持续尾巴"，无法真正区分直达声与反射，
    过度使用会让声音发干。默认 amount 保守，仅响应用户明确诉求。
    """
    n_ch = x.shape[1]
    nperseg, hop = 1024, 256
    from scipy import signal as ss

    # Mid 估计掩码（保留两声道相位关系）
    mid = x.mean(axis=1).astype(np.float64)
    _, _, Zm = ss.stft(mid, nperseg=nperseg, noverlap=nperseg - hop,
                       window="hann", padded=True)
    mag_m = np.abs(Zm)

    # 反射估计：把 50ms 之前的频谱按 0.3s 的衰减常数"余响"过来。
    # 这样得到的是"过去的声音在当前时刻还剩下多少"，也就是混响尾巴；
    # 起音瞬间它还没有积累起来（gain≈1，直达声不动），
    # 衰减段它明显大于当前 mag（gain 下探，尾巴被削），
    # 持续音它≈mag（只按 amount 削一点点，不会把音色抽干）。
    delay = max(1, int(0.05 * fs / hop))
    rt = 0.30
    gamma = float(np.exp(-hop / (rt * fs)))
    delayed = np.pad(mag_m, ((0, 0), (delay, 0)), mode="edge")[:, :mag_m.shape[1]]
    reverb = ss.lfilter([1.0 - gamma], [1.0, -gamma], delayed, axis=1)
    raw_gain = np.clip((mag_m - amount * reverb) / (mag_m + 1e-12), 0.50, 1.0)

    # 频率权重：<250Hz 不动，250–500 过渡，500–9k 全额，9k 以上逐渐减半
    freqs = np.fft.rfftfreq(nperseg, 1.0 / fs)
    w = np.zeros_like(freqs)
    w[(freqs >= band_lo) & (freqs <= band_hi)] = 1.0
    ramp_in = (freqs > band_lo * 0.8) & (freqs < band_lo)
    w[ramp_in] = (freqs[ramp_in] - band_lo * 0.8) / (band_lo * 0.2)
    taper = (freqs > band_hi) & (freqs < band_hi * 1.5)
    w[taper] = 1.0 - 0.5 * (freqs[taper] - band_hi) / (band_hi * 0.5)
    w = w[:, None]
    gain = 1.0 - w * (1.0 - raw_gain)          # 低频处 gain 恒为 1

    out = np.empty_like(x)
    for c in range(n_ch):
        _, _, Z = ss.stft(x[:, c].astype(np.float64), nperseg=nperseg,
                          noverlap=nperseg - hop, window="hann", padded=True)
        _, y = ss.istft(Z * gain, nperseg=nperseg, noverlap=nperseg - hop,
                        window="hann", boundary=True)
        if y.shape[0] < x.shape[0]:
            y = np.pad(y, (0, x.shape[0] - y.shape[0]))
        out[:, c] = y[:x.shape[0]]
    return out


# --------------------------------------------------------------------------
# 主流程（Tier 0）
# --------------------------------------------------------------------------

def render_tier0(src: str, diag: Diagnosis, plan: ProcessPlan, raw_path: str,
                 chunk_sec: float = 30.0, apply_bus_gain: bool = False) -> dict:
    fs, ch = diag.sample_rate, diag.channels
    ctx = _ChainCtx(plan, diag, fs, ch)
    writer = media.RawWriter(raw_path, ch)
    t0 = time.time()
    total = 0
    gain = plan.gain_db if apply_bus_gain else 0.0
    try:
        for block, _first, _last in media.iter_audio(src, fs, ch, chunk_sec=chunk_sec):
            if block.shape[0] == 0:
                continue
            y = process_block(block, ctx, diag.noise_prof, writer.samples, gain)
            writer.write(y)
            total += y.shape[0]
    finally:
        writer.close()
    return {"rendered_samples": total, "rendered_frames": total,
            "raw_sample_rate": fs, "raw_channels": ch,
            "seconds": round(time.time() - t0, 2)}


# --------------------------------------------------------------------------
# 分轨路径（Tier 1）
# --------------------------------------------------------------------------

# 默认六分轨模型：BS-RoFormer bs_6stem_fixed（比 htdemucs_6s 精度更高）
# 保留 DEMUCS_MODEL 名称以兼容旧引用；htdemucs_6s 仍可作为回退模型显式指定
DEMUCS_MODEL = "bs_6stem_fixed"
DEMUCS_STEMS = ["drums", "bass", "other", "vocals", "guitar", "piano"]


def separator_available() -> bool:
    """至少有一个 6 分轨后端可用（BS-RoFormer 或 demucs）。"""
    from . import bs_roformer
    return bs_roformer.backend_available() or find_demucs() is not None


def find_demucs() -> Optional[List[str]]:
    """返回可执行的 demucs 命令前缀（list），找不到返回 None。"""
    env = os.environ.get("AUDIOCLEAN_DEMUCS")
    if env:
        if os.path.exists(env):
            return [env]
        if shutil.which(env):
            return [env]
    base = os.path.expanduser("~/.workbuddy/toolenvs/audioclean")
    for bindir in (os.path.join(base, ".venv", "bin"), os.path.join(base, "bin")):
        exe = os.path.join(bindir, "demucs")
        if os.path.exists(exe):
            return [exe]
        py = os.path.join(bindir, "python")
        if os.path.exists(py):
            # 用 python -m 更稳：不依赖 console_scripts 的 shebang 解释器
            probe = subprocess.run([py, "-c", "import demucs"], capture_output=True)
            if probe.returncode == 0:
                return [py, "-m", "demucs"]
    exe = shutil.which("demucs")
    if exe:
        return [exe]
    return None


def separate(src: str, out_dir: str, model: str = DEMUCS_MODEL,
             two_stems: Optional[str] = None, device: str = "auto",
             progress=None) -> Dict[str, str]:
    """跑分轨，返回 {stem_name: wav_path}。首次运行会自动下载模型。"""
    from . import bs_roformer
    if bs_roformer.is_bs6_model(model):
        try:
            return bs_roformer.run_cli(src, out_dir, model=model,
                                       two_stems=two_stems, device=device,
                                       progress=progress)
        except Exception as e:
            raise media.MediaError(f"BS-RoFormer 分轨失败：{e}") from e

    cmd_prefix = find_demucs()
    if not cmd_prefix:
        raise media.MediaError(
            "未找到可用的分轨后端。请先运行 scripts/bootstrap.sh 安装分轨环境，"
            "或设置 AUDIOCLEAN_DEMUCS 指向 demucs 可执行文件。")

    os.makedirs(out_dir, exist_ok=True)
    # 显式指定 filename 模板：输出 <out>/<model>/<track>/<stem>.wav
    # （不依赖版本默认值；找不到时会走 os.walk 兜底）
    cmd = list(cmd_prefix) + ["-n", model, "-o", out_dir,
                              "--filename", "{track}/{stem}.{ext}", "--int24"]
    if two_stems:
        cmd += ["--two-stems", two_stems]
    if device != "auto":
        cmd += ["-d", device]
    cmd.append(src)

    if progress:
        progress(f"分轨中（{model}）… 首次运行会下载模型，可能需要几分钟")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise media.MediaError(f"分轨失败：{tail}")

    # demucs 输出目录结构：out_dir/<model>/<track_name>/<stem>.wav
    base = os.path.splitext(os.path.basename(src))[0]
    stem_dir = os.path.join(out_dir, model, base)
    if not os.path.isdir(stem_dir):
        # 兼容不同 demucs 版本的目录命名
        for root, _dirs, files in os.walk(out_dir):
            if any(f.endswith(".wav") for f in files):
                stem_dir = root
                break
    found = {}
    for f in sorted(os.listdir(stem_dir)) if os.path.isdir(stem_dir) else []:
        if f.endswith(".wav"):
            found[os.path.splitext(f)[0]] = os.path.join(stem_dir, f)
    if not found:
        raise media.MediaError(f"分轨没有产生 wav 文件：{stem_dir}")
    return found


def _probe_stems(stems: Dict[str, str]) -> Tuple[int, int, int]:
    """取统一采样率/声道/样本数（demucs 一般为 44100 立体声）。"""
    infos = [media.probe(p) for p in stems.values()]
    fs = infos[0].sample_rate
    ch = max(i.channels for i in infos)
    n = max(int(round(i.duration * i.sample_rate)) for i in infos)
    return fs, ch, n


def _tone_tv(y: np.ndarray, fs: int, dyn, start_sample: int) -> np.ndarray:
    """段落动态均衡：块内逐样本的 4 带增益（STFT 域只改幅度，不动相位）。

    `dyn` 为空、或整段增益都接近 0 时直接返回，省掉一次 STFT。
    """
    if not dyn:
        return y
    g = gains_for_block(dyn, y.shape[0], start_sample, fs)
    if g.size == 0 or float(np.abs(g).max()) < 0.05:
        return y
    return dsp.time_varying_tone(y, fs, g)


def _apply_block_mute(y: np.ndarray, fs: int, plan: ProcessPlan, start_sample: int,
                      target_db: Optional[float] = None) -> np.ndarray:
    if not plan.mute_regions:
        return y
    regions = [((a * fs - start_sample) / fs, (b * fs - start_sample) / fs)
               for a, b in plan.mute_regions]
    # 淡变 40ms：头段是讲话（10ms 就够），但尾段是音乐自然衰减被切，
    # 10ms 会听成"硬掐断"，40ms 更接近自然收尾。
    kw = {} if target_db is None else {"target_db": float(target_db)}
    return dsp.mute_regions(y, fs, regions, fade_ms=40.0, **kw)


def render_stems(stems: Dict[str, str], diag: Diagnosis, plan: ProcessPlan,
                 raw_path: str, stems_weight: float = 0.85,
                 chunk_sec: float = 20.0,
                 profiles: Optional[Dict[str, object]] = None,
                 apply_bus_gain: bool = False) -> dict:
    """逐轨处理 → 逐块加权重混 → 总线平衡 → 写 raw。

    三层分工（曾经踩过的坑：分轨路径只做各轨 EQ，结果整体比 Tier0 还暗，
    因为「中高频缺失」这种全局问题被丢掉了；hum 陷波也没继承）：

      保底层  original × (1-w)  : gate + 卫兵链（高通/hum/共振）
      分轨层  Σ stem × w        : gate + 卫兵链 + 该乐器音色 EQ + 该轨电平
      总线    混音后一次过       : 全局平衡 EQ + 动态 EQ + 低频单声道化 + 整段归零
                                  + 混音空间（混响/宽度）
      母带    交付文件上一次过   : 母线压缩 + 响度定标 + 真峰值限幅（ac_core/master.py）

    逐轨的降噪强度、噪声轮廓、工频陷波若来自 `profiles`（逐轨分析），
    就用该轨自己的实测值：噪声在 drums 轨和 vocals 轨是不一样的，
    用全曲噪声轮廓去套每一轨，会把干净的轨也削出金属味。
    """
    fs, ch, _total = _probe_stems(stems)
    w = float(np.clip(stems_weight, 0.0, 1.0))

    # 分轨层：卫兵链 + 本轨音色 EQ（tone_eq 单独传，避免把全局平衡也算进来）
    chains: Dict[str, _ChainCtx] = {}
    for name, path in stems.items():
        sp = plan.stems.get(name) or StemPlan(name=name)
        # 工频陷波：本轨自己的检测只能**加深/补充**，不能把全局的浅化掉。
        # 之前用 `本轨 or 全局` 替换，结果某轨只测出弱谐波（-6dB 兜底），
        # 就把全局 -30dB 的深陷波顶掉了，残余哼声反而比不分轨更明显。
        merged: Dict[float, float] = {}
        for f, dep in list(plan.hum_notches) + list(getattr(sp, "hum_notches", []) or []):
            key = round(float(f), 1)
            merged[key] = min(merged.get(key, 0.0), float(dep))
        per_hum = sorted(merged.items())
        sub = ProcessPlan(
            eq=[],                       # 全局平衡交给总线
            dynamic=[],
            # 逐轨降噪必须受全局 --denoise 约束：低 SNR 素材里 vocals 轨
            # 本身 SNR 低会被算到 0.70，若不受控会把演奏一起当噪声削掉。
            denoise=(min(float(sp.denoise), float(plan.denoise) * 1.15)
                     if plan.denoise > 0 else 0.0),
            denoise_floor=0.2,
            highpass=sp.hpf or plan.highpass,      # 卫兵：继承全局高通
            hum_notches=per_hum,                   # 卫兵：优先本轨实测的工频
            resonance_notches=list(plan.resonance_notches),
            target_lufs=plan.target_lufs,
            gain_db=sp.gain_db,          # 本轨相对电平
            # 讲话段只压人声（vocals + other）：乐器 4 轨完整保留，
            # 这是"去掉人声但不裁掉音乐"的落点。
            mute_regions=(list(plan.voice_regions)
                          if name in ("vocals", "other") else []),
            mono_bass_below=0.0,
        )
        # 人声单独混响：复用逐轨链的混音空间混响，只给 vocals 轨开，不加宽（防声像飘）
        if name == "vocals" and getattr(plan, "vocal_reverb_wet_db", 0.0) < 0:
            sub.mix_space_enable = True
            sub.mix_reverb_wet_db = float(plan.vocal_reverb_wet_db)
            sub.mix_width = 0.0
        chains[name] = _ChainCtx(sub, diag, fs, ch, tone_eq=list(sp.eq))

    # 保底层：gate + 卫兵链（不做音色/平衡，避免与总线重复）
    # 保底层里含着原始混音（15% 权重），讲话也在里面，所以同样要压。
    # 否则"人声轨已压掉、保底层还留 15% 讲话"，讲话会以 -16dB 继续存在。
    base_plan = ProcessPlan(
        eq=[], dynamic=[], denoise=plan.denoise, denoise_floor=plan.denoise_floor,
        highpass=plan.highpass, hum_notches=list(plan.hum_notches),
        resonance_notches=list(plan.resonance_notches),
        target_lufs=plan.target_lufs, gain_db=0.0,
        mute_regions=list(plan.voice_regions),
    )
    base_ctx = _ChainCtx(base_plan, diag, fs, ch)

    # 人声轨独立压缩：跨块延续包络，只作用于 vocals 轨，乐器动态不动
    vcomp_state = dsp.VocalCompState() if plan.vocal_comp else None

    # 总线：全局平衡 + 动态 + 单声道化 + 总增益
    bus_ctx = _ChainCtx(plan, diag, fs, ch)

    # 噪声轮廓：有逐轨分析就用该轨自己的，否则现场估
    profs: Dict[str, Optional[np.ndarray]] = {}
    for name, path in stems.items():
        p = (profiles or {}).get(name)
        prof = getattr(p, "noise_prof", None) if p is not None else None
        profs[name] = prof if prof is not None else _stem_noise_profile(path, fs, ch)

    writer = media.RawWriter(raw_path, ch)
    stem_iters = {name: media.iter_audio(p, fs, ch, chunk_sec=chunk_sec)
                  for name, p in stems.items()}
    orig_iter = media.iter_audio(diag.info.path, fs, ch, chunk_sec=chunk_sec)

    t0 = time.time()
    written = 0
    try:
        while True:
            try:
                oblock, _f, _l = next(orig_iter)
            except StopIteration:
                break
            if oblock.shape[0] == 0:
                break

            # --- 保底层 ---
            y = oblock.astype(np.float32, copy=True)
            if diag.noise_prof is not None and plan.denoise > 0:
                y = _gate_padded(y, fs, diag.noise_prof, plan.denoise, plan.denoise_floor)
            y, base_ctx.guard_zi = dsp.apply_sos(y, base_ctx.guard_sos, base_ctx.guard_zi)
            y = _apply_block_mute(y, fs, base_plan, written, target_db=plan.voice_gate_db)
            acc = (y * (1.0 - w)).astype(np.float32)

            # --- 分轨层 ---
            for name, it in stem_iters.items():
                try:
                    b, _bf, _bl = next(it)
                except StopIteration:
                    continue
                if b.shape[0] == 0:
                    continue
                ctx = chains[name]
                ys = b.astype(np.float32, copy=True)
                if profs[name] is not None and ctx.plan.denoise > 0:
                    ys = _gate_padded(ys, fs, profs[name], ctx.plan.denoise, ctx.plan.denoise_floor)
                ys, ctx.guard_zi = dsp.apply_sos(ys, ctx.guard_sos, ctx.guard_zi)
                ys, ctx.tone_zi = dsp.apply_sos(ys, ctx.tone_sos, ctx.tone_zi)
                if abs(ctx.plan.gain_db) > 1e-6:
                    ys = (ys * (10 ** (ctx.plan.gain_db / 20.0))).astype(np.float32)
                # 人声单独压缩：压住忽大忽小的唱声并用 makeup 抬响度，乐器轨不动
                if name == "vocals" and vcomp_state is not None:
                    ys = dsp.vocal_compressor(ys, fs, vcomp_state, **plan.vocal_comp)
                # 人声轨的讲话段在这里被压掉；其它轨的 mute_regions 是空的。
                # other 轨也要压：htdemucs 把"非演唱的说话"常常分到 other，
                # 只压 vocals 会留下半个讲话。乐器 4 轨不动 → 音乐本体保留。
                if ctx.plan.mute_regions:
                    tgt = (float(plan.voice_gate_db) if name == "vocals"
                           else max(float(plan.voice_gate_db), -26.0))
                    ys = _apply_block_mute(ys, fs, ctx.plan, written, target_db=tgt)
                n = min(acc.shape[0], ys.shape[0])
                acc[:n] += ys[:n] * w

            # --- 总线 ---
            # 去混响只做在总线上：逐轨做会把 6 条轨各自的"尾巴判定"叠起来，
            # 而且分轨本身已有轻微相位涂抹，逐轨去混响会把尾音切得更碎。
            if plan.dereverb:
                acc = _dereverb(acc, fs, amount=plan.dereverb_amount)
            acc, bus_ctx.tone_zi = dsp.apply_sos(acc, bus_ctx.tone_sos, bus_ctx.tone_zi)
            # 下扩展器只做在总线上：逐轨各做一次会叠成 6 倍（与段落动态同理）
            if bus_ctx.expander_state is not None and plan.expander_enable:
                acc = dsp.expander(
                    acc, fs, bus_ctx.expander_state,
                    threshold_db=plan.expander_threshold_db,
                    ratio=plan.expander_ratio,
                    floor_db=plan.expander_floor_db)
            for lo, hi, thr, red in plan.dynamic:
                acc = dsp.dynamic_eq(acc, fs, lo, hi, thr, red)
            # 段落动态均衡只做在总线上：逐轨各做一次会叠成 6 倍
            acc = _tone_tv(acc, fs, plan.dynamic_tone, written)
            if plan.mono_bass_below > 0:
                acc = _mono_bass(acc, bus_ctx)

            # 整段归零必须在混音空间**之前**：否则混响延迟线会吃进讲话，
            # 尾巴漏进相邻的演奏段。
            acc = _apply_block_mute(acc, fs, plan, written)

            # 混音空间（混响 + 宽度）只做在总线上：逐轨做会叠 6 倍
            if bus_ctx.reverb_state is not None and plan.mix_space_enable:
                acc = dsp.glue_reverb(acc, fs, bus_ctx.reverb_state,
                                      wet_db=plan.mix_reverb_wet_db)
                if plan.mix_width > 0:
                    acc = dsp.stereo_width(acc, width=plan.mix_width)

            # 总线整体增益默认不施加：交给母带阶段在交付文件上做
            if apply_bus_gain and abs(plan.gain_db) > 1e-6:
                acc = (acc * (10 ** (plan.gain_db / 20.0))).astype(np.float32)

            writer.write(acc)
            written += acc.shape[0]
    finally:
        writer.close()
    return {"rendered_samples": written, "rendered_frames": written,
            "raw_sample_rate": fs, "raw_channels": ch,
            "seconds": round(time.time() - t0, 2), "stem_weight": w}


def _stem_noise_profile(path: str, fs: int, ch: int) -> Optional[np.ndarray]:
    for block, _f, _l in media.iter_audio(path, fs, ch, chunk_sec=8.0):
        if block.shape[0] < int(0.5 * fs):
            return None
        mid = block.mean(axis=1).astype(np.float64)
        return dsp.noise_profile(mid, fs)
    return None


# --------------------------------------------------------------------------
# 编码 / 回封
# --------------------------------------------------------------------------

def write_premaster(raw_path: str, out_path: str, sample_rate: int, channels: int) -> str:
    """把渲染出的裸流落成「已定稿的混音」文件（float WAV，不做任何 DSP）。

    为什么必须用 float：清理后的信号还没做响度定标，峰值可能超过 0dBFS；
    写 24bit 整型会在这里就削波，母带阶段再也修不回来。float32 保留余量，
    响度与真峰值全部留给母带在交付文件上处理。
    """
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-nostdin",
           "-f", "f32le", "-ar", str(sample_rate), "-ac", str(channels), "-i", raw_path,
           "-c:a", "pcm_f32le", out_path]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise media.MediaError(f"写定稿文件失败：{out.stderr.strip()[:400]}")
    return out_path


def finalize(src: str, raw_path: str, out_path: str, diag: Diagnosis,
             plan: ProcessPlan, raw_sample_rate: Optional[int] = None,
             raw_channels: Optional[int] = None,
             expected_frames: Optional[int] = None,
             audio_only: bool = False,
             audio_codec: str = "aac", audio_bitrate: str = "256k",
             extra_gain_db: float = 0.0,
             spec: Optional["master.MasterSpec"] = None,
             premaster_path: Optional[str] = None,
             work_dir: Optional[str] = None,
             log=None) -> dict:
    """渲染裸流 → 定稿文件 → 母带（落在交付文件上）→ 速度校验。

    硬性契约（禁止变速）：
      * 裸流帧数 = 渲染帧数，按 (raw_sample_rate, raw_channels) 交错读取；
      * 只做等时长重采样，严禁 `atempo` / `asetrate` / `rubberband`；
      * 母带的增益、限幅与测量**全部在输出文件上完成**（交付后不再有 DSP）；
      * 编码后跑 `speed_check`，时间轴/播放速度异常时直接拒绝交付。
    """
    fs_in = raw_sample_rate or diag.sample_rate
    ch_in = raw_channels or diag.channels
    if expected_frames is not None:
        actual_frames = os.path.getsize(raw_path) // (4 * ch_in)
        if abs(actual_frames - expected_frames) > max(2, int(0.001 * expected_frames)):
            raise media.MediaError(
                f"裸流帧数契约失败：渲染 {expected_frames} 帧，但按 {fs_in}Hz/{ch_in}ch "
                f"解读为 {actual_frames} 帧（差 {actual_frames - expected_frames}）。"
                "采样率或声道声明与实际写入不一致会改变播放速度，已中止交付。")

    tmpdir = None
    if premaster_path is None:
        # 临时定稿也必须落在素材所在盘、按素材建的目录里，不落系统 /tmp、不平铺
        base = os.path.splitext(os.path.basename(src))[0]
        parent = work_dir or os.path.join(os.path.dirname(os.path.abspath(out_path)),
                                          base + "_work")
        os.makedirs(parent, exist_ok=True)
        tmpdir = tempfile.mkdtemp(prefix="pm_", dir=parent)
        premaster_path = os.path.join(tmpdir, "premaster.wav")
    try:
        write_premaster(raw_path, premaster_path, fs_in, ch_in)

        is_video_out = bool(diag.info.is_video) and not audio_only
        if spec is None:
            spec = master.MasterSpec(
                target_lufs=plan.target_lufs,
                true_peak_dbtp=plan.true_peak_limit,
                comp=(plan.master_comp if plan.master_enable else "off"))
        codec, br = master.codec_for(out_path, video=is_video_out,
                                     audio_codec=audio_codec, audio_bitrate=audio_bitrate)
        res = master.run_master(
            premaster_path, out_path, spec,
            sample_rate=diag.sample_rate, channels=diag.channels,
            codec=codec, bitrate=br,
            video=(src if is_video_out else None),
            extra_gain_db=extra_gain_db, log=log)
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)

    chk = media.speed_check(src, out_path)
    if not chk["ok"]:
        raise media.MediaError(
            f"播放速度/时间轴校验失败：包络相关 {chk['corr']} < {chk['min_corr']}"
            f"（偏移 {chk['lag_sec']:+.2f}s）。为避免交付变速音频，已中止本次输出。")
    res["speed_check"] = chk
    res["premaster"] = premaster_path
    return res


def measure_output(path: str) -> dict:
    """用 ffmpeg 的 ebur128 复核实际响度（比自算更权威，写进报告）。"""
    import re
    exe = media.which("ffmpeg")
    if not exe:
        return {}
    cmd = [exe, "-hide_banner", "-nostats", "-i", path,
           "-af", "ebur128=peak=true", "-f", "null", "-"]
    out = subprocess.run(cmd, capture_output=True, text=True)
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
