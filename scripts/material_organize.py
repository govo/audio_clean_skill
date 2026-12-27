#!/usr/bin/env python3
"""多素材整理：把多机位视频 + 多条独立录音按音频波峰对齐，按歌曲分组裁切。

这是「剪辑素材整理」，不是音频清理：
  - 不做分轨、不做降噪/EQ/响度处理，不修改任何声音；
  - 只按时间码从原始素材截取片段，视频保留原音轨，按歌分目录、统一命名。

用法见 SKILL.md「多素材整理」分支。仅依赖 ffmpeg + numpy + scipy。
"""
import argparse
import json
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from scipy.io import wavfile
from scipy.signal import stft

SR = 16000
HOP = 160          # 100 fps
NFFT = 512
FPS = SR // HOP
MEDIA_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".m4a", ".mp3", ".wav", ".aac", ".flac"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi"}


# ---------------------------------------------------------------- 对齐核心

def ncc_slide(q, r):
    """归一化互相关：返回 lags k 与 Σ_t q[t]·r[t+k] 的相关值。

    方向约定（必须自检）：若 q == r[a:a+len(q)]，则峰值落在 k == a。
    用滑动窗口局部均值/方差归一化，零填充区不会污染结果。
    """
    # 必须用 float64：float32 的 cumsum(r*r) 在大数值下会灾难性抵消，
    # 使 var_r 趋近 0、NCC 爆表（实测出现过 100+ 的假相关）。
    q = np.asarray(q, dtype=np.float64)
    r = np.asarray(r, dtype=np.float64)
    n, m = len(q), len(r)
    if n > m:
        raise ValueError("query 不能长于 reference")
    N = 1 << int(np.ceil(np.log2(m + n)))
    cc = np.fft.irfft(np.conj(np.fft.rfft(q, N)) * np.fft.rfft(r, N), N)[: m - n + 1]
    cs1 = np.concatenate([[0.0], np.cumsum(r)])
    sum_r = cs1[n:] - cs1[:-n]
    cs2 = np.concatenate([[0.0], np.cumsum(r * r)])
    sum_r2 = cs2[n:] - cs2[:-n]
    var_r = np.maximum(sum_r2 - sum_r ** 2 / n, 1e-12)
    var_q = max(float(((q - q.mean()) ** 2).sum()), 1e-12)
    num = cc - q.sum() * sum_r / n
    return np.arange(m - n + 1), num / np.sqrt(var_r * var_q)


def onset_env(x, n_bands=20):
    """对数频带起音包络（音频「波峰」）。保证每个频带至少覆盖一个 FFT 频点。"""
    _, _, Z = stft(x, fs=SR, nperseg=NFFT, noverlap=NFFT - HOP, padded=False, boundary=None)
    P = np.abs(Z) ** 2
    f = np.fft.rfftfreq(NFFT, 1 / SR)
    usable = np.where((f >= 60) & (f <= 7600))[0]
    if len(usable) < n_bands + 1:
        usable = np.where(f > 0)[0]
    # 按可用频点等分，杜绝空频带（空频带会让分母趋近 0）
    idx = np.unique(np.linspace(0, len(usable) - 1, n_bands + 1).astype(int))
    edges = usable[idx]
    bands = []
    for i in range(n_bands):
        lo, hi = edges[i], edges[i + 1]
        if hi <= lo:
            hi = min(lo + 1, len(f))
        bands.append(P[lo:hi].sum(axis=0))
    lb = np.log(np.stack(bands) + 1e-12)
    flux = np.maximum(0, np.diff(lb, axis=1, prepend=lb[:, :1])).sum(axis=0)
    return np.convolve(flux, np.ones(5) / 5, mode="same").astype(np.float32)


def self_test():
    """已知答案自检：方向与频带都必须精确恢复，否则中止。"""
    rng = np.random.default_rng(0)
    r = rng.normal(size=6000).astype(np.float32)
    q = r[1234:1234 + 500].copy()
    lags, v = ncc_slide(q, r)
    if abs(int(np.argmax(v)) - 1234) > 1 or not (0.99 <= v.max() <= 1.01):
        raise RuntimeError("互相关方向/归一化自检失败，禁止继续对齐")
    # 大数值包络下 numpy 也不得出现虚高相关
    big = rng.normal(size=6000).astype(np.float32) * 1000 + 5000
    q2 = big[1234:1234 + 500].copy()
    _, v2 = ncc_slide(q2, big)
    if not (0.99 <= v2.max() <= 1.01):
        raise RuntimeError("大数值包络归一化自检失败，禁止继续对齐")
    env = onset_env(r)
    if not np.isfinite(env).all() or len(env) < len(r) // HOP - 2:
        raise RuntimeError("起音包络自检失败（空频带或采样率异常）")
    return True


