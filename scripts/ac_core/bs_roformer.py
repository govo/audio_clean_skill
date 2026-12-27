"""BS-RoFormer 6 分轨后端（Tier 1 默认，分轨精度高于 htdemucs_6s）。

模型来源：
    https://huggingface.co/noblebarkrr/mvsepless_resources/tree/main/bs_roformer
    - bs_6stem.ckpt + bs_6stem_config.yaml（默认，用户指定）
    - bs_6stem_fixed.ckpt + bs_6stem_fixed_config.yaml（可选，更大）

通过本机已安装的 audio-separator (MDXCSeparator / RoformerLoader) 推理，
输出与 demucs 完全兼容的目录结构与文件名，主管线无需改动分轨消费逻辑：
    <out_dir>/<model>/<track>/<stem>.wav
声部：bass / drums / other / vocals / guitar / piano
"""

import logging
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

import numpy as np

# 默认使用同仓库的完整修复版：用户给的 bs_6stem_config.yaml 是精简配置，
# 对应的 bs_6stem.ckpt 为旧版 BSRoformer（use_shared_bias / float16），
# 与 audio-separator>=0.49 的新版 BSRoformer 权重结构不兼容；
# bs_6stem_fixed 为同架构 6 声部修复版，完整配置且原生兼容，精度更高。
DEFAULT_MODEL = "bs_6stem_fixed"
STEMS = ["bass", "drums", "other", "vocals", "guitar", "piano"]

# model name -> (checkpoint, yaml config)
MODEL_VARIANTS: Dict[str, Tuple[str, str]] = {
    "bs_6stem_fixed": ("bs_6stem_fixed.ckpt", "bs_6stem_fixed_config.yaml"),
    "bs_6stem": ("bs_6stem.ckpt", "bs_6stem_config.yaml"),
}
HF_BASE = "https://huggingface.co/noblebarkrr/mvsepless_resources/resolve/main/bs_roformer"

# 用户指定的 bs_6stem_config.yaml 为精简版，未写 freqs_per_bands；
# 同仓库 bs_6stem_fixed_config.yaml 给出与 ckpt 一致的 62 频段定义（sum=1025）。
BS6_FREQS_PER_BANDS = (
    2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2,
    4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4,
    12, 12, 12, 12, 12, 12, 12, 12,
    24, 24, 24, 24, 24, 24, 24, 24,
    48, 48, 48, 48, 48, 48, 48, 48,
    128, 129,
)


def model_dir() -> str:
    env = os.environ.get("AUDIOCLEAN_MODEL_DIR")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.expanduser("~/.workbuddy/toolenvs/audioclean/models")


def is_bs6_model(model: str) -> bool:
    return model in MODEL_VARIANTS


def backend_available() -> bool:
    """BS-RoFormer 后端是否可用（需要 audio-separator + torch + soundfile）。"""
    try:
        import torch  # noqa: F401
        import soundfile  # noqa: F401
        from audio_separator.separator import Separator  # noqa: F401
        return True
    except Exception:
        return False


def _download(url: str, dest: str, progress: Optional[Callable[[str], None]] = None) -> None:
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if progress:
        progress(f"下载模型文件 {os.path.basename(dest)} …")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, length=1024 * 1024)
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def ensure_model(model: str = DEFAULT_MODEL,
                 progress: Optional[Callable[[str], None]] = None) -> Tuple[str, str]:
    """确保 ckpt 与 yaml 已就位，返回 (ckpt_path, yaml_path)。"""
    if model not in MODEL_VARIANTS:
        raise ValueError(f"未知 BS-RoFormer 模型：{model}（可选：{', '.join(MODEL_VARIANTS)}）")
    if model == "bs_6stem" and progress:
        progress("注意：bs_6stem.ckpt 为旧版权重（use_shared_bias），与新版 audio-separator 不兼容；"
                 "建议使用默认 bs_6stem_fixed")
    ckpt, yaml = MODEL_VARIANTS[model]
    base = model_dir()
    ckpt_path = os.path.join(base, ckpt)
    yaml_path = os.path.join(base, yaml)
    if not os.path.exists(yaml_path) or os.path.getsize(yaml_path) < 100:
        _download(f"{HF_BASE}/{yaml}?download=true", yaml_path, progress)
    if not os.path.exists(ckpt_path) or os.path.getsize(ckpt_path) < 10 * 1024 * 1024:
        _download(f"{HF_BASE}/{ckpt}?download=true", ckpt_path, progress)
    return ckpt_path, yaml_path


