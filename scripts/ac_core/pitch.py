"""人声音高修正（仅用户明确要求时启用）：基于开源 WORLD 声码器（pyworld）。

为什么用 WORLD（Morise 等，开源声码器，唱见合成/修音标准工具之一）：
  · harvest 估基频、CheapTrick 估频谱包络、D4C 估非周期成分；
  · **只改 f0 基频曲线，不动频谱包络** → 共振峰/音色基本不变，不会「修完像换了个人」；
  · 不改变时长（样本数逐一核对），满足本 Skill「绝不改速度/时间轴」的硬约束。

落点：只作用 **vocals 人声轨**（分轨后的干声轨），乐器轨一律不动。
依赖：toolenv 里的 pyworld + soundfile（scripts/bootstrap.sh 安装）；主管线可能跑在
系统 Python 下，所以这里用子进程 + `python ac_core/pitch.py ...` 的方式调用。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import warnings
from typing import Dict, List, Optional

SCALE_INTERVALS = {
    "chromatic": tuple(range(12)),
    "major": (0, 2, 4, 5, 7, 9, 11),
    "minor": (0, 2, 3, 5, 7, 8, 10),
}
_NOTE_PC = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def parse_key(key) -> Optional[int]:
    """把 C / F# / Bb 这类调名转成音级 0–11；空值返回 None。"""
    if key is None:
        return None
    s = str(key).strip()
    if not s:
        return None
    tok = s[0].upper()
    if tok not in _NOTE_PC:
        raise ValueError(f"看不懂的调名：{key!r}（应像 C、F#、Bb 这样）")
    rest = s[1:].strip().lower().replace("♯", "#").replace("♭", "b")
    pc = _NOTE_PC[tok]
    if rest in ("#", "sharp"):
        pc += 1
    elif rest in ("b", "flat"):
        pc -= 1
    elif rest:
        raise ValueError(f"看不懂的调名：{key!r}（应像 C、F#、Bb 这样）")
    return pc % 12


def allowed_pitch_classes(scale: str = "chromatic", key=None) -> List[int]:
    scale = (scale or "chromatic").lower()
    if scale not in SCALE_INTERVALS:
        raise ValueError(f"不支持的音阶：{scale!r}（chromatic / major / minor）")
    if scale == "chromatic" or not key:
        return list(range(12))
    root = parse_key(key)
    return sorted({(root + iv) % 12 for iv in SCALE_INTERVALS[scale]})


def _note_name(pc: int) -> str:
    names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
    return names[int(pc) % 12]


def worker_python() -> str:
    py = os.environ.get("AUDIOCLEAN_PYTHON")
    if py and os.path.exists(py):
        return py
    base = os.path.expanduser("~/.workbuddy/toolenvs/audioclean")
    for bindir in (os.path.join(".venv", "bin"), "bin"):
        cand = os.path.join(base, bindir, "python")
        if os.path.exists(cand):
            return cand
    return sys.executable


_DEP_CACHE: Dict[str, Optional[str]] = {}


def worker_problem(py: Optional[str] = None) -> Optional[str]:
    """返回子进程环境缺什么（None = 可用）。结果按解释器缓存。"""
    py = py or worker_python()
    if py in _DEP_CACHE:
        return _DEP_CACHE[py]
    try:
        p = subprocess.run([py, "-c", "import pyworld, soundfile, numpy"],
                           capture_output=True, text=True, timeout=60)
        prob = None if p.returncode == 0 else (
            "音高修正依赖不可用（缺 pyworld / soundfile）：请重新运行 "
            "`python3 scripts/audioclean.py bootstrap`")
    except Exception as e:
        prob = f"音高修正子进程启动失败：{type(e).__name__}: {e}"
    _DEP_CACHE[py] = prob
    return prob


def _cfg_key(cfg: dict) -> str:
    keep = {k: cfg.get(k) for k in (
        "preset", "strength", "smooth_ms", "note_smooth_ms", "hysteresis",
        "max_shift_semitones", "frame_period_ms", "scale", "key")}
    return json.dumps(keep, sort_keys=True, ensure_ascii=False)


