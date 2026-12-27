"""HTML 报告：能看、能听、能调、能生成下一步指令。

为什么要有它
------------
Markdown 报告只能"看"。看完之后用户想改一点点（"还是有点闷""低频再收一点"），
只能自己去翻参数、拼命令行，这一步的摩擦足以让人放弃。

所以 HTML 报告要做三件事：
1. **说清处理了什么**：每条动作都带"做了什么 + 凭什么"；
2. **说清处理了哪些方面**：九维覆盖网格，图形化（EQ 曲线 / 频段对比 / 结构时间轴 /
   逐轨卡片 / 响度尺），一眼看出哪一维没做、为什么没做；
3. **把它变成控制面板**：拖动滑杆 → 曲线 / 听感句子 / 精确参数实时更新 →
   一键生成"能直接交给 AI 或命令行"的提示词。

版式与 Python 分离
------------------
版式、CSS、交互全部在 `templates/report.template.html` 里，本模块只负责把数据算好、
把 `{{占位符}}` 填上。改版式不用碰 Python；新增一个声部也不用改版式
（声部卡片、声部滑杆都从实测数据里长出来）。

两条输出通道
------------
* `--feedback "<自然语言>"`：人和 AI 读的意图，走关键词解析，**是近似值**；
* `--tune '<JSON>'`：结构化精确调参（EQ 节点 / dB / 开关），**不过 NLP，零损失**。

报告里明确写「以 --tune 为准」，否则二次处理会因为"2dB 被解析成乘数 1.3"而跑偏。

约束
----
单文件、无外链、无 CDN —— 必须能在 file:// 下双击打开（现场电脑常常没网）。
报告图片同样离线生成：匿名摘要 + 重点改动优先 + 右下角 Skill 二维码 + 底部仓库链接。
"""

from __future__ import annotations

import base64 as _base64
import html as _html
import io as _io
import json
import os
from functools import lru_cache
from typing import Dict, List, Optional

# Skill 公开仓库与二维码（报告图片左下角放仓库链接、右下角放二维码）
SKILL_REPO = "https://github.com/govo/audio_clean_skill"


@lru_cache(maxsize=1)
def skill_qr_data_uri() -> str:
    """生成仓库二维码 PNG 的 data URI；离线内嵌，缺库时返回空串（不阻断报告）。"""
    try:
        import qrcode
        from PIL import Image
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,
                           box_size=8, border=2)
        qr.add_data(SKILL_REPO)
        qr.make(fit=True)
        im = qr.make_image(fill_color="#16181d", back_color="white").convert("RGB")
        im = im.resize((240, 240), Image.Resampling.NEAREST)
        buf = _io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return "data:image/png;base64," + _base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""

# --------------------------------------------------------------------------
# 频段定义（与 analyze 的 band_db 键一一对应）
# --------------------------------------------------------------------------
BAND_RANGES = {
    "sub_20_40": (20, 40),
    "low_40_80": (40, 80),
    "low_80_150": (80, 150),
    "mud_150_300": (150, 300),
    "box_300_600": (300, 600),
    "core_600_1k5": (600, 1500),
    "presence_1k5_5k": (1500, 5000),
    "harsh_2k_5k": (2000, 5000),
    "hiss_6k_14k": (6000, 14000),
    "air_gt14k": (14000, 24000),
}

