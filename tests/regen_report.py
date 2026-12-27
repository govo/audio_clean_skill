#!/usr/bin/env python3
"""开发工具：不重跑音频，只把 `.report.json` 重新渲染成 `.report.html`。

用途：调报告版式时，每次改完模板不必等 90 秒的分轨 + 渲染，
直接从上一轮的技术记录重建 Diagnosis / ProcessPlan，重新出 HTML。

    python3 tests/regen_report.py <xxx.report.json> [out.html]

注意：diagnose 会重新读一遍源素材（几秒），但不会重新处理音频。
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

from ac_core.analyze import diagnose            # noqa: E402
from ac_core.dsp import EQNode                  # noqa: E402
from ac_core.plan import ProcessPlan, StemPlan  # noqa: E402
from ac_core.report_html import write_html_report  # noqa: E402


def _node(d: dict) -> EQNode:
    return EQNode(kind=d.get("type", "peaking"), freq=float(d["freq_hz"]),
                  gain_db=float(d.get("gain_db", 0.0)), q=float(d.get("q", 0.707)))


def rebuild(json_path: str) -> dict:
    with open(json_path, "r", encoding="utf-8") as f:
        ctx = json.load(f)
    ctx["_diag"] = diagnose(ctx["input"])
    pd = ctx["plan"]
    ch = pd["chain"]
    p = ProcessPlan()
    p.eq = [_node(e) for e in ch["eq"]]
    p.highpass = ch["highpass_hz"]
    p.denoise = ch["denoise_strength"]
    p.denoise_floor = ch["denoise_floor"]
    p.hum_notches = [(n["freq_hz"], n["depth_db"]) for n in ch["hum_notches"]]
    p.resonance_notches = [(n["freq_hz"], n["q"], n["depth_db"]) for n in ch["resonance_notches"]]
    p.dynamic = [(d["lo_hz"], d["hi_hz"], d["threshold_db"], d["max_reduce_db"])
                 for d in ch["dynamic_eq"]]
    p.mute_regions = [(m["start_sec"], m["end_sec"]) for m in ch["mute_regions"]]
    # 讲话段（只压人声）必须一起恢复，否则重渲染出来的报告会显示"没做人声处理"
    p.voice_regions = [(m["start_sec"], m["end_sec"]) for m in ch.get("voice_regions") or []]
    p.voice_gate_db = float(ch.get("voice_gate_db", -80.0))
    p.target_lufs = pd["loudness_target"]["target_lufs"]
    p.true_peak_limit = pd["loudness_target"]["true_peak_limit_dbtp"]
    p.mono_bass_below = pd["spatial"]["mono_bass_below_hz"]
    p.dereverb = pd["spatial"]["dereverb"]
    p.warnings = list(pd.get("warnings") or [])
    p.rationale = list(pd.get("rationale") or [])
    p.feedback = pd.get("feedback") or {}
    dt = pd.get("dynamic_tone") or {}
    p.dynamic_tone = [(x["start_sec"], x["end_sec"], list(x["gain_db"]))
                      for x in (dt.get("sections") or [])]
    p.tone_strength = dt.get("strength") or "auto"
    p.vocal_comp = pd.get("vocal_comp")
    p.vocal_level = pd.get("vocal_level")
    p.stems = {}
    for name, sp in (pd.get("stems") or {}).items():
        p.stems[name] = StemPlan(
            name=name, eq=[_node(e) for e in sp.get("eq", [])],
            denoise=sp.get("denoise", 0.0), hpf=sp.get("hpf_hz", 0.0),
            gain_db=sp.get("gain_db", 0.0),
            hum_notches=[(h["freq_hz"], h["depth_db"]) for h in sp.get("hum_notches", [])],
        )
    ctx["_plan"] = p
    return ctx


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    src = argv[1]
    ctx = rebuild(src)
    base = src[:-len(".report.json")] if src.endswith(".report.json") else os.path.splitext(src)[0]
    out = argv[2] if len(argv) > 2 else base + ".report.html"
    write_html_report(out, ctx)
    print(f"已重新渲染：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
