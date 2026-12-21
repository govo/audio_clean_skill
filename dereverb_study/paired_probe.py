"""配对复测：在同一批瞬态时间点上，比较源 / 上一版 / 本版 的尾音指标。

跨文件比较必须锁定同一批事件，否则"哪一段被检出为瞬态"会变，
测出来的 T60/LER 差异里混进了选点偏差。这里用源文件的瞬态作为锚点。
"""

from __future__ import annotations

import json
import sys

import numpy as np

from reverb_probe import (SR, HOP, NPERSEG, decode, stft_mag, band_env,
                          detect_onsets, fit_t60, TAIL_BAND, ONSET_BAND)


def detect_source_onsets(path: str):
    x = decode(path)
    mono = x.mean(axis=1)
    f, _, mag = stft_mag(mono)
    env = band_env(f, mag, *ONSET_BAND)
    db = 10 * np.log10(env + 1e-12)
    idx = detect_onsets(db)
    return [float(i * HOP / SR) for i in idx]


def measure(path: str, onsets, chunk_sec: float = 30.0):
    x = decode(path)
    dur = x.shape[0] / SR
    out = {}
    chunk = int(chunk_sec * SR)
    for start in range(0, x.shape[0], chunk):
        t0 = start / SR
        t1 = t0 + chunk_sec + 1.0
        want = [t for t in onsets if t0 <= t < t1]
        if not want:
            continue
        block = x[start: start + chunk + SR]
        if block.shape[0] < 2 * NPERSEG:
            continue
        f, _, mag = stft_mag(block.mean(axis=1))
        onset_env = band_env(f, mag, *ONSET_BAND)
        tail_env = band_env(f, mag, *TAIL_BAND)
        for t in want:
            i = int(round((t - t0) * SR / HOP))
            if i < 0 or i + 6 >= onset_env.shape[0]:
                continue
            j = i + int(np.argmax(onset_env[i:i + 6]))
            nd = int(0.025 * SR / HOP) + 1
            nl = int(0.300 * SR / HOP) - int(0.060 * SR / HOP)
            direct = np.sum(tail_env[j: j + nd]) / nd
            late = np.sum(tail_env[j + int(0.060 * SR / HOP): j + int(0.300 * SR / HOP)]) / nl
            if direct <= 0 or late <= 0:
                continue
            fit = fit_t60(tail_env, j)
            out[round(t, 3)] = {
                "ler_db": 10 * np.log10(late / direct + 1e-12),
                "t60": fit[0] if fit else None,
            }
    return out


def main(src, v1, v2):
    onsets = detect_source_onsets(src)
    print(f"源瞬态锚点：{len(onsets)} 个")
    data = {}
    for name, path in [("src", src), ("v1", v1), ("v2", v2)]:
        data[name] = measure(path, onsets)
        print(f"{name}: 可测 {len(data[name])} 个")
    common = sorted(set(data["src"]) & set(data["v1"]) & set(data["v2"]))
    print(f"三版共有可测事件：{len(common)}")
    rows = []
    for t in common:
        rows.append({
            "t": t,
            "ler_src": data["src"][t]["ler_db"], "ler_v1": data["v1"][t]["ler_db"],
            "ler_v2": data["v2"][t]["ler_db"],
            "t60_src": data["src"][t]["t60"], "t60_v1": data["v1"][t]["t60"],
            "t60_v2": data["v2"][t]["t60"],
        })
    for key in ("ler", "t60"):
        print(f"\n{key.upper()} 中位数：")
        for ver in ("src", "v1", "v2"):
            vals = np.array([r[f"{key}_{ver}"] for r in rows if r[f"{key}_{ver}"] is not None])
            print(f"  {ver}: {np.median(vals):+.2f}  (n={len(vals)})" if len(vals) else f"  {ver}: n/a")
    # 逐事件差值（配对）
    d_v1 = np.array([r["ler_v1"] - r["ler_src"] for r in rows])
    d_v2 = np.array([r["ler_v2"] - r["ler_src"] for r in rows])
    print(f"\nLER 相对源 Δ：v1 {np.median(d_v1):+.2f}dB / v2 {np.median(d_v2):+.2f}dB")
    rows_t = [r for r in rows if None not in (r["t60_src"], r["t60_v1"], r["t60_v2"])]
    p12 = np.array([r["t60_v1"] - r["t60_src"] for r in rows_t])
    p22 = np.array([r["t60_v2"] - r["t60_src"] for r in rows_t])
    print(f"T60 相对源 Δ：v1 {np.median(p12):+.2f}s / v2 {np.median(p22):+.2f}s")
    with open("dereverb_study/paired.json", "w", encoding="utf-8") as fp:
        json.dump(rows, fp, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