BAND_LABELS = {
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

# --------------------------------------------------------------------------
# 调参面板定义 —— 单一数据源：Python 定义，注入 JS；测试也读这份
# --------------------------------------------------------------------------
# 约定：
#   * `say` 是"用户口吻"的自然语言，必须能被 intent.py 的关键词规则命中；
#     ±1/2/3 档对应"轻/中/重"，措辞刻意错开程度副词（引擎按整句首个程度词缩放）。
#   * `eq` 里 gain_db = 档位 × factor；`oct` 只用于曲线预览。
#   * `delta` 用于非 EQ 的量（降噪增量 / 响度偏移）。
KNOBS: List[dict] = [
    {
        "id": "low", "title": "低频量", "sub": "80–250Hz · 轰 ↔ 薄",
        "min": -3, "max": 3, "default": 0,
        "left": "再收一点（别那么轰）", "right": "再加一点（太薄了）",
        "say": {
            "-3": "低频轰得很严重，要再狠一点收掉",
            "-2": "低频还是轰，再收一些",
            "-1": "低频有一点点轰，再收一点点",
            "1": "低频有点薄了，想厚一点点",
            "2": "低频还是薄，要再厚一些",
            "3": "低频很薄，需要明显加厚",
        },
        "eq": [{"freq_hz": 120, "q": 0.9, "factor": 1.0, "oct": 1.15}],
    },
    {
        "id": "presence", "title": "清晰度", "sub": "3kHz ↔ 350Hz · 闷 ↔ 刺",
        "min": -3, "max": 3, "default": 0,
        "left": "压一点（有点刺）", "right": "提一点（还是闷）",
        "say": {
            "-3": "高频很刺，齿音重",
            "-2": "高频还是刺",
            "-1": "高频稍微有点刺",
            "1": "声音有一点点闷",
            "2": "声音还是闷，不够清晰",
            "3": "整体很闷，蒙得厉害",
        },
        "eq_pos": [
            {"freq_hz": 3000, "q": 0.9, "factor": 0.8, "oct": 1.0},
            {"freq_hz": 300, "q": 0.9, "factor": -0.5, "oct": 0.8},
        ],
        "eq_neg": [{"freq_hz": 3500, "q": 0.9, "factor": 0.9, "oct": 0.8}],
    },
    {
        "id": "air", "title": "空气感", "sub": "12kHz 高架 · 干 ↔ 通透",
        "min": 0, "max": 3, "default": 0,
        "left": "不加", "right": "要更通透",
        "say": {
            "1": "高频稍微少一点，想要通透一点",
            "2": "高频还是偏少，想要通透一些",
            "3": "很干，没有空气感",
        },
        "eq": [{"kind": "highshelf", "freq_hz": 12000, "q": 0.707, "factor": 0.8, "oct": 1.4}],
    },
    {
        "id": "denoise", "title": "降噪", "sub": "底噪还多 ↔ 出现水声",
        "min": 0, "max": 3, "default": 0,
        "left": "保持", "right": "再降一点",
        "say": {
            "1": "底噪有一点点，稍微降一点",
            "2": "底噪明显，再降一些",
            "3": "底噪很重，嘶声明显",
        },
        "delta": "denoise_delta", "factor": 0.1,
    },
    {
        "id": "loudness", "title": "响度", "sub": "目标 LUFS 偏移",
        "min": -3, "max": 3, "default": 0,
        "left": "轻一点", "right": "响一点",
        "say": {
            "-3": "非常响，都破音了",
            "-2": "有明显破音",
            "-1": "音量有点爆了",
            "1": "稍微响一点",
            "2": "声音小，再大声些",
            "3": "太小声了，要大很多",
        },
        "delta": "lufs_delta", "factor": 1.0,
    },
]

HUM_OPTIONS = [
    {"v": "off", "label": "关（别动低频）"},
    {"v": "soft", "label": "一点点"},
    {"v": "auto", "label": "自动（默认）"},
    {"v": "strong", "label": "再彻底些"},
]

# 已知声部的中文名与口语说法；不认识的声部会退化成 --tune.stem_gain_db（精确通道），
# 不硬编"人声听不清"这类句子，避免引擎解析不到反而误导。
STEM_CN = {"vocals": "人声", "drums": "鼓", "bass": "贝斯",
           "guitar": "吉他", "piano": "键盘", "other": "其他"}
STEM_SAY = {
    "vocals": {"+": "人声有点小，再大一点", "-": "人声有点大，稍微收一点"},
    "drums": {"+": "鼓有点弱，再大一点", "-": "鼓有点吵，稍微收一点"},
    "bass": {"+": "贝斯听不清，再大一点", "-": "贝斯有点重，稍微收一点"},
    "guitar": {"+": "吉他有点小，再大一点", "-": "吉他有的大，稍微收一点"},
    "piano": {"+": "键盘有点小，再大一点", "-": "键盘有点大，稍微收一点"},
}

_STEM_ORDER = ["vocals", "drums", "bass", "guitar", "piano"]


# --------------------------------------------------------------------------
# 数据整理
# --------------------------------------------------------------------------
def _fmt(v, nd=1, suffix="") -> str:
    try:
        if v is None:
            return "—"
        return f"{float(v):.{nd}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _band_for(freq: float) -> str:
    for k, (lo, hi) in BAND_RANGES.items():
        if lo <= freq < hi:
            return k
    return "air_gt14k" if freq >= 14000 else "sub_20_40"


def _eq_why(diag, node) -> str:
    """给每个 EQ 节点配一句"实测多少"，避免报告变成无依据的参数表。"""
    b = getattr(diag, "band_db", {}) or {}
    core = b.get("core_600_1k5")
    key = _band_for(node.freq)
    val = b.get(key)
    if val is None or core is None:
        return "按整体频谱偏离量决定（详见逐条决策依据）"
    rel = val - core
    # 所有频段都是相对"600–1500Hz 主体"算的，主体自己不能拿自己当参照
    # （否则会写出"比 600–1500Hz 主体偏低 0.0dB"这种废话），改用频谱重心说明。
    if key == "core_600_1k5":
        cen = getattr(diag, "centroid", 0) or 0
        return (f"600–1500Hz 就是参照主体本身（实测电平 {val:.1f}dBFS）：全曲重心仅 {cen:.0f}Hz，"
                f"主体被低频埋住 → {'补' if node.gain_db > 0 else '收'} {abs(node.gain_db):.1f}dB")
    tone = "偏高" if rel > 0 else "偏低"
    # 写清单位与参照：只有"偏高 18.4dB"才知道该收多少，
    # 单独一个 "-44.5dB" 会让人误以为那是偏差值。
    return (f"{BAND_LABELS.get(key, key)} 实测电平 {val:.1f}dBFS，"
            f"比 600–1500Hz 主体{tone} {abs(rel):.1f}dB → "
            f"{'收' if node.gain_db < 0 else '补'} {abs(node.gain_db):.1f}dB")


def _actions(diag, plan, ctx=None) -> List[dict]:
    """按真实处理顺序把动作展开：每一条都要能回答"做了什么 / 凭什么"。"""
    out: List[dict] = []

    def add(group, title, detail, why):
        out.append({"group": group, "title": title, "detail": detail, "why": why})

    if plan.denoise > 0:
        add("噪声", "谱门限降噪",
            f"强度 {plan.denoise:.2f}（掩码下限 {plan.denoise_floor:.2f}）",
            f"噪底 {diag.noise_floor_db:.1f}dBFS、SNR {diag.snr_db:.1f}dB —— "
            f"用谱域最小统计估噪，不用帧 RMS（否则会把最轻的演奏当噪声，SNR 低估十几 dB）")

    if getattr(plan, "expander_enable", False):
        add("动态", "下扩展器",
            f"阈值 {plan.expander_threshold_db:.0f}dB / {plan.expander_ratio:.1f}:1 / "
            f"最大 {plan.expander_floor_db:.0f}dB",
            "把低于阈值的停顿/尾音/串音按比例再压低，让「停下来」的地方真正安静，"
            "但不一刀切静音（音乐的自然衰减仍保留）")

    if plan.hum_notches:
        nz = "、".join(f"{f:.0f}Hz/{d:.0f}dB" for f, d in plan.hum_notches)
        base = diag.hum.get("detected_base")
        add("噪声", "工频陷波", nz,
            (f"检出 {int(base)}Hz 工频谐波，突出度 "
             f"{diag.hum.get('prominence_%dhz' % int(base), 0):.1f}dB")
            if base else "检出工频谐波突出")
    else:
        add("噪声", "工频陷波（未做）", "不做",
            f"50/60Hz 突出度 {diag.hum.get('prominence_50hz', 0):+.1f}/"
            f"{diag.hum.get('prominence_60hz', 0):+.1f}dB，无显著工频 → "
            f"硬加陷波会挖掉贝斯基频")

    if plan.resonance_notches:
        detail = "、".join(f"{f:.0f}Hz(Q{q:.0f}){d:.1f}dB" for f, q, d in plan.resonance_notches)
        add("噪声", "共振陷波", detail,
            "非音阶窄峰 → 判定为腔体/房间驻波；落在十二平均律 ±40 音分内的窄峰一律不陷波（那是乐器基频）")

    if plan.highpass > 0:
        sub = diag.band_db.get("sub_20_40")
        add("低频", "高通", f"{plan.highpass:.0f}Hz 12dB/oct",
            f"20–40Hz 实测 {_fmt(sub)}dB —— 这一段没有音乐信息，只有台面震动与风噪"
            if sub is not None else "清掉无音乐信息的次声")

    for n in plan.eq:
        add("频段平衡", f"{'提升' if n.gain_db >= 0 else '收敛'} {n.freq:.0f}Hz",
            n.describe(), _eq_why(diag, n))

    for lo, hi, thr, red in plan.dynamic:
        add("动态", "动态 EQ",
            f"{lo:.0f}–{hi:.0f}Hz 峰值超 {thr:.0f}dB 时最多压 {red:.1f}dB",
            "只在刺耳/齿音真的冒头时动作，静态削会把人声削薄")

    if plan.mono_bass_below > 0:
        add("空间", "低频单声道化", f"<{plan.mono_bass_below:.0f}Hz 合并为单声道",
            "低频无方向感，合并后更干净，也更省功放余量")
    if plan.dereverb:
        amt = getattr(plan, "dereverb_amount", 0.35)
        add("空间", "去混响",
            f"谱域削尾音 · 强度 {amt:.2f} · 300Hz 以上",
            "只削瞬态之后的反射尾巴，300Hz 以下保留直达声与贝斯基频；"
            "强度按「稍减」档，不追求把房间抹干")

    if getattr(plan, "mix_space_enable", False):
        wet = getattr(plan, "mix_reverb_wet_db", -24.0)
        width = getattr(plan, "mix_width", 0.12)
        add("混音空间", "混响 + 立体声宽度",
            f"湿声 {wet:.0f}dB · 宽度 +{width:.2f}",
            "属于**混音**阶段（不是母带）：极轻的混响让分轨重混后「各轨各说各话」的听感"
            "重新拢成一首，轻度加宽让单声道现场录音有点立体感；它排在静音之后，"
            "量小到关掉才能听出差别")
    if getattr(plan, "master_enable", False):
        add("母带", "母线压缩 + 响度 + 真峰值",
            f"压缩 {getattr(plan, 'master_comp', 'light')} · 目标 {plan.target_lufs:.1f} LUFS · "
            f"{plan.true_peak_limit:.1f} dBTP",
            "母带只动整体：压缩把最响的段落收一点、线性增益把响度定到目标、"
            "过采样限幅守住真峰值；三者都落在**最终交付文件**上，"
            "母带可基于定稿文件独立重跑（换目标不必重跑分轨与清理）")

    if plan.voice_regions:
        seg = "、".join(f"{a:.2f}–{b:.2f}s" for a, b in plan.voice_regions)
        add("结构", "说话段只压人声", seg,
            f"只把 vocals / other 压 {plan.voice_gate_db:.0f}dB / -26dB，"
            f"drums/bass/guitar/piano 一条轨都不动 —— **声音去掉，时间轴和伴奏都留着**")

    if plan.mute_regions:
        seg = "、".join(f"{a:.2f}–{b:.2f}s" for a, b in plan.mute_regions)
        add("结构", "空白段归零", seg,
            "该段既无音乐也无环境声（纯讲话/调试），零填充 + 40ms 淡变，**样本数一个不变**")

    if getattr(plan, "pitch_correct", None):
        pc = plan.pitch_correct
        pres = (ctx or {}).get("pitch") or {}
        detail = (f"仅 vocals 轨 · {pc.get('preset')} 档"
                  f"（修正 {float(pc.get('strength', 0)) * 100:.0f}% · "
                  f"平滑 {float(pc.get('smooth_ms', 0)):.0f}ms）")
        if pres.get("applied"):
            detail += (f"；平均音准偏差 {pres.get('mean_abs_cents_before', 0):.1f} → "
                       f"{pres.get('mean_abs_cents_after', 0):.1f} 音分")
        add("人声", "人声音高修正", detail,
            "用户明确要求修音高：WORLD 声码器只改基频曲线、保留频谱包络（音色/共振峰），"
            "样本数不变；乐器轨完全不动")

    dyn = getattr(plan, "dynamic_tone", None) or []
    if dyn:
        mx = max(abs(v) for _a, _b, g in dyn for v in g)
        add("段落", "段落动态均衡",
            f"{len(dyn)} 段 · 单段最大 {mx:.1f}dB · 边界 0.6s 斜坡",
            "按 1s 步长扫全程切成段落，每段按自身相对整首的频段偏离微调；"
            "同一首歌的主歌和副歌不是同一种声音，一条静态曲线必然是「这边修好了、那边又错了」")

    add("响度", "响度与峰值",
        f"目标 {plan.target_lufs:.1f} LUFS，限幅 {plan.true_peak_limit:.1f} dBTP",
        f"源 {diag.lufs:.1f} LUFS / 峰值 {diag.true_peak:.1f}dBFS"
        + ("（已削波：本工具不做 de-clip 重建，只用降增益避免继续恶化）"
           if diag.clip_ratio > 1e-5 else ""))

    for i, a in enumerate(out, 1):
        a["n"] = i
    return out


def _dims(diag, plan, ctx) -> List[dict]:
    """九维覆盖：处理了哪些方面，哪一维没做、为什么。"""
    b = diag.band_db
    core = b.get("core_600_1k5")
    dims: List[dict] = []

    def dim(key, name, status, kvs, action):
        dims.append({"key": key, "name": name, "status": status,
                     "kvs": [{"k": k, "v": v} for k, v in kvs], "action": action})

    dim("noise", "噪声基底",
        "done" if plan.denoise > 0 else "skip",
        [("噪底", _fmt(diag.noise_floor_db, 1, " dBFS")), ("SNR", _fmt(diag.snr_db, 1, " dB"))],
        f"谱门限降噪 {plan.denoise:.2f}" if plan.denoise > 0 else "噪底已足够干净，未做降噪")

    base = diag.hum.get("detected_base")
    if plan.hum_notches:
        st, act = "done", f"{len(plan.hum_notches)} 个谐波窄带陷波"
    elif float(diag.hum.get("prominence_50hz", 0) or 0) > 6 or (
            base and float(diag.hum.get("prominence_%dhz" % int(base), 0) or 0) > 6):
        st, act = "warn", "检出工频但判为乐器基频/已足够轻，未陷波"
    else:
        st, act = "skip", "无显著工频 → 不做陷波（硬做会挖贝斯基频）"
    dim("hum", "工频嗡声", st,
        [("50Hz", f"{diag.hum.get('prominence_50hz', 0):+.1f} dB"),
         ("60Hz", f"{diag.hum.get('prominence_60hz', 0):+.1f} dB")], act)

    low = b.get("low_80_150")
    rel = (low - core) if (low is not None and core is not None) else None
    low_nodes = [n for n in plan.eq if n.freq < 250 and n.gain_db < -0.2]
    dim("low", "低频轰鸣",
        "done" if (low_nodes or plan.highpass > 0) else ("warn" if rel and rel > 12 else "skip"),
        [("80–150Hz", _fmt(low, 1, " dB")),
         ("相对主体", ("%+.1f dB" % rel) if rel is not None else "—")],
        (f"HPF {plan.highpass:.0f}Hz + " if plan.highpass > 0 else "")
        + ("、".join(f"{n.freq:.0f}Hz {n.gain_db:+.1f}dB" for n in low_nodes) or "无低频收束"))

    boosts = sum(n.gain_db for n in plan.eq if n.gain_db > 0)
    cuts = sum(n.gain_db for n in plan.eq if n.gain_db < 0)
    after_centroid = ((ctx.get("after_diag") or {}).get("spectrum") or {}).get("centroid_hz")
    dim("balance", "频段平衡",
        "done" if plan.eq else "skip",
        [("EQ 段数", f"{len(plan.eq)} 段"), ("提升/衰减", f"+{boosts:.1f} / {cuts:.1f} dB")],
        (f"重心 {diag.centroid:.0f}Hz → {float(after_centroid):.0f}Hz" if after_centroid
         else f"重心 {diag.centroid:.0f}Hz")
        if plan.eq else "频谱已平衡，未做 EQ")

    dim("dynamic", "刺耳与齿音",
        "done" if plan.dynamic else "skip",
        [("2–5kHz", _fmt(b.get("harsh_2k_5k"), 1, " dB")), ("动态段", f"{len(plan.dynamic)} 段")],
        f"{len(plan.dynamic)} 段动态 EQ（只压峰值）" if plan.dynamic else "无间歇性刺耳，未做动态处理")

    _exp_on = getattr(plan, "expander_enable", False)
    dim("expander", "尾音/串音",
        "done" if _exp_on else "skip",
        [("阈值", f"{getattr(plan, 'expander_threshold_db', -42):.0f}dB" if _exp_on else "—"),
         ("扩展比", f"{getattr(plan, 'expander_ratio', 2.0):.1f}:1" if _exp_on else "—")],
        (f"下扩展器：阈值 {getattr(plan, 'expander_threshold_db', -42):.0f}dB 以下按 "
         f"{getattr(plan, 'expander_ratio', 2.0):.1f}:1 压低（最多 {getattr(plan, 'expander_floor_db', -12):.0f}dB）"
         if _exp_on else
         "尾音/串音不突出，未启用下扩展器（避免连自然衰减一起压低）"))

    _mix_on = getattr(plan, "mix_space_enable", False)
    dim("mix_space", "混音空间（混响/宽度）",
        "done" if _mix_on else "skip",
        [("湿声", f"{getattr(plan, 'mix_reverb_wet_db', -24):.0f}dB" if _mix_on else "—"),
         ("宽度", f"+{getattr(plan, 'mix_width', 0.12):.2f}" if _mix_on else "—")],
        (f"混音阶段：{getattr(plan, 'mix_reverb_wet_db', -24):.0f}dB 湿声混响 + "
         f"+{getattr(plan, 'mix_width', 0.12):.2f} 立体声宽度，把整首歌拢成一体"
         "（排在静音之后，不属于母带）"
         if _mix_on else
         "未启用混音空间（保守，避免现场录音变糊；或用户关闭）"))

    _mas_on = getattr(plan, "master_enable", False)
    dim("master", "母带（压缩/响度/真峰值）",
        "done" if _mas_on else "skip",
        [("压缩", getattr(plan, "master_comp", "light") if _mas_on else "—"),
         ("目标", f"{plan.target_lufs:.1f} LUFS" if _mas_on else "保持清理后响度")],
        ("母带只动整体，且落在最终交付文件上；可基于定稿文件独立重跑"
         if _mas_on else
         "未做母带：不提响度，目标以清理后实测为准"))

    dim("space", "空间与低频指向",
        "done" if (plan.mono_bass_below > 0 or plan.dereverb) else "skip",
        [("单声道化", f"<{plan.mono_bass_below:.0f}Hz" if plan.mono_bass_below > 0 else "未做"),
         ("去混响", f"已启用 · {getattr(plan, 'dereverb_amount', 0.35):.2f}" if plan.dereverb else "未做")],
        "；".join(x for x in [
            f"<{plan.mono_bass_below:.0f}Hz 单声道化" if plan.mono_bass_below > 0 else "",
            f"谱域去混响（强度 {getattr(plan, 'dereverb_amount', 0.35):.2f}，300Hz 以上）" if plan.dereverb else ""] if x) or "未处理")

    n_voice = len(getattr(plan, "voice_regions", None) or [])
    n_mute = len(plan.mute_regions or [])
    if n_voice or n_mute:
        st = "done"
        act = "、".join(x for x in [
            f"说话段只压人声 {n_voice} 段" if n_voice else "",
            f"空白段归零 {n_mute} 段" if n_mute else ""] if x)
    else:
        st, act = "skip", "未检出需要去声音的非演奏讲话段"
    dim("struct", "头尾非演奏段", st,
        [("只压人声", f"{n_voice} 段"), ("空白归零", f"{n_mute} 段")], act)

    after = ctx.get("after_metrics") or {}
    dim("loud", "响度与峰值", "done",
        [("LUFS", f"{diag.lufs:.1f} → {_fmt(after.get('lufs'), 1)}"),
         ("峰值", f"{diag.true_peak:.1f} → {_fmt(after.get('true_peak_dbfs'), 1)} dBTP")],
        f"目标 {plan.target_lufs:.1f} LUFS / 限幅 {plan.true_peak_limit:.1f} dBTP")

    dyn = getattr(plan, "dynamic_tone", None) or []
    secs_n = len((ctx.get("sections") or {}).get("list") or [])
    if dyn:
        mx = max(abs(v) for _a, _b, g in dyn for v in g)
        dim("section", "段落动态", "done",
            [("段数", f"{len(dyn)} 段"), ("单段上限", f"±{mx:.1f} dB")],
            "按段落做时变 EQ（不是整首一条曲线）")
    else:
        dim("section", "段落动态", "skip",
            [("段数", f"{secs_n} 段已扫" if secs_n else "未扫描"),
             ("档位", str(getattr(plan, "tone_strength", "off")))],
            "整首使用同一条静态曲线" + ("（用户关闭）" if secs_n else ""))

    if ctx.get("stem_model"):
        dim("stem", "声部（逐轨）", "done",
            [("模型", str(ctx.get("stem_model"))), ("轨数", f"{len(plan.stems)}")],
            "每轨独立测量后单独开处方，再重混（不是套模板）")
    else:
        dim("stem", "声部（逐轨）", "skip",
            [("模式", "整体处理"), ("轨数", "0")],
            "未分轨：整体 EQ 无法分别处理各乐器；「分不开/糊」时用 --stems force")
    return dims


def _stems_payload(ctx) -> Optional[dict]:
    profs = ctx.get("stem_profiles") or {}
    plan = ctx.get("_plan")
    if not ctx.get("stem_model") or not profs:
        return None
    names = [n for n in _STEM_ORDER if n in profs]
    # 新增/自定义声部：不在已知列表里的一律追加，版式与面板会自动长出来
    names += [n for n in profs if n not in names]
    rows = []
    for name in names:
        p = profs.get(name) or {}
        sp = plan.stems.get(name) if plan else None
        # 讲话段的人声门控只落在 vocals / other 两轨上，其它轨原样保留；
        # 这张卡片必须如实写出来，否则读报告的人会以为"整段被静音了"。
        gate = ""
        if plan is not None and getattr(plan, "voice_regions", None):
            if name == "vocals":
                gate = f"说话段压 {plan.voice_gate_db:.0f}dB"
            elif name == "other":
                gate = "说话段压 -26dB"
            # 其它轨不写"保留不动"：每张卡都写一遍反而把重点淹掉，
            # 标题栏那句"只压 vocals / other"已经说明白了。
        rows.append({
            "name": name,
            "cn": STEM_CN.get(name, name),
            "rms": round(float(p.get("rms_db") or 0), 1),
            "snr": round(float(p.get("snr_db") or 0), 1),
            "centroid": round(float(p.get("centroid_hz") or 0)),
            "lf": round(float(p.get("lf_lt80_share_db") or 0), 1),
            "hum": round(float(p.get("hum_base_hz") or 0)),
            "issues": [i.get("code", "") for i in (p.get("issues") or [])],
            "gain": round(float(getattr(sp, "gain_db", 0) or 0), 1) if sp else 0.0,
            "denoise": round(float(getattr(sp, "denoise", 0) or 0), 2) if sp else 0.0,
            "hpf": round(float(getattr(sp, "hpf", 0) or 0)) if sp else 0,
            "eq": [n.describe() for n in (getattr(sp, "eq", []) or [])],
            "gate": gate,
        })
    return {"model": ctx.get("stem_model"), "weight": ctx.get("stem_weight"), "rows": rows}


def _bus_curve(plan, sr: int) -> dict:
    """总线 EQ 的合成幅频响应（20–20k，220 点）——曲线图的"本轮实际"。"""
    import numpy as np

    from . import dsp

    nodes = list(plan.eq)
    if plan.highpass > 0:
        nodes.insert(0, dsp.EQNode("highpass", plan.highpass, 0.0, 0.707))
    freqs = np.logspace(np.log10(20.0), np.log10(20000.0), 220)
    if not nodes:
        return {"f": [round(float(f), 1) for f in freqs], "db": [0.0] * len(freqs)}
    try:
        sos = dsp.build_sos(nodes, sr)
        from scipy import signal as ss
        _w, h = ss.sosfreqz(sos, worN=freqs, fs=sr)
        db = 20.0 * np.log10(np.abs(h) + 1e-9)
    except Exception:
        db = np.zeros_like(freqs)
    return {"f": [round(float(f), 1) for f in freqs],
            "db": [round(float(v), 2) for v in db]}


def _sections_payload(ctx, plan) -> Optional[dict]:
    """段落画像 + 每段的 4 带增益（画条状图与热力图用）。"""
    data = ctx.get("sections") or {}
    items = data.get("list") or []
    if not items:
        return None
    dyn = getattr(plan, "dynamic_tone", None) or []
    gains = {round(float(a), 2): g for a, _b, g in dyn}
    rows = []
    for it in items:
        g = gains.get(round(float(it.get("start_sec", 0.0)), 2)) or it.get("gain_db") or [0, 0, 0, 0]
        row = dict(it)
        row["gain_db"] = [round(float(v), 2) for v in g]
        rows.append(row)
    return {
        "count": len(rows),
        "window_sec": data.get("window_sec", 2.0),
        "hop_sec": data.get("hop_sec", 1.0),
        "bands": data.get("bands") or [],
        "strength": getattr(plan, "tone_strength", "auto"),
        "list": rows,
    }


def _curve_range(plan, curve: dict) -> Optional[dict]:
    """把各段的 4 带增益换算成整条曲线，取上下包络 —— 用来画"曲线在不同段落间浮动"。"""
    dyn = getattr(plan, "dynamic_tone", None) or []
    freqs = curve.get("f") or []
    if not dyn or not freqs:
        return None
    import numpy as np

    from . import dsp

    base = np.array(curve["db"], dtype=np.float64)
    fr = np.array(freqs, dtype=np.float64)
    resp = np.array([dsp.tone_curve_db(fr, g) for _a, _b, g in dyn])
    lo = base + resp.min(axis=0)
    hi = base + resp.max(axis=0)
    lo = np.minimum(lo, base)
    hi = np.maximum(hi, base)
    return {"lo": [round(float(v), 2) for v in lo],
            "hi": [round(float(v), 2) for v in hi]}


def _context_payload(ctx) -> Optional[dict]:
    """把录制背景整理成 HTML 卡片要展示的字段。"""
    rc = ctx.get("context") or {}
    if not rc.get("text") and not rc.get("matched"):
        return None
    fields = [
        ("内容类型", rc.get("content_type")),
        ("录音方式", rc.get("recording_method")),
        ("设备/条件", rc.get("gear")),
        ("环境", rc.get("environment")),
        ("用途", rc.get("purpose")),
        ("已知噪声", rc.get("known_noise")),
        ("录音距离", rc.get("distance")),
    ]
    rows = [{"k": k, "v": v} for k, v in fields if v]
    struct = []
    if rc.get("has_speech_intro"):
        struct.append("开头有讲话/调试")
    if rc.get("has_applause_tail"):
        struct.append("结尾有掌声/讲话")
    return {
        "text": rc.get("text") or "",
        "rows": rows,
        "struct": struct,
        "matched_n": len(rc.get("matched") or []),
    }


def _payload(ctx: dict, html_path: str) -> dict:
    diag = ctx["_diag"]
    plan = ctx["_plan"]
    after = ctx.get("after_metrics") or {}
    chk = ctx.get("length_check") or {}
    out_path = ctx.get("output") or ""
    out_dir = os.path.dirname(os.path.abspath(out_path)) if out_path else os.getcwd()
    try:
        play = os.path.relpath(out_path, out_dir)
    except ValueError:
        play = os.path.basename(out_path)
    from urllib.parse import quote
    play = quote(play.replace(os.sep, "/"))

    cli = ctx.get("cli") or {}
    stems = _stems_payload(ctx)
    bands_before = diag.band_db or {}
    bands_after = ((ctx.get("after_diag") or {}).get("spectrum") or {}).get("bands") or {}

    labels, before, afterb = [], [], []
    for k in BAND_RANGES:
        if k not in bands_before:
            continue
        labels.append(BAND_LABELS[k])
        before.append(round(float(bands_before[k]), 1))
        afterb.append(round(float(bands_after[k]), 1) if k in bands_after else None)

    eq_nodes = [{"kind": n.kind, "freq_hz": round(n.freq, 1),
                 "gain_db": round(n.gain_db, 2),
                 "q": round(n.q, 2) if n.kind in ("peaking", "notch") else None}
                for n in plan.eq]
    notches = [{"freq_hz": round(f, 1), "depth_db": round(d, 1)} for f, d in plan.hum_notches]
    notches += [{"freq_hz": round(f, 1), "depth_db": round(d, 1)}
                for f, _q, d in plan.resonance_notches]

    st = ctx.get("structure") or {}
    timeline = {
        "duration": round(diag.duration, 3),
        "music_start": st.get("performance_start_sec"),
        "music_end": st.get("music_end_sec"),
        "tail_is_speech": st.get("tail_is_speech"),
        "mutes": [[round(a, 3), round(b, 3)] for a, b in (plan.mute_regions or [])],
        # 只压人声的区间：时间轴上要和"整段归零"分开画，
        # 一个是"这段本来就空"，一个是"这段有音乐，只是把人声拿掉"
        "voices": [[round(a, 3), round(b, 3)] for a, b in (plan.voice_regions or [])],
        "voice_gate_db": round(float(getattr(plan, "voice_gate_db", -80.0)), 1),
    }

    curve_cache = _bus_curve(plan, diag.sample_rate)
    skill_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    stem_list = [n for n in (stems or {}).get("rows", []) if n["name"] != "other"]
    out_kind = ("video" if os.path.splitext(out_path)[1].lower()
                in (".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".ts") else "audio")
    return {
        "meta": {
            "input": ctx["input"],
            "input_name": os.path.basename(ctx["input"]),
            "output": out_path,
            "output_name": os.path.basename(out_path),
            "play": play,
            "kind": "video" if diag.info.is_video else "audio",
            "out_kind": out_kind,
            "duration": round(diag.duration, 3),
            "sample_rate": diag.sample_rate,
            "channels": diag.channels,
            "mode": ctx.get("mode") or "",
            "elapsed": ctx.get("elapsed_sec"),
            "version": ctx.get("version"),
            "report_html": os.path.basename(html_path),
            "skill_root": skill_root,
        },
        "result": {
            "lufs_before": round(diag.lufs, 1),
            "lufs_after": round(float(after["lufs"]), 1) if after.get("lufs") is not None else None,
            "target": plan.target_lufs,
            "peak_before": round(diag.true_peak, 1),
            "peak_after": (round(float(after["true_peak_dbfs"]), 1)
                           if after.get("true_peak_dbfs") is not None else None),
            "peak_limit": plan.true_peak_limit,
            "length_ok": bool(chk.get("ok")),
            "len_src": chk.get("src_duration"),
            "len_dst": chk.get("dst_duration"),
            "len_delta": chk.get("delta_sec"),
            "len_tol": chk.get("tolerance_sec"),
            "video_ok": chk.get("video_stream_preserved"),
            "video_text": chk.get("src_video") or "",
        },
        "dims": _dims(diag, plan, ctx),
        "actions": _actions(diag, plan, ctx),
        "rationale": plan.rationale,
        "bands": {"labels": labels, "before": before, "after": afterb},
        "curve": _bus_curve(plan, diag.sample_rate),
        "curve_range": _curve_range(plan, curve_cache),
        "eq_nodes": eq_nodes,
        "notches": notches,
        "sections": _sections_payload(ctx, plan),
        "stems": stems,
        "stem_list": [r["name"] for r in stem_list],
        "stem_cn": {r["name"]: r["cn"] for r in (stems or {}).get("rows", [])},
        "stem_say": {k: v for k, v in STEM_SAY.items()},
        "timeline": timeline,
        "structure": st,
        "issues": [{"code": i.code, "note": i.note, "sev": round(i.severity, 2)}
                   for i in diag.issues],
        "warnings": (plan.warnings or []) + (ctx.get("degraded") or []),
        "feedback_text": ctx.get("feedback_text") or "",
        "context": _context_payload(ctx),
        "cli": {**cli, "stem_weight": ctx.get("stem_weight") or cli.get("stems_weight") or 0.85},
        "knobs": KNOBS,
        "hum_options": HUM_OPTIONS,
        "has_stems": bool(stems),
    }


# --------------------------------------------------------------------------
# 片段渲染
# --------------------------------------------------------------------------
def _pills(p: dict) -> str:
    r = p["result"]
    m = p["meta"]
    out = [
        f'<span class="pill">目标 <b>{_fmt(r["target"], 1)} LUFS</b></span>',
        f'<span class="pill">实测 <b>{_fmt(r["lufs_after"], 1)} LUFS</b></span>',
        f'<span class="pill">峰值 <b>{_fmt(r["peak_after"], 2)} dBTP</b></span>',
        f'<span class="pill">时长 <b>{m["duration"]:.3f}s</b></span>',
        f'<span class="pill">长度 <b>{"✅ 一致" if r["length_ok"] else "❌ 偏差"}</b></span>',
        f'<span class="pill">{m["sample_rate"]}Hz / {m["channels"]}ch / '
        f'{"视频" if m["out_kind"] == "video" else "音频"}</span>',
    ]
    return "".join(out)


def _verdict(p: dict) -> str:
    r = p["result"]
    m = p["meta"]
    items = [
        ("长度一致性", "✅ 通过" if r["length_ok"] else "❌ 未通过",
         f'源 {_fmt(r["len_src"], 2)}s → 输出 {_fmt(r["len_dst"], 2)}s（偏差 {_fmt(r["len_delta"], 2)}s）',
         "ok" if r["length_ok"] else "bad"),
        ("响度", f'{_fmt(r["lufs_before"], 1)} → {_fmt(r["lufs_after"], 1)} LUFS',
         f'目标 {_fmt(r["target"], 1)}', ""),
        ("峰值", f'{_fmt(r["peak_before"], 1)} → {_fmt(r["peak_after"], 2)} dBTP',
         f'限幅 {_fmt(r["peak_limit"], 1)}', ""),
    ]
    if m["kind"] == "video":
        if m["out_kind"] == "video":
            items.append(("画面", "原样保留（copy）" if r["video_ok"] else "已变化",
                          r["video_text"] or "", "ok" if r["video_ok"] else "bad"))
        else:
            items.append(("画面", "尚未合成（先试听音频）",
                          "试听确认后再用 mux 贴回画面", ""))
    items.append(("处理方式", m["mode"], f'{m["elapsed"]}s', ""))
    out = []
    for label, val, sub, cls in items:
        out.append(f'<div class="vitem {cls}"><div class="l">{_html.escape(label)}</div>'
                   f'<div class="v">{_html.escape(str(val))}</div>'
                   f'<small>{_html.escape(str(sub))}</small></div>')
    return "".join(out)


_DIM_TAG = {"done": "已处理", "skip": "无需处理", "warn": "受限/未做"}


def _dims_html(p: dict) -> str:
    out = []
    for d in p["dims"]:
        # kvs 是 [{"k":..,"v":..}]，直接 `for k, v in ...` 会遍历到键名本身
        # （曾经的 bug：报告里每个维度都显示成 "k / v"）
        kvs = "".join(f'<div class="kv"><span>{_html.escape(kv["k"])}</span>'
                      f'<b>{_html.escape(str(kv["v"]))}</b></div>' for kv in d["kvs"])
        out.append(
            f'<div class="dim {d["status"]}">'
            f'<div class="dh"><b>{_html.escape(d["name"])}</b>'
            f'<span class="tag">{_DIM_TAG.get(d["status"], d["status"])}</span></div>'
            f'{kvs}<div class="act">{_html.escape(d["action"])}</div></div>')
    return "".join(out)


def _actions_html(p: dict) -> str:
    out = []
    for a in p["actions"]:
        out.append(
            f'<div class="act"><div class="n">{a["n"]:02d}</div><div class="body">'
            f'<div class="arow"><span class="g">{_html.escape(a["group"])}</span>'
            f'<h4>{_html.escape(a["title"])}</h4>'
            f'<span class="d">{_html.escape(a["detail"])}</span></div>'
            f'<div class="w">依据：{_html.escape(a["why"])}</div></div></div>')
    return "".join(out)


def _context_html(p: dict) -> str:
    c = p.get("context")
    if not c:
        return ""
    rows = "".join(
        f'<div class="kv"><span>{_html.escape(r["k"])}</span>'
        f'<b>{_html.escape(str(r["v"]))}</b></div>' for r in c["rows"])
    struct = ""
    if c["struct"]:
        struct = ('<div class="ctxstruct">' +
                  "".join(f'<span class="pill">{_html.escape(s)}</span>' for s in c["struct"]) +
                  '</div>')
    text = f'<p class="ctxtext">“{_html.escape(c["text"])}”</p>' if c["text"] else ""
    if not rows and not struct and not text:
        return ""
    return (
        '<section class="card ctx">'
        '<div class="hdrow"><h2>录制背景（用户提供）</h2>'
        '<span class="sub">描述指导策略，实测定最终参数</span></div>'
        + text
        + ('<div class="ctxgrid">' + rows + '</div>' if rows else "")
        + struct
        + '<p class="note">以上是用户对素材来源的描述，引擎据此微调降噪/去混响/母带等策略；'
          '但每个参数最终仍以实测客观量为准。</p>'
        '</section>')


def _risk_html(p: dict) -> str:
    ws = p.get("warnings") or []
    if not ws:
        return '<p class="issue">无特殊风险提示。</p>'
    lis = "".join(f"<li>{_html.escape(w)}</li>" for w in ws)
    return f'<div class="warnbox"><b>⚠️ 需要注意</b><ul>{lis}</ul></div>'


# --------------------------------------------------------------------------
# 模板装载与渲染
# --------------------------------------------------------------------------
_TEMPLATE_CACHE: Dict[str, str] = {}


def template_path() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..",
                                        "templates", "report.template.html"))


def load_template() -> str:
    path = template_path()
    if path not in _TEMPLATE_CACHE:
        if not os.path.exists(path):
            raise FileNotFoundError(f"找不到报告模板：{path}")
        with open(path, "r", encoding="utf-8") as f:
            _TEMPLATE_CACHE[path] = f.read()
    return _TEMPLATE_CACHE[path]


def render_html(ctx: dict, html_path: str) -> str:
    p = _payload(ctx, html_path)
    m = p["meta"]
    if m["out_kind"] == "video":
        player = (f'<div class="player"><video src="./{m["play"]}" controls '
                  f'preload="metadata"></video></div>')
    else:
        player = (f'<div class="player"><audio src="./{m["play"]}" controls '
                  f'preload="metadata"></audio></div>')

    rationale = "".join(f'<div class="rl">· {_html.escape(r)}</div>' for r in p["rationale"])
    issues = "".join(
        f'<div class="issue"><b>{_html.escape(i["code"])}</b> {_html.escape(i["note"])}</div>'
        for i in p["issues"]) or '<div class="issue">未检出问题。</div>'
    done = sum(1 for d in p["dims"] if d["status"] == "done")

    subs = {
        "{{TITLE}}": _html.escape(f"清理报告 · {m['input_name']}"),
        "{{NAME}}": _html.escape(m["input_name"]),
        "{{INPUT}}": _html.escape(m["input"]),
        "{{PILLS}}": _pills(p),
        "{{PLAYER}}": player,
        "{{MODE}}": _html.escape(m["mode"]),
        "{{ELAPSED}}": str(m["elapsed"]),
        "{{VERDICT}}": _verdict(p),
        "{{CONTEXT}}": _context_html(p),
        "{{DONE}}": str(done),
        "{{TOTAL}}": str(len(p["dims"])),
        "{{DIMS}}": _dims_html(p),
        "{{ACTIONS}}": _actions_html(p),
        "{{NRA}}": str(len(p["rationale"])),
        "{{RATIONALE}}": rationale,
        "{{RISK}}": _risk_html(p),
        "{{ISSUES}}": issues,
        "{{SKILL_REPO}}": SKILL_REPO,
        "{{QR_DATA_URI}}": skill_qr_data_uri(),
        "{{QR_DISPLAY}}": "block" if skill_qr_data_uri() else "none",
        "{{DATA_JSON}}": json.dumps(p, ensure_ascii=False),
    }
    out = load_template()
    for k, v in subs.items():
        out = out.replace(k, v)
    return out


def write_html_report(path: str, ctx: dict) -> str:
    html = render_html(ctx, path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path
