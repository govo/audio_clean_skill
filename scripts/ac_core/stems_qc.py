"""分轨质检（六分轨）：任何 6 分轨结果在落盘 / 复用前都必须过这一关。

背景（踩过的坑）：
    本机 BS-RoFormer 6 分轨模型（bs_6stem_fixed）在一段真实的排练录音上
    0–62.5s 整段塌陷——`vocals` 轨是数字静音（≈ -128 dBFS），整段人声连同伴奏
    被整块并进了 `other` 轨（other ≈ 原始混音）。旧脚本对此**没有任何校验**，
    把错误分轨直接落盘、后续清理/均衡全部建立在错误分轨上，导致：
      · 前段人声怎么加 --vocal-comp / --vocal-level / --vocal-boost 都没反应（加在空轨上）
      · other 被当「观众/房间声」压低、高通，前段直接埋掉

判定逻辑（按 1s 块）：
    塌陷块 = 该块 mix(六轨之和) 有能量(>-45dBFS)
             且 vocals 近似静音(<-65dBFS)
             且 other 占 mix 能量 > 99%（share > -3dB，即 other ≈ 整段混音）
    连续塌陷 >= min_span 秒 → 判为塌陷区段 → 该次分轨不合格。

正常情况（含纯器乐前奏）：前奏 vocals 也可以是静音，但那时 other 只占混音的一小部分
（鼓/吉他/贝斯各在其位），不会触发。
"""

from __future__ import annotations

from typing import Dict, List, Optional

import numpy as np

SIX_STEMS = ("drums", "bass", "other", "vocals", "guitar", "piano")

# 默认阈值
BLOCK_SEC = 1.0
ACTIVE_DB = -45.0      # mix 块有能量
DEAD_DB = -65.0        # vocals 块近似静音
SHARE_DB = -3.0        # other 占 mix 能量比（other / mix）> -3dB ≈ >99%
MIN_SPAN_SEC = 8.0     # 连续多少秒算塌陷


def _block_levels(path: str, block_sec: float = BLOCK_SEC) -> np.ndarray:
    """按块算 dBFS 电平（各声道能量平均）。"""
    try:
        import soundfile as sf
        x, fs = sf.read(path, always_2d=True, dtype="float32")
    except ImportError:
        import subprocess
        from . import media
        fs = media.probe(path).sample_rate
        ch = media.probe(path).channels
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le", "-acodec", "pcm_f32le",
             "-ac", str(ch), "-"], capture_output=True)
        if p.returncode != 0:
            raise RuntimeError(f"ffmpeg 读取失败：{p.stderr.decode(errors='replace')[-300:]}")
        x = np.frombuffer(p.stdout, dtype="<f4").reshape(-1, ch)
    b = max(1, int(round(block_sec * fs)))
    n = len(x) // b
    if n <= 0:
        return np.full(1, -140.0)
    x = x[: n * b].reshape(n, b, x.shape[1]).astype(np.float64)
    e = np.mean(x ** 2, axis=(1, 2))
    return 10.0 * np.log10(e + 1e-14)


def _runs(mask: np.ndarray) -> List[tuple]:
    """把布尔序列压成 [(start_idx, end_idx_exclusive), ...]（允许 1 块空洞桥接）。"""
    idx = np.flatnonzero(mask)
    if idx.size == 0:
        return []
    runs = []
    s = p = int(idx[0])
    for i in idx[1:]:
        i = int(i)
        if i - p <= 2:      # 中间最多空 1 块，仍算同一段
            p = i
        else:
            runs.append((s, p + 1))
            s = p = i
    runs.append((s, p + 1))
    return runs