def pair_offset(env_a, env_b, win_s=20.0, step_s=10.0):
    """求 B 相对 A 的偏移 off：B 的 t_B 对应 A 的 t_B + off。

    分块滑窗 + 强命中取中位数；对鼓点周期性（任意节拍都能"对上"）有免疫力。
    返回 (off_s, score, n_hits, global_off_s)。
    """
    W = int(win_s * FPS)
    S = int(step_s * FPS)
    short, long_ = (env_b, env_a) if len(env_b) <= len(env_a) else (env_a, env_b)
    b_is_short = len(env_b) <= len(env_a)
    hits = []
    for i in range(0, len(short) - W, S):
        q = short[i:i + W]
        lags, v = ncc_slide(q, long_)
        if len(v) == 0:
            continue
        peak = int(np.argmax(v))
        med = float(np.median(v))
        if v[peak] < 0.30 or (med > 0 and v[peak] / med < 1.30):
            continue
        off = (peak - i) if b_is_short else -(peak - i)
        hits.append((off / FPS, float(v[peak])))

    # 全局互相关作为独立交叉验证
    g_lags, g_v = ncc_slide(short, long_)
    g_off = (int(np.argmax(g_v)) if b_is_short else -int(np.argmax(g_v))) / FPS
    if not hits:
        return None, 0.0, 0, g_off
    vals = sorted(h[0] for h in hits)
    off = vals[len(vals) // 2]
    # 与主峰一致性检查
    if abs(off - g_off) > 3.0:
        return None, float(np.mean([h[1] for h in hits])), len(hits), g_off
    return off, float(np.mean([h[1] for h in hits])), len(hits), g_off


# ---------------------------------------------------------------- 工具

def probe_wav(path, work):
    """抽 16k 单声道 wav 仅供读波峰；不是成品音频。"""
    # 按素材独立建临时目录，指定 --work 时也不把各素材的探针文件平铺在共享工作根里
    out = work / (path.stem + "_work") / "_probe" / (path.stem + "_" + path.suffix.lower().lstrip(".") + ".wav")
    out.parent.mkdir(parents=True, exist_ok=True)
    if not out.exists():
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path),
                        "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(out)], check=True)
    return out


def read_wav(path):
    sr, x = wavfile.read(path)
    if sr != SR:
        raise RuntimeError(f"探针采样率异常: {path} ({sr})")
    return x.astype(np.float32) / 32768.0


def duration_of(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True, check=True)
    return float(r.stdout.strip())


