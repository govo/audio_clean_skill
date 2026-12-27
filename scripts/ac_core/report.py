"""报告生成：JSON（机器可读）+ Markdown（人读，讲清「改了什么、为什么、还差什么」）。"""

from __future__ import annotations

import json
import os
from typing import Dict, List, Optional

from .analyze import Diagnosis
from .plan import ProcessPlan


def _band_rows(before: Dict[str, float], after: Optional[Dict[str, float]]) -> List[str]:
    labels = {
        "sub_20_40": "20–40Hz 次声/隆隆",
        "low_40_80": "40–80Hz 低频主体",
        "low_80_150": "80–150Hz 低频堆积",
        "mud_150_300": "150–300Hz 浑浊",
        "box_300_600": "300–600Hz 箱体/桶声",
        "core_600_1k5": "600–1500Hz 主体清晰度",
        "presence_1k5_5k": "1.5–5kHz 存在感",
        "harsh_2k_5k": "2–5kHz 刺耳区",
        "hiss_6k_14k": "6–14kHz 嘶声区",
        "air_gt14k": "14kHz 以上空气感",
    }
    rows = ["| 频段 | 处理前 | 处理后 | 变化 |", "|---|---|---|---|"]
    for k, label in labels.items():
        b = before.get(k)
        if b is None:
            continue
        if after is not None and k in after:
            a = after[k]
            rows.append(f"| {label} | {b:.1f} | {a:.1f} | {a - b:+.1f} dB |")
        else:
            rows.append(f"| {label} | {b:.1f} | — | — |")
    return rows