def check_six_stems(stems: Dict[str, str], block_sec: float = BLOCK_SEC,
                    active_db: float = ACTIVE_DB, dead_db: float = DEAD_DB,
                    share_db: float = SHARE_DB,
                    min_span_sec: float = MIN_SPAN_SEC) -> dict:
    """校验六分轨结果。返回报告 dict：

    {
      "ok": bool,
      "issues": [...],                # 阻塞性问题（不通过）
      "warnings": [...],              # 提示（不阻塞）
      "collapsed_spans": [{"start": 0.0, "end": 62.5, "reason": "..."}],
      "stems": {name: {"rms_db":..., "active_ratio":...}},
    }
    """
    report: dict = {"ok": False, "issues": [], "warnings": [],
                    "collapsed_spans": [], "stems": {}}
    missing = [s for s in SIX_STEMS if s not in stems]
    if missing:
        report["issues"].append(f"缺少分轨：{', '.join(missing)}")
        return report
    missing_files = [s for s in SIX_STEMS if not stems.get(s) or not __import__("os").path.isfile(stems[s])]
    if missing_files:
        report["issues"].append(f"分轨文件不存在：{', '.join(missing_files)}")
        return report

    try:
        lv = {s: _block_levels(stems[s], block_sec) for s in SIX_STEMS}
    except Exception as e:  # noqa: BLE001
        report["issues"].append(f"分轨读取失败：{e}")
        return report

    n = min(len(v) for v in lv.values())
    lv = {s: v[:n] for s, v in lv.items()}
    power = sum(10.0 ** (lv[s] / 10.0) for s in SIX_STEMS)
    mix_db = 10.0 * np.log10(power + 1e-14)

    active = mix_db > active_db
    v_dead = lv["vocals"] < dead_db
    share = lv["other"] - mix_db                       # other 相对 mix（dB）
    suspect = active & v_dead & (share > share_db)

    # 各轨画像
    for s in SIX_STEMS:
        report["stems"][s] = {
            "rms_db": round(float(10.0 * np.log10(np.mean(10.0 ** (lv[s] / 10.0)) + 1e-14)), 1),
            "active_ratio": round(float(np.mean(lv[s] > dead_db)), 3),
        }

    spans = []
    for a, b in _runs(suspect):
        dur = (b - a) * block_sec
        if dur >= min_span_sec:
            sh_med = float(np.median(share[a:b]))
            spans.append({
                "start": round(a * block_sec, 1),
                "end": round(b * block_sec, 1),
                "reason": (f"vocals≈静音（{np.median(lv['vocals'][a:b]):.0f}dBFS），"
                           f"other 占混音能量 {100.0 * 10.0 ** (sh_med / 10.0):.1f}%"
                           f"（{sh_med:+.1f}dB）→ 整段人声+伴奏被并进 other"),
            })
    report["collapsed_spans"] = spans
    if spans:
        desc = "、".join(f"{sp['start']:.1f}–{sp['end']:.1f}s" for sp in spans)
        report["issues"].append(
            f"6 分轨塌陷：{desc} 的 vocals 轨近似静音、内容被并进 other（错误分轨，拒绝使用）")
    else:
        report["ok"] = True

    # 提示级：整曲完全没有可用人声（可能是纯器乐，也可能是另一类失败）
    if not spans and active.sum() * block_sec >= 20.0:
        vocal_active = np.mean(active & (lv["vocals"] > -60.0))
        if vocal_active < 0.01:
            report["warnings"].append("整曲未检出人声轨能量（纯器乐属正常；若确有人声，请人工复核）")
    return report


def summarize(report: dict, max_chars: int = 300) -> str:
    """把报告压成一行人话，用于日志 / manifest。"""
    parts = []
    if report.get("ok"):
        parts.append("分轨质检通过")
    else:
        parts.append("分轨质检未通过：" + "；".join(report.get("issues") or []))
    for sp in report.get("collapsed_spans") or []:
        parts.append(f"塌陷区段 {sp['start']:.1f}–{sp['end']:.1f}s")
    for w in report.get("warnings") or []:
        parts.append("提示：" + w)
    s = "；".join(parts)
    return s[:max_chars]
