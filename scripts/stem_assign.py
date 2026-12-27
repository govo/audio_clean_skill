#!/usr/bin/env python3
"""声明式声部合成：按用户声明「哪段录音归哪个声部」直接重混成品。

与 multisource_master.py 的区别
--------------------------------
multisource_master.py 的前提：每个输入都是完整混音 → 先分轨 → 逐声部择优。
本脚本的前提：用户手上已有分轨录音（或想手工指定）→ 直接声明 → 按权重混合 → Master。
不需要 demucs（除非声明了「底稿」并要求补齐未单独录的声部）。

用法
----
  python3 scripts/stem_assign.py guide                      # 小白引导
  python3 scripts/stem_assign.py template *.wav             # 生成填空模板
  python3 scripts/stem_assign.py parse "鼓=a.wav 贝斯=b.wav" --files a.wav b.wav
  python3 scripts/stem_assign.py run --declare "鼓=a.wav 贝斯=b.wav" --files a.wav b.wav
  python3 scripts/stem_assign.py run --manifest map.json --out 成品.wav
  python3 scripts/stem_assign.py self-test
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ac_core import assignment as asg          # noqa: E402
from ac_core import master as ac_master        # noqa: E402  统一母带实现
from ac_core import media                      # noqa: E402
from multisource_master import (               # noqa: E402
    STEMS, _loudnorm_two_pass, _tool_python, ncc_slide, onset_env, read_wav,
)

SR = 48000
ALIGN_SR = 16000
HOP = 160                    # 与 onset_env 配套：16000 / 160 = 100fps


def _decode(path: str, sr: int = SR) -> np.ndarray:
    """ffmpeg 解码任意音视频为 float32 立体声 [N, 2]。"""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn",
           "-ar", str(sr), "-ac", "2", "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise media.MediaError(f"读取失败：{os.path.basename(path)} — {r.stderr.decode('utf-8', 'replace')[:200]}")
    x = np.frombuffer(r.stdout, dtype=np.float32).copy()
    if x.size == 0:
        raise media.MediaError(f"没有音频数据：{path}")
    return x.reshape(-1, 2)


def _mono16(path: str) -> np.ndarray:
    """给 onset_env 用的 16k 单声道（复制成 2 列以匹配 onset_env 的 x.mean(1) 接口）。"""
    cmd = ["ffmpeg", "-v", "error", "-i", path, "-vn",
           "-ar", str(ALIGN_SR), "-ac", "1", "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        return np.zeros((0, 2), dtype=np.float32)
    x = np.frombuffer(r.stdout, dtype=np.float32).copy()
    return np.stack([x, x], axis=1)


def _write_wav(path: Path, x: np.ndarray, sr: int = SR) -> None:
    from scipy.io import wavfile
    path.parent.mkdir(parents=True, exist_ok=True)
    wavfile.write(str(path), sr, np.clip(x, -1.0, 1.0).astype(np.float32))


def _rms_db(x: np.ndarray) -> float:
    v = float(np.sqrt((x.astype(np.float64) ** 2).mean()))
    return 20 * np.log10(max(v, 1e-9))


def _estimate_offset(path: str, ref_env: np.ndarray) -> tuple[float, float]:
    """用起音包络估计当前文件相对主轴的偏移（秒），同时返回相关系数。"""
    env = onset_env(_mono16(path))
    if len(env) < 1500 or len(ref_env) < 2000:
        return 0.0, 0.0
    q = env[1000:min(len(env), 20000)]
    if len(q) < 1000 or len(ref_env) < len(q) + 200:
        return 0.0, 0.0
    v = ncc_slide(q, ref_env)
    lo, hi = max(0, 850), min(len(v), 1150)
    k = lo + int(np.argmax(v[lo:hi]))
    return round((k - 1000) / 100.0, 3), round(float(v[k]), 3)


def _align_to(x: np.ndarray, offset_s: float, target_n: int) -> np.ndarray:
    """把 x 相对主轴的起点偏移 offset_s 落到 [0, target_n) 上，不裁_start。"""
    shift = int(round(offset_s * SR))
    out = np.zeros((target_n, 2), dtype=np.float32)
    src_start = max(0, -shift)
    dst_start = max(0, shift)
    n = min(len(x) - src_start, target_n - dst_start)
    if n > 0:
        out[dst_start:dst_start + n] = x[src_start:src_start + n]
    return out


def _balance_gain(levels: dict[str, float]) -> dict[str, float]:
    """把各声明声部的电平温和拉到中位数附近（±6dB 封顶），避免某一轨盖过全部。"""
    vals = [v for v in levels.values() if np.isfinite(v)]
    if len(vals) < 2:
        return {}
    med = float(np.median(vals))
    return {k: round(float(np.clip(med - v, -6.0, 6.0)), 2) for k, v in levels.items()}


def _fill_from_reference(work: Path, reference: str, missing: list[str]) -> dict[str, Path]:
    """从完整混音底稿用 BS-RoFormer 6-stem 分轨补齐未声明声部；不可用时明确报错。"""
    py = _tool_python()
    stem_root = work / "ref_stems"
    model = os.environ.get("AUDIOCLEAN_STEM_MODEL", "bs_6stem_fixed")
    if model.startswith("bs_6stem"):
        cli = Path(__file__).resolve().parent / "ac_core" / "bs_roformer.py"
        cmd = [py, str(cli), reference, str(stem_root), "--model", model, "--device", "auto"]
    else:
        cmd = [py, "-m", "demucs", "-n", model, "-d", "auto",
               "-o", str(stem_root), reference]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    base = Path(reference).stem
    d = stem_root / model / base
    return {s: d / f"{s}.wav" for s in missing if (d / f"{s}.wav").exists()}


def cmd_guide(args) -> int:
    print("=" * 66)
    print("  声明式声部合成 —— 三步就能把多段录音合成一条成品")
    print("=" * 66)
    print("\n第 1 步：把文件摆出来")
    print("  告诉我你有哪些录音（直接把文件拖进对话，或给一个目录）。")
    print("  例：我有三段录音：drum.wav、bass.wav、vocal.m4a")
    print("\n第 2 步：声明每段录音归哪个声部（不用懂术语，说大白话就行）")
    print("  例：鼓 = drum.wav")
    print("      贝斯 = bass.wav")
    print("      人声 = vocal.m4a")
    print("  同一声部多段按比例分布：鼓 = 底鼓麦.wav 60% + 吊镲麦.wav 40%")
    print("  只想挑最好的一条：鼓 = 鼓麦A.wav + 鼓麦B.wav 择优选一条")
    print("  另有完整混音想补齐缺的声部：底稿 = 现场混音.wav")
    print("\n第 3 步：我先把确认表给你核对，确认后再合成")
    print("  全程不改原文件，成品写在原素材所在目录，并附一份清单报告。")
    print("声部可选：" + " / ".join(asg.STEM_LABELS[s] for s in asg.STEMS))
    print("  别名：鼓/架子鼓/打鼓 · 贝斯/低音 · 人声/主唱/唱歌 · 吉他 · 键盘/钢琴/合成器 · 其他")
    print("\n先生成填空模板：python3 scripts/stem_assign.py template <你的文件...>")
    return 0


def cmd_template(args) -> int:
    print(asg.template_text(args.files))
    return 0


def _manifest_from_args(args) -> asg.AssignmentManifest:
    if args.manifest:
        return asg.load_manifest(args.manifest, args.files or None)
    text = args.declare
    if text and text.startswith("@"):
        with open(text[1:], "r", encoding="utf-8") as f:
            text = f.read()
    return asg.parse_declaration(text or "", args.files or [])


def cmd_parse(args) -> int:
    m = _manifest_from_args(args)
    print(asg.render_confirmation(m))
    if args.json:
        Path(args.json).write_text(json.dumps(m.as_dict(), ensure_ascii=False, indent=2))
        print(f"\n清单已写入：{args.json}")
    return 0 if m.valid else 2


def cmd_run(args) -> int:
    m = _manifest_from_args(args)
    print(asg.render_confirmation(m))
    if not m.valid:
        print("\n请先按上面的提示修正声明，再执行合成。")
        return 2
    if args.dry_run:
        print("\n--dry-run：只确认声明，不处理音频。")
        return 0

    # 中间文件（含底稿补齐用的分轨）默认**保留**在首个素材旁，
    # 只有 --clean-temp 才清理；事后也可用 `audioclean.py clean <目录> --yes`。
    work: Path | None = None
    degraded: list[str] = []
    align_info: dict[str, dict] = {}
    try:
        # 1) 主轴：优先底稿，否则最长的声明轨
        all_paths = [s.path for a in m.stems.values() for s in a.sources]
        if m.reference:
            all_paths.append(m.reference)
        work = Path(all_paths[0]).resolve().parent / (Path(all_paths[0]).stem + "_assign_work")
        work.mkdir(parents=True, exist_ok=True)
        ref_path = m.reference or max(all_paths, key=lambda p: media.probe(p).duration)
        ref_env = onset_env(_mono16(ref_path))
        target_n = len(_decode(ref_path))
        print(f"\n主轴：{os.path.basename(ref_path)}（{target_n / SR:.2f}s）")

        # 2) 解码声明轨 + 对齐
        cache: dict[str, np.ndarray] = {}
        for p in dict.fromkeys(all_paths):
            x = _decode(p)
            dur_in = round(len(x) / SR, 3)
            off, ncc = (0.0, 0.0) if p == ref_path else _estimate_offset(p, ref_env)
            if args.align == "off":
                off = 0.0
            elif abs(off) > 0.15 and ncc >= 0.25:
                x = _align_to(x, off, target_n)
            else:
                # 小偏差或相关度低：不冒然平移，直接按长度对齐
                off = 0.0
            x = x[:target_n]
            if len(x) < target_n:
                x = np.pad(x, ((0, target_n - len(x)), (0, 0)))
            cache[p] = x
            align_info[os.path.basename(p)] = dict(
                duration_in=dur_in, offset_s=off, ncc=ncc, rms_db=round(_rms_db(x), 2),
            )

        # 3) 逐声部合成
        stems_mix: dict[str, np.ndarray] = {}
        level_db: dict[str, float] = {}
        chosen: dict[str, list[str]] = {}
        for stem in STEMS:
            a = m.stems.get(stem)
            if not a:
                continue
            srcs = [(s.path, s.weight) for s in a.sources]
            if a.mode == "best" and len(srcs) > 1:
                best = max(srcs, key=lambda t: _rms_db(cache[t[0]]))
                chosen[stem] = [os.path.basename(best[0])]
                y = cache[best[0]].copy()
                align_info[os.path.basename(best[0])]["selected_for"] = stem
            else:
                chosen[stem] = [os.path.basename(p) for p, _ in srcs]
                y = np.zeros((target_n, 2), dtype=np.float64)
                for p, w in srcs:
                    y += cache[p].astype(np.float64) * w
                y = y.astype(np.float32)
            if abs(a.gain_db) > 1e-6:
                y = (y.astype(np.float64) * (10 ** (a.gain_db / 20.0))).astype(np.float32)
            stems_mix[stem] = y
            level_db[stem] = round(_rms_db(y), 2)

        # 4) 底稿补齐未声明声部
        if m.fill_missing == "from_reference" and m.reference and m.missing_stems:
            try:
                extra = _fill_from_reference(work, m.reference, m.missing_stems)
                for stem, p in extra.items():
                    x, sr = read_wav(p)
                    if x.ndim == 1:
                        x = np.stack([x, x], 1)
                    if sr != SR:
                        from scipy import signal as ss
                        g = int(np.gcd(sr, SR))
                        x = ss.resample_poly(x, SR // g, sr // g, axis=0).astype(np.float32)
                    off, ncc = _estimate_offset(p, ref_env)
                    if args.align != "off" and abs(off) > 0.15 and ncc >= 0.25:
                        x = _align_to(x, off, target_n)
                    x = x[:target_n]
                    if len(x) < target_n:
                        x = np.pad(x, ((0, target_n - len(x)), (0, 0)))
                    stems_mix[stem] = x
                    chosen[stem] = [f"底稿分轨:{os.path.basename(p)}"]
                    level_db[stem] = round(_rms_db(x), 2)
                missed = [s for s in m.missing_stems if s not in extra]
                if missed:
                    degraded.append("底稿分轨缺少：" + "、".join(missed))
            except Exception as e:
                degraded.append(f"底稿补齐失败（{type(e).__name__}: {e}）；"
                                "未声明的声部留空，已声明声部照常合成。"
                                "如需补齐请先运行 scripts/bootstrap.sh 安装分轨环境")
        elif m.missing_stems:
            degrade_note = "未声明声部留空：" + "、".join(asg.STEM_LABELS[s] for s in m.missing_stems)
            degraded.append(degrade_note)

        gains = _balance_gain(level_db) if args.balance else {}
        acc = np.zeros((target_n, 2), dtype=np.float64)
        for stem, x in stems_mix.items():
            g = gains.get(stem, 0.0)
            acc += x.astype(np.float64) * (10 ** (g / 20.0))
        # 严禁硬削波：np.clip 会在母带之前就产生削波失真，母带修不回来。
        # 超 0dBFS 只做线性缩放，响度交给母带重新定标。
        peak = float(np.abs(acc).max()) if acc.size else 0.0
        scale_note = None
        if peak > 0.98:
            acc = (acc * (0.98 / peak)).astype(np.float32)
            scale_note = (f"混合峰值 {20 * np.log10(peak):+.1f} dBFS 超标 → 线性缩放 "
                          f"{20 * np.log10(0.98 / peak):+.1f}dB（不削波）")
        raw = work / "_raw.wav"
        _write_wav(raw, acc)

        # 5) 修复高通 + 混音宽度（都不属于母带）→ 母带（统一走 ac_core/master.py）
        filt = ["highpass=f=28"]
        if args.width > 0:
            w = 1.0 + args.width
            a, b = 0.5 * (1 + w), 0.5 * (1 - w)
            filt.append(f"pan=stereo|FL={a:.4f}*FL+{b:.4f}*FR|FR={b:.4f}*FL+{a:.4f}*FR")
        pre = work / "_pre.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(raw),
                        "-af", ",".join(filt), "-ar", str(SR), "-ac", "2",
                        "-c:a", "pcm_f32le", str(pre)], check=True)

        out = Path(args.out) if args.out else Path(all_paths[0]).parent / "声明合成_成品.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        spec = ac_master.MasterSpec(
            target_lufs=args.lufs, true_peak_dbtp=args.tp,
            comp=("light" if args.glue else "off"),
            comp_params=(dict(threshold_db=-14.0, ratio=float(args.glue_ratio),
                              attack_ms=20.0, release_ms=150.0, knee=2.0)
                         if args.glue else None))
        mres = ac_master.run_master(str(pre), str(out), spec, sample_rate=SR, channels=2,
                                    codec="pcm_s24le", log=print)
        post = media.measure_loudness(str(out))
        out_dur = media.probe(str(out)).duration
        ok = abs(target_n / SR - out_dur) < 0.05
        if scale_note:
            m.warnings = list(m.warnings) + [scale_note]

        report = dict(
            declaration=m.raw_text,
            manifest=m.as_dict(),
            chosen_sources=chosen,
            align=align_info,
            stem_levels_db=level_db,
            balance_gain_db=gains,
            degraded=degraded,
            warnings=m.warnings,
            pre_master_chain=filt,
            master=mres,
            master_chain=[mres["chain"]],
            output_loudness=post,
            length_ok=ok,
            output=str(out),
        )
        rep = out.with_name(out.stem + "_assignment_report.json")
        rep.write_text(json.dumps(report, ensure_ascii=False, indent=2))

        if not mres.get("ok"):
            rejected = Path(str(out) + ".rejected")
            try:
                out.replace(rejected)
            except OSError:
                rejected = out
            print(f"\n❌ 母带未达标，已拒绝交付：{mres['lufs']:.1f} LUFS / "
                  f"{mres['true_peak_dbfs']:.1f} dBTP（目标 {mres['target_lufs']:.1f} / "
                  f"{mres['true_peak_limit_dbtp']:.1f}）；未达标产物：{rejected}")
            return 2

        print(f"\n成品：{out}")
        print(f"清单：{rep}")
        print("声部来源：" + "、".join(f"{asg.STEM_LABELS[s]}={'/'.join(v)}" for s, v in chosen.items()))
        print(f"响度：{mres['lufs_in']} → {post.get('lufs')} LUFS，"
              f"真峰值 {post.get('true_peak_dbfs')} dBFS；长度校验 {'✅' if ok else '⚠ 有偏差'}")
        for d in degraded:
            print(f"  ⚠ {d}")
        return 0 if ok else 1
    finally:
        import shutil
        if work is None:
            pass
        elif getattr(args, "clean_temp", False):
            shutil.rmtree(work, ignore_errors=True)
            print(f"中间文件已清理（--clean-temp）：{work}")
        else:
            print(f"中间文件保留：{work}（含底稿补齐分轨；"
                  f"要清理用 `python3 scripts/audioclean.py clean {work} --yes`）")


def self_test() -> int:
    files = ["/tmp/鼓.wav", "/tmp/bass_track.m4a", "/tmp/主唱.wav"]
    m = asg.parse_declaration("鼓 = 鼓.wav 70% + bass_track.m4a 30%\n主唱.wav 是主唱", files)
    assert m.valid, m.errors
    d = m.stems["drums"].sources
    assert abs(d[0].weight - 0.7) < 1e-6 and abs(d[1].weight - 0.3) < 1e-6, d
    assert "vocals" in m.stems
    m2 = asg.parse_declaration("第一段是鼓，第二段是贝斯，第三段是主唱", files)
    assert m2.valid and m2.stems["drums"].sources[0].path == "/tmp/鼓.wav", m2.as_dict()
    assert m2.stems["bass"].sources[0].path == "/tmp/bass_track.m4a"
    assert m2.stems["vocals"].sources[0].path == "/tmp/主唱.wav"
    m3 = asg.parse_declaration("不存在的声部 = 鼓.wav", files)
    assert "没看懂" in "".join(m3.warnings)
    table = asg.render_confirmation(m)
    assert "70%" in table and "30%" in table
    print("self-test OK: 声明解析 / 权重分布 / 序号声明 / 确认表 / 未知声部提示")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="声明式声部合成（按用户指定把音频分发到声部）")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("guide", help="打印小白引导").set_defaults(func=cmd_guide)
    sub.add_parser("self-test", help="解析与确认表自检").set_defaults(func=lambda a: self_test())

    t = sub.add_parser("template", help="按现有文件生成填空声明模板")
    t.add_argument("files", nargs="+")
    t.set_defaults(func=cmd_template)

    for name in ("parse", "run"):
        s = sub.add_parser(name, help="解析并确认声明" if name == "parse" else "按声明合成成品")
        s.add_argument("--declare", help="声明文本，或 @声明文件（与 --manifest 二选一）")
        s.add_argument("--manifest", help="结构化 JSON 清单（与声明文本二选一）")
        s.add_argument("--files", nargs="*", default=[], help="用户提供的音频/视频文件（用于匹配文件名与序号）")
        if name == "parse":
            s.add_argument("--json", help="把解析出的清单写入 JSON")
        else:
            s.add_argument("--out", help="成品路径（默认写在首个素材所在目录）")
            s.add_argument("--dry-run", action="store_true", help="只打印确认表，不处理音频")
            s.add_argument("--align", default="auto", choices=["auto", "off"], help="是否自动对齐各轨（默认 auto）")
            s.add_argument("--balance", action="store_true", help="自动拉平各声部电平（±6dB 内）")
            s.add_argument("--lufs", type=float, default=-14.0, help="目标响度，默认 -14 LUFS")
            s.add_argument("--tp", type=float, default=-1.5, help="真峰值上限 dBTP")
            s.add_argument("--lra", type=float, default=None,
                           help="动态范围参考值 LU（仅记录：母带不强制压动态）")
            s.add_argument("--glue", action="store_true", default=True)
            s.add_argument("--no-glue", dest="glue", action="store_false")
            s.add_argument("--glue-ratio", type=float, default=2.0)
            s.add_argument("--width", type=float, default=0.08)
            s.add_argument("--clean-temp", action="store_true",
                           help="跑完就删掉 <首个素材名>_assign_work/ 中间文件（默认保留）")
        s.set_defaults(func=cmd_parse if name == "parse" else cmd_run)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
