#!/usr/bin/env python3
"""BandLive Audio Cleaner —— 乐队现场录音清理 CLI。

用法
----
  python3 scripts/audioclean.py analyze  <文件|目录>            # 只体检，不改动
  python3 scripts/audioclean.py run      <文件|目录> [选项]     # 清理并输出
  python3 scripts/audioclean.py bootstrap [--extra]             # 安装分轨环境（demucs）
  python3 scripts/audioclean.py guide                           # 小白入口：选择题 + 声明示例
  python3 scripts/audioclean.py feedback-help                   # 打印听感访谈话术
  python3 scripts/audioclean.py context-help                    # 打印录制背景访谈话术

常用示例
--------
  # 直接清理，自动判断
  python3 scripts/audioclean.py run 现场录像.mp4 --out ./cleaned

  # 告诉它你听到的问题
  python3 scripts/audioclean.py run 现场录像.mp4 --feedback "太闷，鼓听不清，前面有人在说话"

  # 指定做 6 分轨后逐轨处理（需要 demucs）
  python3 scripts/audioclean.py run ./素材目录 --stems force --extract guitar,piano

  # 只要诊断报告，不落盘
  python3 scripts/audioclean.py analyze ./素材目录 --json report.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ac_core import media, pipeline, sections as sections_mod, stems_analysis
from ac_core.analyze import diagnose
from ac_core.intent import (apply_tune, context_prompt, feedback_prompt, load_tune,
                            parse_context, parse_feedback)
from ac_core.plan import build_plan
from ac_core.report import render_markdown, write_reports
from ac_core.report_html import write_html_report

PROFILES = {
    "band-live-video": "乐队现场 / 培训录像（默认，目标 -16 LUFS）",
    "band-live-audio": "纯音频演出（目标 -14 LUFS）",
    "rehearsal-room": "排练房（房间轰鸣重）",
    "gentle": "保守处理，只做最小必要修复",
    "archive": "存档，保持原响度",
}


def _log(msg: str, quiet: bool = False):
    if not quiet:
        print(msg, flush=True)


def _out_path(src: str, out_root: str, in_root: str, ext: str) -> str:
    base = os.path.splitext(os.path.basename(src))[0]
    if in_root and os.path.isdir(in_root):
        rel = os.path.relpath(os.path.dirname(src), in_root)
        sub = "" if rel == "." else rel
    else:
        sub = ""
    name = f"{base}_clean{ext}"
    return os.path.join(out_root, sub, name)


def _decide_stems(diag, plan, opts, quiet, fb=None) -> tuple:
    """决定是否走分轨：返回 (use_stems: bool, reason: str)。"""
    if opts.stems == "off":
        return False, "用户指定关闭分轨"
    if opts.stems == "force" or plan.force_stems or opts.extract:
        return True, ("用户要求分轨" if opts.stems == "force" else
                      ("用户点名分离声部" if opts.extract else "用户要求「分出层次」"))
    # 有些判断**只能**靠分轨完成，不开分轨就只能猜：
    if fb is not None:
        if getattr(fb, "mute_tail", False):
            return True, "要判断结尾是讲话还是掌声，必须先分轨（看人声轨是否还在、乐器是否已停）"
        if getattr(fb, "hum_mentioned", False):
            return True, "要判断「嗡嗡声」是乐器本体还是房间隆隆，必须先分轨"
    if getattr(opts, "mute_scope", "") in ("pre-roll", "head-tail"):
        # 不是"整段静音"而是"只压人声"：必须知道哪一轨是人声、那段有没有音乐，
        # 没有分轨就只能猜，猜错就把伴奏/掌声一起切了。
        return True, "要去掉头/尾的说话声，必须先分轨：只压人声轨，音乐与掌声原样保留"
    # auto：有明显频段冲突/闷/远时才值得分轨（分轨有代价）
    if diag.has("DULL") and diag.get_sev("DULL") >= 0.7:
        return True, "检测到严重发闷/远距离，分轨后逐轨修复效果更好"
    if diag.has("LOW_MUD") and diag.has("MUD"):
        return True, "低频与中低频同时堆积，需要分轨才能分别处理"
    return False, "整体问题可用整体 EQ 解决，不必分轨"


def _log_stem_table(profiles: dict, plan, quiet: bool) -> None:
    """把逐轨分析结果打出来——这是"分轨后到底看到了什么"的证据。"""
    if quiet or not profiles:
        return
    _log("      逐轨分析：", quiet)
    _log(f"        {'轨':<8}{'RMS':>8}{'SNR':>7}{'重心':>8}{'低频占比':>9}"
         f"{'工频':>7}  {'处方'}", quiet)
    for name in ("vocals", "drums", "bass", "guitar", "piano", "other"):
        p = profiles.get(name)
        if p is None:
            continue
        sp = plan.stems.get(name)
        codes = ",".join(i["code"] for i in p.issues) or "-"
        hum = p.hum.get("detected_base", 0) or 0
        act = "电平%+.0f" % (sp.gain_db if sp else 0)
        extra = f" EQ{len(sp.eq)}" if sp and sp.eq else ""
        if sp and sp.hum_notches:
            extra += f" hum{len(sp.hum_notches)}点"
        if sp and sp.denoise > 0:
            extra += f" 降噪{sp.denoise:.2f}"
        _log(f"        {name:<8}{p.rms_db:8.1f}{p.snr_db:7.1f}{p.centroid:8.0f}"
             f"{p.lf_share_db:9.1f}{hum:7.0f}  [{codes}] {act}{extra}", quiet)


def run_one(src: str, args, out_root: str, in_root: str, index: int, total: int) -> dict:
    quiet = args.quiet
    tag = f"[{index}/{total}]"
    _log(f"{tag} {os.path.basename(src)}", quiet)

    t_start = time.time()
    result = {"input": src, "status": "failed", "output": None}
    try:
        diag = diagnose(src, verbose=False)
        _log(f"      诊断：{diag.lufs:.1f} LUFS · 重心 {diag.centroid:.0f}Hz · "
             f"SNR {diag.snr_db:.0f}dB · 检出 {len(diag.issues)} 项", quiet)
        if diag.issues and not quiet:
            for i in diag.issues:
                _log(f"        · {i.code:<11} {i.note}", quiet)

        # 段落扫描：1–4 秒粒度看整首歌怎么走。它是"不同时间点不同处理"的依据，
        # 必须在定方案之前完成（否则只能整首一刀切）。
        sec_obj = None
        if getattr(args, "dynamic_tone", "auto") != "off":
            try:
                sec_obj = sections_mod.analyze(src, win_sec=args.section_sec)
                if not quiet and sec_obj.sections:
                    _log(f"      段落：{len(sec_obj.sections)} 段 / 窗口 {sec_obj.win_sec:.1f}s"
                         f"（{', '.join(f'{x.start:.0f}-{x.end:.0f}s' for x in sec_obj.sections[:5])}"
                         f"{' …' if len(sec_obj.sections) > 5 else ''}）", quiet)
            except Exception as e:
                _log(f"      ⚠ 段落扫描失败，退回整首静态处理：{e}", quiet)
                sec_obj = None

        fb = parse_feedback(args.feedback or "")
        rc = parse_context(getattr(args, "context", "") or "")
        if not rc.empty and not quiet:
            tags = "、".join(f"{m['field']}={m['label']}" for m in rc.matched)
            _log(f"      录制背景：{tags}", quiet)
        # 报告面板给的精确调参优先于关键词解析：自然语言只说方向，dB 必须原样送达
        if getattr(args, "tune", None):
            try:
                apply_tune(fb, load_tune(args.tune))
                _log(f"      报告调参：{args.tune[:120]}", quiet)
            except (OSError, ValueError) as e:
                raise media.MediaError(str(e))
        if getattr(args, "hum", "auto") != "auto":
            fb.hum = {"off": 0.0, "soft": 0.42, "strong": 1.3}[args.hum]
            fb.hum_mentioned = True
            _log(f"      嗡嗡声：{args.hum}", quiet)
        plan = build_plan(diag, profile=args.profile,
                          target_lufs=args.target_lufs,
                          denoise_override=args.denoise,
                          mute_scope=args.mute_scope,
                          feedback=fb,
                          context=rc,
                          sections=sec_obj,
                          tone=getattr(args, "dynamic_tone", "auto"),
                          expander=getattr(args, "expander", "auto"),
                          master=getattr(args, "master", "auto"))
        if fb.unknowns and not quiet:
            _log(f"      ⚠ 有听感描述没听懂：{fb.unknowns}（已忽略，可用标准说法重述）", quiet)

        desc = [f"降噪 {plan.denoise:.2f}", f"HPF {plan.highpass:.0f}Hz",
                f"EQ {len(plan.eq)} 段"]
        if plan.mute_regions:
            desc.append(f"整段归零 {plan.mute_regions[0][0]:.1f}-{plan.mute_regions[0][1]:.1f}s")
        if plan.voice_regions:
            desc.append(f"只压人声 {len(plan.voice_regions)} 段")
        if plan.hum_notches:
            desc.append(f"hum 陷波 {len(plan.hum_notches)} 点")
        if plan.dynamic_tone:
            desc.append(f"段落动态 {len(plan.dynamic_tone)} 段（±"
                        f"{max(abs(v) for _a, _b, g in plan.dynamic_tone for v in g):.1f}dB）")
        _log("      方案：" + " / ".join(desc), quiet)

        if args.dry_run:
            _log("      --dry-run：不落盘", quiet)
            result.update({"status": "dry-run", "plan": plan.as_dict(),
                           "diagnosis": diag.as_dict()})
            return result

        ext = os.path.splitext(src)[1].lower()
        if diag.info.is_video:
            out_ext = ".mp4" if ext in (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".ts") else ext
            if ext in (".mov", ".mkv"):
                out_ext = ext  # 保留原容器，避免流不兼容
        else:
            out_ext = ".wav"
        out_path = _out_path(src, out_root, in_root, out_ext)
        if os.path.exists(out_path) and not args.force:
            _log(f"      跳过（已存在，--force 覆盖）：{out_path}", quiet)
            result.update({"status": "skipped", "output": out_path})
            return result

        degraded = []
        saved_stems: dict = {}
        use_stems, why = _decide_stems(diag, plan, args, quiet, fb=fb)
        if use_stems and pipeline.find_demucs() is None:
            use_stems = False
            degraded.append("未安装 demucs，已降级为「整体处理（Tier 0）」。"
                            "要启用 6 分轨请运行 scripts/bootstrap.sh")
            _log("      ⚠ 未找到 demucs → 降级为整体处理", quiet)
        if use_stems:
            _log(f"      分轨：{why}", quiet)
        mode = "6 分轨逐轨处理 + 重混" if use_stems else "整体处理（Tier 0）"

        tmp = tempfile.mkdtemp(prefix="audioclean_")
        raw = os.path.join(tmp, "audio.f32")
        stems = {}
        raw_sr = None
        try:
            if use_stems:
                stem_root = os.path.join(tmp, "stems")
                try:
                    stems = pipeline.separate(src, stem_root, model=args.model,
                                              two_stems=args.two_stems,
                                              device=args.device)
                    _log(f"      分轨完成：{', '.join(sorted(stems))}", quiet)
                except media.MediaError as e:
                    degraded.append(f"分轨失败，已降级为整体处理：{e}")
                    _log(f"      ⚠ 分轨失败 → 降级：{e}", quiet)
                    use_stems = False

            profiles: dict = {}
            tail_region = None
            tail_speech = False
            if use_stems and stems:
                # ---- 先分轨，再分析，最后才定处方 ----
                # 顺序不能反：没有逐轨数据就定处方，等于用一张固定表套所有素材。
                sr_s, ch_s, _n_s = pipeline._probe_stems(stems)
                profiles = stems_analysis.analyze_stems(stems, sr_s, ch_s, mix=diag)
                _mstart, _mend = stems_analysis.music_span(profiles, diag.duration)
                if _mend is not None and diag.duration - _mend >= 0.8:
                    tail_region = (_mend, diag.duration)
                    tail_speech, _tr = stems_analysis.tail_is_speech(
                        profiles, _mend, diag.duration)
                plan = build_plan(diag, profile=args.profile,
                                  target_lufs=args.target_lufs,
                                  denoise_override=args.denoise,
                                  mute_scope=args.mute_scope,
                                  feedback=fb,
                                  context=rc,
                                  stem_profiles=profiles,
                                  tail_region=tail_region,
                                  tail_has_speech=tail_speech,
                                  sections=sec_obj,
                                  tone=getattr(args, "dynamic_tone", "auto"),
                                  expander=getattr(args, "expander", "auto"),
                                  master=getattr(args, "master", "auto"))
                _log_stem_table(profiles, plan, quiet)
                if _mend is not None:
                    _log(f"      结构：乐器活跃 {_mstart:.2f}–{_mend:.2f}s / 总长 {diag.duration:.2f}s"
                         + (f"；结尾 {tail_region[1] - tail_region[0]:.1f}s "
                            f"{'判为讲话 → 只压人声' if tail_speech else '判为自然收尾/掌声 → 不动'}"
                            if tail_region else ""), quiet)
                if plan.voice_regions:
                    vr = "、".join(f"{a:.2f}–{b:.2f}s" for a, b in plan.voice_regions)
                    _log(f"      只压人声区间（音乐/掌声保留）：{vr}", quiet)
                if plan.mute_regions:
                    mr = "、".join(f"{a:.2f}–{b:.2f}s" for a, b in plan.mute_regions)
                    _log(f"      整段归零区间（该段无音乐也无环境声）：{mr}", quiet)

                info = pipeline.render_stems(stems, diag, plan, raw,
                                             stems_weight=args.stems_weight,
                                             profiles=profiles)
                raw_sr = info.get("raw_sample_rate")
                _log(f"      逐轨处理+重混：{info['seconds']}s", quiet)
            else:
                mode = "整体处理（Tier 0）"
                info = pipeline.render_tier0(src, diag, plan, raw)
                _log(f"      渲染：{info['seconds']}s", quiet)

            # 第二遍响度校正 + 峰值保护
            # 1) EQ/降噪会改变整体能量，一次性增益必然偏 1-3dB → 补差值
            # 2) 重混可能让峰值超过 0dBFS（分轨相加、频段重叠），
            #    若只靠末端 limiter，会被硬压十几 dB 产生失真；
            #    这里先退增益，宁可响度略低也不让 limiter 干重活。
            raw_fs = raw_sr or diag.sample_rate
            extra_gain = 0.0
            raw_m = media.measure_raw_loudness(raw, raw_fs, diag.channels)
            if raw_m.get("lufs") is not None:
                delta = plan.target_lufs - float(raw_m["lufs"])
                peak = raw_m.get("true_peak_dbfs")
                if peak is not None and (peak + delta) > (plan.true_peak_limit + 0.5):
                    capped = plan.true_peak_limit - float(peak)
                    plan.warnings.append(
                        f"重混后峰值 {peak:.1f}dBFS 偏高，为免限幅器过度压缩，"
                        f"增益从 {delta:+.1f}dB 收敛到 {capped:+.1f}dB"
                        f"（最终响度会略低于目标 {plan.target_lufs:.1f} LUFS）")
                    _log(f"      ⚠ 峰值保护：增益 {delta:+.1f} → {capped:+.1f}dB", quiet)
                    delta = capped
                if abs(delta) >= 0.3:
                    extra_gain = round(delta, 2)
                    _log(f"      响度校正：{raw_m['lufs']:.1f} → 目标 {plan.target_lufs:.1f} "
                         f"（补 {extra_gain:+.1f}dB）", quiet)
                else:
                    _log(f"      响度：{raw_m['lufs']:.1f} LUFS（已达目标）", quiet)

            pipeline.finalize(src, raw, out_path, diag, plan,
                              raw_sample_rate=raw_sr,
                              audio_codec=args.audio_codec,
                              audio_bitrate=args.audio_bitrate,
                              extra_gain_db=extra_gain)

            # 保存分轨产物（必须在这里：临时目录马上就会被清掉）
            if args.save_stems and stems:
                stem_root = os.path.splitext(out_path)[0] + "_stems"
                os.makedirs(stem_root, exist_ok=True)
                import subprocess as _sp
                for name, p in stems.items():
                    dst = os.path.join(stem_root, f"{name}.wav")
                    r = _sp.run(["ffmpeg", "-v", "error", "-y", "-i", p,
                                 "-c:a", "pcm_s24le", dst], capture_output=True, text=True)
                    if r.returncode != 0:
                        raise media.MediaError(f"保存分轨 {name} 失败：{r.stderr.strip()[:200]}")
                    saved_stems[name] = dst
                _log(f"      分轨已保存：{stem_root}/", quiet)
            elif stems and args.keep_temp:
                saved_stems = dict(stems)
        finally:
            if args.keep_temp:
                _log(f"      临时文件保留：{tmp}", quiet)
            else:
                import shutil
                shutil.rmtree(tmp, ignore_errors=True)

        chk = media.compare_length(src, out_path)
        after = pipeline.measure_output(out_path)
        try:
            after_diag = diagnose(out_path, verbose=False)
            after_d = after_diag.as_dict()
        except Exception:
            after_d = {}

        ctx = {
            "input": src,
            "output": out_path,
            "mode": mode,
            "profile": args.profile,
            "feedback_text": args.feedback or "",
            "context": rc.as_dict(),
            "diagnosis": diag.as_dict(),
            "plan": plan.as_dict(),
            "after_metrics": after,
            "after_diag": after_d,
            "final_lufs": after.get("lufs"),
            "length_check": chk,
            "stems": saved_stems,
            "stem_profiles": {k: v.as_dict() for k, v in (profiles or {}).items()},
            "structure": {
                "performance_start_sec": round(diag.performance_start, 2),
                "music_end_sec": round(tail_region[0], 2) if tail_region else None,
                "tail_sec": round(tail_region[1] - tail_region[0], 2) if tail_region else None,
                "tail_is_speech": tail_speech,
            },
            "sections": sec_obj.as_dict() if sec_obj else None,
            "stem_model": args.model if use_stems else None,
            "stem_weight": args.stems_weight if use_stems else None,
            "degraded": degraded,
            "elapsed_sec": round(time.time() - t_start, 2),
            "version": "1.1.0",
            "cli": {
                "profile": args.profile,
                "context": getattr(args, "context", "") or "",
                "mute_scope": args.mute_scope,
                "stems": args.stems,
                "stems_weight": args.stems_weight,
                "model": args.model,
                "two_stems": args.two_stems,
                "device": args.device,
                "audio_codec": args.audio_codec,
                "audio_bitrate": args.audio_bitrate,
                "denoise": args.denoise,
                "target_lufs": args.target_lufs,
                "force": bool(args.force),
            },
            "_diag": diag,
            "_plan": plan,
        }
        json_path = os.path.splitext(out_path)[0] + ".report.json"
        md_path = os.path.splitext(out_path)[0] + ".report.md"
        html_path = os.path.splitext(out_path)[0] + ".report.html"
        write_reports(json_path, md_path, ctx)
        # HTML 报告每次必出：它是唯一"能看 + 能调 + 能生成下一步指令"的载体
        try:
            write_html_report(html_path, ctx)
        except Exception as e:  # 报告失败不能拖垮已完成的音频
            _log(f"      ⚠ HTML 报告生成失败（音频已正常输出）：{type(e).__name__}: {e}", quiet)
            if args.debug:
                traceback.print_exc()
            html_path = None

        ok = chk.get("ok")
        _log(f"      输出：{out_path}", quiet)
        if html_path:
            _log(f"      报告：{html_path}（可拖动调参并生成下一步提示词）", quiet)
        _log(f"      校验：{'✅ 长度一致' if ok else '❌ 长度偏差 ' + str(chk.get('delta_sec'))}"
             f" / 响度 {after.get('lufs', float('nan')):.1f} LUFS", quiet)
        result.update({"status": "ok" if ok else "ok-length-warn",
                       "output": out_path, "report_md": md_path,
                       "report_html": html_path,
                       "length_check": chk, "mode": mode})

    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        _log(f"      ❌ 失败：{result['error']}", quiet)
        if args.debug:
            traceback.print_exc()
    finally:
        result["elapsed_sec"] = round(time.time() - t_start, 2)
    return result


def cmd_analyze(args) -> int:
    files = media.scan_inputs(args.input, recursive=not args.no_recursive)
    if not files:
        print("没有找到可处理的音频/视频文件。")
        return 1
    all_d: dict = {}
    for i, src in enumerate(files, 1):
        print(f"[{i}/{len(files)}] {src}")
        d = diagnose(src, verbose=not args.quiet)
        all_d[src] = d.as_dict()
        if not args.quiet:
            print(render_markdown({"input": src, "output": "(未处理)", "diagnosis": d.as_dict(),
                                   "plan": build_plan(d).as_dict(), "after_metrics": {},
                                   "length_check": {"ok": True}, "_diag": d,
                                   "_plan": build_plan(d)}))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(all_d, f, ensure_ascii=False, indent=2)
        print(f"已写入 {args.json}")
    return 0


def cmd_run(args) -> int:
    files = media.scan_inputs(args.input, recursive=not args.no_recursive)
    if not files:
        print("没有找到可处理的音频/视频文件。")
        return 1
    in_root = args.input if os.path.isdir(args.input) else os.path.dirname(args.input)
    out_root = args.out or os.path.join(in_root or ".", "cleaned")
    os.makedirs(out_root, exist_ok=True)

    print(f"待处理 {len(files)} 个文件 → {out_root}")
    if args.feedback:
        print(f"听感输入：「{args.feedback}」")
    if getattr(args, "context", ""):
        print(f"录制背景：「{args.context}」")
    print("─" * 60)
    results = []
    for i, src in enumerate(files, 1):
        results.append(run_one(src, args, out_root, in_root, i, len(files)))
    print("─" * 60)

    ok = [r for r in results if r["status"].startswith("ok")]
    skip = [r for r in results if r["status"] == "skipped"]
    bad = [r for r in results if r["status"] == "failed"]
    dry = [r for r in results if r["status"] == "dry-run"]
    print(f"完成：成功 {len(ok)} / 跳过 {len(skip)} / 失败 {len(bad)}"
          + (f" / 预演 {len(dry)}" if dry else ""))
    for r in bad:
        print(f"  ❌ {os.path.basename(r['input'])}：{r.get('error')}")
    if args.json_summary:
        with open(args.json_summary, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
    return 0 if not bad else 2


def cmd_bootstrap(args) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "bootstrap.sh")
    if not os.path.exists(script):
        print(f"找不到 {script}")
        return 1
    import subprocess
    cmd = ["bash", script]
    if args.extra:
        cmd.append("--extra")
    return subprocess.call(cmd)


def cmd_guide(args) -> int:
    print("=" * 66)
    print("  第一次用？先回一个数字，我按你的情况一步步来")
    print("=" * 66)
    print("\n1. 修声音：一条录像/录音闷、轰、有嗡嗡声、前面有人说话")
    print("2. 理素材：多个机位视频 + 多条录音混在一起，要分清并按歌分好（不修声音）")
    print("3. 拼成品：同一首歌有好几份录音，挑每样最好的合出一条干净成品")
    print("4. 指定声部合成：我有几段分开录的音频，要自己指定哪段当鼓、哪段当人声")
    print("5. 配歌词：给视频做同步歌词字幕")
    print("\n不知道选几也没关系，直接说「我有 X 个文件，想……」就行。")
    print("\n如果选 4（指定哪段录音当哪个声部），可以这样告诉我：")
    print("  鼓 = drum.wav")
    print("  贝斯 = bass.m4a")
    print("  人声 = 主唱.wav")
    print("  底稿 = 现场混音.wav        # 可选：用它补齐没单独录的声部")
    print("  鼓 = 底鼓麦.wav 60% + 吊镲麦.wav 40%   # 同一声部多段按比例分布")
    print("  也可以说大白话：「第一段是鼓，第二段是贝斯，第三段是主唱」")
    print("  我会先把「声部声明确认表」给你核对，你说对了再合成，原文件不动。")
    print("\n常用入口：")
    print("  python3 scripts/audioclean.py feedback-help      # 怎么描述「哪里难听」")
    print("  python3 scripts/audioclean.py context-help       # 怎么描述「怎么录的」")
    print("  python3 scripts/stem_assign.py guide             # 指定声部合成的完整引导")
    print("  python3 scripts/stem_assign.py template <文件...> # 生成填空声明表")
    print("\n完整的小白交互话术见 references/onboarding.md")
    return 0


def cmd_feedback_help(args) -> int:
    print(feedback_prompt())
    print("\n可以直接照着说（整句发给我即可）：")
    for s in ["太闷了，人声听不清", "低频轰得很", "后面有点刺耳、齿音重",
              "底噪/嘶声很明显", "前面有人在说话，帮我静音掉", "鼓太弱了，不实",
              "声音太散、没层次", "有点混响、发空", "太响了，有破音", "要更通透一点",
              "稍微去掉一点点嗡嗡声就行", "结尾有人在说话，音乐别动"]:
        print(f"  · {s}")
    print("\n引擎会原样记下你的话，再翻译成处理动作；不会要求你填频率或参数。")
    return 0


def cmd_context_help(args) -> int:
    print(context_prompt())
    print("\n可以直接照着说（整句发给我即可）：")
    for s in ["手机iPhone直录的网课，室内有空调，开头有讲话，用于复盘",
              "乐队现场演出，现场用专业话筒拾音，结尾有掌声，准备发布",
              "声卡内录的弹唱，安静房间，近距离领夹麦",
              "会议演讲，机内麦远距离单机位，户外有风，存档"]:
        print(f"  · {s}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="audioclean",
        description="乐队现场录音清理：去环境嗡声、按混音逻辑做频段平衡、"
                    "可选用 6 分轨逐轨修复后重混，输出与原素材严格等长。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="只做诊断，不改动文件")
    a.add_argument("input", help="音频/视频文件或目录")
    a.add_argument("--json", help="把诊断结果写入 JSON")
    a.add_argument("--quiet", action="store_true", help="只输出结论，不打印详情")
    a.add_argument("--no-recursive", action="store_true", help="目录不递归")
    a.set_defaults(func=cmd_analyze)

    r = sub.add_parser("run", help="执行清理并输出")
    r.add_argument("input", help="音频/视频文件或目录")
    r.add_argument("--out", help="输出目录（默认 <输入目录>/cleaned）")
    r.add_argument("--profile", default="band-live-video", choices=list(PROFILES),
                   help="场景预设")
    r.add_argument("--feedback", help="用户听感原话，如「太闷，鼓听不清，前面有人说话」")
    r.add_argument("--context",
                   help="录制背景描述，如「手机直录的网课，室内有空调，用于复盘」。"
                        "说明内容类型/录音方式/设备条件/环境/用途，引擎据此微调策略并写进报告")
    r.add_argument("--tune",
                   help="报告面板的结构化调参（JSON 或 @文件）。"
                        "例：'{\"eq\":[{\"freq_hz\":120,\"gain_db\":-2}],\"hum\":\"off\"}'")
    r.add_argument("--hum", default="auto", choices=["auto", "off", "soft", "strong"],
                   help="嗡嗡声处理档位：auto 按实测 / off 不动 / soft 只一点点 / strong 更彻底")
    r.add_argument("--dynamic-tone", default="auto",
                   choices=["auto", "off", "gentle", "strong"],
                   help="段落动态均衡（跟着歌曲走势做时变 EQ）：auto 默认 / off 关闭 / "
                        "gentle 更保守 / strong 更积极")
    r.add_argument("--section-sec", type=float, default=2.0,
                   help="段落扫描的窗口长度（秒，默认 2.0；步长固定 1s）")
    r.add_argument("--target-lufs", type=float, help="目标响度（覆盖 profile）")
    r.add_argument("--denoise", type=float, help="降噪强度 0-0.85（覆盖自动判断）")
    r.add_argument("--expander", default="auto", choices=["auto", "off", "on"],
                   help="下扩展器（收紧尾音/压低底噪串音）：auto 按实测底噪/动态范围判断 / "
                        "off 关闭 / on 强制启用")
    r.add_argument("--master", default="auto",
                   choices=["auto", "off", "on", "medium"],
                   help="母带（最后的 glue 混响 + 立体声宽度 + 响度提升）：auto 默认轻量 glue / "
                        "off 关闭（不加混响/宽度）/ on 轻量 glue / medium 中等空间感")
    r.add_argument("--mute-scope", default="pre-roll",
                   choices=["pre-roll", "head-tail", "none"],
                   help="头尾说话声的处理范围：pre-roll=仅开头（默认）/ "
                        "head-tail=开头+结尾 / none=不动。"
                        "**只压人声轨（vocals/other），音乐与掌声原样保留**；"
                        "只有确认该段无音乐也无环境声时才整段归零。长度始终不变")
    r.add_argument("--stems", default="auto", choices=["auto", "force", "off"],
                   help="分轨策略：auto 自动判断 / force 强制 / off 关闭")
    r.add_argument("--model", default=pipeline.DEMUCS_MODEL,
                   help="分轨模型：htdemucs_6s(默认) / htdemucs / htdemucs_ft / mdx_extra")
    r.add_argument("--two-stems", help="仅分两轨，如 vocals（用于只想去人声/只留伴奏）")
    r.add_argument("--extract", help="额外关注的声部，逗号分隔，如 guitar,piano")
    r.add_argument("--stems-weight", type=float, default=0.85,
                   help="分轨层权重 0-1（余下留给原始混合作保底，防分轨幻觉）")
    r.add_argument("--device", default="auto", help="demucs 设备：auto/cpu/mps/cuda")
    r.add_argument("--save-stems", action="store_true",
                   help="把分轨 wav 保存到 <输出名>_stems/ 供单独使用")
    r.add_argument("--audio-codec", default="aac", help="视频音频编码（aac/libopus/mp3）")
    r.add_argument("--audio-bitrate", default="256k", help="视频音频码率")
    r.add_argument("--dry-run", action="store_true", help="只出方案，不处理")
    r.add_argument("--force", action="store_true", help="覆盖已存在的输出")
    r.add_argument("--keep-temp", action="store_true", help="保留下载/中间文件")
    r.add_argument("--json-summary", help="把批处理结果写入 JSON")
    r.add_argument("--no-recursive", action="store_true", help="目录不递归")
    r.add_argument("--quiet", action="store_true", help="精简输出")
    r.add_argument("--debug", action="store_true", help="出错时打印堆栈")
    r.set_defaults(func=cmd_run)

    b = sub.add_parser("bootstrap", help="安装分轨环境（demucs + 模型预热）")
    b.add_argument("--extra", action="store_true", help="额外安装 audio-separator（UVR 模型）")
    b.set_defaults(func=cmd_bootstrap)

    g = sub.add_parser("guide", help="小白入口：选择题定位主线，含声部声明示例")
    g.set_defaults(func=cmd_guide)

    fh = sub.add_parser("feedback-help", help="打印听感访谈话术与可用说法")
    fh.set_defaults(func=cmd_feedback_help)

    ch = sub.add_parser("context-help", help="打印录制背景访谈话术与可用说法")
    ch.set_defaults(func=cmd_context_help)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
