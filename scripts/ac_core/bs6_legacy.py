"""旧版 ZFTurbo BSRoformer 推理（bs_6stem.ckpt + bs_6stem_config.yaml）。

权重特征：use_shared_bias、预计算 rotary cos/sin buffers、fp16 保存；
与 audio-separator>=0.49 的新版 BSRoformer 架构不兼容，故独立实现，
并采用 ZFTurbo 原始 demix_track 重叠相加，避免换模型/换分块造成的异常差异。
"""

from __future__ import annotations

import os
import subprocess
import time
from typing import Callable, Dict, Optional

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

FREQS_PER_BANDS = (
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4,
    12, 12, 12, 12, 12, 12, 12, 12,
    24, 24, 24, 24, 24, 24, 24, 24,
    48, 48, 48, 48, 48, 48, 48, 48,
    128, 129,
)


class RMSNorm(nn.Module):
    def __init__(self, dim: int):
        super().__init__()
        self.scale = dim ** 0.5
        self.gamma = nn.Parameter(torch.ones(dim))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = x.to(self.gamma.device)
        if x.dtype in (torch.float16, torch.bfloat16):
            return F.normalize(x.float(), dim=-1).to(x.dtype) * self.scale * self.gamma
        return F.normalize(x, dim=-1) * self.scale * self.gamma


class RotaryCache(nn.Module):
    def __init__(self, cos_emb: torch.Tensor, sin_emb: torch.Tensor):
        super().__init__()
        self.register_buffer("cos_emb", cos_emb.clone())
        self.register_buffer("sin_emb", sin_emb.clone())

    @staticmethod
    def rotate_half(t: torch.Tensor) -> torch.Tensor:
        t = t.reshape(*t.shape[:-1], -1, 2)
        return torch.stack((-t[..., 1], t[..., 0]), dim=-1).flatten(-2)

    def rotate_queries_or_keys(self, t: torch.Tensor) -> torch.Tensor:
        n = t.shape[-2]
        cos = self.cos_emb[:n].to(device=t.device, dtype=torch.float32)
        sin = self.sin_emb[:n].to(device=t.device, dtype=torch.float32)
        x = t.float()
        return (x * cos + self.rotate_half(x) * sin).to(t.dtype)


