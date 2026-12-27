#!/usr/bin/env python3
"""六分轨独立入口（只做分轨，不做任何清理/均衡/母带）。

功能拆分原则：分轨（本文件 + ac_core/separation.py）与清理（audioclean.py +
ac_core/pipeline.py）是两件事，互不掺杂；清理流程需要分轨时也调用同一个
ac_core.separation.separate()，行为完全一致（同样带质检与塌陷自动回退）。

用法：
    python3 scripts/separate.py "天亮说.mp4" --out-dir "天亮说_stems" --device mps

产物（<out-dir>/）：
    drums.wav bass.wav other.wav vocals.wav guitar.wav piano.wav
    stems.json        清单（model / model_used / separation_fallback / separation_qc）
    separation.json   本次分轨质检原始报告（含塌陷区段、实际用的模型）

行为：
    · 默认复用已通过质检的 <out-dir>（--re-separate 强制重分）
    · 六分轨结果先过质检；整段塌陷 → 本次结果作废并报错，不静默替换模型；
      需要换模型时显式传 --fallback-model
    · --device mps/cuda 走 GPU（不可用时自动回退 CPU）
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from ac_core import media, separation, stems_qc  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="六分轨（含质检 + 塌陷自动回退）；只分轨，不做清理")
    ap.add_argument("src", help="输入音频或视频")
    ap.add_argument("--out-dir", default=None,
                    help="分轨落盘目录（默认 <素材目录>/<素材名>_stems/）")
    ap.add_argument("--model", default=separation.DEMUCS_MODEL,
                    help=f"主分轨模型（默认 {separation.DEMUCS_MODEL}）")
    ap.add_argument("--fallback-model", default=None,
                    help=f"质检不合格时显式指定回退模型（如 {separation.SIX_STEM_FALLBACK}）；"
                         "默认不回退，避免静默换模型造成分轨差异")
    ap.add_argument("--device", default="auto",
                    help="推理设备：auto / mps / cuda / cpu（GPU 不可用自动退回 CPU）")
    ap.add_argument("--two-stems", default=None,
                    help="只拆两轨（如 vocals）；缺省拆六轨")
    ap.add_argument("--re-separate", action="store_true",
                    help="忽略已通过质检的缓存，强制重新分轨")
    args = ap.parse_args(argv)

    src = os.path.abspath(args.src)
    if not os.path.isfile(src):
        print(f"素材不存在：{src}", file=sys.stderr)
        return 2
    if not separation.separator_available():
        print("未找到分轨后端（BS-RoFormer / demucs）。请先运行 scripts/bootstrap.sh", file=sys.stderr)
        return 2

    base = os.path.splitext(os.path.basename(src))[0]
    out_dir = args.out_dir or os.path.join(os.path.dirname(src), f"{base}_stems")

    # 1) 复用缓存（必须是通过质检的六分轨；旧版无质检记录的分轨目录会被拒绝）
    cached = {} if args.re_separate else separation.load_cached_stems(
        out_dir, src, model=args.model, two_stems=args.two_stems)
    if cached:
        print(f"复用已通过质检的分轨：{out_dir}/（--re-separate 可强制重分）", flush=True)
        info = {}
        try:
            with open(os.path.join(out_dir, separation.SEPARATION_INFO_FILE), encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            pass
        report = info.get("qc")
    else:
        work = os.path.join(out_dir, "__sep_work")
        raw_stems = separation.separate(
            src, work, model=args.model, two_stems=args.two_stems,
            device=args.device, fallback_model=args.fallback_model,
            progress=lambda m: print(m, flush=True))
        try:
            with open(os.path.join(work, separation.SEPARATION_INFO_FILE), encoding="utf-8") as fh:
                info = json.load(fh)
        except (OSError, ValueError):
            info = {}
        cached = separation.persist_stems(
            raw_stems, out_dir, src, model=args.model, two_stems=args.two_stems,
            device=args.device, sep_info=info)
        # 落盘完成后清掉临时工作目录（正式产物已平铺在 out_dir 下）
        shutil.rmtree(work, ignore_errors=True)
        report = info.get("qc")

    # 2) 汇报
    summary = {
        "out_dir": out_dir,
        "model_requested": info.get("requested_model", args.model),
        "model_used": info.get("model_used", args.model),
        "fallback": bool(info.get("fallback")),
        "device": args.device,
        "qc": report,
        "stems": sorted(cached),
    }
    print("─" * 60)
    if info.get("fallback"):
        pq = (info.get("primary_qc") or {}).get("issues") or []
        print(f"质检结论：{info.get('requested_model')} 结果不合格已作废"
              f"（{'；'.join(pq)}）")
        print(f"实际用模型：{info.get('model_used')}（六分轨回退，质检通过）")
    else:
        print(f"实际用模型：{summary['model_used']}（质检：{stems_qc.summarize(report or {})}）")
    print(f"分轨目录：{out_dir}/")
    for s in sorted(cached):
        print(f"  {s}.wav")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
