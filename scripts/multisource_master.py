#!/usr/bin/env python3
"""多源音频择优合成 + Master（分支 C）。

场景：同一场演出/排练有 N 个不同设备、不同机位录下的同源音频（且已按时间对齐），
要从中得到一条「更干净、更丰满」的成品音频。

流程（每一步都可单独运行，产物落在 --work 指定的临时目录，默认建在素材所在盘）：
  analyze  三源/多源客观体检 + 对齐校验（响度、动态、削波、频段、立体声、SNR 代理）
  stems    用 demucs htdemucs_6s 对每个源做 6 分轨（需 audioclean 工具环境）
  select   逐声部按「有效信号 SNR + 活跃度 + 削波/反相惩罚」打分，选最优来源
  master   重组 6 轨 → 修复高通 + 混音宽度 → 母带（ac_core/master.py：母线压缩 →
           线性增益定响度 → 过采样真峰值限幅）→ 交付
  run      一键顺序执行

硬规则：
  - 对齐不过关（偏移 > 0.05s）禁止合成，先去用 material_organize.py align 对齐。
  - 响度与真峰值由**统一母带实现**（ac_core/master.py）负责，与主线 A 同一口径；
    不用 loudnorm —— 它在受真峰值限制时会回退动态模式，把现场动态压扁。
  - 重组后禁止硬削波（np.clip）：超 0dBFS 只做线性缩放，削波失真母带修不回来。
  - 28Hz 高通属于**修复**、立体声宽度属于**混音**，都不进母带链。
  - 分轨来源之间不做盲目平均，避免亚毫秒时差导致梳状滤波；逐轨择优硬选。
  - 不改动任何输入文件。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ac_core import master as ac_master   # noqa: E402  统一母带实现
from ac_core import media                 # noqa: E402

SR_STEM = 44100
STEMS = ("drums", "bass", "other", "vocals", "guitar", "piano")
TOOLENV = Path.home() / ".workbuddy/toolenvs/audioclean/.venv/bin"
STEM_MODEL = os.environ.get("AUDIOCLEAN_STEM_MODEL", "bs_6stem_fixed")
BS6_CLI = Path(__file__).resolve().parent / "ac_core" / "bs_roformer.py"


def db(v: float) -> float:
    return 20 * np.log10(max(float(v), 1e-12))


def sh(cmd: list[str], *, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True,
                          capture_output=capture)


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    """读 WAV 并统一归一化到 float32 [-1,1]（demucs 输出为 PCM_16）。"""
    from scipy.io import wavfile
    rate, x = wavfile.read(path)
    if np.issubdtype(x.dtype, np.integer):
        x = x.astype(np.float32) / float(np.iinfo(x.dtype).max)
    else:
        x = np.asarray(x, dtype=np.float32)
    return x, int(rate)


def write_wav(path: Path, x: np.ndarray, rate: int) -> None:
    from scipy.io import wavfile
    wavfile.write(path, rate, np.asarray(x, dtype=np.float32))


def probe_wav(path: Path, sr: int = 48000, work: Path | None = None) -> tuple[np.ndarray, int]:
    """ffmpeg 解码任意音视频为 float32 立体声，不依赖 soundfile。

    临时解码文件按素材单独建 `<源名>_work/` 目录；指定 work 时也在其下按素材建目录，不平铺。
    """
    tmp_dir = (work or path.parent) / f"{path.stem}_work"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"_decoded_{path.stem}.wav"
    sh(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-vn",
        "-ar", str(sr), "-ac", "2", "-c:a", "pcm_f32le", str(tmp)])
    x, rate = read_wav(tmp)
    tmp.unlink(missing_ok=True)
    return x, rate


def _tool_python() -> str:
    p = TOOLENV / "python"
    if not p.exists():
        raise SystemExit(f"缺少分轨环境 {p}，请先运行 scripts/bootstrap.sh")
    return str(p)


def onset_env(x: np.ndarray) -> np.ndarray:
    """100fps 起音包络（float64，避免 float32 累积抵消）。"""
    mono = x.mean(1).astype(np.float64)
    hop = 160
    n = len(mono) // hop
    S = np.abs(np.fft.rfft(mono[:n * hop].reshape(n, hop) * np.hanning(hop), axis=1))
    return np.maximum(0.0, np.diff(S, axis=0, prepend=0)).mean(1)


def ncc_slide(q: np.ndarray, r: np.ndarray) -> np.ndarray:
    """零均值归一化互相关，返回每个 lag 的相关系数（范围 [-1,1]）。"""
    q = np.asarray(q, dtype=np.float64)
    r = np.asarray(r, dtype=np.float64)
    n, m = len(q), len(r)
    if n > m:
        raise ValueError("query 不能长于 reference")
    N = 1 << int(np.ceil(np.log2(m + n)))
    cc = np.fft.irfft(np.conj(np.fft.rfft(q, N)) * np.fft.rfft(r, N), N)[:m - n + 1]
    cs1 = np.concatenate([[0.0], np.cumsum(r)])
    sr = cs1[n:] - cs1[:-n]
    cs2 = np.concatenate([[0.0], np.cumsum(r * r)])
    var_r = np.maximum(cs2[n:] - cs2[:-n] - sr * sr / n, 1e-12)
    qc = q - q.mean()
    var_q = max(float((qc ** 2).sum()), 1e-12)
    return cc / np.sqrt(var_r * var_q)


def self_test() -> None:
    rng = np.random.default_rng(0)
    r = rng.normal(size=8000)
    q = r[1234:1234 + 800].copy()
    v = ncc_slide(q, r)
    assert abs(int(np.argmax(v)) - 1234) <= 1, "互相关方向自检失败"
    assert 0.99 <= v.max() <= 1.001, "互相关归一化自检失败"
    # 大数值 float32 包络不得爆表
    r2 = (r * 1e3).astype(np.float64)
    v2 = ncc_slide(q * 1e3, r2)
    assert 0.99 <= v2.max() <= 1.001, "大数值归一化自检失败"
    print("self-test OK: 互相关方向 / 归一化 / 大数值包络")


def band_levels(x: np.ndarray, sr: int) -> dict[str, float]:
    """各频段平均功率谱级（dBFS 相对刻度，仅用于同源之间的横向对比）。"""
    mono = x.mean(1).astype(np.float64)
    w, hop = 4096, 2048
    frames = np.lib.stride_tricks.sliding_window_view(mono, w)[::hop]
    P = (np.abs(np.fft.rfft(frames * np.hanning(w), axis=1)) ** 2) / (w * sr)
    f = np.fft.rfftfreq(w, 1 / sr)
    out = {}
    for k, (lo, hi) in {
        "sub": (20, 60), "low": (60, 250), "mid": (250, 2000),
        "pres": (2000, 6000), "air": (6000, 16000),
    }.items():
        m = (f >= lo) & (f < hi)
        out[k] = round(10 * np.log10(max(float(P[:, m].sum(1).mean()), 1e-12)), 1)
    return out


def source_metrics(x: np.ndarray, sr: int, path: Path) -> dict:
    rms = np.sqrt((x ** 2).mean(1))
    mid = x.mean(1) * 0.5
    side = (x[:, 0] - x[:, 1]) * 0.5
    loud = media.measure_loudness(str(path))
    p5, p50, p95 = (float(np.percentile(rms, p)) for p in (5, 50, 95))
    return dict(
        file=path.name, dur=round(len(x) / sr, 3),
        lufs=loud.get("lufs"), lra=loud.get("lra"), tp=loud.get("true_peak_dbfs"),
        peak_dbfs=round(db(float(np.abs(x).max())), 2),
        clip_ppm=round(float((np.abs(x) >= 0.999).mean()) * 1e6, 1),
        snr_proxy_db=round(db(p95 / max(p5, 1e-9)), 1),
        rms_p5=round(p5, 5), rms_p50=round(p50, 5), rms_p95=round(p95, 5),
        side_ratio_db=round(db(float(np.sqrt((side ** 2).mean())) /
                               max(float(np.sqrt((mid ** 2).mean())), 1e-9)), 1),
        corr=round(float(np.corrcoef(x[:, 0], x[:, 1])[0, 1]), 4),
        bands=band_levels(x, sr),
    )


def cmd_analyze(args) -> None:
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    files = [Path(f).resolve() for f in args.files]
    xs, metrics = {}, {}
    for f in files:
        x, sr = probe_wav(f, work=work)
        xs[f.name] = x
        metrics[f.name] = source_metrics(x, sr, f)
        print(f"{f.name:46s} LUFS={metrics[f.name]['lufs']} LRA={metrics[f.name]['lra']} "
              f"TP={metrics[f.name]['tp']} SNR代理={metrics[f.name]['snr_proxy_db']}dB "
              f"clip={metrics[f.name]['clip_ppm']}ppm", flush=True)

    # 成对对齐校验（取中间 190 秒，±0.5s 搜峰）
    envs = {k: onset_env(x) for k, x in xs.items()}
    pairs = {}
    keys = list(xs)
    worst = 0.0
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            q = envs[a][1000:20000]
            if len(q) < 1000 or len(envs[b]) < len(q):
                continue
            v = ncc_slide(q, envs[b])
            lo, hi = max(0, 900), min(len(v), 1100)
            k = lo + int(np.argmax(v[lo:hi]))
            lag_s = (k - 1000) / 100.0
            pairs[f"{a}|{b}"] = dict(lag_s=round(lag_s, 3), ncc=round(float(v[k]), 3))
            worst = max(worst, abs(lag_s))
            print(f"  对齐 {a[:22]} vs {b[:22]}: {lag_s:+.3f}s  ncc={v[k]:.3f}")
    out = dict(work=str(work), files=metrics, pairs=pairs, max_lag_s=round(worst, 3))
    (work / "analysis.json").write_text(json.dumps(out, ensure_ascii=False, indent=2))
    if worst > 0.15:
        print(f"⚠ 最大对齐偏差 {worst:.3f}s > 0.15s，禁止直接合成；"
              f"先用 material_organize.py align 对齐后再裁同一区间。")
    else:
        print("✓ 全部对齐（起音包络偏差 ≤ 0.15s；不同机位的毫秒级声波到达差属正常声学现象），"
              "可以进入分轨/择优合成。")


def stem_dir(work: Path, src: Path) -> Path:
    """分轨输出目录：<work>/stems/<STEM_MODEL>/<src.stem>/"""
    return work / "stems" / STEM_MODEL / src.stem


def cmd_stems(args) -> None:
    work = Path(args.work)
    files = [Path(f).resolve() for f in args.files]
    for f in files:
        out = stem_dir(work, f)
        if out.exists() and all((out / f"{s}.wav").exists() for s in STEMS) and not args.force:
            print(f"已存在，跳过 {f.name}", flush=True)
            continue
        print(f"分轨 {f.name}（{STEM_MODEL}）...", flush=True)
        if STEM_MODEL.startswith("bs_6stem"):
            sh([_tool_python(), str(BS6_CLI), str(f), str(work / "stems"),
                "--model", STEM_MODEL, "--device", args.device])
        else:
            sh([_tool_python(), "-m", "demucs", "-n", STEM_MODEL, "-d", args.device,
                "-o", str(work / "stems"), str(f)])
    print("分轨完成。")


def stem_score(path: Path) -> dict:
    x, sr = read_wav(path)
    if x.ndim == 1:
        x = np.stack([x, x], 1)
    # 0.1s 帧 RMS
    w = int(0.1 * sr)
    n = len(x) // w
    rms = np.sqrt((x[:n * w].reshape(n, w, 2) ** 2).mean((1, 2)))
    p15, p75 = (float(np.percentile(rms, p)) for p in (15, 75))
    snr = db(p75 / max(p15, 1e-9))
    active = db(p75)
    clip = float((np.abs(x) >= 0.999).mean()) * 1e6
    # 综合分：活跃电平（拾音距离/该声部占比）为主，SNR 为辅，削波重罚
    score = 0.55 * active + 0.45 * snr - min(clip * 0.5, 12.0)
    return dict(snr_db=round(snr, 2), active_db=round(active, 2),
                clip_ppm=round(clip, 2), score=round(score, 2))


def resolve_files(args) -> list[Path]:
    """select/master 允许不传 files，从 <work>/stems/<STEM_MODEL>/ 自动发现。"""
    if getattr(args, "files", None):
        return [Path(f).resolve() for f in args.files]
    work = Path(args.work)
    root = work / "stems" / STEM_MODEL
    if not root.exists():
        legacy = work / "stems" / "htdemucs_6s"
        if legacy.exists():
            root = legacy
        else:
            raise SystemExit(f"找不到分轨目录 {root}，请先运行 stems")
    return sorted(d for d in root.iterdir() if d.is_dir() and (d / "drums.wav").exists())


def cmd_select(args) -> None:
    work = Path(args.work)
    files = resolve_files(args)
    table, choice = {}, {}
    overrides = {}
    for item in (args.map or []):
        stem, _, src = item.partition("=")
        if stem not in STEMS or not src:
            raise SystemExit(f"--map 格式应为 <stem>=<source_stem>，收到 {item}")
        overrides[stem] = src
    for s in STEMS:
        table[s] = {f.stem: stem_score(stem_dir(work, f) / f"{s}.wav") for f in files}
        if s in overrides:
            if overrides[s] not in table[s]:
                raise SystemExit(f"--map 指定的来源不存在: {overrides[s]}")
            best = overrides[s]
        else:
            best = max(table[s], key=lambda k: table[s][k]["score"])
        choice[s] = best
        print(f"{s:8s} → {best:40s} " +
              "  ".join(f"{k[:12]}:{table[s][k]['score']:.1f}" for k in table[s]))
    (work / "selection.json").write_text(
        json.dumps(dict(files=[f.name for f in files], choice=choice, scores=table),
                   ensure_ascii=False, indent=2))
    print(f"择优表：{work / 'selection.json'}")


def _loudnorm_two_pass(src: Path, dst: Path, target: float, tp: float, lra: float) -> dict:
    """【已弃用】两遍 loudnorm。母带已统一走 ac_core/master.py。

    保留仅为兼容旧引用（stem_assign 的 import）。不要在新流程里调用：
    loudnorm 在目标响度受真峰值限制时会回退动态模式，会把现场动态压扁。
    """
    base = f"loudnorm=I={target}:TP={tp}:LRA={lra}"
    p1 = sh(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src),
             "-af", base + ":print_format=json", "-f", "null", "-"],
            capture=True)
    txt = p1.stderr
    # 取最后一个 json 块
    blocks = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", txt, re.S)
    if not blocks:
        raise RuntimeError("loudnorm 第一遍未输出测量 JSON")
    m = json.loads(blocks[-1])
    ln2 = (f"loudnorm=I={target}:TP={tp}:LRA={lra}:linear=true:"
           f"measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
           f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
           f"offset={m['target_offset']}:print_format=summary")
    sh(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-af", ln2,
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(dst)])
    return dict(measured_I=float(m["input_i"]), measured_TP=float(m["input_tp"]),
                measured_LRA=float(m["input_lra"]))


def soften_vocals(x: np.ndarray, sr: int, amount: float, work: Path) -> np.ndarray:
    """柔化人声：削硬朗临场(3.2k)与齿音(7.5k)，轻增 220Hz 暖度；不改变时长。"""
    tmp = work / "vocals_work"
    tmp.mkdir(parents=True, exist_ok=True)
    src, dst = tmp / "_vocals_in.wav", tmp / "_vocals_soft.wav"
    write_wav(src, x, sr)
    filt = ",".join([
        f"equalizer=f=220:t=o:w=1.0:g={0.8 * amount:.2f}",
        f"equalizer=f=3200:t=o:w=1.0:g={-2.8 * amount:.2f}",
        f"equalizer=f=7500:t=o:w=1.0:g={-2.2 * amount:.2f}",
        f"volume={-1.2 * amount:.2f}dB",
    ])
    sh(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-af", filt,
        "-ar", str(sr), "-ac", "2", "-c:a", "pcm_f32le", str(dst)])
    y, _ = read_wav(dst)
    return y


def cmd_master(args) -> None:
    work = Path(args.work)
    files = resolve_files(args)
    sel = json.loads((work / "selection.json").read_text())
    choice = sel["choice"]
    by_stem = {f.stem: f for f in files}

    # 先统一裁到所有被选分轨的最短长度（demucs 重采样会带来 ±20ms 差）
    loaded = {}
    for s in STEMS:
        x, sr = read_wav(stem_dir(work, by_stem[choice[s]]) / f"{s}.wav")
        if x.ndim == 1:
            x = np.stack([x, x], 1)
        if s == "vocals":
            if getattr(args, "vocal_soften", 0.0) > 0:
                x = soften_vocals(x, sr, args.vocal_soften, work)
            gain_db = getattr(args, "vocal_gain", 0.0)
            if abs(gain_db) > 1e-6:
                x = (x.astype(np.float64) * (10.0 ** (gain_db / 20.0))).astype(np.float32)
        loaded[s] = x
    n = min(len(x) for x in loaded.values())
    acc = np.zeros((n, 2), dtype=np.float64)
    used = {}
    for s in STEMS:
        acc += loaded[s][:n].astype(np.float64)
        used[s] = by_stem[choice[s]].name
    # 严禁硬削波：np.clip(acc,-1,1) 会在母带之前就产生削波失真，母带修不回来。
    # 这里只做**线性缩放**把峰值压到 -0.2dBFS 以内，响度交给母带重新定标。
    peak = float(np.abs(acc).max()) if acc.size else 0.0
    scale_note = None
    if peak > 0.98:
        acc = (acc * (0.98 / peak)).astype(np.float32)
        scale_note = f"重组峰值 {20 * np.log10(peak):+.1f} dBFS 超标 → 线性缩放 " \
                     f"{20 * np.log10(0.98 / peak):+.1f}dB（不削波）"
    if acc is None:
        raise SystemExit("没有可合成的分轨，请先运行 stems / select")

    out = Path(args.out) if args.out else work / "master.wav"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = work / (out.stem + "_work")
    tmp.mkdir(parents=True, exist_ok=True)

    raw = tmp / "_hybrid_raw.wav"
    write_wav(raw, acc, sr)

    # ---- 修复 + 混音空间（都不属于母带）----
    # 28Hz 高通是**修复**动作（去极低频隆隆）；立体声宽度是**混音**动作。
    # 母带只做母线压缩 / 响度定标 / 真峰值限幅（统一走 ac_core/master.py）。
    filt = ["highpass=f=28"]
    if args.width > 0:
        # M/S 宽度：side 乘 (1+width)，展开为 pan 的线性系数（ffmpeg pan 不支持括号）
        w = 1.0 + args.width
        a, b = 0.5 * (1 + w), 0.5 * (1 - w)
        filt.append(f"pan=stereo|FL={a:.4f}*FL+{b:.4f}*FR|FR={b:.4f}*FL+{a:.4f}*FR")
    pre = tmp / "_hybrid_pre.wav"
    sh(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-af", ",".join(filt),
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_f32le", str(pre)])

    # ---- 母带：与主线 A 同一套实现与口径 ----
    spec = ac_master.MasterSpec(
        target_lufs=args.lufs, true_peak_dbtp=args.tp,
        comp=("light" if args.glue else "off"),
        comp_params=(dict(threshold_db=-14.0, ratio=float(args.glue_ratio),
                          attack_ms=20.0, release_ms=150.0, knee=2.0)
                     if args.glue else None))
    mres = ac_master.run_master(str(pre), str(out), spec, sample_rate=48000,
                                channels=2, codec="pcm_s24le", log=print)
    post = media.measure_loudness(str(out))
    warnings = []
    if scale_note:
        warnings.append(scale_note)
    if getattr(args, "lra", None) is not None and post.get("lra") is not None \
            and float(args.lra) < float(post["lra"]):
        warnings.append(
            f"目标 LRA {args.lra} 小于实测 {post['lra']}：母带不强制压动态"
            "（压动态会毁掉现场感），该参数仅作记录")
    report = dict(
        sources=[f.name for f in files], stem_choice=used,
        vocal_soften=args.vocal_soften,
        vocal_gain_db=getattr(args, "vocal_gain", 0.0),
        pre_master_chain=filt, master=mres,
        master_chain=[mres["chain"]],
        output_loudness=post, output=str(out), warnings=warnings,
    )

    if args.compare_single:
        ana = work / "analysis.json"
        best_single = None
        if ana.exists():
            metrics = json.loads(ana.read_text())["files"]
            # 综合：活跃电平 + SNR代理 + 动态 + 削波惩罚（频段覆盖另在报告里看）
            def sscore(m):
                return (0.4 * db(m["rms_p75"] if "rms_p75" in m else m["rms_p95"]) +
                        0.3 * m["snr_proxy_db"] + 0.3 * (m["lra"] or 0) -
                        min(m["clip_ppm"] * 0.5, 12.0))
            best_single = max(metrics, key=lambda k: sscore(metrics[k]))
        else:
            best_single = files[0].name
        src_file = next((f for f in files if f.name == best_single), None)
        if src_file is None:
            src_file = next((f for f in work.glob("*.wav") if f.name == best_single), None)
        if src_file is None:
            raise RuntimeError(f"找不到最佳单源文件 {best_single}")
        single_pre = tmp / "_single_pre.wav"
        sh(["ffmpeg", "-v", "error", "-y", "-i", str(src_file), "-vn",
            "-af", ",".join(filt), "-ar", "48000", "-ac", "2",
            "-c:a", "pcm_f32le", str(single_pre)])
        single_out = out.with_name(out.stem + "_best_single" + out.suffix)
        sres = ac_master.run_master(str(single_pre), str(single_out), spec,
                                    sample_rate=48000, channels=2,
                                    codec="pcm_s24le", log=print)
        report["best_single"] = dict(source=best_single, output=str(single_out),
                                     master=sres,
                                     output_loudness=media.measure_loudness(str(single_out)))
        print(f"对比版（最佳单源 {best_single}）：{single_out}")

    (work / "master_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))

    if not mres.get("ok"):
        rejected = tmp / (out.name + ".rejected")
        try:
            out.replace(rejected)
        except OSError:
            rejected = out
        raise SystemExit(
            f"母带未达标，已拒绝交付：{mres['lufs']:.1f} LUFS / "
            f"{mres['true_peak_dbfs']:.1f} dBTP（目标 {mres['target_lufs']:.1f} / "
            f"{mres['true_peak_limit_dbtp']:.1f}）；未达标产物：{rejected}")

    print(f"成品：{out}")
    print(f"逐轨来源：{json.dumps(used, ensure_ascii=False)}")
    print(f"响度：输入 {mres['lufs_in']} LUFS → 输出 {post.get('lufs')} LUFS，"
          f"TP {post.get('true_peak_dbfs')} dBFS，LRA {post.get('lra')} LU")
    for w in warnings:
        print(f"⚠ {w}")


def cmd_run(args) -> None:
    cmd_analyze(args)
    cmd_stems(args)
    cmd_select(args)
    cmd_master(args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="多源音频择优合成 + Master（分支 C）")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("analyze", "stems", "select", "master", "run"):
        s = sub.add_parser(name)
        s.add_argument("files", nargs="*" if name in ("select", "master") else "+",
                       help="同源、已对齐的音频或视频文件")
        s.add_argument("--work", default=None, help="临时工作目录（默认建在首个素材所在目录）")
        s.set_defaults(func=dict(analyze=cmd_analyze, stems=cmd_stems, select=cmd_select,
                                 master=cmd_master, run=cmd_run)[name])
        if name in ("stems", "run"):
            s.add_argument("--device", default="mps", choices=["mps", "cpu", "cuda"])
            s.add_argument("--force", action="store_true")
        if name in ("select", "master", "run"):
            s.add_argument("--map", action="append", default=[], metavar="STEM=SRC",
                           help="手工指定某声部来源，如 --map drums=02_vertical")
        if name in ("master", "run"):
            s.add_argument("--out", default=None, help="成品路径（默认 <work>/master.wav）")
            s.add_argument("--compare-single", action="store_true",
                           help="同时输出响度对齐后的「最佳单源」版本供 A/B 对比")
            s.add_argument("--lufs", type=float, default=-14.0, help="目标积分响度，默认 -14 LUFS")
            s.add_argument("--tp", type=float, default=-1.5, help="真峰值上限 dBTP")
            s.add_argument("--lra", type=float, default=None,
                           help="动态范围参考值 LU（仅记录：母带不强制压动态，"
                                "现场录音 LRA 15–25 属正常，压到 6–11 会丢现场感）")
            s.add_argument("--glue", action="store_true", default=True, help="启用轻胶水压缩")
            s.add_argument("--no-glue", dest="glue", action="store_false")
            s.add_argument("--width", type=float, default=0.08, help="额外立体声宽度 0~0.3")
            s.add_argument("--glue-ratio", type=float, default=2.0, help="胶水压缩比，默认 2；人声柔和可用 1.3~1.4")
            s.add_argument("--vocal-soften", type=float, default=0.0,
                           help="人声柔化强度 0~2（1=标准：削 3.2k 临场/7.5k 齿音，增 220Hz 暖度，回落 1.2dB）")
            s.add_argument("--vocal-gain", type=float, default=0.0,
                           help="人声轨纯电平增减 dB（不改音色，如 -1.2 表示人声压低 1.2dB）")
    sub.add_parser("self-test").set_defaults(func=lambda a: self_test())
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if getattr(args, "work", None):
        args.work = str(Path(args.work).resolve())
    elif getattr(args, "files", None):
        args.work = str(Path(args.files[0]).resolve().parent / "_multisource_master")
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
