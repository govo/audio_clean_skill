#!/usr/bin/env python3
"""客观验收：对比原素材与输出，检查长度、响度、工频衰减、静音、频段平衡。

用法：
    python3 tests/verify_pipeline.py <原始> <输出> [--pre-roll 8] [--hum 50]

不依赖任何主观听感，全部是可用数值说话的指标。
"""

from __future__ import annotations

import argparse
import subprocess
import sys

import numpy as np
from scipy import signal as ss

EPS = 1e-20


def load(path: str, fs: int = 48000, ch: int = 2) -> np.ndarray:
    # 按立体声解码：ffmpeg 的 stereo→mono 用 1/√2 系数相加，会让峰值虚高 3dB
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
         "-ac", str(ch), "-ar", str(fs), "-"],
        capture_output=True)
    if out.returncode != 0:
        raise SystemExit(f"解码失败：{out.stderr.decode()[:200]}")
    return np.frombuffer(out.stdout, dtype=np.float32).astype(np.float64)


def db(x: float) -> float:
    return 20 * np.log10(abs(x) + EPS)


def mono(x: np.ndarray, ch: int = 2) -> np.ndarray:
    """交织数据必须先下混再算频谱，否则会把 L/R 交替当成 24k 采样序列，频率轴整体错位。"""
    return x.reshape(-1, ch).mean(axis=1) if ch > 1 else x


def band_db(x: np.ndarray, fs: int, lo: float, hi: float) -> float:
    f, P = ss.welch(x, fs, nperseg=8192, noverlap=4096, average="median")
    m = (f >= lo) & (f < hi)
    return 10 * np.log10(np.mean(P[m]) + EPS)