def creation_time(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=creation_time",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    s = r.stdout.strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


STAMP = re.compile(r"(\d{8})_(\d{6})")


def name_stamp(name):
    """从文件名解析开始时间（如 20261220_000218.m4a）。"""
    m = STAMP.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None


def slow_env(x):
    """慢能量包络（1s RMS 上采样到 100fps）——第二条独立特征，用于交叉验证。"""
    n = len(x) // 1600
    rms = np.sqrt((x[:n * 1600].reshape(n, 1600) ** 2).mean(axis=1))
    return np.repeat(np.log(rms + 1e-6), 10).astype(np.float32)


def stitch_envs(parts, envs):
    """parts = [(name, offset_s), ...]；按帧数精确拼接，返回拼接包络。"""
    out = []
    cur_frames = 0
    for name, off in parts:
        target = int(round(off * FPS))
        if target > cur_frames:
            out.append(np.zeros(target - cur_frames, np.float32))
            cur_frames = target
        out.append(envs[name])
        cur_frames += len(envs[name])
    return np.concatenate(out)


def stitch_audio(parts, probes):
    """按 (name, offset_s) 拼接主时间轴音频。"""
    out, cur = [], 0
    for name, off in parts:
        target = int(round(off * SR))
        if target > cur:
            out.append(np.zeros(target - cur, np.float32))
            cur = target
        x = read_wav(probes[name])
        out.append(x)
        cur += len(x)
    return np.concatenate(out)


def dual_offset(env_a, env_b, sa, sb):
    """双特征（起音 + 慢能量）交叉验证；两者一致才接受，返回 (off, score, hits)。"""
    o1, s1, h1, _ = pair_offset(env_a, env_b)
    o2, s2, h2, _ = pair_offset(sa, sb)
    if o1 is None or o2 is None or abs(o1 - o2) > 0.5:
        return None, max(s1, s2), min(h1, h2)
    return round((o1 + o2) / 2, 2), min(s1, s2), min(h1, h2)


def discover(inputs):
    files = []
    for p in inputs:
        p = Path(p)
        if p.is_dir():
            files += [f for f in sorted(p.iterdir()) if f.is_file() and f.suffix.lower() in MEDIA_EXT]
        elif p.is_file():
            files.append(p)
    return files


def default_work(files, explicit=None):
    if explicit:
        return Path(explicit).resolve()
    parent = Path(files[0]).resolve().parent
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return parent / f"_material_organize_{stamp}"


# ---------------------------------------------------------------- 步骤 1：对齐

def cmd_align(args):
    self_test()
    files = discover(args.inputs)
    if len(files) < 2:
        raise SystemExit("至少需要 2 个素材才能对齐")
    work = default_work(files, args.work)
    work.mkdir(parents=True, exist_ok=True)
    (work / "alignment.json").write_text(json.dumps({"work": str(work)}, ensure_ascii=False, indent=2))

    envs, slows, durs = {}, {}, {}
    for f in files:
        key = f.name
        w = probe_wav(f, work)
        x = read_wav(w)
        envs[key] = onset_env(x)
        slows[key] = slow_env(x)
        durs[key] = duration_of(f)
        print(f"探针 {key:48s} {durs[key]:7.2f}s", flush=True)

    # 主时间轴：时间戳命名的连续录音按文件名开始时间拼接（覆盖全场）；
    # 没有时间戳录音时退回单条最长素材。
    stamped = sorted([(name_stamp(f.name), f.name) for f in files if name_stamp(f.name)])
    if len(stamped) >= 2 and not args.master:
        t0 = stamped[0][0]
        parts = [(name, (st - t0).total_seconds()) for st, name in stamped]
        T = stitch_envs(parts, envs)
        Ts = stitch_envs(parts, slows)
        master = "MASTER_TIMELINE"
        print(f"\n主时间轴：拼接 {len(parts)} 条录音，起点 {t0}，全长 {len(T)/FPS:.1f}s")
    else:
        master = args.master or max(durs, key=durs.get)
        if master not in envs:
            raise SystemExit(f"--master 不在素材列表中: {master}")
        T, Ts = envs[master], slows[master]
        t0 = name_stamp(master)
        print(f"\n主时间轴：{master}（{len(T)/FPS:.1f}s）")

    alignments = {}
    if master in durs:
        alignments[master] = dict(master_start_s=0.0, dur_s=durs[master],
                                  off_score=1.0, off_hits=0)
    unresolved = []
    for k in durs:
        if k == master:
            continue
        off, score, hits = dual_offset(T, envs[k], Ts, slows[k])
        if off is None:
            unresolved.append(k)
            print(f"  {k:48s} 未直接命中，稍后传递求解")
            continue
        alignments[k] = dict(master_start_s=round(off, 2), dur_s=durs[k],
                             off_score=round(score, 3), off_hits=hits)

    # 传递求解：对主轴未直接命中的素材，通过已定位素材中转
    for _ in range(len(unresolved)):
        still = []
        for k in unresolved:
            best = None
            for mid, a in alignments.items():
                if mid not in envs or k == mid:
                    continue
                off, score, hits = dual_offset(envs[mid], envs[k], slows[mid], slows[k])
                if off is not None:
                    cand = a["master_start_s"] + off
                    if best is None or score > best[0]:
                        best = (score, cand, mid)
            if best:
                alignments[k] = dict(master_start_s=round(best[1], 2), dur_s=durs[k],
                                     off_score=round(best[0], 3), via=best[2])
                print(f"  {k:48s} 经 {best[2]} 传递 → {best[1]:+.2f}s")
            else:
                still.append(k)
        unresolved = still
        if not unresolved:
            break

    out = dict(master=master, t0=t0.isoformat() if t0 else None,
               master_parts=parts if master == "MASTER_TIMELINE" else None,
               probes={k: str(probe_wav(f, work)) for k, f in ((f.name, f) for f in files)},
               files={k: alignments[k] for k in sorted(alignments)},
               unresolved=unresolved)
    (work / "alignment.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"\n对齐完成：{len(alignments)}/{len(files)}，未解决 {len(unresolved)}")
    for k, a in out["files"].items():
        print(f"  {k:48s} 主轴起点 {a['master_start_s']:9.2f}s  时长 {a['dur_s']:7.2f}s")
    print(f"对齐表：{work / 'alignment.json'}")
    return work


# ---------------------------------------------------------------- 步骤 2：分段

def cmd_segments(args):
    work = Path(args.work).resolve()
    al = json.loads((work / "alignment.json").read_text())
    master = al["master"]
    if al.get("master_parts"):
        x = stitch_audio(al["master_parts"], al["probes"])
    else:
        x = read_wav(al["probes"][al["master"]])
    W = SR
    n = len(x) // W
    xs = x[:n * W].reshape(n, W)
    rms = 10 * np.log10((xs ** 2).mean(axis=1) + 1e-12)
    freqs = np.fft.rfftfreq(W, 1 / SR)
    lowmask = (freqs >= 40) & (freqs < 150)
    low = np.array([10 * np.log10((np.abs(np.fft.rfft(s)) ** 2)[lowmask].sum() / (W ** 2) + 1e-12)
                    for s in xs])

    # 自适应阈值：音乐段总体能量与低频都显著高于说话/空白
    tr = max(float(np.percentile(rms, 30)), float(np.median(rms)) - 7)
    tl = max(float(np.percentile(low, 30)), float(np.median(low)) - 7)
    mask = (rms > tr) & (low > tl)
    gap = args.gap
    m = mask.copy()
    i = 0
    while i < len(m):
        if m[i]:
            i += 1
            continue
        j = i
        while j < len(m) and not m[j]:
            j += 1
        if 0 < i and j < len(m) and j - i <= gap:
            m[i:j] = True
        i = j
    segs, i = [], 0
    while i < len(m):
        if not m[i]:
            i += 1
            continue
        j = i
        while j < len(m) and m[j]:
            j += 1
        if j - i >= args.min_sec:
            segs.append(dict(id=len(segs) + 1, start=i, end=j))
        i = j

    t0 = datetime.fromisoformat(al["t0"]) if al.get("t0") else None
    out = dict(说明="剪辑点清单，仅用于定位裁切区间；不做任何音频处理。",
               t0=al.get("t0"), master=master,
               segments=[dict(s, clock=(t0 + timedelta(seconds=s["start"])).strftime("%H:%M:%S"))
                         if t0 else s for s in segs])
    (work / "cut_points.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"阈值 rms>{tr:.1f}dB low>{tl:.1f}dB，检出 {len(segs)} 段：")
    for s in out["segments"]:
        print(f"  {s['id']:2d}. {s['start']:5d}-{s['end']:5d}s ({s['end']-s['start']:4d}s)"
              + (f"  {s['clock']}" if "clock" in s else ""))
    print(f"剪辑点：{work / 'cut_points.json'}")
    return work


# ---------------------------------------------------------------- 步骤 3：机位识别 + 裁切

def frame_gray(path, t):
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                        "-frames:v", "1", "-vf", "scale=320:-1,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True, check=True)
    return np.frombuffer(r.stdout, dtype=np.uint8).astype(np.float32)


def assign_roles(files, al):
    """按素材类型 + 画面相似度自动分机位；同画面视为同一机位。"""
    roles, videos = {}, [f for f in files if f.suffix.lower() in VIDEO_EXT]
    groups = []  # [(label, [path])]
    for f in videos:
        placed = False
        for g in groups:
            ref = g[1][0]
            # 取两者在主轴上的共同时段中点比画面
            a, b = al["files"][f.name], al["files"][ref.name]
            s, e = max(a["master_start_s"], b["master_start_s"]), min(
                a["master_start_s"] + a["dur_s"], b["master_start_s"] + b["dur_s"])
            same = False
            if e - s > 2:
                t = (s + e) / 2
                g1 = frame_gray(ref, t - b["master_start_s"])
                g2 = frame_gray(f, t - a["master_start_s"])
                if g1.shape == g2.shape and float(np.abs(g1 - g2).mean()) < 10:
                    same = True
            else:
                # 无重叠时按分辨率/方向兜底
                p1 = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                     "-show_entries", "stream=width,height", "-of", "csv=p=0", str(ref)],
                                    capture_output=True, text=True).stdout.strip()
                p2 = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                     "-show_entries", "stream=width,height", "-of", "csv=p=0", str(f)],
                                    capture_output=True, text=True).stdout.strip()
                same = (p1 == p2)
            if same:
                g[1].append(f)
                placed = True
                break
        if not placed:
            groups.append([f"机位{len(groups) + 1}", [f]])
    for label, fs in groups:
        for f in fs:
            roles[f.name] = label
    for f in files:
        if f.name not in roles:
            roles[f.name] = "录音"
    return roles


