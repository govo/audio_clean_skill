"""盲测混响/反射：不用参考干声，只从录音里找"直达声之后的尾音"。

指标
----
1. 尾音/直达比 LER：以高频瞬态起音为锚（3–9kHz，鼓/拨弦/辅音最锋利），
   比较 0–25ms（直达+早期）与 60–300ms（反射尾巴）在 1–4kHz 的能量
2. 衰减时间 T60：起音后能量从 -5dB 掉到 -25dB 的斜率拟合（R²>0.9 才收）
3. 双声道相干：尾音段 200–2000Hz 的 L/R 相干性，越低越接近扩散场（反射主导）
4. 填充率 fill：每 5 秒内 500–2kHz 的 P20/P95 能量比（dB）。
   干声在乐句间会掉下去；混响把间隙"填满"，fill 越高说明房间尾巴越厚
5. 分段地图：每 5 秒的 LER/T60/fill，指出"哪几段反射过多"

诚实的局限：音乐本身的自然衰减与房间混响在盲测里无法完全分离；
指标用于相对比较与定位问题段，不宣称是精确 RT60。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import numpy as np

SR = 48000
CH = 2
NPERSEG = 2048
HOP = 512
ONSET_BAND = (3000, 9000)
TAIL_BAND = (1000, 4000)


def decode(path: str, sr: int = SR, ch: int = CH) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-f", "f32le",
           "-acodec", "pcm_f32le", "-ac", str(ch), "-ar", str(sr), "-"]
    raw = subprocess.run(cmd, stdout=subprocess.PIPE, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, ch)


def stft_mag(x: np.ndarray):
    from scipy import signal as ss
    f, t, Z = ss.stft(x, fs=SR, nperseg=NPERSEG, noverlap=NPERSEG - HOP,
                      window="hann", padded=True, boundary=None)
    return f, t, np.abs(Z)


def band_env(f: np.ndarray, mag: np.ndarray, lo: float, hi: float) -> np.ndarray:
    sel = (f >= lo) & (f <= hi)
    return np.sum(mag[sel] ** 2, axis=0)


def detect_onsets(env_db: np.ndarray, thr: float = 4.0, min_gap: int = 10) -> np.ndarray:
    k = 4
    base = np.convolve(env_db, np.ones(k) / k, mode="full")[: len(env_db)]
    rise = env_db - base
    cand = np.where(rise > thr)[0]
    picked = []
    for i in cand:
        if not picked or i - picked[-1] >= min_gap:
            picked.append(int(i))
        elif env_db[i] > env_db[picked[-1]]:
            picked[-1] = int(i)
    return np.array(picked, dtype=int)


def fit_t60(env_lin: np.ndarray, peak: int, max_frames: int = 60):
    seg = env_lin[peak: peak + max_frames]
    if len(seg) < 8:
        return None
    db = 10 * np.log10(seg + 1e-12)
    db = np.convolve(db, np.ones(3) / 3, mode="same")
    hi = db[0] - 5.0
    lo = db[0] - 25.0
    i5 = np.argmax(db <= hi)
    i25 = np.argmax(db <= lo)
    if db[0] <= hi or i25 <= i5 or i25 - i5 < 4:
        return None
    idx = np.arange(i5, i25)
    y = db[idx]
    A = np.vstack([idx, np.ones(len(idx))]).T
    slope, intercept = np.linalg.lstsq(A, y, rcond=None)[0]
    if slope >= -0.5 or slope <= -1200.0:
        return None
    pred = A @ np.array([slope, intercept])
    ss_res = np.sum((y - pred) ** 2)
    ss_tot = np.sum((y - y.mean()) ** 2) + 1e-12
    r2 = 1 - ss_res / ss_tot
    if r2 < 0.9:
        return None
    t60 = 60.0 / (-slope) * (HOP / SR)
    if not (0.03 < t60 < 2.0):
        return None
    return float(t60), float(r2)


def coherence_late(Lm: np.ndarray, Rm: np.ndarray, f: np.ndarray, i0: int, i1: int):
    sel = (f >= 200) & (f <= 2000)
    a = Lm[sel, i0:i1].ravel()
    b = Rm[sel, i0:i1].ravel()
    den = np.sqrt(np.sum(a ** 2) * np.sum(b ** 2)) + 1e-12
    return float(abs(np.sum(a * b)) / den)


def main(path: str, out_json: str):
    print(f"解码 {path} ...", flush=True)
    x = decode(path)
    dur = x.shape[0] / SR
    print(f"时长 {dur:.1f}s", flush=True)

    events = []
    fill = {}
    chunk_sec = 30.0
    chunk = int(chunk_sec * SR)

    for start in range(0, x.shape[0], chunk):
        block = x[start: start + chunk + SR]
        if block.shape[0] < 2 * NPERSEG:
            break
        mono = block.mean(axis=1)
        f, t, mag = stft_mag(mono)
        _, _, magL = stft_mag(block[:, 0])
        _, _, magR = stft_mag(block[:, 1])
        onset_env = band_env(f, mag, ONSET_BAND[0], ONSET_BAND[1])
        tail_env = band_env(f, mag, TAIL_BAND[0], TAIL_BAND[1])
        fill_env = band_env(f, mag, 500, 2000)
        db = 10 * np.log10(onset_env + 1e-12)
        onsets = detect_onsets(db)
        block_t0 = start / SR

        # 每 5 秒的填充率（P20/P95）
        rmswin = int(2.0 * SR / HOP)
        for k0 in range(0, mag.shape[1], rmswin):
            i0, i1 = k0, min(k0 + rmswin, mag.shape[1])
            if i1 - i0 < rmswin // 2:
                continue
            seg = 10 * np.log10(fill_env[i0:i1] + 1e-12)
            p20, p95 = np.percentile(seg, 20), np.percentile(seg, 95)
            key = int((block_t0 + k0 * HOP / SR) // 5)
            fill.setdefault(key, []).append(float(p95 - p20))

        n_on = len(onset_env)
        for i in onsets:
            if i + 6 >= n_on:
                continue
            j = i + int(np.argmax(onset_env[i:i + 6]))
            nd = int(0.025 * SR / HOP) + 1
            nl = int(0.300 * SR / HOP) - int(0.060 * SR / HOP)
            direct = np.sum(tail_env[j: j + nd]) / nd
            late = np.sum(tail_env[j + int(0.060 * SR / HOP): j + int(0.300 * SR / HOP)]) / nl
            if direct <= 0 or late <= 0:
                continue
            # 按「单位时间功率」比，避免窗口长短造成的偏差（否则恒定为 +9.8dB）
            ler_db = 10 * np.log10(late / direct + 1e-12)
            fit = fit_t60(tail_env, j)
            coh = coherence_late(magL, magR, f, j + 6, j + 28)
            ev_t = block_t0 + j * HOP / SR
            if ev_t > dur - 0.35:
                continue
            events.append({
                "t": round(ev_t, 3),
                "ler_db": round(float(ler_db), 2),
                "t60": round(fit[0], 3) if fit else None,
                "coh": round(coh, 3),
            })

    win = 5.0
    seg_stats, seg_fill = {}, {}
    for ev in events:
        seg_stats.setdefault(int(ev["t"] // win), []).append(ev)
    for k, vals in fill.items():
        seg_fill[k] = float(np.median(vals))

    rows = []
    for k in sorted(set(seg_stats) | set(seg_fill)):
        evs = seg_stats.get(k, [])
        ler = np.array([e["ler_db"] for e in evs])
        t60 = np.array([e["t60"] for e in evs if e["t60"]])
        coh = np.array([e["coh"] for e in evs])
        rows.append({
            "start": k * win,
            "end": k * win + win,
            "n": len(evs),
            "ler_med": round(float(np.median(ler)), 1) if len(ler) else None,
            "t60_med": round(float(np.median(t60)), 2) if len(t60) else None,
            "coh_med": round(float(np.median(coh)), 2) if len(coh) else None,
            "fill_db": round(seg_fill[k], 1) if k in seg_fill else None,
        })

    all_ler = np.array([e["ler_db"] for e in events])
    all_t60 = np.array([e["t60"] for e in events if e["t60"]])
    all_coh = np.array([e["coh"] for e in events])
    all_fill = np.array([r["fill_db"] for r in rows if r["fill_db"] is not None])
    summary = {
        "file": os.path.basename(path),
        "duration_sec": round(dur, 1),
        "onsets": len(events),
        "ler_db_median": round(float(np.median(all_ler)), 1) if len(all_ler) else None,
        "ler_db_p90": round(float(np.percentile(all_ler, 90)), 1) if len(all_ler) else None,
        "t60_median_sec": round(float(np.median(all_t60)), 2) if len(all_t60) else None,
        "t60_p90_sec": round(float(np.percentile(all_t60, 90)), 2) if len(all_t60) else None,
        "coherence_median": round(float(np.median(all_coh)), 2) if len(all_coh) else None,
        "fill_db_median": round(float(np.median(all_fill)), 1) if len(all_fill) else None,
        "segments": rows,
        "events": events,
    }
    with open(out_json, "w", encoding="utf-8") as fp:
        json.dump(summary, fp, ensure_ascii=False, indent=2)
    print(json.dumps({k: v for k, v in summary.items()
                      if k not in ("segments", "events")}, ensure_ascii=False, indent=2))
    ranked = sorted([r for r in rows if r["ler_med"] is not None],
                    key=lambda r: -(r["ler_med"] or -99))[:12]
    print("\n反射占比最高的 12 段：")
    for r in ranked:
        t60 = f"{r['t60_med']:.2f}s" if r["t60_med"] else "  -- "
        print(f"  {r['start']:6.0f}-{r['end']:6.0f}s  LER {r['ler_med']:+5.1f}dB  "
              f"T60 {t60}  相干 {r['coh_med']:.2f}  fill {r['fill_db']}dB  n={r['n']}")
    return summary


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
