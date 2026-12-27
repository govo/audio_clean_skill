"""声明式声部分配：把「用户说哪段录音是哪个声部」变成可执行清单。

为什么需要这一层
----------------
分支 C 原有的 --map 隐含前提：每个输入都是**完整混音**，要先分轨再挑某个声部。
但乐队常常已经手上有分轨录音（单独录的鼓、单独录的贝斯、单独录的人声），
这时不该再花钱分轨，更不该让 AI 去猜「哪段是鼓」。

本模块让用户可以**直接声明**：
    drum_take1.wav = 鼓
    drum_take2.wav = 鼓 30%      # 同一声部可多段分布
    bass.wav = 贝斯
    vocal.m4a = 主唱
    底稿 = 现场混音.wav           # 可选：未声明的声部从这条完整混音补

设计约束
--------
* 不猜声部。声明不出来就明确列出来问，绝不把「看着像鼓」当成用户确认。
* 大白话与 JSON 两种输入共用同一份结构化清单，确认表是动手前的必经环节。
* 所有错误都给「怎么改」的人话提示，不抛原始正则或堆栈给小白。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

STEMS = ("drums", "bass", "vocals", "guitar", "piano", "other")

# 按「最长别名优先」匹配，避免「电吉他」被「吉他」之外的词抢走
STEM_ALIASES: Dict[str, Tuple[str, ...]] = {
    "drums": ("架子鼓", "鼓组", "打鼓", "底鼓", "军鼓", "鼓", "drums", "drum", "kit", "kick", "snare"),
    "bass": ("贝斯", "低音吉他", "电贝斯", "低音提琴", "bass", "贝司"),
    "vocals": ("主唱", "人声", "和声", "唱歌", "演唱", "歌手", "vocals", "vocal", "voice", "singing"),
    "guitar": ("电吉他", "木吉他", "吉他", "扫弦", "guitars", "guitar"),
    "piano": ("合成器", "电子琴", "键盘", "钢琴", "piano", "keys", "keyboard", "synth"),
    "other": ("其他", "其它", "环境", "氛围", "杂项", "others", "other", "misc"),
}

STEM_LABELS = {
    "drums": "鼓", "bass": "贝斯", "vocals": "人声",
    "guitar": "吉他", "piano": "键盘/钢琴", "other": "其他",
}

# 参考底稿的说法
_REF_PAT = re.compile(r"底稿|参考混音|完整混音|原始混音|补(齐|全|足)|reference|fallback", re.I)
# 明确「不混入，只挑一条」的说法
_BEST_PAT = re.compile(r"择[优选]|挑一条|只取一条|选最好|best", re.I)
# 行内可当作文件名的 token（含扩展名，或路径）
_FILE_PAT = re.compile(
    r"(?:[A-Za-z]:[\\/])?"
    r"[^\s，,。；;=→\[\]()（）《》\"'`+]+?"
    r"\.(?:wav|flac|mp3|m4a|aac|ogg|opus|aif|aiff|mp4|mov|mkv|m4v|avi|webm|ts)\b",
    re.I,
)
_WEIGHT_PAT = re.compile(r"(\d+(?:\.\d+)?)\s*%|权重\s*(\d+(?:\.\d+)?)|[:：]\s*(\d+(?:\.\d+)?)")

_IGNORE_LINE = re.compile(r"^(?:#|//|[-*·]\s*$)")


@dataclass
class SourceRef:
    path: str
    weight: float = 1.0


@dataclass
class StemAssignment:
    stem: str
    sources: List[SourceRef] = field(default_factory=list)
    mode: str = "mix"          # mix（按权重叠加）| best（挑最响/最干净的一条）
    gain_db: float = 0.0

    def as_dict(self) -> dict:
        return {
            "stem": self.stem,
            "label": STEM_LABELS[self.stem],
            "mode": self.mode,
            "gain_db": round(self.gain_db, 2),
            "sources": [{"path": s.path, "weight": round(s.weight, 4)} for s in self.sources],
        }


@dataclass
class AssignmentManifest:
    stems: Dict[str, StemAssignment] = field(default_factory=dict)
    reference: Optional[str] = None
    fill_missing: str = "silence"      # silence | from_reference
    files: List[str] = field(default_factory=list)
    raw_text: str = ""
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors and bool(self.stems)

    @property
    def assigned_files(self) -> set[str]:
        out = set()
        for a in self.stems.values():
            for s in a.sources:
                out.add(os.path.abspath(s.path))
        if self.reference:
            out.add(os.path.abspath(self.reference))
        return out

    @property
    def unassigned_files(self) -> List[str]:
        return [f for f in self.files
                if os.path.abspath(f) not in self.assigned_files]

    @property
    def missing_stems(self) -> List[str]:
        return [s for s in STEMS if s not in self.stems]

    def as_dict(self) -> dict:
        return {
            "stems": {k: v.as_dict() for k, v in self.stems.items()},
            "reference": self.reference,
            "fill_missing": self.fill_missing,
            "files": self.files,
            "raw_text": self.raw_text,
            "warnings": self.warnings,
            "errors": self.errors,
        }


# --------------------------------------------------------------------------
# 声部别名与文件匹配
# --------------------------------------------------------------------------

_ALIAS_FLAT: List[Tuple[str, str]] = sorted(
    [(alias, stem) for stem, aliases in STEM_ALIASES.items() for alias in aliases],
    key=lambda t: len(t[0]), reverse=True,
)


def find_stem(token: str) -> Optional[str]:
    """在一段文字里找第一个出现的声部别名 → 规范声部名（找不到返回 None）。"""
    low = token.lower()
    for alias, stem in _ALIAS_FLAT:
        if alias in low:
            return stem
    return None


_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_ORDINAL_PAT = re.compile(r"第\s*(\d+|[一二两三四五六七八九十])\s*(?:段|个|条|轨|号)?")


def _ordinal(token: str) -> Optional[int]:
    m = _ORDINAL_PAT.fullmatch(token.strip())
    if not m:
        return None
    raw = m.group(1)
    return int(raw) if raw.isdigit() else _CN_DIGITS.get(raw)


def resolve_file(token: str, files: Iterable[str]) -> Optional[str]:
    """把用户写法（全路径 / 文件名 / 序号 / 模糊名）对到真实文件。"""
    token = token.strip().strip("`'\"“”《》（）()[]【】")
    if not token:
        return None
    file_list = [os.path.abspath(f) for f in files]
    cand = os.path.abspath(os.path.expanduser(token)) if ("/" in token or "\\" in token) else token

    if os.path.isfile(cand):
        return os.path.abspath(cand)
    # 文件名精确匹配（忽略大小写）
    t_low = token.lower()
    for f in file_list:
        if os.path.basename(f).lower() == t_low:
            return f
    t_base = os.path.basename(t_low)
    for f in file_list:
        if os.path.basename(f).lower() == t_base:
            return f
    # 去扩展名匹配
    t_stem = os.path.splitext(t_low)[0]
    for f in file_list:
        if os.path.splitext(os.path.basename(f))[0].lower() == t_stem:
            return f
    # 序号写法：1 / 2 / 第1段 / 第二段
    idx = _ordinal(token)
    if idx is None and token.isdigit():
        idx = int(token)
    if idx is not None:
        idx -= 1
        if 0 <= idx < len(file_list):
            return file_list[idx]
    # 唯一子串匹配
    hits = [f for f in file_list if t_stem and t_stem in os.path.basename(f).lower()]
    if len(hits) == 1:
        return hits[0]
    return None


def _parse_weight(segment: str) -> float:
    m = _WEIGHT_PAT.search(segment)
    if not m:
        return 1.0
    val = next((float(g) for g in m.groups() if g is not None), 1.0)
    return val / 100.0 if val > 1.0 else val


def _normalize_weights(sources: List[SourceRef]) -> None:
    total = sum(max(s.weight, 0.0) for s in sources)
    if total <= 0:
        for s in sources:
            s.weight = 1.0 / len(sources)
    else:
        for s in sources:
            s.weight = max(s.weight, 0.0) / total


def _add_source(manifest: AssignmentManifest, stem: str, path: str,
                weight: float, mode: str = "mix") -> None:
    a = manifest.stems.setdefault(stem, StemAssignment(stem=stem))
    if mode == "best":
        a.mode = "best"
    # 同一文件在同一声部重复声明 → 合并权重，不重复叠加
    for s in a.sources:
        if s.path == path:
            s.weight += weight
            return
    a.sources.append(SourceRef(path=path, weight=weight))


def _finalize_weights(m: AssignmentManifest) -> None:
    for a in m.stems.values():
        _normalize_weights(a.sources)


def _split_sources(segment: str) -> List[str]:
    """把 'a.wav 70% + b.wav 30%' 拆成 ['a.wav 70%', 'b.wav 30%']。"""
    return [p.strip() for p in re.split(r"[+＋、]|和|与|以及", segment) if p.strip()]


def _line_tokens(line: str) -> List[str]:
    """提取一句里所有像文件名或序号的 token。"""
    found = _FILE_PAT.findall(line)
    if found:
        return found
    return re.findall(r"第\s*(?:\d+|[一二两三四五六七八九十])\s*(?:段|个|条|轨|号)?|(?<!\w)\d+(?!\w)", line)


def _extract_sources(text: str) -> List[Tuple[str, float]]:
    """提取 (文件/序号 token, 紧随其后的权重) 列表。"""
    matches = list(_FILE_PAT.finditer(text))
    if matches:
        out = []
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
            out.append((m.group(0), _parse_weight(text[m.end():end])))
        return out
    toks = re.findall(r"第\s*(?:\d+|[一二两三四五六七八九十])\s*(?:段|个|条|轨|号)?", text)
    return [(t, _parse_weight(text[text.find(t) + len(t):])) for t in toks]


def _strip_tokens(text: str, tokens: List[str]) -> str:
    """从句子里抹掉文件名/序号，避免文件名里的词（如 bass_track）抢走声部判定。"""
    out = text
    for t in tokens:
        out = out.replace(t, " ")
    return out


def _parse_clause(clause: str, files: List[str], manifest: AssignmentManifest,
                  raw_line: str) -> None:
    raw = clause.strip().lstrip("-*·").strip()
    if not raw or _IGNORE_LINE.match(raw):
        return
    # 去掉行首「1.」「①」等编号，避免被当成文件序号
    cleaned = re.sub(r"^\s*(?:\d+[.、)]|[①②③④⑤⑥⑦⑧⑨⑩])\s*", "", raw)

    left_tokens = _line_tokens(cleaned)
    # 有明确分隔符时，优先从左侧取声部（「鼓 = a.wav」），右侧取文件
    m = re.search(r"(?:=>|→|➜|[=＝:：])", cleaned)
    if m:
        left, right = cleaned[:m.start()], cleaned[m.end():]
        pairs = _extract_sources(right)
        if not pairs:
            pairs = _extract_sources(left)
        tokens = [t for t, _ in pairs]
        stem = find_stem(_strip_tokens(_strip_tokens(left, left_tokens), tokens))
        if stem is None:
            stem = find_stem(_strip_tokens(right, tokens))
        search_text = left + " " + right
    else:
        pairs = _extract_sources(cleaned)
        tokens = [t for t, _ in pairs]
        stem = find_stem(_strip_tokens(cleaned, tokens))
        search_text = cleaned

    if _REF_PAT.search(search_text):
        if tokens:
            p = resolve_file(tokens[0], files)
            if p:
                manifest.reference = p
                manifest.fill_missing = "from_reference"
                return
        manifest.warnings.append("提到了「底稿/补齐」，但没有写出底稿文件名。")
        return

    if stem is None:
        if tokens:
            manifest.warnings.append(
                f"没看懂这句用的是哪个声部：「{raw[:60]}」。"
                "请写明声部，例如「鼓 = 文件名.wav」或「文件名.wav 是鼓」。")
        return

    if not tokens:
        manifest.warnings.append(
            f"认出了声部「{STEM_LABELS[stem]}」，但没找到对应文件：「{raw[:60]}」。"
            "请写出文件名，或把文件拖进对话。")
        return

    mode = "best" if _BEST_PAT.search(cleaned) else "mix"
    resolved = [(resolve_file(t, files), w) for t, w in pairs]
    unknown = [t for t, (path, _w) in zip(tokens, resolved) if path is None]
    if unknown:
        manifest.errors.append(
            f"找不到文件 {'、'.join(unknown)}（在「{raw[:60]}」里）。"
            f"现有文件：{', '.join(os.path.basename(f) for f in files) or '（未提供）'}")
        return
    for path, w in resolved:
        if path:
            _add_source(manifest, stem, path, w, mode=mode)


def _parse_line(line: str, files: List[str], manifest: AssignmentManifest) -> None:
    # 逗号/分号拆子句：「第一段是鼓，第二段是贝斯」→ 两条独立声明
    for part in re.split(r"[，,。；;]", line):
        _parse_clause(part, files, manifest, line)


def parse_declaration(text: str, files: Iterable[str]) -> AssignmentManifest:
    """解析用户的自然语言声明，产出结构化清单（不执行任何音频处理）。"""
    file_list = [os.path.abspath(f) for f in files]
    m = AssignmentManifest(files=file_list, raw_text=text or "")
    if not text or not text.strip():
        m.errors.append("还没有任何声部声明。请至少说明一段录音用于哪个声部，例如「鼓 = 鼓录音.wav」。")
        return m
    for line in str(text).splitlines():
        _parse_line(line, file_list, m)
    _finalize_weights(m)
    m.warnings += _cross_check(m)
    return m


def _cross_check(m: AssignmentManifest) -> List[str]:
    """跨行检查：同一文件是否分给多个声部、是否给了完整混音却没声明底稿。"""
    warns: List[str] = []
    owner: Dict[str, List[str]] = {}
    for stem, a in m.stems.items():
        for s in a.sources:
            owner.setdefault(s.path, []).append(stem)
    for path, stems in owner.items():
        if len(stems) > 1:
            warns.append(
                f"「{os.path.basename(path)}」被同时分给 {'、'.join(STEM_LABELS[s] for s in stems)}，"
                "同一段录音一般只属于一个声部；如果确实要复用请确认。")
    if m.reference and m.reference in owner:
        warns.append(
            f"「{os.path.basename(m.reference)}」既被当作底稿又被当作某个声部，"
            "底稿通常应是完整混音，请确认不会重复叠加。")
    return warns


def load_manifest(path_or_obj, files: Optional[Iterable[str]] = None) -> AssignmentManifest:
    """读 JSON 清单，支持结构化字段与扁平 {'drums': 'a.wav'} 两种写法。"""
    if isinstance(path_or_obj, dict):
        data = path_or_obj
        raw = ""
    else:
        with open(path_or_obj, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"清单不是合法 JSON：{e}；也可以直接把大白话声明传给 parse 命令")

    file_list = [os.path.abspath(f) for f in (files or data.get("files") or [])]
    m = AssignmentManifest(files=file_list, raw_text=data.get("raw_text") or raw)

    ref = data.get("reference")
    if ref:
        p = resolve_file(ref, file_list) or ref
        m.reference = os.path.abspath(p)
        if not os.path.isfile(m.reference):
            m.errors.append(f"底稿文件不存在：{ref}")
    m.fill_missing = data.get("fill_missing", "from_reference" if m.reference else "silence")

    stems_obj = data.get("stems")
    if stems_obj is None:
        stems_obj = {k: v for k, v in data.items()
                     if k in STEMS or (isinstance(k, str) and find_stem(k) == k)}
    if not isinstance(stems_obj, dict):
        raise ValueError("清单里的 stems 需要是一个对象")

    for key, val in stems_obj.items():
        stem = key if key in STEMS else find_stem(str(key))
        if stem is None:
            m.errors.append(f"不认识的声部「{key}」，可用：{', '.join(STEM_LABELS[s] for s in STEMS)}")
            continue
        if isinstance(val, str):
            val = {"sources": [val]}
        elif isinstance(val, list):
            val = {"sources": val}
        if not isinstance(val, dict):
            m.errors.append(f"声部「{STEM_LABELS[stem]}」的写法不对，应写文件名或列表")
            continue
        mode = "best" if val.get("mode") == "best" else "mix"
        gain = float(val.get("gain_db", 0.0))
        srcs = val.get("sources") or []
        if isinstance(srcs, (str, dict)):
            srcs = [srcs]
        for item in srcs:
            if isinstance(item, str):
                segs = _split_sources(item)
            elif isinstance(item, dict):
                segs = [str(item.get("path") or item.get("file") or "")]
            else:
                segs = []
            for seg in segs:
                tok = seg.strip()
                p = resolve_file(tok, file_list)
                if not p:
                    m.errors.append(f"声部「{STEM_LABELS[stem]}」找不到文件：{tok}")
                    continue
                w = float(item.get("weight", 1.0)) if isinstance(item, dict) else _parse_weight(seg)
                _add_source(m, stem, p, w, mode=mode)
        if stem in m.stems:
            m.stems[stem].gain_db = gain
            m.stems[stem].mode = mode

    _finalize_weights(m)
    m.warnings += _cross_check(m)
    return m


def render_confirmation(m: AssignmentManifest) -> str:
    """给小白看的确认表：动手前必展示，让用户一眼核对有没有配错。"""
    lines = ["声部声明确认表（请核对，配错请直接说「把 X 改成 Y」）：", ""]
    if not m.stems:
        lines.append("  （还没有任何声部声明）")
    else:
        lines.append(f"  {'声部':<14}{'音频文件':<38}{'分布'}")
        lines.append("  " + "─" * 66)
        for stem in STEMS:
            a = m.stems.get(stem)
            if not a:
                continue
            label = f"{STEM_LABELS[stem]} ({stem})"
            for idx, s in enumerate(a.sources):
                show_label = label if idx == 0 else " " * len(label)
                pct = f"{s.weight * 100:.0f}%"
                if a.mode == "best":
                    pct += " · 择优"
                lines.append(f"  {show_label:<14}{os.path.basename(s.path):<38}{pct}")
    lines.append("")
    if m.missing_stems:
        missing = "、".join(STEM_LABELS[s] for s in m.missing_stems)
        if m.fill_missing == "from_reference" and m.reference:
            lines.append(f"未声明的声部：{missing} → 将从底稿「{os.path.basename(m.reference)}」自动补齐")
        else:
            lines.append(f"未声明的声部：{missing} → 成品里留空（不影响已声明声部）")
    if m.reference:
        lines.append(f"参考底稿：{os.path.basename(m.reference)}")
    if m.unassigned_files:
        lines.append("未分配文件：" + "、".join(os.path.basename(f) for f in m.unassigned_files))
    if m.warnings:
        lines.append("")
        lines.append("需要留意：")
        lines += [f"  · {w}" for w in m.warnings]
    if m.errors:
        lines.append("")
        lines.append("请先修正：")
        lines += [f"  ✗ {e}" for e in m.errors]
    return "\n".join(lines)


def template_text(files: Iterable[str]) -> str:
    """根据现有文件生成一份填空模板，小白只需在每行填声部。"""
    file_list = list(files)
    lines = [
        "把下面每行「???」换成声部名，直接发给我就行：",
        "声部可选：鼓 / 贝斯 / 人声 / 吉他 / 键盘(钢琴) / 其他",
        "同一声部有多段录音时，可以写百分比，例如：鼓 = 鼓麦A.wav 70% + 鼓麦B.wav 30%",
        "",
    ]
    for i, f in enumerate(file_list, 1):
        name = os.path.basename(f) if os.path.isabs(f) else f
        lines.append(f"{i}. {name} = ???")
    lines += [
        "",
        "如果还有一条完整的现场混音，想用它补齐没单独录的声部，再加一行：",
        "底稿 = 完整混音文件名.wav",
        "",
        "不想填也行，直接说「你按文件名帮我认一下」，我会先列出猜测让你确认。",
    ]
    return "\n".join(lines)


def help_text() -> str:
    return (
        "怎么声明「哪段录音归哪个声部」：\n"
        "  鼓 = 鼓录音.wav\n"
        "  贝斯 = bass_track.m4a\n"
        "  人声 = 主唱.wav\n"
        "  鼓 = 底鼓麦.wav 60% +  overhead.wav 40%     # 同一声部多段按比例分布\n"
        "  鼓 = 底鼓麦.wav + overhead.wav 择优选一条     # 或只挑最好的一条\n"
        "  底稿 = 现场混音.wav                          # 可选：未声明声部从这条完整混音补齐\n"
        "\n"
        "也可以直接说大白话：「第一段是鼓，第二段是贝斯，第三段是主唱」\n"
        "声部可选：鼓 / 贝斯 / 人声 / 吉他 / 键盘(钢琴) / 其他\n"
        "别名：鼓/架子鼓/打鼓 · 贝斯/低音 · 人声/主唱/唱歌 · 吉他 · 键盘/钢琴/合成器 · 其他\n"
    )