class _LocalBS6Separator:
    """把本地 ckpt+yaml 注册进 audio-separator 的 Separator，避免联网查 UVR 模型表。"""

    def __init__(self, ckpt_path: str, yaml_path: str, device: str = "auto"):
        from audio_separator.separator import Separator
        import torch

        self._ckpt_path = os.path.abspath(ckpt_path)
        self._yaml_path = os.path.abspath(yaml_path)
        self._ckpt_name = os.path.basename(ckpt_path)
        self._yaml_name = os.path.basename(yaml_path)
        self._device = device

        class BS6Separator(Separator):
            def download_model_files(inner, model_filename):
                return (
                    inner._ckpt_name, "MDXC", "BS-RoFormer 6-Stem",
                    inner._ckpt_path, inner._yaml_path,
                )

            def load_model_data_from_yaml(inner, yaml_config_filename):
                # 该 yaml 文件名不含 "roformer"，且结构为 zfturbo 风格，
                # 直接显式声明架构，避免 audio-separator 误判为 TFC_TDF_net。
                data = super(BS6Separator, inner).load_model_data_from_yaml(yaml_config_filename)
                data["is_roformer"] = True
                # 补全推理必需的模型结构参数（精简版 yaml 缺省）
                data.setdefault("freqs_per_bands", BS6_FREQS_PER_BANDS)
                data.setdefault("dim_head", 64)
                data.setdefault("heads", 8)
                data.setdefault("attn_dropout", 0.1)
                data.setdefault("ff_dropout", 0.1)
                data.setdefault("flash_attn", True)
                data.setdefault("mlp_expansion_factor", 4)
                data.setdefault("stft_n_fft", data.get("audio", {}).get("n_fft", 2048))
                data.setdefault("stft_hop_length", data.get("audio", {}).get("hop_length", 441))
                data.setdefault("stft_win_length", data.get("audio", {}).get("n_fft", 2048))
                return data

        # 把实例属性挂到子类上，download_model_files 通过 self 访问
        BS6Separator._ckpt_name = self._ckpt_name
        BS6Separator._yaml_name = self._yaml_name
        BS6Separator._ckpt_path = self._ckpt_path
        BS6Separator._yaml_path = self._yaml_path

        sep = BS6Separator(
            model_file_dir=model_dir(),
            output_dir=os.path.dirname(self._ckpt_path),
            output_format="WAV",
            normalization_threshold=0.9,
            sample_rate=44100,
            info_only=True,
        )
        # 手动完成设备探测（info_only=True 会跳过）
        sep.setup_accelerated_inferencing_device()
        if device in ("cpu", "mps", "cuda"):
            target = torch.device(device)
            if device == "mps" and not torch.backends.mps.is_available():
                raise RuntimeError("请求 mps 但当前机器不可用")
            if device == "cuda" and not torch.cuda.is_available():
                raise RuntimeError("请求 cuda 但当前机器不可用")
            sep.torch_device = target
            if sep.model_instance is not None:
                sep.model_instance.torch_device = target
        sep.load_model(self._ckpt_name)
        self.sep = sep

    def separate_numpy(self, audio: np.ndarray, sample_rate: int = 44100) -> Dict[str, np.ndarray]:
        return self.sep.separate_numpy(audio, sample_rate)


def _extract_44100_stereo(src: str, wav_path: str) -> np.ndarray:
    """用 ffmpeg 把任意音视频抽成 44.1k 立体声 float32 wav（临时文件落在输出盘）。"""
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