class FeedForward(nn.Module):
    def __init__(self, dim: int, mult: int = 4, dropout: float = 0.0):
        super().__init__()
        inner = int(dim * mult)
        self.net = nn.Sequential(
            RMSNorm(dim), nn.Linear(dim, inner), nn.GELU(),
            nn.Dropout(dropout), nn.Linear(inner, dim), nn.Dropout(dropout),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


class Attention(nn.Module):
    def __init__(self, dim: int, heads: int, dim_head: int, dropout: float,
                 shared_qkv_bias: nn.Parameter, shared_out_bias: nn.Parameter,
                 rotary_embed: RotaryCache):
        super().__init__()
        self.heads = heads
        self.scale = dim_head ** -0.5
        inner = heads * dim_head
        self.rotary_embed = rotary_embed
        self.norm = RMSNorm(dim)
        self.to_qkv = nn.Linear(dim, inner * 3, bias=True)
        self.to_qkv.bias = shared_qkv_bias
        self.to_gates = nn.Linear(dim, heads)
        self.to_out = nn.Sequential(nn.Linear(inner, dim, bias=True), nn.Dropout(dropout))
        self.to_out[0].bias = shared_out_bias

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = self.norm(x)
        b, n, _ = x.shape
        q, k, v = self.to_qkv(x).view(b, n, 3, self.heads, -1).unbind(dim=2)
        q, k, v = (t.transpose(1, 2) for t in (q, k, v))
        q = self.rotary_embed.rotate_queries_or_keys(q)
        k = self.rotary_embed.rotate_queries_or_keys(k)
        out = F.scaled_dot_product_attention(q, k, v, scale=self.scale)
        gates = self.to_gates(x).sigmoid().transpose(1, 2).unsqueeze(-1)
        out = out * gates
        return self.to_out(out.transpose(1, 2).reshape(b, n, -1))


class Transformer(nn.Module):
    def __init__(self, dim: int, depth: int, heads: int, dim_head: int,
                 attn_dropout: float, ff_dropout: float,
                 shared_qkv_bias: nn.Parameter, shared_out_bias: nn.Parameter,
                 rotary_embed: RotaryCache):
        super().__init__()
        self.layers = nn.ModuleList([
            nn.ModuleList([
                Attention(dim, heads, dim_head, attn_dropout,
                          shared_qkv_bias, shared_out_bias, rotary_embed),
                FeedForward(dim, mult=4, dropout=ff_dropout),
            ]) for _ in range(depth)
        ])
        self.norm = nn.Identity()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        for attn, ff in self.layers:
            x = attn(x) + x
            x = ff(x) + x
        return self.norm(x)


class BandSplit(nn.Module):
    def __init__(self, dim: int, dim_inputs):
        super().__init__()
        self.dim_inputs = tuple(dim_inputs)
        self.to_features = nn.ModuleList([
            nn.Sequential(RMSNorm(d), nn.Linear(d, dim)) for d in self.dim_inputs
        ])

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.stack(
            [net(part) for part, net in zip(x.split(self.dim_inputs, dim=-1), self.to_features)],
            dim=-2,
        )


def _mlp(dim_in: int, dim_out: int, dim_hidden: int, depth: int) -> nn.Sequential:
    dims = (dim_in, *((dim_hidden,) * (depth - 1)), dim_out)
    net = []
    for i, (a, b) in enumerate(zip(dims[:-1], dims[1:])):
        net.append(nn.Linear(a, b))
        if i < len(dims) - 2:
            net.append(nn.Tanh())
    return nn.Sequential(*net)


class MaskEstimator(nn.Module):
    def __init__(self, dim: int, dim_inputs, depth: int, mlp_expansion_factor: int):
        super().__init__()
        self.dim_inputs = tuple(dim_inputs)
        hidden = dim * mlp_expansion_factor
        self.to_freqs = nn.ModuleList([
            nn.Sequential(_mlp(dim, d * 2, hidden, depth), nn.GLU(dim=-1))
            for d in self.dim_inputs
        ])

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.cat([net(f) for f, net in zip(x.unbind(dim=-2), self.to_freqs)], dim=-1)


class BSRoformerLegacy(nn.Module):
    def __init__(self, cfg: dict):
        super().__init__()
        audio, m = cfg["audio"], cfg["model"]
        depth = int(m["depth"])
        dim = int(m["dim"])
        heads = int(m.get("heads", 8))
        dim_head = int(m.get("dim_head", 64))
        time_depth = int(m.get("time_transformer_depth", 1))
        freq_depth = int(m.get("freq_transformer_depth", 1))
        mlp_exp = int(m.get("mlp_expansion_factor", 4))
        mask_depth = int(m.get("mask_estimator_depth", 2))
        attn_dropout = float(m.get("attn_dropout", 0.0))
        ff_dropout = float(m.get("ff_dropout", 0.0))
        self.num_stems = int(m.get("num_stems", 6))
        self.audio_channels = 2 if m.get("stereo", True) else 1
        self.n_fft = int(audio.get("n_fft", 2048))
        self.hop_length = int(audio.get("hop_length", 441))
        self.win_length = int(audio.get("n_fft", 2048))
        freqs = tuple(m.get("freqs_per_bands") or FREQS_PER_BANDS)
        assert sum(freqs) == self.n_fft // 2 + 1

        head_dim = dim_head
        theta = 10000.0
        inv = 1.0 / (theta ** (torch.arange(0, head_dim, 2).float() / head_dim))
        max_t = int(cfg["inference"].get("dim_t", 1101)) + 50
        max_f = len(freqs)
        time_phase = torch.arange(max_t).float()[:, None] * inv[None]
        freq_phase = torch.arange(max_f).float()[:, None] * inv[None]
        cos_t, sin_t = time_phase.cos().repeat_interleave(2, -1), time_phase.sin().repeat_interleave(2, -1)
        cos_f, sin_f = freq_phase.cos().repeat_interleave(2, -1), freq_phase.sin().repeat_interleave(2, -1)

        self.register_buffer("cos_emb_time", cos_t)
        self.register_buffer("sin_emb_time", sin_t)
        self.register_buffer("cos_emb_freq", cos_f)
        self.register_buffer("sin_emb_freq", sin_f)
        time_rotary = RotaryCache(cos_t, sin_t)
        freq_rotary = RotaryCache(cos_f, sin_f)

        self.shared_qkv_bias = nn.Parameter(torch.zeros(3 * heads * dim_head))
        self.shared_out_bias = nn.Parameter(torch.zeros(dim))
        self.layers = nn.ModuleList([
            nn.ModuleList([
                Transformer(dim, time_depth, heads, dim_head, attn_dropout, ff_dropout,
                            self.shared_qkv_bias, self.shared_out_bias, time_rotary),
                Transformer(dim, freq_depth, heads, dim_head, attn_dropout, ff_dropout,
                            self.shared_qkv_bias, self.shared_out_bias, freq_rotary),
            ]) for _ in range(depth)
        ])
        self.final_norm = RMSNorm(dim)
        dim_inputs = tuple(2 * f * self.audio_channels for f in freqs)
        self.band_split = BandSplit(dim, dim_inputs)
        self.mask_estimators = nn.ModuleList([
            MaskEstimator(dim, dim_inputs, mask_depth, mlp_exp)
            for _ in range(self.num_stems)
        ])

    def forward(self, raw_audio: torch.Tensor) -> torch.Tensor:
        b, s, t = raw_audio.shape
        window = torch.hann_window(self.win_length, device=raw_audio.device)
        stft_kwargs = dict(n_fft=self.n_fft, hop_length=self.hop_length,
                           win_length=self.win_length, normalized=False)
        spec = torch.stft(raw_audio.reshape(b * s, t), window=window,
                          return_complex=True, **stft_kwargs)
        f_bins, t_len = spec.shape[-2], spec.shape[-1]
        stft_repr = torch.view_as_real(spec).reshape(b, s, f_bins, t_len, 2)
        stft_repr = stft_repr.permute(0, 2, 1, 3, 4).reshape(b, f_bins * s, t_len, 2)
        x = stft_repr.permute(0, 2, 1, 3).reshape(b, t_len, -1)
        dtype = next(self.band_split.parameters()).dtype
        x = self.band_split(x.to(dtype))
        bands = x.shape[2]

        for time_transformer, freq_transformer in self.layers:
            xt = x.transpose(1, 2).reshape(b * bands, t_len, x.shape[-1])
            xt = time_transformer(xt)
            x = xt.reshape(b, bands, t_len, x.shape[-1]).transpose(1, 2)
            xf = x.reshape(b * t_len, bands, x.shape[-1])
            xf = freq_transformer(xf)
            x = xf.reshape(b, t_len, bands, x.shape[-1])

        x = self.final_norm(x)
        mask = torch.stack([fn(x) for fn in self.mask_estimators], dim=1)
        mask = mask.reshape(b, self.num_stems, t_len, f_bins * s, 2)
        mask = torch.view_as_complex(mask.float().permute(0, 1, 3, 2, 4))
        spec = torch.view_as_complex(stft_repr.float()).unsqueeze(1)
        masked = (spec * mask).reshape(b, self.num_stems, f_bins, s, t_len)
        masked = masked.permute(0, 1, 3, 2, 4).reshape(
            b * self.num_stems * s, f_bins, t_len)
        out = torch.istft(masked, window=window, return_complex=False, **stft_kwargs)
        return out.reshape(b, self.num_stems, s, -1)[..., :t]


def load_config(yaml_path: str) -> dict:
    import yaml
    with open(yaml_path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def build_from_files(ckpt_path: str, yaml_path: str, device: str = "auto") -> tuple:
    cfg = dict(load_config(yaml_path))
    cfg["audio"] = dict(cfg["audio"])
    sd = torch.load(ckpt_path, map_location="cpu")
    if isinstance(sd, dict) and "state_dict" in sd and isinstance(sd["state_dict"], dict):
        sd = sd["state_dict"]
    max_frames = int(sd["cos_emb_time"].shape[0])
    chunk = int(cfg["audio"]["chunk_size"])
    derived_hop = chunk // (max_frames - 1)
    if derived_hop > 0 and chunk % derived_hop == 0:
        cfg["audio"]["hop_length"] = derived_hop
    model = BSRoformerLegacy(cfg)
    missing, unexpected = model.load_state_dict(sd, strict=True)
    if missing or unexpected:
        raise RuntimeError(f"权重与模型结构不匹配：missing={missing[:8]} unexpected={unexpected[:8]}")
    dev = _resolve_device(device)
    dtype = torch.float32 if dev.type == "cpu" else torch.float16
    model = model.to(device=dev, dtype=dtype)
    model.eval()
    return model, cfg


def _resolve_device(device: str) -> torch.device:
    if device == "mps":
        if not torch.backends.mps.is_available():
            raise RuntimeError("请求 mps 但当前机器不可用")
        return torch.device("mps")
    if device == "cuda":
        if not torch.cuda.is_available():
            raise RuntimeError("请求 cuda 但当前机器不可用")
        return torch.device("cuda")
    if device == "cpu":
        return torch.device("cpu")
    for name in ("mps", "cuda"):
        if getattr(torch.backends, name, None) and (
            torch.backends.mps.is_available() if name == "mps" else torch.cuda.is_available()
        ):
            return torch.device(name)
    return torch.device("cpu")


def _chunk_size(cfg: dict, model: BSRoformerLegacy) -> int:
    hop = model.hop_length
    c = int(cfg["audio"]["chunk_size"])
    max_frames = int(model.cos_emb_time.shape[0])
    if c // hop + 1 > max_frames:
        c = (max_frames - 1) * hop
    return c


def demix_track(model: BSRoformerLegacy, cfg: dict, mix: torch.Tensor) -> Dict[str, np.ndarray]:
    c = _chunk_size(cfg, model)
    n = max(1, int(cfg["inference"].get("num_overlap", 2)))
    step = int(c // n)
    border = c - step
    batch_size = max(1, int(cfg["inference"].get("batch_size", 1)))
    instruments = list(cfg["training"]["instruments"])
    if mix.ndim == 3:
        mix = mix.squeeze(0)
    length_init = mix.shape[-1]
    if length_init > 2 * border and border > 0:
        mix = F.pad(mix, (border, border), mode="reflect")

    device = mix.device
    shape = (model.num_stems,) + tuple(mix.shape)
    result = torch.zeros(shape, dtype=torch.float32, device=device)
    counter = torch.zeros(shape, dtype=torch.float32, device=device)
    i = 0
    batch_data, batch_locations = [], []
    with torch.inference_mode():
        while i < mix.shape[1]:
            part = mix[:, i:i + c]
            length = part.shape[-1]
            if length < c:
                if length > c // 2 + 1:
                    part = F.pad(part, (0, c - length), mode="reflect")
                else:
                    part = F.pad(part, (0, c - length), mode="constant", value=0)
            batch_data.append(part)
            batch_locations.append((i, length))
            i += step
            if len(batch_data) >= batch_size or i >= mix.shape[1]:
                arr = torch.stack(batch_data, dim=0)
                x = model(arr)
                for j, (start, l) in enumerate(batch_locations):
                    result[..., start:start + l] += x[j, ..., :l].float()
                    counter[..., start:start + l] += 1.0
                batch_data, batch_locations = [], []
    estimated = (result / counter).cpu().numpy()
    np.nan_to_num(estimated, copy=False, nan=0.0)
    if length_init > 2 * border and border > 0:
        estimated = estimated[..., border:-border]
    return dict(zip(instruments, estimated))


def _extract_44100_stereo(src: str, wav_path: str) -> np.ndarray:
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", src,
           "-vn", "-ac", "2", "-ar", "44100", "-c:a", "pcm_f32le", wav_path]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"抽取音频失败：{(p.stderr or '').strip()[-400:]}")
    import soundfile as sf
    data, sr = sf.read(wav_path, dtype="float32", always_2d=True)
    if sr != 44100:
        raise RuntimeError(f"重采样异常：{sr}")
    return data


def separate(src: str, out_dir: str, model_name: str = "bs_6stem",
             two_stems: Optional[str] = None, device: str = "auto",
             progress: Optional[Callable[[str], None]] = None,
             ckpt_path: Optional[str] = None,
             yaml_path: Optional[str] = None) -> Dict[str, str]:
    import soundfile as sf
    if __package__:
        from . import bs_roformer as _bsr
    else:
        import bs_roformer as _bsr

    if not ckpt_path or not yaml_path:
        default_ckpt, default_yaml = _bsr.ensure_model(model_name, progress)
        ckpt_path = ckpt_path or default_ckpt
        yaml_path = yaml_path or default_yaml
    t0 = time.time()
    base = os.path.splitext(os.path.basename(src))[0]
    stem_dir = os.path.join(out_dir, model_name, base)
    os.makedirs(stem_dir, exist_ok=True)
    tmp_wav = os.path.join(stem_dir, f"__mix_{os.getpid()}.wav")
    try:
        mix = _extract_44100_stereo(src, tmp_wav)
        try:
            model, cfg = build_from_files(ckpt_path, yaml_path, device=device)
        except Exception as e:
            if device in ("auto", "mps"):
                if progress:
                    progress(f"MPS 推理失败（{str(e)[:120]}），回退 CPU 重试…")
                model, cfg = build_from_files(ckpt_path, yaml_path, device="cpu")
            else:
                raise
        if progress:
            progress(f"BS-RoFormer 分轨中（{model_name}，{len(mix)/44100:.1f}s，"
                     f"hop={model.hop_length}，chunk={_chunk_size(cfg, model)}）…")
        x = torch.from_numpy(mix.T.copy()).to(next(model.parameters()).device).float()
        stems = demix_track(model, cfg, x)
    finally:
        if os.path.exists(tmp_wav):
            os.remove(tmp_wav)

    names = [k for k in (cfg["training"]["instruments"]) if k in stems]
    if len(names) < 6:
        raise RuntimeError(f"分轨输出缺少声部：{names}")
    out: Dict[str, str] = {}
    if two_stems:
        target = two_stems.lower()
        if target not in stems:
            raise RuntimeError(f"不支持的 two-stems 目标：{two_stems}")
        pairs = ((target, stems[target]), ("no_" + target, sum(stems[s] for s in names if s != target)))
    else:
        pairs = ((s, stems[s]) for s in names)
    for name, arr in pairs:
        p = os.path.join(stem_dir, f"{name}.wav")
        sf.write(p, np.clip(arr.T, -1.0, 1.0), 44100, subtype="PCM_24")
        out[name] = p
    if progress:
        progress(f"分轨完成：{', '.join(out)}（{time.time() - t0:.1f}s）")
    return out
