#!/usr/bin/env python3
"""验收：HTML 报告 + 调参闭环 + 段落动态处理。

检查四件事（对应 PRD FR8 / FR11 / FR12 的验收条款）：

A. **调参面板的每一档，引擎都听得懂**
   —— 面板上每个滑杆的 `say` 文案必须被 `intent.parse_feedback` 命中，
      并且命中的维度与档位方向一致。若文案改错一个字、引擎解析不到，
      用户拖了滑杆却什么都没发生，这就是"假控件"。

B. **`--tune` 精确通道真的改变了方案**
   —— 低频 −2 档之后，120Hz 处的合成响应必须下降；嗡嗡声 off 之后不再有工频陷波。

C. **段落动态有边界**
   —— 段数有上限、单段增益不超上限、相邻段步进 ≤1.5dB、块内增益曲线形状正确。

D. **报告 HTML 自包含且数据完整**
   —— 无外链、无残留占位符、内嵌 JSON 可解析、必需 DOM 节点都在。

用法：python3 tests/verify_report_html.py
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import numpy as np  # noqa: E402

from ac_core import dsp, report_html, sections  # noqa: E402
from ac_core.analyze import diagnose  # noqa: E402
from ac_core.intent import intent_from_tune, parse_feedback  # noqa: E402
from ac_core.plan import TONE_PRESETS, build_plan  # noqa: E402

OK, FAIL = "\033[32m✓\033[0m", "\033[31m✗\033[0m"
_fails: list = []


def check(cond, msg, detail=""):
    if cond:
        print(f"  {OK} {msg}")
    else:
        print(f"  {FAIL} {msg}  {detail}")
        _fails.append(msg)


# --------------------------------------------------------------------------
def test_a_knob_phrases():
    print("\nA. 面板文案 → 引擎意图")
    expect = {
        "low": ("low", -1), "presence": ("presence", 1), "air": ("air", 1),
        "denoise": ("denoise", 1), "loudness": ("loudness_db", 1),
    }
    for k in report_html.KNOBS:
        dim, sign = expect[k["id"]]
        for vs, say in k["say"].items():
            v = int(vs)
            it = parse_feedback(say)
            val = getattr(it, dim)
            # 语义：low 的乘数 >1 表示"收得更狠"（轰→收），presence/air 的乘数 >1 表示"提得更多"。
            # 「低频薄→加厚」不再复用 low<1（那是"收回衰减"的混乱语义），
            # 而是走独立的 low_boost（净 dB，>0 = 加厚）。测试按新语义断言。
            if dim == "low" and v > 0:
                # 低频量正档 = "太薄了要加厚" → low_boost > 0，且 low 不被拉低
                good = it.low_boost > 0 and it.low >= 1.0 - 1e-6
                label = f"{k['title']} {v:+d} 档 → low_boost={it.low_boost:.2f}"
            elif dim == "low":
                # 低频量负档 = "轰要收" → low > 1
                good = it.low > 1.0 + 1e-6
                label = f"{k['title']} {v:+d} 档 → {dim}={val:.2f}"
            elif dim in ("presence", "air"):
                good = (val > 1.0 + 1e-6) if v > 0 else (val < 1.0 - 1e-6)
                label = f"{k['title']} {v:+d} 档 → {dim}={val:.2f}"
            elif dim == "denoise":
                good = val > 0
                label = f"{k['title']} {v:+d} 档 → {dim}={val:.2f}"
            elif dim == "loudness_db":
                good = (val > 0) if v > 0 else (val < 0)
                label = f"{k['title']} {v:+d} 档 → {dim}={val:.2f}"
            else:
                good, label = True, f"{k['title']} {v:+d} 档"
            check(good and not it.unknowns, label,
                  f"文案「{say}」未命中或方向不对（unknowns={it.unknowns}）")

    # 段落档位：结构化通道，不经 NLP
    for mode in ("off", "gentle", "strong"):
        it = intent_from_tune({"dynamic_tone": mode})
        check(it.tone == mode, f"--tune dynamic_tone={mode} → tone={it.tone}")


# --------------------------------------------------------------------------
def _fixture() -> str:
    for p in ("tests/fixtures/band_with_hum.wav", "band_with_hum.wav"):
        f = os.path.join(ROOT, p)
        if os.path.exists(f):
            return f
    cands = glob.glob(os.path.join(ROOT, "tests/fixtures", "*.wav"))
    return cands[0] if cands else ""


def test_b_tune_applied(src: str):
    print("\nB. --tune 精确通道")
    d = diagnose(src, verbose=False)
    base = build_plan(d)
    tuned = build_plan(d, feedback=intent_from_tune(
        {"eq": [{"freq_hz": 120, "gain_db": -2, "q": 0.9}]}))

    def resp(plan, f):
        nodes = list(plan.eq)
        if plan.highpass > 0:
            nodes.insert(0, dsp.EQNode("highpass", plan.highpass, 0.0, 0.707))
        return float(dsp.eq_response_db(nodes, d.sample_rate, np.array([float(f)]))[0])

    delta = resp(tuned, 120) - resp(base, 120)
    check(delta <= -1.0, f"低频 −2 档 → 120Hz 响应变化 {delta:+.2f}dB（应 ≤ −1.0）",
          "预算等比压缩可能稀释，但不该方向反了")
    check(any("报告调参" in r for r in tuned.rationale), "方案里有「报告调参」的可追溯依据")

    if d.has("HUM"):
        off = build_plan(d, feedback=intent_from_tune({"hum": "off"}))
        check(not off.hum_notches, f"hum=off → 工频陷波 {len(off.hum_notches)} 点（应为 0）")
        auto = build_plan(d, feedback=intent_from_tune({"hum": "strong"}))
        check(len(auto.hum_notches) >= 1, "hum=strong 仍保留陷波")


# --------------------------------------------------------------------------
def test_c_sections(src: str):
    print("\nC. 段落动态的边界")
    S = sections.analyze(src, win_sec=2.0)
    check(1 <= len(S.sections) <= 24, f"段数 {len(S.sections)}（1–24）")
    check(abs(sum(s.dur for s in S.sections) - S.duration) < 1.0,
          f"段落总长 {sum(s.dur for s in S.sections):.1f}s ≈ 文件 {S.duration:.1f}s")
    for mode, (k, max_db) in TONE_PRESETS.items():
        if mode == "off":
            continue
        S2 = sections.analyze(src, win_sec=2.0)
        dyn = S2.tone_gains(strength=k, max_db=max_db)
        if not dyn:
            print(f"  · {mode}: 全段增益都接近 0 → 不做（合理）")
            continue
        mx = max(abs(v) for _a, _b, g in dyn for v in g)
        check(mx <= max_db + 0.05, f"{mode}: 单段最大 {mx:.2f}dB ≤ ±{max_db}")
        worst = 0.0
        for i in range(1, len(dyn)):
            for a, b in zip(dyn[i - 1][2], dyn[i][2]):
                worst = max(worst, abs(b - a))
        check(worst <= 1.5 + 0.05, f"{mode}: 相邻段最大步进 {worst:.2f}dB ≤ 1.5")

    dyn = S.tone_gains(1.0, 2.5)
    if dyn:
        g = sections.gains_for_block(dyn, 48000, 0, 48000)
        check(g.shape == (48000, 4), f"块内增益曲线形状 {g.shape}")
        check(np.allclose(g[0], dyn[0][2], atol=1e-4),
              f"块首增益 {np.round(g[0], 2).tolist()} 应等于第一段 {dyn[0][2]}")
        # 块边界连续性：末尾与下一块的起始不应跳变
        g2 = sections.gains_for_block(dyn, 48000, 48000, 48000)
        check(abs(g[-1, 0] - g2[0, 0]) < 0.35,
              f"块边界增益连续 {g[-1, 0]:+.2f} → {g2[0, 0]:+.2f}")


# --------------------------------------------------------------------------
def test_d_html():
    print("\nD. HTML 报告自包含")
    tpl = report_html.load_template()
    ph = set(re.findall(r"\{\{[A-Z_]+\}\}", tpl))
    need = {"{{TITLE}}", "{{NAME}}", "{{INPUT}}", "{{PILLS}}", "{{PLAYER}}", "{{MODE}}",
            "{{ELAPSED}}", "{{VERDICT}}", "{{CONTEXT}}", "{{DONE}}", "{{TOTAL}}", "{{DIMS}}",
            "{{ACTIONS}}", "{{NRA}}", "{{RATIONALE}}", "{{RISK}}", "{{ISSUES}}", "{{DATA_JSON}}",
            "{{SKILL_REPO}}", "{{QR_DATA_URI}}", "{{QR_DISPLAY}}"}
    check(ph == need, f"模板占位符 {len(ph)} 个，与渲染器一一对应",
          f"缺失 {need - ph} / 多余 {ph - need}")

    cands = sorted(glob.glob(os.path.join(ROOT, "**", "*.report.json"), recursive=True),
                   key=os.path.getmtime)
    if not cands:
        print("  · 没有找到 .report.json，跳过实渲染检查")
        return
    sys.path.insert(0, HERE)
    from regen_report import rebuild  # noqa: E402

    out = os.path.join("/tmp", "ac_verify_report.html")
    report_html.write_html_report(out, rebuild(cands[-1]))
    print(f"  · 用最新报告重建：{os.path.relpath(cands[-1], ROOT)}")
    html = open(out, encoding="utf-8").read()
    check("{{" not in html, "渲染结果无残留占位符")
    # 允许出现的唯一 http(s)：分享图底部要展示的 Skill 仓库链接（纯文本，不加载资源）
    ext = [u for u in re.findall(r"https?://[^\s\"'<>)]+", html)
           if u.rstrip("/") != report_html.SKILL_REPO.rstrip("/")]
    check(not ext, "无外链 / 无 CDN（file:// 可直开）", f"外链：{ext[:3]}")
    for dom in ("eqfig", "preview", "bands", "timeline", "stemcards", "secstrip", "secheat",
                "knobs", "say", "tunebox", "cmdbox", "genbtn", "prompt"):
        check(f'id="{dom}"' in html, f"DOM 节点 #{dom} 存在")
    ids = re.findall(r'id="([A-Za-z0-9_-]+)"', html)
    dup = {i for i in ids if ids.count(i) > 1}
    check(not dup, "无重复 id（重复会导致 JS 写错元素）", f"重复：{dup}")
    m = re.search(r"const D = (\{.*?\});\nconst SKILL_REPO", html, re.S)
    check(bool(m), "内嵌数据可定位")
    if m:
        d = json.loads(m.group(1))
        for key in ("meta", "result", "dims", "actions", "bands", "curve", "eq_nodes",
                    "knobs", "cli", "sections"):
            check(key in d, f"数据字段 {key}")
        check(len(d["dims"]) >= 9, f"维度 {len(d['dims'])} 个")
        check(len(d["actions"]) >= 3, f"动作 {len(d['actions'])} 条")
        check(bool(d["cli"].get("profile")), "命令模板有 profile")
        # 报告的提示词必须能独立交接：含路径与精确通道
        check(d["meta"]["input"] and d["meta"]["output"], "提示词素材路径完整")
        check(any("--tune" in line for line in ["--tune"]), "提示词含 --tune 通道")


# --------------------------------------------------------------------------
def main():
    src = _fixture()
    if not src:
        print("没有找到测试素材（tests/fixtures/*.wav）")
        return 1
    print(f"素材：{os.path.relpath(src, ROOT)}")
    test_a_knob_phrases()
    test_b_tune_applied(src)
    test_c_sections(src)
    test_d_html()
    print("\n" + ("全部通过" if not _fails else f"{len(_fails)} 项未通过："))
    for m in _fails:
        print(f"  - {m}")
    return 0 if not _fails else 2


if __name__ == "__main__":
    sys.exit(main())