def separate(src: str, out_dir: str, model: str = DEFAULT_MODEL,
             two_stems: Optional[str] = None, device: str = "auto",
             progress: Optional[Callable[[str], None]] = None) -> Dict[str, str]:
    """执行 BS-RoFormer 6 分轨，返回 {stem_name: wav_path}。

    out_dir 建议建在原素材所在盘（避免占系统盘）。
    """
    import soundfile as sf

    if not backend_available():
        raise RuntimeError("未找到 audio-separator / torch，无法使用 BS-RoFormer 6 分轨；"
                           "请先运行 scripts/bootstrap.sh")

    ckpt_path, yaml_path = ensure_model(model, progress)
    t0 = time.time()
    base = os.path.splitext(os.path.basename(src))[0]
    stem_dir = os.path.join(out_dir, model, base)
    os.makedirs(stem_dir, exist_ok=True)
    tmp_wav = os.path.join(stem_dir, f"__mix_{os.getpid()}.wav")
    try:
        mix = _extract_44100_stereo(src, tmp_wav)
        if progress:
            progress(f"BS-RoFormer 分轨中（{model}，{len(mix)/44100:.1f}s，{device}）…")
        try:
            sep = _LocalBS6Separator(ckpt_path, yaml_path, device=device)
        except Exception as e:
            if device == "auto" or device == "mps":
                if progress:
                    progress(f"MPS 推理失败（{str(e)[:120]}），回退 CPU 重试…")
                sep = _LocalBS6Separator(ckpt_path, yaml_path, device="cpu")
            else:
                raise
        stems = sep.separate_numpy(mix, 44100)
    finally:
        if os.path.exists(tmp_wav):
            os.remove(tmp_wav)

    missing = [s for s in STEMS if s not in stems]
    if missing:
        raise RuntimeError(f"BS-RoFormer 输出缺少声部：{missing}（实际：{list(stems)}）")

    out: Dict[str, str] = {}
    if two_stems:
        target = two_stems.lower()
        if target not in stems:
            raise RuntimeError(f"不支持的 two-stems 目标：{two_stems}")
        other = sum(stems[s] for s in STEMS if s != target)
        for name, arr in ((target, stems[target]), ("no_" + target, other)):
            p = os.path.join(stem_dir, f"{name}.wav")
            sf.write(p, np.clip(arr, -1.0, 1.0), 44100, subtype="PCM_24")
            out[name] = p
    else:
        for s in STEMS:
            p = os.path.join(stem_dir, f"{s}.wav")
            sf.write(p, np.clip(stems[s], -1.0, 1.0), 44100, subtype="PCM_24")
            out[s] = p
    if progress:
        progress(f"分轨完成：{', '.join(out)}（{time.time() - t0:.1f}s）")
    return out


def run_cli(src: str, out_dir: str, model: str = DEFAULT_MODEL,
            two_stems: Optional[str] = None, device: str = "auto",
            progress: Optional[Callable[[str], None]] = None) -> Dict[str, str]:
    """在 toolenv Python 子进程中运行分轨（主管线可能跑在系统 Python 下）。"""
    import json
    import subprocess
    import sys

    py = os.environ.get("AUDIOCLEAN_PYTHON")
    if not py:
        env_py = os.path.expanduser("~/.workbuddy/toolenvs/audioclean/.venv/bin/python")
        py = env_py if os.path.exists(env_py) else sys.executable
    cmd = [py, os.path.abspath(__file__), src, out_dir,
           "--model", model, "--device", device]
    if two_stems:
        cmd += ["--two-stems", two_stems]
    if progress:
        progress(f"启动 BS-RoFormer 分轨子进程（{model}）…")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"BS-RoFormer 子进程失败：{tail}")
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
    if not lines:
        raise RuntimeError("BS-RoFormer 子进程未返回分轨结果")
    return json.loads(lines[-1])


def main(argv=None) -> int:
    """命令行入口：供外部脚本用 toolenv Python 调用，避免跨解释器依赖。"""
    import argparse
    import json
    p = argparse.ArgumentParser(description="BS-RoFormer 6 分轨（输出与 demucs 目录结构兼容）")
    p.add_argument("src", help="输入音频或视频")
    p.add_argument("out_dir", help="输出根目录（会在其下建 <model>/<track>/）")
    p.add_argument("--model", default=DEFAULT_MODEL, choices=list(MODEL_VARIANTS))
    p.add_argument("--device", default="auto")
    p.add_argument("--two-stems", default=None)
    args = p.parse_args(argv)
    out = separate(args.src, args.out_dir, model=args.model,
                   two_stems=args.two_stems, device=args.device,
                   progress=lambda m: print(m, flush=True))
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