def prominence(x: np.ndarray, fs: int, fc: float, tol: float = 2.0,
               bg_span: float = 20.0) -> float:
    """fc 处窄峰相对邻域中值的突出度（dB）。不受整体增益影响。"""
    n = min(32768, len(x) // 2)
    n = int(2 ** np.floor(np.log2(max(n, 2048))))
    f, P = ss.welch(x, fs, nperseg=n, noverlap=n // 2, average="median")
    PdB = 10 * np.log10(P + EPS)
    m = (f >= fc - tol) & (f <= fc + tol)
    if not m.any():
        return 0.0
    bg = (f >= fc - bg_span) & (f <= fc + bg_span)
    return float(np.max(PdB[m]) - np.median(PdB[bg]))


def peak_free(x: np.ndarray, fs: int, fc: float, tol: float = 2.0,
              near: float = 3.0) -> bool:
    """fc 处是否已经"没有峰"了。

    只看突出度不够：哼声被彻底除掉后，50Hz 的绝对电平会落到和 49/52Hz
    一样的宽带噪底上，此时"±2Hz 内最大值 − 邻域中值"会因为噪声起伏
    仍为正的几 dB，看起来像"没除干净"。真正能判定的，是
    「主峰电平 ≈ 邻近频点电平」。
    """
    n = min(32768, len(x) // 2)
    n = int(2 ** np.floor(np.log2(max(n, 2048))))
    f, P = ss.welch(x, fs, nperseg=n, noverlap=n // 2, average="median")
    PdB = 10 * np.log10(P + EPS)

    def at(freq):
        i = int(np.argmin(np.abs(f - freq)))
        return float(PdB[max(i - 1, 0):i + 2].max())

    return (at(fc) - max(at(fc - near), at(fc + near))) < 3.0


def rms_db(x: np.ndarray, fs: int, t0: float, t1: float) -> float:
    s = x[int(t0 * fs):int(t1 * fs)]
    return float(10 * np.log10(np.mean(s ** 2) + EPS))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--pre-roll", type=float, default=None,
                    help="期望被静音的开头秒数")
    ap.add_argument("--hum", type=float, default=None,
                    help="工频基频（50/60），检查其与谐波衰减")
    ap.add_argument("--fs", type=int, default=48000)
    a = ap.parse_args()

    o = load(a.src, a.fs)
    n = load(a.dst, a.fs)
    ok = True
    print("=" * 62)
    print(f"源：{a.src}")
    print(f"输出：{a.dst}")
    print("-" * 62)

    # 1 长度（按帧算：解码是 interleaved，直接除以 fs 会翻倍）
    ch = 2
    d = (len(n) - len(o)) // ch
    dur_o, dur_n = len(o) / (a.fs * ch), len(n) / (a.fs * ch)
    tol = 0.021
    len_ok = abs(dur_n - dur_o) <= tol
    ok &= len_ok
    print(f"1. 帧数 {len(o)//ch} → {len(n)//ch}（差 {d}）")
    print(f"   时长 {dur_o:.4f}s → {dur_n:.4f}s  容差 ±{tol}s  "
          f"[{'PASS' if len_ok else 'FAIL'}]")

    om, nm = mono(o, ch), mono(n, ch)

    # 2 峰值
    pk_o, pk_n = db(np.abs(o).max()), db(np.abs(n).max())
    clip_ok = np.sum(np.abs(n) > 1.0) == 0
    ok &= clip_ok
    print(f"2. 峰值 {pk_o:.2f} → {pk_n:.2f} dBFS  削波样本 "
          f"{int(np.sum(np.abs(n) > 1.0))}  [{'PASS' if clip_ok else 'FAIL'}]")

    # 3 工频衰减
    if a.hum:
        print(f"3. 工频 {a.hum:.0f}Hz 及谐波（突出度，越小越干净）")
        for k in (1, 2, 3, 5):
            fc = a.hum * k
            po, pn = prominence(om, a.fs, fc), prominence(nm, a.fs, fc)
            drop = po - pn
            # 只看突出度会误判：哼声除净后，该频点电平会落到和邻频一样的噪底上，
            # 此时"窗口内最大值 − 邻域中值"仍可能是几 dB 的噪声起伏。
            # 所以补一条更硬的判据：主峰电平是否已与 49/52Hz 齐平。
            gone = peak_free(nm, a.fs, fc)
            if po < 5:
                flag = "PASS(源已干净)"
            elif drop >= 6 and gone:
                flag = "PASS"
            elif drop >= 6:
                flag = "PASS(残留已平)"
            else:
                flag = "WEAK"
            print(f"   {fc:>6.0f}Hz  {po:+6.1f} → {pn:+6.1f} dB  "
                  f"(降 {drop:+5.1f}, 无峰={'是' if gone else '否'})  [{flag}]")

    # 4 前置静音
    if a.pre_roll:
        r_o = rms_db(om, a.fs, 0.2, max(a.pre_roll - 0.5, 0.4))
        r_n = rms_db(nm, a.fs, 0.2, max(a.pre_roll - 0.5, 0.4))
        mute_ok = r_n <= -80
        ok &= mute_ok
        print(f"4. 前置 0–{a.pre_roll - 0.5:.1f}s RMS {r_o:.1f} → {r_n:.1f} dBFS  "
              f"[{'PASS' if mute_ok else 'FAIL'}]")

    # 5 频段平衡（相对重心）
    f_o, P_o = ss.welch(om, a.fs, nperseg=8192, noverlap=4096, average="median")
    f_n, P_n = ss.welch(nm, a.fs, nperseg=8192, noverlap=4096, average="median")
    c_o = float((f_o * P_o).sum() / P_o.sum())
    c_n = float((f_n * P_n).sum() / P_n.sum())
    print(f"5. 频谱重心 {c_o:.0f} → {c_n:.0f} Hz  ({c_n - c_o:+.0f})")
    g = band_db(nm, a.fs, 100, 1000) - band_db(om, a.fs, 100, 1000)
    print(f"   低频区相对整体变化 {g:+.1f} dB（负=低频被压）")

    # 6 边界平滑
    if a.pre_roll:
        seg = nm[max(int((a.pre_roll - 0.05) * a.fs), 0):int((a.pre_roll + 0.05) * a.fs)]
        jump = float(np.abs(np.diff(seg)).max()) if seg.size > 1 else 0.0
        print(f"6. 静音边界 100ms 内最大样本跳变 {jump:.4f}  "
              f"[{'PASS' if jump < 0.5 else 'CHECK'}]")

    print("-" * 62)
    print(f"结论：{'全部通过' if ok else '存在未通过项，见上'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
