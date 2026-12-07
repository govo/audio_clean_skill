#!/usr/bin/env python3
"""验证「分轨 → 逐轨处理 → 重混」代码路径（不依赖 demucs）。

用带通滤波把一段真实素材拆成 6 个「假分轨」（44.1kHz，模拟 demucs 输出格式），
然后跑真实的 render_stems + finalize，检查：
  - 样本数/时长是否守恒（这是最容易出错的地方）
  - 输出是否无 NaN/Inf、峰值合理
  - 重混权重是否真的生效

它验证的是**管线正确性**，不是分离质量（分离质量由 demucs 模型决定）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile

import numpy as np
import scipy.io.wavfile as wf
from scipy import signal as ss

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from ac_core import media, pipeline          # noqa: E402
from ac_core.analyze import diagnose          # noqa: E402
from ac_core.plan import build_plan           # noqa: E402

STEM_BANDS = {
    "drums":  (35, 250),
    "bass":   (35, 280),
    "other":  (200, 6000),
    "vocals": (150, 5000),
    "guitar": (250, 5000),
    "piano":  (150, 4000),
}


def load(path: str, fs: int, ch: int = 2) -> np.ndarray:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
         "-ac", str(ch), "-ar", str(fs), "-"], capture_output=True)
    return np.frombuffer(out.stdout, dtype=np.float32).reshape(-1, ch).copy()


def main() -> int:
    src = os.path.join(HERE, "fixtures", "band_with_hum.wav")
    if not os.path.exists(src):
        print("缺少测试素材，请先运行 tests 生成脚本")
        return 1

    tmp = tempfile.mkdtemp(prefix="stemtest_")
    clip = os.path.join(tmp, "clip.wav")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-t", "12",
                    "-c:a", "pcm_s16le", clip], check=True)

    diag = diagnose(clip, verbose=False)
    plan = build_plan(diag)

    # 造 6 个 44.1k 假分轨（模拟 demucs 输出格式与目录结构）
    fs = 44100
    x = load(clip, fs)
    stem_dir = os.path.join(tmp, "stems", pipeline.DEMUCS_MODEL, "clip")
    os.makedirs(stem_dir, exist_ok=True)
    stems = {}
    for name, (lo, hi) in STEM_BANDS.items():
        sos = ss.butter(3, [lo, hi], btype="band", fs=fs, output="sos")
        y = ss.sosfilt(sos, x, axis=0).astype(np.float32)
        p = os.path.join(stem_dir, f"{name}.wav")
        wf.write(p, fs, (np.clip(y, -1, 1) * 32767).astype(np.int16))
        stems[name] = p
    print(f"假分轨已生成：{', '.join(stems)}")

    raw = os.path.join(tmp, "mix.f32")
    info = pipeline.render_stems(stems, diag, plan, raw, stems_weight=0.85)
    print(f"渲染完成：{info}")

    out = os.path.join(tmp, "out.wav")
    pipeline.finalize(clip, raw, out, diag, plan,
                      raw_sample_rate=info.get("raw_sample_rate"),
                      extra_gain_db=0.0)

    src_len = int(round(media.probe(clip).duration * 48000))
    dst_len = int(round(media.probe(out).duration * 48000))
    y = load(out, 48000, 2)  # 必须按立体声测：-ac 1 会让峰值虚高 3dB

    ok = True
    print("-" * 56)
    print(f"源样本 {src_len} → 输出样本 {dst_len}（差 {dst_len - src_len}）")
    if abs(dst_len - src_len) > 48:
        ok = False
        print("✗ 长度不符合契约")
    else:
        print("✓ 长度一致（±1ms）")

    if not np.all(np.isfinite(y)):
        ok = False
        print("✗ 输出含 NaN/Inf")
    else:
        pk = 20 * np.log10(np.abs(y).max() + 1e-12)
        print(f"✓ 无 NaN/Inf，峰值 {pk:.1f} dBFS")
        if pk > 0.5:
            ok = False
            print("✗ 峰值超过 0dBFS")

    # 权重生效检查：weight=0 时应≈纯原始处理，weight=1 时应更接近纯分轨和
    print("-" * 56)
    raw2 = os.path.join(tmp, "mix_w0.f32")
    pipeline.render_stems(stems, diag, plan, raw2, stems_weight=0.0)
    a = np.fromfile(raw, dtype=np.float32)
    b = np.fromfile(raw2, dtype=np.float32)
    n = min(a.size, b.size)
    delta = 20 * np.log10(np.abs(a[:n] - b[:n]).mean() + 1e-12)
    print(f"权重 0 vs 0.85 的差异量级 {delta:.1f} dBFS → "
          f"{'✓ 权重生效' if delta > -40 else '✗ 权重可能无效'}")

    print("-" * 56)
    print("结论：" + ("分轨重混管线路由正确" if ok else "存在问题"))
    print(f"（临时文件：{tmp}）")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