def cmd_cut(args):
    work = Path(args.work).resolve()
    src_dir = work.parent if args.src is None else Path(args.src).resolve()
    al = json.loads((work / "alignment.json").read_text())
    cuts = json.loads((work / "cut_points.json").read_text())["segments"]
    # 只处理参与对齐的素材，忽略目录里其它无关文件
    files = [f for f in discover([src_dir]) if f.name in al["files"]]
    by_name = {f.name: f for f in files}
    roles = assign_roles(files, al) if args.auto_roles else {}
    out_dir = Path(args.out).resolve() if args.out else work / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    for seg in cuts:
        s, e = seg["start"], seg["end"]
        clock = seg.get("clock", "")
        prefix = f"歌曲{seg['id']:02d}_{clock.replace(':', '')}" if clock else f"歌曲{seg['id']:02d}"
        items = []
        for name, a in al["files"].items():
            if name not in by_name:
                continue
            off, dur = a["master_start_s"], a["dur_s"]
            cs, ce = max(0.0, s - off), min(dur, e - off)
            if ce - cs < args.min_cover:
                continue
            f = by_name[name]
            role = roles.get(name, "录音")
            items.append(dict(src=f.name, role=role, clip_s=cs, clip_dur=ce - cs,
                              name=f"{prefix}_{role}_{f.stem}{f.suffix}"))
        rows.append(dict(prefix=prefix, seg=seg, items=items))

    total = sum(len(r["items"]) for r in rows)
    print(f"分组：{len(rows)} 首歌，{total} 个片段；输出 {out_dir}")
    if not args.run:
        for r in rows:
            print(f"\n{r['prefix']}  主轴 {r['seg']['start']}-{r['seg']['end']}s")
            for it in r["items"]:
                print(f"    {it['role']:6s} {it['src']:44s} 本地 {it['clip_s']:7.2f}s +{it['clip_dur']:6.2f}s")
        print("\n（仅预览；加 --run 执行裁切）")
        return work

    done = 0
    for r in rows:
        d = out_dir / r["prefix"]
        d.mkdir(exist_ok=True)
        for it in r["items"]:
            src, dst = by_name[it["src"]], d / it["name"]
            if it["role"] != "录音":
                cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{it['clip_s']:.3f}",
                       "-i", str(src), "-t", f"{it['clip_dur']:.3f}",
                       "-c:v", "libx264", "-crf", "18", "-preset", "fast",
                       "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(dst)]
            else:
                cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{it['clip_s']:.3f}",
                       "-i", str(src), "-t", f"{it['clip_dur']:.3f}",
                       "-c:a", "aac", "-b:a", "256k", str(dst)]
            print(f"[{done+1}/{total}] {it['role']} {it['name']}", flush=True)
            subprocess.run(cmd, check=True)
            done += 1

    # 清单
    lines = ["# 多素材整理清单", "", "按音频波峰对齐后按歌曲分组裁切；不做分轨、不做音频处理。",
             "", "| 组 | 开始 | 时长 | 素材 |", "|---|---|---|---|"]
    for r in rows:
        names = " / ".join(it["role"] + ":" + it["src"] for it in r["items"]) or "（无素材覆盖）"
        lines.append(f"| {r['prefix']} | {r['seg'].get('clock','-')} | "
                     f"{r['seg']['end']-r['seg']['start']}s | {names} |")
    (out_dir / "00_整理清单.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n完成：{done} 个片段，输出 {out_dir}")
    return work