def _json_safe(o):
    """numpy 标量/布尔不能直接进 JSON，统一转成原生类型。"""
    import numpy as np

    if isinstance(o, dict):
        return {k: _json_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_json_safe(v) for v in o]
    if isinstance(o, (np.bool_, bool)):
        return bool(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return [_json_safe(v) for v in o.tolist()]
    return o


def write_reports(out_json: str, out_md: str, ctx: dict) -> None:
    """JSON 只存可序列化字段；Markdown 需要进程内对象（_diag/_plan）。"""
    clean = {k: v for k, v in ctx.items() if not k.startswith("_")}
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(_json_safe(clean), f, ensure_ascii=False, indent=2, default=str)
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(render_markdown(ctx))


def render_markdown(ctx: dict) -> str:
    src = ctx["input"]
    diag: Diagnosis = ctx["_diag"]
    plan: ProcessPlan = ctx["_plan"]
    after = ctx.get("after_metrics") or {}
    L: List[str] = []

    L.append(f"# 音频清理报告 · {os.path.basename(src)}")
    L.append("")
    L.append(f"- 输出：`{ctx['output']}`")
    L.append(f"- 素材：{diag.duration:.1f}s / {diag.sample_rate}Hz / {diag.channels}ch"
             + (" / 视频" if diag.info.is_video else " / 音频"))
    if ctx.get("mode"):
        L.append(f"- 处理模式：{ctx['mode']}")
    L.append("")

    # 录制背景（用户提供，留痕）
    rc = ctx.get("context") or {}
    if rc.get("text") or rc.get("matched"):
        L.append("## 〇、录制背景（用户提供）")
        L.append("")
        if rc.get("text"):
            L.append(f"> {rc['text']}")
            L.append("")
        pairs = [
            ("内容类型", "content_type"),
            ("录音方式", "recording_method"),
            ("设备/条件", "gear"),
            ("环境", "environment"),
            ("用途", "purpose"),
            ("已知噪声", "known_noise"),
            ("录音距离", "distance"),
        ]
        for label, key in pairs:
            if rc.get(key):
                L.append(f"- {label}：{rc[key]}")
        if rc.get("has_speech_intro"):
            L.append("- 结构：开头有讲话/调试")
        if rc.get("has_applause_tail"):
            L.append("- 结构：结尾有掌声/讲话")
        L.append("")
        L.append("> 以上为用户描述，引擎据此微调策略（如降噪强度、去混响、母带），"
                 "但最终仍以实测客观量为准。")
        L.append("")

    # 1. 结论
    L.append("## 一、结论")
    L.append("")
    chk = ctx.get("length_check") or {}
    ok_len = chk.get("ok")
    L.append(f"- 长度一致性：{'✅ 通过' if ok_len else '❌ 未通过'} "
             f"（源 {chk.get('src_duration')}s → 输出 {chk.get('dst_duration')}s，"
             f"偏差 {chk.get('delta_sec')}s，容差 {chk.get('tolerance_sec')}s）")
    if diag.info.is_video:
        L.append(f"- 画面：{'✅ 原样保留（copy）' if chk.get('video_stream_preserved') else '⚠️ 已变化'}"
                 f"  {chk.get('src_video') or ''}")
    L.append(f"- 响度：{diag.lufs:.1f} LUFS → "
             f"{after.get('lufs', ctx.get('final_lufs', float('nan'))):.1f} LUFS "
             f"（目标 {plan.target_lufs:.1f}）")
    L.append(f"- 峰值：{diag.true_peak:.1f} dBFS → "
             f"{after.get('true_peak_dbfs', float('nan')):.1f} dBTP（限制 {plan.true_peak_limit:.1f}）")
    L.append("")

    # 2. 做了什么
    L.append("## 二、处理内容与依据")
    L.append("")
    L.append("处理顺序：降噪 → 高通/陷波 → 平衡 EQ → 动态 EQ → 空间 → 增益 → 静音 → 限幅。")
    L.append("")
    L.append("| 步骤 | 参数 | 依据 |")
    L.append("|---|---|---|")
    if plan.highpass > 0:
        L.append(f"| 高通 | {plan.highpass:.0f}Hz 12dB/oct | 清掉无音乐信息的次声 |")
    if plan.hum_notches:
        nz = ", ".join(f"{f:.0f}Hz" for f, _ in plan.hum_notches)
        L.append(f"| 工频陷波 | {nz} | 检测到工频谐波突出 |")
    if plan.resonance_notches:
        nz = ", ".join(f"{f:.0f}Hz(Q{q:.0f})" for f, q, _ in plan.resonance_notches)
        L.append(f"| 共振陷波 | {nz} | 非音阶窄峰，判定为腔体/房间共振 |")
    if plan.denoise > 0:
        L.append(f"| 谱门限降噪 | 强度 {plan.denoise:.2f} / 下限 {plan.denoise_floor:.2f} | "
                 f"底噪 {diag.noise_floor_db:.1f}dBFS、SNR {diag.snr_db:.1f}dB |")
    for n in plan.eq:
        L.append(f"| 平衡 EQ | {n.describe()} | 见下方依据 |")
    for lo, hi, thr, red in plan.dynamic:
        L.append(f"| 动态 EQ | {lo:.0f}–{hi:.0f}Hz ≤{red:.1f}dB | 仅压峰值，避免削薄音色 |")
    if plan.mono_bass_below > 0:
        L.append(f"| 低频单声道化 | <{plan.mono_bass_below:.0f}Hz | 低频无方向感，合并更干净 |")
    if plan.dereverb:
        amt = getattr(plan, "dereverb_amount", 0.35)
        L.append(f"| 去混响 | 强度 {amt:.2f} · 300Hz 以上 | "
                 f"中高频反射尾巴过厚（T60 实测零点几秒），只削尾音、保留低频直达声 |")
    if getattr(plan, "pitch_correct", None):
        pc = plan.pitch_correct
        pres = ctx.get("pitch") or {}
        det = (f"仅 vocals 轨 · 档位 {pc.get('preset')} · 修正比例 "
               f"{float(pc.get('strength', 0)) * 100:.0f}% · 目标 "
               f"{pc.get('key') or '最近半音'}（{pc.get('scale')}）")
        if pres.get("applied"):
            det += (f"；平均音准偏差 {pres.get('mean_abs_cents_before', 0):.1f} → "
                    f"{pres.get('mean_abs_cents_after', 0):.1f} 音分")
        L.append(f"| 人声音高修正 | {det} | "
                 f"用户明确要求修音高；WORLD 声码器只改基频、保留共振峰，乐器轨不动 |")
    if plan.mute_regions:
        seg = ", ".join(f"{a:.2f}–{b:.2f}s" for a, b in plan.mute_regions)
        L.append(f"| 静音（不裁切） | {seg} | 非演奏段，保留时长以便回贴 |")
    L.append("")

    L.append("### 逐条决策依据")
    L.append("")
    for r in plan.rationale:
        L.append(f"- {r}")
    L.append("")

    # 3. 频段对比
    L.append("## 三、频段平衡变化")
    L.append("")
    after_bands = ((ctx.get("after_diag") or {}).get("spectrum") or {}).get("bands")
    L.extend(_band_rows(diag.band_db, after_bands))
    L.append("")
    if after_bands:
        L.append("> 判断改善看「变化」列：整体响度通常会下降（比如 −6dB），")
        L.append("> 所以要看的不是绝对值，而是**低频段比中高频段多降了多少** —— 那才是平衡的改善。")
        L.append("")

    # 4. 分轨
    if ctx.get("stem_model"):
        L.append("## 四、先分轨 → 再逐轨分析 → 再处理")
        L.append("")
        L.append(f"模型：`{ctx.get('stem_model')}`；"
                 f"分轨层权重 {ctx.get('stem_weight')}，"
                 f"保底层 {1 - float(ctx.get('stem_weight') or 0):.2f}")
        L.append("")
        L.append("三层分工：保底层（原混合，压住分轨幻觉）+ 分轨层（各乐器按实测修正）"
                 "+ 总线（全局频段平衡，只做一次）。")
        L.append("")

        st = ctx.get("structure") or {}
        if st.get("music_end_sec") is not None or st.get("performance_start_sec"):
            L.append("### 结构判断（靠分轨能量曲线，不靠总电平）")
            L.append("")
            if st.get("performance_start_sec") is not None:
                L.append(f"- 演奏起点：{st['performance_start_sec']:.2f}s")
            if st.get("music_end_sec") is not None:
                L.append(f"- 乐器停止：{st['music_end_sec']:.2f}s，"
                         f"其后 {st.get('tail_sec')}s 判为"
                         f"{'**讲话**（人声轨仍活跃）→ 已静音' if st.get('tail_is_speech') else '自然收尾/掌声 → 未静音'}")
            L.append("")
            L.append("> 为什么不用总电平判断：掌声往往比演唱还响，"
                     "按音量判会把「音乐已停」误判成「音乐还在」，从而漏掉结尾讲话。")
            L.append("")

        profs = ctx.get("stem_profiles") or {}
        if profs:
            L.append("### 逐轨实测")
            L.append("")
            L.append("| 轨 | RMS | 噪底 | SNR | 重心 | <80Hz 占比 | 工频 | 检出问题 |")
            L.append("|---|---|---|---|---|---|---|---|")
            for name in ("vocals", "drums", "bass", "guitar", "piano", "other"):
                p = profs.get(name)
                if not p:
                    continue
                codes = "、".join(i.get("code", "") for i in p.get("issues", [])) or "—"
                hum = p.get("hum_base_hz") or 0
                L.append(f"| {name} | {p.get('rms_db'):.1f}dB | {p.get('noise_floor_db'):.1f}dB "
                         f"| {p.get('snr_db'):.1f}dB | {p.get('centroid_hz'):.0f}Hz "
                         f"| {p.get('lf_lt80_share_db'):.1f}dB | "
                         f"{('%.0fHz' % hum) if hum else '无'} | {codes} |")
            L.append("")
            L.append("> 「<80Hz 占比」是关键判据：同一段低频在各个轨里是不同的东西 —— "
                     "bass 轨的是乐器本体（不能动），other 轨的是房间隆隆（应该削）。"
                     "所以每轨的处方必须来自它自己的测量。")
            L.append("")

        L.append("### 逐轨处方")
        L.append("")
        L.append("| 分轨 | 高通 | 电平 | 降噪 | 工频陷波 | 该轨音色处理 |")
        L.append("|---|---|---|---|---|---|")
        for name, sp in plan.stems.items():
            eqs = "; ".join(n.describe() for n in sp.eq) or "—"
            hum = ", ".join(f"{f:.0f}Hz/{d:.0f}dB" for f, d in sp.hum_notches) or "—"
            L.append(f"| {name} | {sp.hpf:.0f}Hz | {sp.gain_db:+.1f}dB | {sp.denoise:.2f} "
                     f"| {hum} | {eqs} |")
        L.append("")

        ev_lines: List[str] = []
        for name, sp in plan.stems.items():
            for e in getattr(sp, "evidence", []) or []:
                ev_lines.append(f"- **{name}**：{e}")
        if ev_lines:
            L.append("### 逐轨依据（每条都对应一个实测数字）")
            L.append("")
            L.extend(ev_lines)
            L.append("")

        if ctx.get("stems"):
            L.append("分轨文件（可用 `--save-stems` 保留）：")
            for name, p in (ctx["stems"] or {}).items():
                L.append(f"- `{p}`")
            L.append("")

    # 5. 未做到 / 风险
    L.append("## 五、局限与风险提示")
    L.append("")
    if plan.warnings:
        for w in plan.warnings:
            L.append(f"- ⚠️ {w}")
    else:
        L.append("- 无特殊风险提示。")
    if ctx.get("degraded"):
        for d in ctx["degraded"]:
            L.append(f"- ⚠️ {d}")
    L.append("- 物理上限：单机位远距离拾音无法还原录音棚分轨品质；"
             "去混响、去串音只能改善，不能消除。")
    L.append("")

    # 6. 建议
    L.append("## 六、复听建议")
    L.append("")
    L.append("1. 先听 0–10 秒：确认前置段已静音且边界无「咔哒」。")
    L.append("2. 听低频：是否还有「轰」但贝斯音高可辨（没有变成空洞）。")
    L.append("3. 听 2–5kHz：是否不刺耳但仍能听清细节（没有变闷）。")
    L.append("4. 听整体：播完不累、可以连看一小时。")
    L.append("5. 若觉得降噪过头（水声/金属味），用 `--denoise 0.3` 重跑。")
    L.append("")
    return "\n".join(L) + "\n"