def _read_sidecar(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _write_sidecar(path: str, data: dict) -> None:
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass


def correct_vocals(src: str, dst: str, cfg: dict, log=None) -> dict:
    """对 vocals 轨做音高修正，产物写到 dst（等长、同采样率/声道）；返回统计。

    同参数 + 同源文件命中缓存时直接复用 dst（报告重跑/保真档重渲不必重算）。
    失败抛 RuntimeError；调用方负责降级并如实写进报告。
    """
    scale = (cfg.get("scale") or "chromatic").lower()
    key = cfg.get("key")
    allowed_pitch_classes(scale, key)

    side = dst + ".json"
    st = os.stat(src)
    cache = _read_sidecar(side)
    if (os.path.isfile(dst) and cache.get("cfg_key") == _cfg_key(cfg)
            and cache.get("src_size") == st.st_size
            and cache.get("src_mtime_ns") == st.st_mtime_ns
            and cache.get("stats", {}).get("applied")):
        out = dict(cache["stats"])
        out["cached"] = True
        return out

    prob = worker_problem()
    if prob:
        raise RuntimeError(prob)

    py = worker_python()
    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    cmd = [
        py, os.path.abspath(__file__), src, dst,
        "--preset", str(cfg.get("preset", "medium")),
        "--strength", str(float(cfg.get("strength", 0.85))),
        "--smooth-ms", str(float(cfg.get("smooth_ms", 35.0))),
        "--note-smooth-ms", str(float(cfg.get("note_smooth_ms", 35.0))),
        "--hysteresis", str(float(cfg.get("hysteresis", 0.12))),
        "--max-shift", str(float(cfg.get("max_shift_semitones", 1.0))),
        "--frame-period-ms", str(float(cfg.get("frame_period_ms", 5.0))),
        "--scale", scale,
        "--key", str(key or ""),
    ]
    if log:
        log(f"      人声音高修正（{cfg.get('preset', 'medium')}，WORLD）分析中…")
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise RuntimeError(f"音高修正失败：{tail}")
    lines = [ln.strip() for ln in proc.stdout.splitlines()
             if ln.strip().startswith("{") and ln.strip().endswith("}")]
    if not lines:
        raise RuntimeError("音高修正子进程没有返回结果")
    stats = json.loads(lines[-1])
    if stats.get("applied"):
        stats["cached"] = False
        _write_sidecar(side, {"cfg_key": _cfg_key(cfg), "src_size": st.st_size,
                              "src_mtime_ns": st.st_mtime_ns, "stats": stats})
    else:
        try:
            if os.path.exists(dst):
                os.remove(dst)
        except OSError:
            pass
    return stats


# --------------------------------------------------------------------------
# 子进程侧：WORLD 分析 → 只修 f0 曲线 → 重建（保留频谱包络/共振峰/时长）
# --------------------------------------------------------------------------

def _nearest_allowed(midi, pcs):
    import numpy as np
    pcs = np.asarray(pcs, dtype=np.float64)
    m = midi[:, None]
    cand = pcs[None, :] + 12.0 * np.round((m - pcs[None, :]) / 12.0)
    d = np.abs(m - cand)
    j = d.argmin(axis=1)
    return cand[np.arange(len(midi)), j], d[np.arange(len(midi)), j]


def _correct_f0(f0, frame_period_ms: float, cfg: dict):
    import numpy as np
    from scipy.ndimage import median_filter
    from scipy.signal.windows import hann

    strength = float(cfg.get("strength", 0.85))
    smooth_ms = float(cfg.get("smooth_ms", 35.0))
    note_smooth_ms = float(cfg.get("note_smooth_ms", 35.0))
    hyst = float(cfg.get("hysteresis", 0.12))
    max_shift = float(cfg.get("max_shift_semitones", 1.0))
    pcs = allowed_pitch_classes(cfg.get("scale", "chromatic"), cfg.get("key"))

    n = len(f0)
    voiced = f0 > 0
    stats = {"frames_total": int(n), "frames_voiced": int(voiced.sum()),
             "voiced_ratio": round(float(voiced.mean()) if n else 0.0, 3)}
    if voiced.sum() < 20:
        return f0.copy(), stats, False

    idx = np.arange(n)
    midi = np.zeros(n)
    midi[voiced] = 69.0 + 12.0 * np.log2(f0[voiced] / 440.0)
    midi_f = np.interp(idx, idx[voiced], midi[voiced])

    win = max(3, int(round(note_smooth_ms / frame_period_ms)) | 1)
    med = median_filter(midi_f, size=win, mode="nearest")
    near, dist = _nearest_allowed(med, pcs)

    target = np.empty(n)
    cur = near[0]
    for i in range(n):
        if near[i] != cur and dist[i] + hyst < abs(med[i] - cur):
            cur = near[i]
        target[i] = cur

    dev = np.clip(target - midi, -max_shift, max_shift)
    corr = dev * strength
    corr[~voiced] = 0.0

    w = max(1, int(round(smooth_ms / frame_period_ms)))
    if w > 1:
        corr_f = np.interp(idx, idx[voiced], corr[voiced])
        ker = hann(w + 2)[1:-1]
        ker = ker / ker.sum()
        pad = w // 2
        corr = np.convolve(np.pad(corr_f, (pad, w - 1 - pad), mode="edge"),
                           ker, mode="valid")
        corr[~voiced] = 0.0

    new_f0 = f0.copy()
    new_f0[voiced] = f0[voiced] * 2.0 ** (corr[voiced] / 12.0)

    new_midi = np.zeros(n)
    new_midi[voiced] = 69.0 + 12.0 * np.log2(new_f0[voiced] / 440.0)
    near_after, _ = _nearest_allowed(np.clip(new_midi, 0.0, 200.0), pcs)
    dev_before = np.abs(midi - target) * 100.0
    dev_after = np.abs(new_midi - near_after) * 100.0
    shift_c = corr[voiced] * 100.0
    moved = voiced & (np.abs(corr) > 0.0002)

    stats.update({
        "frames_corrected": int(moved.sum()),
        "mean_abs_cents_before": round(float(dev_before[voiced].mean()), 1),
        "mean_abs_cents_after": round(float(dev_after[voiced].mean()), 1),
        "median_shift_cents": round(float(np.median(shift_c)), 1),
        "p95_abs_shift_cents": round(float(np.percentile(np.abs(shift_c), 95)), 1),
        "max_shift_cents": round(float(np.abs(shift_c).max()), 1),
    })
    improved = (stats["mean_abs_cents_before"] - stats["mean_abs_cents_after"]) >= 0.5
    return new_f0, stats, improved


def _run_worker(args) -> int:
    warnings.filterwarnings("ignore")
    import numpy as np
    import pyworld as pw
    import soundfile as sf

    cfg = {
        "preset": args.preset,
        "strength": args.strength,
        "smooth_ms": args.smooth_ms,
        "note_smooth_ms": args.note_smooth_ms,
        "hysteresis": args.hysteresis,
        "max_shift_semitones": args.max_shift,
        "scale": args.scale,
        "key": (args.key or "").strip() or None,
    }
    allowed_pitch_classes(cfg["scale"], cfg["key"])

    x, fs = sf.read(args.src, dtype="float64", always_2d=True)
    n = x.shape[0]
    result = {"applied": False, "engine": "WORLD vocoder (pyworld)",
              "preset": cfg["preset"], "scale": cfg["scale"], "key": cfg["key"]}
    if n < int(0.2 * fs):
        result["reason"] = "人声轨太短，未做音高修正"
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    mono = x.mean(axis=1)
    fp = float(args.frame_period_ms)
    f0, t = pw.harvest(mono, fs, f0_floor=args.f0_floor, f0_ceil=args.f0_ceil,
                       frame_period=fp)
    new_f0, stats, improved = _correct_f0(f0, fp, cfg)
    result.update(stats)
    if stats.get("voiced_ratio", 0.0) < 0.02:
        result["reason"] = "人声轨里没有检测到稳定的演唱音高（可能这一段没人唱）"
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0
    if not improved:
        result["reason"] = (
            f"人声已在调上（平均音准偏差 {stats.get('mean_abs_cents_before', 0):.1f} 音分），未做改动")
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return 0

    out = np.empty_like(x)
    for c in range(x.shape[1]):
        ch_x = np.ascontiguousarray(x[:, c])
        sp = pw.cheaptrick(ch_x, f0, t, fs)
        ap = pw.d4c(ch_x, f0, t, fs)
        y = pw.synthesize(new_f0, sp, ap, fs, fp)
        del sp, ap
        if len(y) < n:
            y = np.pad(y, (0, n - len(y)))
        out[:, c] = y[:n]
    if not np.all(np.isfinite(out)):
        raise RuntimeError("WORLD 重建输出含非有限值")

    rms_in = float(np.sqrt(np.mean(x ** 2)) + 1e-12)
    rms_out = float(np.sqrt(np.mean(out ** 2)) + 1e-12)
    level_db = 20.0 * np.log10(rms_out / rms_in)
    if not np.isfinite(level_db) or abs(level_db) > 6.0:
        raise RuntimeError(f"重建后电平异常（{level_db:+.1f}dB），拒绝输出")
    result["level_change_db"] = round(level_db, 2)

    sf.write(args.dst, out.astype(np.float32), fs, subtype="FLOAT")
    info = sf.info(args.dst)
    if info.frames != n:
        raise RuntimeError(f"输出样本数与输入不一致（{info.frames} vs {n}）")
    result["applied"] = True
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="人声音高修正子进程（WORLD / pyworld）")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--preset", default="medium")
    p.add_argument("--strength", type=float, default=0.85)
    p.add_argument("--smooth-ms", type=float, default=35.0)
    p.add_argument("--note-smooth-ms", type=float, default=35.0)
    p.add_argument("--hysteresis", type=float, default=0.12)
    p.add_argument("--max-shift", type=float, default=1.0)
    p.add_argument("--frame-period-ms", type=float, default=5.0)
    p.add_argument("--scale", default="chromatic", choices=list(SCALE_INTERVALS))
    p.add_argument("--key", default="")
    p.add_argument("--f0-floor", type=float, default=65.0)
    p.add_argument("--f0-ceil", type=float, default=1000.0)
    args = p.parse_args(argv)
    return _run_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