def main():
    ap = argparse.ArgumentParser(description="多素材整理（波峰对齐 → 分段 → 按歌裁切）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("align", help="波峰对齐，生成 alignment.json")
    p.add_argument("inputs", nargs="+")
    p.add_argument("--work", help="临时目录（默认建在素材所在目录）")
    p.add_argument("--master", help="指定主时间轴素材文件名")
    p.set_defaults(func=cmd_align)

    p = sub.add_parser("segments", help="按能量包络找剪辑点")
    p.add_argument("--work", required=True)
    p.add_argument("--min-sec", type=int, default=25, help="最短歌曲段（秒）")
    p.add_argument("--gap", type=int, default=6, help="合并小于该秒数的空洞")
    p.set_defaults(func=cmd_segments)

    p = sub.add_parser("cut", help="按歌分组裁切（默认仅预览）")
    p.add_argument("--work", required=True)
    p.add_argument("--src", help="原素材目录（默认 work 的父目录）")
    p.add_argument("--out", help="输出目录（默认 work/output）")
    p.add_argument("--min-cover", type=float, default=4.0, help="素材最小覆盖秒数")
    p.add_argument("--auto-roles", action="store_true", help="自动按画面相似度分机位")
    p.add_argument("--run", action="store_true", help="真正执行裁切")
    p.set_defaults(func=cmd_cut)

    sub.add_parser("self-test", help="对齐算法已知答案自检").set_defaults(
        func=lambda a: (self_test(), print("自检通过：互相关方向与频带划分均正确")))
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
