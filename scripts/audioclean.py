#!/usr/bin/env python3
"""BandLive Audio Cleaner —— 乐队现场录音清理 CLI。

用法
----
  python3 scripts/audioclean.py analyze  <文件|目录>            # 只体检，不改动
  python3 scripts/audioclean.py run      <文件|目录> [选项]     # 清理并输出
  python3 scripts/audioclean.py master   <定稿音频> [选项]      # 只重做母带（不重跑清理/分轨）
  python3 scripts/audioclean.py mux      <原视频> <确认的WAV>   # 视频第二步：回封
  python3 scripts/audioclean.py clean    <目录> [--yes]         # 清理中间文件（默认预演）
  python3 scripts/audioclean.py bootstrap [--extra]             # 安装分轨环境（demucs）
  python3 scripts/audioclean.py guide                           # 小白入口：选择题 + 声明示例
  python3 scripts/audioclean.py feedback-help                   # 打印听感访谈话术
  python3 scripts/audioclean.py context-help                    # 打印录制背景访谈话术

产物落盘（硬规则）
----------------
  * 结果默认写在**源文件所在目录**（`--out` 可改）。
  * 分轨产物落盘到 `<结果根>/<源名>_stems/`（含 stems.json 清单），是全程产物：
    换权重、重跑母带、做声明合成都直接复用，默认不重跑分轨（`--re-separate` 强制重分）。
  * 清理定稿 `<源名>_premaster.wav`、母带成品、报告一律保留——用户要听最终结果。
  * 临时/中间文件默认建在**素材所在目录**下的 `<源名>_work/`；即使指定
    `--out` / `--work`，也在指定目录下按素材名（及相对结构）再建 `<源名>_work/`，
    绝不把临时文件平铺在目录里。默认保留，只有 `--clean-temp` 或 `clean` 子命令才清理。

视频两阶段（硬规则）
--------------------
  * 视频输入在 run 阶段**一律只输出清理后的 WAV**（--audio-only 默认开启，可省略），
    让用户先试听；用户确认后再用 `mux <原视频> <确认的WAV>` 合成视频。
  * 纯音频输入不需要这一步，直接产出成品音频。

常用示例
--------
  # 视频第一步：只出音频供试听（结果、分轨、定稿都落在素材旁边）
  python3 scripts/audioclean.py run 现场录像.mp4

  # 告诉它你听到的问题
  python3 scripts/audioclean.py run 现场录像.mp4 --feedback "太闷，鼓听不清，前面有人在说话"

  # 用户试听确认后的第二步：把已确认的 WAV 原样贴回画面
  python3 scripts/audioclean.py mux 现场录像.mp4 现场录像_clean.wav

  # 指定做 6 分轨后逐轨处理（需要 demucs），分轨落在 <源名>_stems/
  python3 scripts/audioclean.py run ./素材目录 --stems force --extract guitar,piano

  # 只要诊断报告，不落盘
  python3 scripts/audioclean.py analyze ./素材目录 --json report.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ac_core import dsp, fidelity, master, media, pipeline, sections as sections_mod, separation, stems_analysis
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


def _parse_vocal_region_boosts(specs) -> list:
    """把 `--vocal-boost-region START-END:dB` 解析为分段提升列表。

    形如 `63.15-65.95:4.0`（秒-秒:dB），可重复传多次；格式错误直接报错，不静默忽略。
    """
    out = []
    for spec in (specs or []):
        s = str(spec).strip().replace("，", ",")
        try:
            span, db_s = s.rsplit(":", 1)
            a_s, b_s = span.replace("–", "-").split("-", 1)
            a, b, g = float(a_s), float(b_s), float(db_s)
        except ValueError:
            raise media.MediaError(
                f"--vocal-boost-region 格式应为 START-END:dB（秒），例如 63.15-65.95:4.0，收到：{spec!r}")
        if a < 0 or b <= a:
            raise media.MediaError(f"--vocal-boost-region 起止时间无效：{spec!r}（要求 0 ≤ 起 < 止）")
        if abs(g) > 12:
            raise media.MediaError(f"--vocal-boost-region 增益超出 ±12dB 范围：{spec!r}")
        out.append({"start_sec": round(a, 3), "end_sec": round(b, 3), "gain_db": round(g, 2)})
    return out


def _parse_stem_region_boosts(specs) -> list:
    """把 `--stem-boost-region STEM:START-END:dB` 解析为分轨局部提升列表。

    形如 `other:13.40-15.45:8.0`（分轨名:起-止秒:dB），可重复传多次。
    """
    out = []
    for spec in (specs or []):
        s = str(spec).strip()
        try:
            stem, rest = s.split(":", 1)
            stem = stem.strip()
            span, db_s = rest.rsplit(":", 1)
            a_s, b_s = span.replace("–", "-").split("-", 1)
            a, b, g = float(a_s), float(b_s), float(db_s)
        except ValueError:
            raise media.MediaError(
                "--stem-boost-region 格式应为 STEM:START-END:dB，例如 other:13.40-15.45:8.0，"
                f"收到：{spec!r}")
        if not stem:
            raise media.MediaError(f"--stem-boost-region 缺少分轨名：{spec!r}")
        if a < 0 or b <= a:
            raise media.MediaError(f"--stem-boost-region 起止时间无效：{spec!r}（要求 0 ≤ 起 < 止）")
        if abs(g) > 12:
            raise media.MediaError(f"--stem-boost-region 增益超出 ±12dB 范围：{spec!r}")
        out.append({"stem": stem, "start_sec": round(a, 3), "end_sec": round(b, 3),
                    "gain_db": round(g, 2)})
    return out


def _out_path(src: str, out_root: str, in_root: str, ext: str,
              suffix: str = "_clean") -> str:
    base = os.path.splitext(os.path.basename(src))[0]
    if in_root and os.path.isdir(in_root):
        rel = os.path.relpath(os.path.dirname(src), in_root)
        sub = "" if rel == "." else rel
    else:
        sub = ""
    return os.path.join(out_root, sub, f"{base}{suffix}{ext}")


def _stage_sidecar(out_path: str) -> str:
    """清理阶段与母带阶段之间的交接单：母带据此知道定稿文件、目标与实测。"""
    return os.path.splitext(out_path)[0] + ".stage.json"


# --------------------------------------------------------------------------
# 产物落盘规则（硬规则）
# --------------------------------------------------------------------------
# 1) 结果默认写在**源文件所在目录**（--out 可改）。
# 2) 分轨产物是全程都要用的重要文件：默认落盘到 <结果根>/<源名>_stems/，
#    并写 stems.json 清单；后续阶段（重跑母带、换分轨权重、声明合成）一律复用它。
# 3) 清理定稿 <源名>_premaster.wav、母带成品、报告一律保留——用户要听最终结果。
# 4) 临时文件（<源名>_work/ 里的裸流、未达标 .rejected 等）默认建在素材所在目录下，
#    指定 --out / --work 时也在指定目录下按素材名另建子目录，绝不平铺；
#    默认保留，只有用户明确要求才清理：
#    运行中加 --clean-temp，或事后用 `audioclean.py clean <路径> --yes`。

STEM_MANIFEST = "stems.json"
WORK_SUFFIX = "_work"
STEMS_SUFFIX = "_stems"


def _src_dir(src: str) -> str:
    return os.path.dirname(os.path.abspath(src)) or "."


def _base_name(src: str) -> str:
    return os.path.splitext(os.path.basename(src))[0]


def _stems_root(src: str, args, out_root: str, in_root: str) -> str:
    """分轨产物目录。默认跟着结果走（--out 指定则在其下），--stems-dir 可单独指定。"""
    root = getattr(args, "stems_dir", None) or out_root
    return _out_path(src, root, in_root, "", suffix=STEMS_SUFFIX)


def _work_dir_for(src: str, args, out_root: str, in_root: str) -> str:
    """单个素材的临时文件目录（硬规则）。

    默认落在素材所在目录下的 `<源名>_work/`；即使指定 --out 或 --work，
    也在指定目录下按素材名（以及输入目录的相对结构）再建 `<源名>_work/`，
    所有中间文件都进这个目录，绝不把临时文件平铺在结果根或工作根里。
    """
    root = getattr(args, "work", None) or out_root
    return _out_path(src, root, in_root, "", suffix=WORK_SUFFIX)


def _dir_size(path: str) -> str:
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    for unit in ("B", "KB", "MB", "GB"):
        if total < 1024 or unit == "GB":
            return f"{total:.0f}{unit}" if unit == "B" else f"{total:.1f}{unit}"
        total /= 1024.0
    return f"{total:.1f}GB"


def _persist_stems(stems: dict, stem_dir: str, src: str, args, sep_info: dict | None = None) -> dict:
    """把分轨落盘为 <stem_dir>/<声部>.wav + stems.json（细节在 ac_core/separation.py）。"""
    return separation.persist_stems(
        stems, stem_dir, src,
        model=getattr(args, "model", separation.DEMUCS_MODEL),
        two_stems=getattr(args, "two_stems", None),
        device=getattr(args, "device", "auto"),
        sep_info=sep_info)


def _load_stems_manifest(stem_dir: str, src: str, args) -> dict:
    """已有分轨能复用就复用（校验逻辑在 ac_core/separation.load_cached_stems）。"""
    return separation.load_cached_stems(
        stem_dir, src,
        model=getattr(args, "model", separation.DEMUCS_MODEL),
        two_stems=getattr(args, "two_stems", None))


def _trash(path: str) -> bool:
    """删除一律走系统废纸篓，绝不 rm。找不到废纸篓通道就拒绝执行。"""
    import shutil as _sh
    for cmd in (["trash"], ["trash-put"], ["gio", "trash"]):
        exe = _sh.which(cmd[0])
        if exe:
            r = subprocess.run([exe] + cmd[1:] + [path], capture_output=True, text=True)
            return r.returncode == 0
    if sys.platform == "darwin":
        script = ('tell application "Finder" to delete POSIX file '
                  f'"{os.path.abspath(path)}"')
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        return r.returncode == 0
    return False


def _decide_stems(diag, plan, opts, quiet, fb=None) -> tuple:
    """决定是否走分轨：返回 (use_stems: bool, reason: str)。"""
    if opts.stems == "off":
        return False, "用户指定关闭分轨"
    if getattr(plan, "pitch_correct", None):
        return True, "要修正人声音高，必须先分轨取出 vocals 人声轨（只改人声，乐器不动）"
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


def _log_pitch_result(res, plan, degraded, quiet: bool) -> None:
    if not getattr(plan, "pitch_correct", None):
        return
    cfg = plan.pitch_correct
    if not res:
        msg = "人声音高修正未执行：本次没有拿到人声分轨处理结果"
        degraded.append(msg)
        _log(f"      ⚠ {msg}", quiet)
        return
    if res.get("applied"):
        _log(f"      人声音高修正（{cfg.get('preset')}，WORLD）：只动 vocals 轨，"
             f"修正 {res.get('frames_corrected', 0)} 帧，平均音准偏差 "
             f"{res.get('mean_abs_cents_before', 0):.1f} → "
             f"{res.get('mean_abs_cents_after', 0):.1f} 音分"
             f"（最大移动 {res.get('max_shift_cents', 0):.0f} 音分）", quiet)
        return
    reason = res.get("reason") or res.get("error") or "未说明原因"
    msg = f"人声音高修正未生效（{cfg.get('preset')}）：{reason}"
    degraded.append(msg)
    _log(f"      ⚠ {msg}", quiet)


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
                          master=getattr(args, "master", "on"),
                          master_comp=getattr(args, "master_comp", None),
                          destination=getattr(args, "destination", None),
                          vocal_boost_db=getattr(args, "vocal_boost", 0.0) or 0.0,
                          vocal_reverb_wet_db=getattr(args, "vocal_reverb", 0.0) or 0.0,
                          vocal_comp=getattr(args, "vocal_comp", "off"),
                          vocal_level=getattr(args, "vocal_level", "off"),
                          vocal_level_target_db=getattr(args, "vocal_level_db", None),
                          pitch_correct=getattr(args, "pitch_correct", None),
                          pitch_key=getattr(args, "pitch_key", None),
                          pitch_scale=getattr(args, "pitch_scale", "chromatic"),
                          section_level=getattr(args, "section_level", "auto"),
                          vocal_region_boosts=_parse_vocal_region_boosts(
                              getattr(args, "vocal_boost_region", None)),
                          stem_region_boosts=_parse_stem_region_boosts(
                              getattr(args, "stem_boost_region", None)))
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
        if plan.pitch_correct:
            desc.append(f"人声音高修正 {plan.pitch_correct.get('preset')}（仅 vocals 轨）")
        _log("      方案：" + " / ".join(desc), quiet)

        if args.dry_run:
            _log("      --dry-run：不落盘", quiet)
            result.update({"status": "dry-run", "plan": plan.as_dict(),
                           "diagnosis": diag.as_dict()})
            return result

        mux_video = bool(getattr(args, "mux_video", False))
        if mux_video:
            raise media.MediaError(
                "--mux-video 已停用：禁止跳过音频确认直接合成视频。"
                "请先 `audioclean.py run <原视频> --audio-only` 输出 WAV 供试听，"
                "确认后用 `audioclean.py mux <原视频> <确认的WAV>` 回封视频。")
        # 硬性流程：视频素材在 run 阶段一律只出音频（--audio-only 是默认且可省略），
        # 绝不在用户试听确认前合成视频；纯音频素材不触发这一步。
        audio_only = bool(getattr(args, "audio_only", False)) or diag.info.is_video
        if diag.info.is_video:
            _log("      视频素材：第一步只输出 WAV 供试听确认；"
                 "确认后用 `audioclean.py mux <原视频> <确认的WAV>` 回封视频", quiet)

        stage = getattr(args, "stage", "all")
        if stage == "clean" or audio_only or not diag.info.is_video:
            out_ext = ".wav"      # 音频阶段 / 视频第一阶段 / 纯音频素材：不合成视频
        else:
            ext = os.path.splitext(src)[1].lower()
            out_ext = ext if ext in (".mov", ".mkv") else (
                ".mp4" if ext in (".mp4", ".m4v", ".avi", ".webm", ".ts") else ext)
        out_path = _out_path(src, out_root, in_root, out_ext)
        premaster_path = _out_path(src, out_root, in_root, ".wav", suffix="_premaster")
        if stage == "clean":
            out_path = premaster_path     # 只清理：产物就是「已定稿的混音」
        if os.path.exists(out_path) and not args.force:
            _log(f"      跳过（已存在，--force 覆盖）：{out_path}", quiet)
            result.update({"status": "skipped", "output": out_path})
            return result

        degraded = []
        saved_stems: dict = {}
        stem_dir = _stems_root(src, args, out_root, in_root)
        use_stems, why = _decide_stems(diag, plan, args, quiet, fb=fb)
        if use_stems and not pipeline.separator_available():
            use_stems = False
            degraded.append("未安装分轨后端（BS-RoFormer / demucs），已降级为「整体处理（Tier 0）」。"
                            "要启用 6 分轨请运行 scripts/bootstrap.sh")
            _log("      ⚠ 未找到分轨后端 → 降级为整体处理", quiet)
        if plan.pitch_correct and not use_stems:
            msg = "人声音高修正未执行：需要先分轨取出 vocals 人声轨，本次未走分轨"
            degraded.append(msg)
            _log(f"      ⚠ {msg}", quiet)
        if use_stems:
            _log(f"      分轨：{why}", quiet)
        mode = "6 分轨逐轨处理 + 重混" if use_stems else "整体处理（Tier 0）"

        # 临时文件目录：默认建在素材所在目录下、按素材名独立成目录；
        # 指定 --out / --work 时同样按素材名（及相对目录结构）在其下建独立目录，不平铺。
        # 跑完**保留**。只有用户明确要求（--clean-temp 或事后 `audioclean.py clean`）才清理。
        tmp = _work_dir_for(src, args, out_root, in_root)
        os.makedirs(tmp, exist_ok=True)
        raw = os.path.join(tmp, "audio.f32")
        stems = {}
        raw_sr = None
        try:
            if use_stems:
                reused = ({} if getattr(args, "re_separate", False)
                          else _load_stems_manifest(stem_dir, src, args))
                if reused:
                    stems = reused
                    _log(f"      复用已有分轨（跳过重分）：{stem_dir}/", quiet)
                else:
                    try:
                        sep_out = os.path.join(tmp, "stems")
                        raw_stems = pipeline.separate(src, sep_out,
                                                      model=args.model,
                                                      two_stems=args.two_stems,
                                                      device=args.device)
                        sep_info = {}
                        try:
                            with open(os.path.join(sep_out, pipeline.SEPARATION_INFO_FILE),
                                      encoding="utf-8") as fh:
                                sep_info = json.load(fh)
                        except (OSError, ValueError):
                            sep_info = {}
                        if sep_info.get("fallback"):
                            _log(f"      ⚠ 分轨质检：{sep_info.get('requested_model')} 结果塌陷已作废，"
                                 f"改用 {sep_info.get('model_used')} 6 分轨（质检通过）", quiet)
                        elif sep_info.get("qc", {}).get("ok"):
                            _log("      分轨质检通过（六轨完整、人声未塌陷）", quiet)
                        _log(f"      分轨完成：{', '.join(sorted(raw_stems))}", quiet)
                        # 分轨是全程产物：立刻落盘，之后所有阶段都读这份文件
                        stems = _persist_stems(raw_stems, stem_dir, src, args, sep_info=sep_info)
                        _log(f"      分轨已保存：{stem_dir}/（含 {STEM_MANIFEST}）", quiet)
                    except media.MediaError as e:
                        degraded.append(f"分轨失败，已降级为整体处理：{e}")
                        _log(f"      ⚠ 分轨失败 → 降级：{e}", quiet)
                        use_stems = False
                saved_stems = dict(stems)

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
                                  master=getattr(args, "master", "on"),
                                  master_comp=getattr(args, "master_comp", None),
                                  destination=getattr(args, "destination", None),
                                  vocal_boost_db=getattr(args, "vocal_boost", 0.0) or 0.0,
                                  vocal_reverb_wet_db=getattr(args, "vocal_reverb", 0.0) or 0.0,
                                  vocal_comp=getattr(args, "vocal_comp", "off"),
                                  vocal_level=getattr(args, "vocal_level", "off"),
                                  vocal_level_target_db=getattr(args, "vocal_level_db", None),
                                  pitch_correct=getattr(args, "pitch_correct", None),
                                  pitch_key=getattr(args, "pitch_key", None),
                                  pitch_scale=getattr(args, "pitch_scale", "chromatic"),
                                  section_level=getattr(args, "section_level", "auto"),
                                  vocal_region_boosts=_parse_vocal_region_boosts(
                                      getattr(args, "vocal_boost_region", None)),
                                  stem_region_boosts=_parse_stem_region_boosts(
                                      getattr(args, "stem_boost_region", None)))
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
                                             profiles=profiles,
                                             work_dir=tmp,
                                             log=(lambda m: _log(m, quiet)))
                raw_sr = info.get("raw_sample_rate")
                _log_pitch_result(info.get("pitch"), plan, degraded, quiet)
                _log(f"      逐轨处理+重混：{info['seconds']}s", quiet)
            else:
                mode = "整体处理（Tier 0）"
                info = pipeline.render_tier0(src, diag, plan, raw)
                _log(f"      渲染：{info['seconds']}s", quiet)

            raw_fs = raw_sr or diag.sample_rate
            raw_ch = info.get("raw_channels") or diag.channels
            if plan.section_level:
                sl_info = dsp.level_sections(raw, raw_fs, raw_ch, **plan.section_level)
                if sl_info.get("applied"):
                    _log(f"      全曲段落电平均衡：活跃段离散度 "
                         f"{sl_info['active_spread_p90_p10_before_db']:.1f} → "
                         f"{sl_info['active_spread_p90_p10_after_db']:.1f}dB"
                         f"（增益 {sl_info['gain_range_db'][0]:+.1f}~{sl_info['gain_range_db'][1]:+.1f}dB）",
                         quiet)

            # ---- 定稿：渲染裸流 → float WAV（母带阶段的输入）----
            # 清理链不做整体增益、不做限幅；响度与真峰值全部留给母带，
            # 这样母带可以基于定稿文件独立重跑（换目标不必重跑分轨与清理）。
            pipeline.write_premaster(raw, premaster_path, raw_fs, raw_ch)

            # 目标响度：master off / 存档 → 以**清理后实测**为准。
            # 绝不能用清理前的原始响度当目标：降噪、EQ 削减、去混响、压人声都会改变能量。
            raw_m = media.measure_raw_loudness(raw, raw_fs, raw_ch)
            if plan.keep_source_loudness and raw_m.get("lufs") is not None:
                plan.target_lufs = round(float(raw_m["lufs"]), 1)
                plan.rationale.append(
                    f"保持响度：目标改用清理后实测 {plan.target_lufs:.1f} LUFS"
                    f"（原始素材 {diag.lufs:.1f} LUFS，清理必然改变能量）")
                _log(f"      保持响度：目标 = 清理后实测 {plan.target_lufs:.1f} LUFS", quiet)

            master_res = None
            nat = {"ok": True, "skipped": True, "metrics": {}, "reasons": []}
            if stage == "clean":
                _log(f"      只清理（--stage clean）：定稿文件 {premaster_path}", quiet)
                _log("      母带留到下一阶段："
                     f"python3 scripts/audioclean.py master {premaster_path}", quiet)
            else:
                # 视频素材最终要封装成有损 AAC：母带先留 0.5dB 余量，
                # 否则 WAV 上达标的真峰值在最终 mp4 上会因编码过冲而超标。
                lossy = bool(diag.info.is_video) or out_ext in (".mp3", ".m4a")
                spec = master.MasterSpec(
                    target_lufs=plan.target_lufs,
                    true_peak_dbtp=plan.true_peak_limit,
                    comp=(plan.master_comp if plan.master_enable else "off"),
                    lossy_headroom_db=(0.5 if lossy else None))
                master_res = pipeline.finalize(
                    src, raw, out_path, diag, plan,
                    raw_sample_rate=raw_sr,
                    raw_channels=info.get("raw_channels"),
                    expected_frames=info.get("rendered_frames"),
                    audio_only=audio_only,
                    audio_codec=args.audio_codec,
                    audio_bitrate=args.audio_bitrate,
                    spec=spec, premaster_path=premaster_path,
                    work_dir=tmp,
                    log=(lambda m: _log("      " + m, quiet)))
                _log(f"      母带：{master_res['lufs']:.1f} LUFS · "
                     f"{master_res['true_peak_dbfs']:.1f} dBTP · "
                     f"LRA {master_res.get('lra')}（目标 {plan.target_lufs:.1f} / "
                     f"{master_res['true_peak_limit_dbtp']:.1f} dBTP）", quiet)

                # 自然度门禁：检出「层层叠成亮/薄/平、听感像变速变调」的过度处理，
                # 自动切保真档重做一次；仍不合格就拒绝交付，绝不静默输出不自然成品。
                nat = fidelity.check_naturalness(src, out_path)
                if not nat["ok"] and not plan.fidelity_fallback:
                    _log(f"      ⚠ 自然度自检未通过：{'；'.join(nat['reasons'])} → 切保真档重做", quiet)
                    plan.apply_fidelity_fallback()
                    if use_stems and stems:
                        info = pipeline.render_stems(stems, diag, plan, raw,
                                                     stems_weight=args.stems_weight,
                                                     profiles=profiles,
                                                     work_dir=tmp)
                        raw_sr = info.get("raw_sample_rate")
                    else:
                        info = pipeline.render_tier0(src, diag, plan, raw)
                    raw_fs = raw_sr or diag.sample_rate
                    raw_ch = info.get("raw_channels") or diag.channels
                    if plan.section_level:
                        dsp.level_sections(raw, raw_fs, raw_ch, **plan.section_level)
                    pipeline.write_premaster(raw, premaster_path, raw_fs, raw_ch)
                    raw_m = media.measure_raw_loudness(raw, raw_fs, raw_ch)
                    spec = master.MasterSpec(
                        target_lufs=plan.target_lufs,
                        true_peak_dbtp=plan.true_peak_limit,
                        comp=(plan.master_comp if plan.master_enable else "off"),
                        lossy_headroom_db=(0.5 if lossy else None))
                    master_res = pipeline.finalize(
                        src, raw, out_path, diag, plan,
                        raw_sample_rate=raw_sr,
                        raw_channels=info.get("raw_channels"),
                        expected_frames=info.get("rendered_frames"),
                        audio_only=audio_only,
                        audio_codec=args.audio_codec,
                        audio_bitrate=args.audio_bitrate,
                        spec=spec, premaster_path=premaster_path,
                        work_dir=tmp,
                        log=(lambda m: _log("      " + m, quiet)))
                    nat = fidelity.check_naturalness(src, out_path)
                if not nat["ok"]:
                    raise media.MediaError(
                        "自然度自检未通过，已拒绝交付不自然音频：" + "；".join(nat["reasons"]))
                _log(f"      自然度自检：通过（重心比 {nat['metrics'].get('centroid_ratio')} / "
                     f"倾斜 {nat['metrics'].get('tilt_db'):+.1f}dB / "
                     f"谱相关 {nat['metrics'].get('log_spec_corr')}）", quiet)
                # 母带记录：视频封装（mux）时据此复测门禁
                try:
                    with open(os.path.splitext(out_path)[0] + ".master.json",
                              "w", encoding="utf-8") as fh:
                        json.dump(master_res, fh, ensure_ascii=False, indent=2)
                except OSError as e:
                    _log(f"      ⚠ 母带记录写入失败（不影响音频）：{e}", quiet)

            # 交接单：母带阶段据此独立重跑
            stage_info = {
                "stage": stage,
                "source": src,
                "premaster": premaster_path,
                "stems_dir": stem_dir if saved_stems else None,
                "stems": saved_stems or None,
                "work_dir": tmp,
                "sample_rate": diag.sample_rate,
                "channels": diag.channels,
                "target_lufs": plan.target_lufs,
                "true_peak_limit_dbtp": plan.true_peak_limit,
                "master_comp": plan.master_comp if plan.master_enable else "off",
                "keep_source_loudness": plan.keep_source_loudness,
                "clean_lufs": raw_m.get("lufs"),
                "clean_true_peak_dbfs": raw_m.get("true_peak_dbfs"),
            }
            try:
                with open(_stage_sidecar(premaster_path), "w", encoding="utf-8") as fh:
                    json.dump(stage_info, fh, ensure_ascii=False, indent=2)
            except OSError as e:
                _log(f"      ⚠ 交接单写入失败（不影响音频）：{e}", quiet)
        finally:
            # 中间文件默认保留：用户要听结果、也可能要重跑母带/换权重，
            # 只有明确要求（--clean-temp）才清理。
            if getattr(args, "clean_temp", False):
                import shutil
                shutil.rmtree(tmp, ignore_errors=True)
                _log(f"      中间文件已清理（--clean-temp）：{tmp}", quiet)
            else:
                _log(f"      中间文件保留：{tmp}（{_dir_size(tmp)}）"
                     f"；要清理用 `audioclean.py clean {tmp} --yes`", quiet)

        chk = media.compare_length(src, out_path, audio_only=audio_only or stage == "clean")
        speed = media.speed_check(src, out_path)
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
            "speed_check": speed,
            "naturalness_check": nat,
            "stems": saved_stems,
            "stems_dir": stem_dir if saved_stems else None,
            "work_dir": tmp,
            "stem_profiles": {k: v.as_dict() for k, v in (profiles or {}).items()},
            "structure": {
                "performance_start_sec": round(diag.performance_start, 2),
                "music_end_sec": round(tail_region[0], 2) if tail_region else None,
                "tail_sec": round(tail_region[1] - tail_region[0], 2) if tail_region else None,
                "tail_is_speech": tail_speech,
            },
            "sections": sec_obj.as_dict() if sec_obj else None,
            "pitch": info.get("pitch") if use_stems else None,
            "stem_model": args.model if use_stems else None,
            "stem_weight": args.stems_weight if use_stems else None,
            "destination": getattr(args, "destination", None),
            "master_requested": getattr(args, "master", "on"),
            "stage": stage,
            "premaster": premaster_path,
            "master": master_res,
            "audio_only": audio_only,
            "degraded": degraded,
            "elapsed_sec": round(time.time() - t_start, 2),
            "version": "1.2.0",
            "cli": {
                "profile": args.profile,
                "destination": getattr(args, "destination", None),
                "master": getattr(args, "master", "on"),
                "vocal_boost": getattr(args, "vocal_boost", 0.0),
                "vocal_reverb": getattr(args, "vocal_reverb", 0.0),
                "vocal_comp": getattr(args, "vocal_comp", "off"),
                "vocal_level": getattr(args, "vocal_level", "off"),
                "pitch_correct": getattr(args, "pitch_correct", None),
                "pitch_key": getattr(args, "pitch_key", None),
                "pitch_scale": getattr(args, "pitch_scale", "chromatic"),
                "vocal_boost_region": list(getattr(args, "vocal_boost_region", []) or []),
                "stem_boost_region": list(getattr(args, "stem_boost_region", []) or []),
                "audio_only": audio_only,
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

        # ---- 交付门禁（母带未达标 = 不得交付）----
        # 响度偏差 > 0.6 LU 或真峰值超限，一律视为未达标：产物改名 .rejected，
        # 定稿文件保留，用户可以用 `audioclean.py master <定稿>` 重做母带。
        if master_res is not None and not master_res.get("ok"):
            os.makedirs(tmp, exist_ok=True)
            rejected = os.path.join(tmp, os.path.basename(out_path) + ".rejected")
            try:
                os.replace(out_path, rejected)
            except OSError:
                rejected = out_path
            reasons = []
            if not master_res.get("ok_lufs"):
                reasons.append(f"响度 {master_res['lufs']:.1f} LUFS 距目标 "
                               f"{master_res['target_lufs']:.1f} 超过 ±0.6 LU")
            if not master_res.get("ok_true_peak"):
                reasons.append(f"真峰值 {master_res['true_peak_dbfs']:.1f} dBTP 超限 "
                               f"{master_res['true_peak_limit_dbtp']:.1f} dBTP")
            raise media.MediaError(
                "母带未达标，已拒绝交付：" + "；".join(reasons) +
                f"（未达标产物：{rejected}；定稿文件保留：{premaster_path}）")

        ok = chk.get("ok")
        _log(f"      输出：{out_path}", quiet)
        if html_path:
            _log(f"      报告：{html_path}（可拖动调参并生成下一步提示词）", quiet)
        _log(f"      校验：{'✅ 长度一致' if ok else '❌ 长度偏差 ' + str(chk.get('delta_sec'))}"
             f" / 速度 {'✅ 不变' if speed['ok'] else '❌ 异常'}"
             f" / 响度 {after.get('lufs', float('nan')):.1f} LUFS", quiet)
        result.update({"status": "ok" if ok else "ok-length-warn",
                       "output": out_path, "report_md": md_path,
                       "report_html": html_path,
                       "premaster": premaster_path,
                       "stems_dir": stem_dir if saved_stems else None,
                       "work_dir": tmp,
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


def run_master_only(src: str, args, out_root: str, index: int, total: int) -> dict:
    """母带阶段：只对**已定稿**的音频做母带，不重跑清理与分轨。

    输入通常是 `run --stage clean`（或 `run`）留下的 `<名>_premaster.wav`；
    目标响度 / 真峰值 / 压缩档位优先取 CLI，其次取交接单 `<定稿>.stage.json`。
    """
    quiet = getattr(args, "quiet", False)
    result = {"input": src, "status": "failed", "output": None}
    t0 = time.time()
    try:
        side: dict = {}
        side_path = _stage_sidecar(src)
        if os.path.exists(side_path):
            try:
                with open(side_path, encoding="utf-8") as fh:
                    side = json.load(fh)
            except (OSError, ValueError):
                side = {}

        target = getattr(args, "lufs", None)
        if target is None:
            target = side.get("target_lufs", -14.0)
        tp = getattr(args, "tp", None)
        if tp is None:
            tp = side.get("true_peak_limit_dbtp", -1.5)
        comp = getattr(args, "comp", None) or side.get("master_comp") or "light"

        video = getattr(args, "video", None)
        base = os.path.splitext(os.path.basename(src))[0]
        for suf in ("_premaster", "_clean"):
            if base.endswith(suf):
                base = base[: -len(suf)]
                break
        if video:
            # 硬性流程：视频第二阶段的前提是第一阶段已产出 WAV 供用户试听确认
            vbase = os.path.splitext(os.path.basename(video))[0]
            candidates = [os.path.join(os.path.dirname(os.path.abspath(video)), vbase + "_clean.wav"),
                          os.path.join(out_root, vbase + "_clean.wav")]
            if not any(os.path.isfile(p) for p in candidates):
                raise media.MediaError(
                    "视频素材必须先执行 `audioclean.py run <原视频> --audio-only` "
                    "输出 _clean.wav 供试听确认，确认后才可合成视频；"
                    "未找到已产出的音频：" + candidates[0])
            vext = os.path.splitext(video)[1].lower()
            out_ext = vext if vext in (".mov", ".mkv") else ".mp4"
            out = getattr(args, "out", None) or os.path.join(
                out_root, vbase + "_clean" + out_ext)
        else:
            out = getattr(args, "out", None) or os.path.join(out_root, base + "_master.wav")
        if os.path.isdir(out):
            out = os.path.join(out, base + ("_clean.mp4" if video else "_master.wav"))

        # 交付采样率必须与**原素材**一致：分轨模型固定 44.1kHz，定稿文件随之降采样；
        # 若单独母带按定稿的 44.1kHz 输出，放进 48kHz 工程会被误读成变速变调。
        out_sr = side.get("sample_rate")
        out_ch = side.get("channels")
        if video and not out_sr:
            vi = media.probe(video)
            out_sr, out_ch = vi.sample_rate, vi.channels
        _log(f"[{index}/{total}] 母带：{os.path.basename(src)} → {os.path.basename(out)}", quiet)
        spec = master.MasterSpec(target_lufs=float(target), true_peak_dbtp=float(tp),
                                 comp=str(comp))
        res = master.run_master(src, out, spec, sample_rate=out_sr, channels=out_ch,
                                video=video,
                                log=(lambda m: _log("      " + m, quiet)))
        source_path = side.get("source")
        if source_path and os.path.isfile(source_path) and res.get("ok"):
            try:
                res["naturalness_check"] = fidelity.check_naturalness(source_path, out)
            except Exception:
                pass
        try:
            with open(os.path.splitext(out)[0] + ".master.json", "w", encoding="utf-8") as fh:
                json.dump(res, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

        if not res.get("ok"):
            rejected_dir = os.path.join(os.path.dirname(os.path.abspath(out)),
                                        base + WORK_SUFFIX)
            os.makedirs(rejected_dir, exist_ok=True)
            rejected = os.path.join(rejected_dir, os.path.basename(out) + ".rejected")
            try:
                os.replace(out, rejected)
            except OSError:
                rejected = out
            raise media.MediaError(
                f"母带未达标，已拒绝交付：{res['lufs']:.1f} LUFS / "
                f"{res['true_peak_dbfs']:.1f} dBTP（目标 {res['target_lufs']:.1f} / "
                f"{res['true_peak_limit_dbtp']:.1f}）；未达标产物：{rejected}")

        _log(f"      ✅ {res['lufs']:.1f} LUFS · {res['true_peak_dbfs']:.1f} dBTP · "
             f"LRA {res.get('lra')}", quiet)
        _log(f"      输出：{out}", quiet)
        result.update({"status": "ok", "output": out, "master": res})
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        _log(f"      ❌ 失败：{result['error']}", quiet)
        if getattr(args, "debug", False):
            traceback.print_exc()
    finally:
        result["elapsed_sec"] = round(time.time() - t0, 2)
    return result


def cmd_master(args) -> int:
    """母带子命令：输入是已定稿音频，输出是交付文件（音频或封装好的视频）。"""
    src = args.input
    if not os.path.isfile(src):
        print(f"母带输入必须是已定稿的音频文件：{src}")
        return 1
    out_root = args.out or os.path.dirname(os.path.abspath(src))
    if args.out and not os.path.splitext(args.out)[1] and not os.path.isdir(args.out):
        os.makedirs(args.out, exist_ok=True)
    r = run_master_only(src, args, out_root, 1, 1)
    if args.json_summary:
        with open(args.json_summary, "w", encoding="utf-8") as f:
            json.dump([r], f, ensure_ascii=False, indent=2)
    return 0 if r["status"] == "ok" else 2


def cmd_clean(args) -> int:
    """清理本工具产生的**中间文件**。

    只认本工具自己的产物：`<名>_work/`（渲染裸流）、`.rejected`（未达标产物），
    以及显式要求时的 `<名>_stems/`。分轨与清理定稿默认不动。
    先列清单，必须 `--yes` 才动手，且一律走系统废纸篓（不 rm）。
    """
    want_stems = args.what in ("stems", "all")
    targets: list = []

    def _consider(path: str) -> None:
        name = os.path.basename(path.rstrip(os.sep))
        if not os.path.isdir(path):
            return
        if name.endswith(WORK_SUFFIX) or (want_stems and name.endswith(STEMS_SUFFIX)):
            targets.append(path)

    for p in args.paths:
        ap = os.path.abspath(p)
        if not os.path.exists(ap):
            print(f"路径不存在：{p}")
            continue
        if os.path.isfile(ap):
            if ap.endswith(".rejected"):
                targets.append(ap)
            else:
                print(f"跳过（不是本工具的中间产物）：{p}")
            continue
        if os.path.basename(ap).endswith((WORK_SUFFIX, STEMS_SUFFIX)):
            _consider(ap)
            continue
        # 目录：只往下一层找，不做全盘递归
        for name in sorted(os.listdir(ap)):
            _consider(os.path.join(ap, name))

    if not targets:
        print("没有找到可清理的中间产物（只清理 <名>_work/ 与 .rejected；"
              "分轨与定稿需要 --what stems 才动）。")
        return 0

    print("⚠️ 此操作非常危险，可能导致不可逆的数据丢失！")
    print(f"以下 {len(targets)} 项将被移入系统废纸篓：")
    for t in targets:
        size = _dir_size(t) if os.path.isdir(t) else f"{os.path.getsize(t) / 1024:.0f}KB"
        print(f"  · {t}（{size}）")
    if len(targets) > 10:
        print(f"一次最多处理 10 项，本次只处理前 10 项；剩下的请再跑一次。")
        targets = targets[:10]
    if not args.yes:
        print("\n这是预演，没有删任何东西。确认无误后加 --yes 重跑同一条命令。")
        return 0

    failed = []
    for t in targets:
        if _trash(t):
            print(f"  ✅ 已移入废纸篓：{t}")
        else:
            failed.append(t)
    if failed:
        print("\n❌ 以下项目没能移入废纸篓（未做任何删除，请手动处理）：")
        for t in failed:
            print(f"  · {t}")
        return 2
    print("\n清理完成。分轨、清理定稿与母带成品均未改动。")
    return 0


def cmd_run(args) -> int:
    files = media.scan_inputs(args.input, recursive=not args.no_recursive)
    if not files:
        print("没有找到可处理的音频/视频文件。")
        return 1
    in_root = args.input if os.path.isdir(args.input) else os.path.dirname(os.path.abspath(args.input))
    # 结果默认写在**源文件所在目录**（--out 可改）；分轨与定稿同样落在这里。
    out_root = args.out or in_root or "."
    os.makedirs(out_root, exist_ok=True)

    dest = getattr(args, "destination", None) or "social"
    master_opt = getattr(args, "master", "on")
    print(f"待处理 {len(files)} 个文件 → {out_root}")
    print(f"发布去向：「{dest}」（social 社交媒体默认 -14 LUFS） · "
          f"母带 Master：{'做（清理后统一响度 + 提响度）' if master_opt != 'off' else '不做（只清理、不提响度）'}")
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
    print("\n开工前必问两件事（选 1 时）：")
    print("  ① 要发到哪里？——社交媒体（抖音/视频号/B站/小红书/YouTube）/ 教学复盘 / 存档 / 自用")
    print("  ② 最后要不要做母带 Master（统一响度、提响度）？——默认做；")
    print("     只有你说「不用，只清理」才不做，也不用提响度。")
    print("\n视频素材两条硬规则（不可跳过）：")
    print("  ① 禁止改变播放速度：只改音色/响度，绝不变速；输出必须通过「速度 ✅ 不变」校验")
    print("  ② 先音频、后视频：视频先只出 _clean.wav 供你试听确认（--audio-only 可省略），")
    print("     确认后再 `audioclean.py mux <原视频> <确认的_clean.wav>` 贴回画面；纯音频无需这一步")
    print("\n常用入口：")
    print("  python3 scripts/audioclean.py feedback-help      # 怎么描述「哪里难听」")
    print("  python3 scripts/audioclean.py context-help       # 怎么描述「怎么录的」")
    print("  python3 scripts/stem_assign.py guide             # 指定声部合成的完整引导")
    print("  python3 scripts/stem_assign.py template <文件...> # 生成填空声明表")
    print("\n完整的小白交互话术见 references/onboarding.md")
    return 0


def cmd_mux(args) -> int:
    """两阶段流程第二步：把用户已确认的 WAV 原样贴回原视频，画面 copy，绝不重算 DSP。"""
    src, wav = args.video, args.audio
    vi = media.probe(src)
    ai = media.probe(wav)
    if not vi.is_video:
        raise media.MediaError(f"第一个参数必须是原视频：{src}")
    if ai.is_video:
        raise media.MediaError(f"第二个参数必须是已确认的音频 WAV：{wav}")
    chk_in = media.speed_check(src, wav)
    if not chk_in["ok"]:
        raise media.MediaError(
            f"确认音频与原视频时间轴不一致（包络相关 {chk_in['corr']}），拒绝回封")

    out_dir = args.out or os.path.dirname(os.path.abspath(src))
    os.makedirs(out_dir, exist_ok=True)
    ext = os.path.splitext(src)[1].lower()
    out_ext = ext if ext in (".mov", ".mkv") else (
        ".mp4" if ext in (".mp4", ".m4v", ".avi", ".webm", ".ts") else ext)
    out_path = os.path.join(out_dir, f"{os.path.splitext(os.path.basename(src))[0]}_clean{out_ext}")
    cmd = ["ffmpeg", "-v", "error", "-y", "-nostdin", "-i", src, "-i", wav,
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
           "-c:a", args.audio_codec, "-b:a", args.audio_bitrate,
           "-ar", str(vi.sample_rate), "-ac", str(vi.channels),
           "-af", "apad", "-shortest", "-movflags", "+faststart", out_path]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise media.MediaError(f"视频回封失败：{p.stderr.strip()[:400]}")
    chk = media.compare_length(src, out_path)
    sp = media.speed_check(src, out_path)
    if not sp["ok"]:
        os.remove(out_path)
        raise media.MediaError(
            f"回封后播放速度校验失败（包络相关 {sp['corr']}），已删除异常成品")
    after = pipeline.measure_output(out_path)

    # ---- 封装后复测门禁 ----
    # 有损编码会带来峰值过冲，母带指标必须在**最终交付文件**上复核。
    mj = os.path.splitext(wav)[0] + ".master.json"
    if os.path.exists(mj):
        try:
            with open(mj, encoding="utf-8") as fh:
                mres = json.load(fh)
        except (OSError, ValueError):
            mres = {}
        target = mres.get("target_lufs")
        limit = mres.get("true_peak_limit_dbtp")
        lufs = after.get("lufs")
        tp = after.get("true_peak_dbfs")
        bad = []
        if target is not None and lufs is not None and abs(float(target) - float(lufs)) > 0.6:
            bad.append(f"响度 {lufs:.1f} LUFS 距目标 {float(target):.1f} 超过 ±0.6 LU")
        if limit is not None and tp is not None and float(tp) > float(limit) + 0.15:
            bad.append(f"真峰值 {tp:.1f} dBTP 超限 {float(limit):.1f} dBTP")
        if bad:
            os.remove(out_path)
            raise media.MediaError(
                "封装后复测未达标，已删除成品：" + "；".join(bad) +
                f"。改用母带直接落在最终视频上："
                f"python3 scripts/audioclean.py master {wav} --video {src}"
                f" --lufs {target} --tp {limit}")

    print(f"输出：{out_path}")
    print(f"校验：{'✅ 长度一致' if chk['ok'] else '❌ 长度偏差 ' + str(chk['delta_sec'])}"
          f" / 速度 ✅ 不变 / 响度 {after.get('lufs', float('nan')):.1f} LUFS")
    return 0


def cmd_feedback_help(args) -> int:
    print(feedback_prompt())
    print("\n可以直接照着说（整句发给我即可）：")
    for s in ["太闷了，人声听不清", "低频轰得很", "后面有点刺耳、齿音重",
              "底噪/嘶声很明显", "前面有人在说话，帮我静音掉", "鼓太弱了，不实",
              "声音太散、没层次", "有点混响、发空", "太响了，有破音", "要更通透一点",
              "稍微去掉一点点嗡嗡声就行", "结尾有人在说话，音乐别动",
              "人声有点跑调，帮我修一下音高", "主唱音准不太稳，修一下（强一点）"]:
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
    r.add_argument("--out", help="输出目录（默认源文件所在目录）")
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
    r.add_argument("--master", default="on",
                   choices=["auto", "off", "on", "medium"],
                   help="母带处理（母线压缩 + 统一响度 + 真峰值限幅，落在交付文件上）："
                        "on 默认做 / off 只清理、不提响度 / medium 更强的混音空间与压缩；"
                        "auto 等同 on")
    r.add_argument("--master-comp", default=None,
                   choices=["off", "light", "medium"],
                   help="母带母线压缩档位（默认随 --master：light / medium）")
    r.add_argument("--stage", default="all", choices=["all", "clean"],
                   help="处理阶段：all 清理+母带一次做完（默认）/ "
                        "clean 只做清理与重混，输出 <名>_premaster.wav 定稿文件，"
                        "母带改用 `audioclean.py master <定稿>` 独立重跑")
    r.add_argument("--destination", default=None,
                   choices=["social", "teaching", "archive", "personal"],
                   help="发布去向（开工前必问）：social 社交媒体（默认 -14 LUFS + Master）/ "
                        "teaching 教学复盘（-16）/ archive 存档（保持原响度）/ personal 自用")
    r.add_argument("--mute-scope", default="pre-roll",
                   choices=["pre-roll", "head-tail", "none"],
                   help="头尾说话声的处理范围：pre-roll=仅开头（默认）/ "
                        "head-tail=开头+结尾 / none=不动。"
                        "**只压人声轨（vocals/other），音乐与掌声原样保留**；"
                        "只有确认该段无音乐也无环境声时才整段归零。长度始终不变")
    r.add_argument("--stems", default="auto", choices=["auto", "force", "off"],
                   help="分轨策略：auto 自动判断 / force 强制 / off 关闭")
    r.add_argument("--model", default=pipeline.DEMUCS_MODEL,
                   help="分轨模型：bs_6stem(BS-RoFormer，默认，用户指定权重) / bs_6stem_fixed / "
                        "htdemucs_6s / htdemucs / htdemucs_ft / mdx_extra")
    r.add_argument("--two-stems", help="仅分两轨，如 vocals（用于只想去人声/只留伴奏）")
    r.add_argument("--extract", help="额外关注的声部，逗号分隔，如 guitar,piano")
    r.add_argument("--stems-weight", type=float, default=0.85,
                   help="分轨层权重 0-1（余下留给原始混合作保底，防分轨幻觉）")
    r.add_argument("--device", default="auto", help="demucs 设备：auto/cpu/mps/cuda")
    r.add_argument("--save-stems", action="store_true",
                   help="（已默认开启，保留兼容）分轨始终保存到 <结果根>/<源名>_stems/")
    r.add_argument("--stems-dir",
                   help="分轨产物根目录（默认跟着结果走：--out 指定则在其下，否则源文件所在目录）")
    r.add_argument("--re-separate", action="store_true",
                   help="忽略已落盘的分轨，强制重新分轨（默认校验通过就复用）")
    r.add_argument("--audio-codec", default="aac", help="视频音频编码（aac/libopus/mp3）")
    r.add_argument("--audio-bitrate", default="256k", help="视频音频码率")
    r.add_argument("--vocal-boost", type=float, default=0.0,
                   help="人声轨额外提升 dB（如 2.5，只动 vocals 轨，乐器不动）")
    r.add_argument("--vocal-comp", default="off", choices=["off", "light", "medium", "strong"],
                   help="人声轨单独动态压缩档位（只动 vocals 轨，乐器动态不动）："
                        "off 不做 / light 2:1 / medium 3:1 / strong 4:1；带 makeup 抬响度")
    r.add_argument("--vocal-level", default="off", choices=["off", "gentle", "medium", "strong"],
                   help="人声轨乐句级自动电平均衡（只动 vocals 轨）：按乐句把忽大忽小/开头偏小"
                        "的人声拉齐到同一目标电平后再进压缩；静音不抬底噪")
    r.add_argument("--vocal-level-db", type=float, default=None,
                   help="人声乐句均衡的目标电平 dBFS（覆盖档位默认值；调高 1dB ≈ 人声整体前移 1dB）")
    r.add_argument("--section-level", default="auto",
                   choices=["auto", "off", "gentle", "medium", "strong"],
                   help="全曲段落电平均衡（默认 auto=medium）：消除前小后大/段落忽大忽小，"
                        "慢速增益骑行并对静音不抬底噪；off 关闭")
    r.add_argument("--vocal-boost-region", action="append", default=[], metavar="START-END:dB",
                   help="人声轨局部提升（可重复）：只对 vocals 轨指定时间段额外线性增益，"
                        "如 63.15-65.95:4.0 表示该段人声 +4dB（两端 60ms 淡变，其余不动）")
    r.add_argument("--stem-boost-region", action="append", default=[], metavar="STEM:START-END:dB",
                   help="指定分轨的局部提升（可重复）：如 other:13.40-15.45:8.0 表示 other 轨"
                        "该段 +8dB（30–200Hz 等其它时段不动）；用于人声被分到 other 轨的开头句")
    r.add_argument("--vocal-reverb", type=float, default=0.0,
                   help="人声轨单独混响湿声 dB（如 -14，0 表示不加；只作用于 vocals 轨）")
    r.add_argument("--pitch-correct", default=None,
                   choices=["off", "gentle", "medium", "strong"],
                   help="人声（vocals 轨）音高修正：默认不做，**只有用户明确要求修音高时才用**。"
                        "off 关闭 / gentle 轻微（多保留自然颤音）/ medium 标准 / strong 强修正；"
                        "用 WORLD 声码器只改基频、保留音色共振峰，乐器轨不动；需分轨")
    r.add_argument("--pitch-key", default=None,
                   help="音高修正的目标调性根音（如 C、F#、Bb；配合 --pitch-scale major/minor 使用；"
                        "不填则吸附到最近半音）")
    r.add_argument("--pitch-scale", default="chromatic",
                   choices=["chromatic", "major", "minor"],
                   help="音高修正的目标音阶：chromatic 半音阶（默认）/ major 大调 / minor 小调"
                        "（需同时给 --pitch-key，如 --pitch-key C --pitch-scale major）")
    r.add_argument("--audio-only", action="store_true",
                   help="只输出清理后的 WAV 音频（视频素材默认已开启，可省略；纯音频无此步骤）")
    r.add_argument("--mux-video", action="store_true",
                   help="（已停用，保留兼容）视频默认先出 WAV 供试听，"
                        "确认后改用 `mux` 子命令贴回画面")
    r.add_argument("--work", help="临时文件根目录（默认素材所在目录；指定时也按素材名在其下建 <源名>_work/，不平铺）")
    r.add_argument("--dry-run", action="store_true", help="只出方案，不处理")
    r.add_argument("--force", action="store_true", help="覆盖已存在的输出")
    r.add_argument("--keep-temp", action="store_true",
                   help="（已默认保留，保留兼容）中间文件默认不删")
    r.add_argument("--clean-temp", action="store_true",
                   help="跑完就删掉 <源名>_work/ 中间文件（默认保留；事后也可用 clean 子命令）")
    r.add_argument("--json-summary", help="把批处理结果写入 JSON")
    r.add_argument("--no-recursive", action="store_true", help="目录不递归")
    r.add_argument("--quiet", action="store_true", help="精简输出")
    r.add_argument("--debug", action="store_true", help="出错时打印堆栈")
    r.set_defaults(func=cmd_run)

    b = sub.add_parser("bootstrap", help="安装分轨环境（demucs + 模型预热）")
    b.add_argument("--extra", action="store_true", help="额外安装 audio-separator（UVR 模型）")
    b.set_defaults(func=cmd_bootstrap)

    m = sub.add_parser("mux", help="两阶段第二步：把用户确认过的 WAV 原样贴回原视频（画面 copy）")
    m.add_argument("video", help="原视频文件")
    m.add_argument("audio", help="已试听确认的 _clean.wav")
    m.add_argument("--out", help="输出目录（默认与原视频同目录）")
    m.add_argument("--audio-codec", default="aac", help="视频音频编码（aac/libopus/mp3）")
    m.add_argument("--audio-bitrate", default="256k", help="视频音频码率")
    m.set_defaults(func=cmd_mux)

    ms = sub.add_parser("master",
                        help="母带阶段：对已定稿音频做母带（不重跑清理与分轨）")
    ms.add_argument("input", help="已定稿的音频（通常是 <名>_premaster.wav）")
    ms.add_argument("--out", help="输出文件或目录（默认与输入同目录，<名>_master.wav）")
    ms.add_argument("--lufs", type=float, help="目标响度（默认取交接单，其次 -14）")
    ms.add_argument("--tp", type=float, help="真峰值上限 dBTP（默认取交接单，其次 -1.5）")
    ms.add_argument("--comp", default=None, choices=["off", "light", "medium"],
                    help="母线压缩档位（默认取交接单，其次 light）")
    ms.add_argument("--video", help="原视频：用户已试听确认 --audio-only 输出的 WAV 后，母带直接落在最终封装文件上")
    ms.add_argument("--audio-codec", default="aac", help="视频音频编码（aac/libopus/mp3）")
    ms.add_argument("--audio-bitrate", default="256k", help="视频音频码率")
    ms.add_argument("--json-summary", help="把结果写入 JSON")
    ms.add_argument("--quiet", action="store_true", help="精简输出")
    ms.add_argument("--debug", action="store_true", help="出错时打印堆栈")
    ms.set_defaults(func=cmd_master)

    g = sub.add_parser("guide", help="小白入口：选择题定位主线，含声部声明示例")
    g.set_defaults(func=cmd_guide)

    cl = sub.add_parser("clean", help="清理本工具产生的中间文件（先列清单，--yes 才动手，走废纸篓）")
    cl.add_argument("paths", nargs="+", help="要清理的目录或文件（只认 <名>_work/ 与 .rejected）")
    cl.add_argument("--what", default="work", choices=["work", "stems", "all"],
                    help="work 只清中间文件（默认）/ stems 连分轨一起清 / all 两者都清")
    cl.add_argument("--yes", action="store_true", help="确认执行（不加就是预演，只列清单）")
    cl.set_defaults(func=cmd_clean)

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
