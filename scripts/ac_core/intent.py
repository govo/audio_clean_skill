"""用户听感 → 处理意图。

为什么需要这一层
--------------
自动诊断只能给出"客观量"，但"哪里难听"往往只有听的人知道：
同一个 -3dB @280Hz，可能是"闷"，也可能是"暖"。用户一句"太闷了，鼓听不清"
比十条频谱曲线更有决定权。

设计
----
* 关键词规则 → 5 个宏观维度（低频/浑浊/存在感/空气/降噪）+ 若干硬开关。
* 维度用**乘数**而不是叠加，避免"自动计划已提 3dB + 用户又说闷 → 提 6dB"爆表。
* 程度副词（很/特别/一点/稍微）调节乘数强度。
* 识别不到的词进 unknowns，由调用方追问，不瞎猜。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class FeedbackIntent:
    text: str = ""
    matched: List[dict] = field(default_factory=list)
    low: float = 1.0        # 20-250Hz 处理强度乘数（>1 更狠）
    mud: float = 1.0        # 150-500Hz
    presence: float = 1.0   # 1k-5k
    air: float = 1.0        # 6k+
    low_boost: float = 0.0  # 低频加厚诉求的净 dB（>0 = 在 120Hz 附近正向补，抵消过度的低频削减）
    denoise: float = 0.0    # 降噪强度增量
    hum: float = 1.0        # 工频/嗡嗡声处理强度乘数（<1 表示"只要一点点"）
    hum_mentioned: bool = False
    loudness_db: float = 0.0
    stem_gain: Dict[str, float] = field(default_factory=dict)
    mute_head: bool = False
    mute_tail: bool = False
    force_mute_preroll: bool = False
    disable_mute_preroll: bool = False
    dereverb: bool = False
    dereverb_amount: float = 0.35   # 去混响强度 0–0.6；0.35 为默认，"一点点"约 0.18
    mono_bass: bool = False
    expander: float = 0.0    # 下扩展器诉求：>0 启用（收紧尾音/压底噪串音），<0 关闭
    master: float = 0.0      # 母带诉求：>0 启用（glue 混响/空间感），<0 关闭；≥2 中等空间
    pitch_correct: str = "off"   # 人声音高修正档位：off/gentle/medium/strong（仅用户明确要求）
    unknowns: List[str] = field(default_factory=list)
    # 报告面板的结构化调参（--tune）：不经关键词解析，直接落成 EQ 节点与开关
    extra_eq: List[dict] = field(default_factory=list)
    tune: dict = field(default_factory=dict)
    tone: str | None = None      # 段落动态均衡档位 auto/off/gentle/strong

    @property
    def empty(self) -> bool:
        return not self.matched and not self.unknowns

    def as_dict(self) -> dict:
        d = {
            "text": self.text,
            "matched": self.matched,
            "biases": {"low": round(self.low, 2), "mud": round(self.mud, 2),
                       "presence": round(self.presence, 2), "air": round(self.air, 2),
                       "denoise_delta": round(self.denoise, 2),
                       "hum_strength": round(self.hum, 2),
                       "loudness_delta_db": round(self.loudness_db, 2)},
            "stem_gain_db": {k: round(v, 2) for k, v in self.stem_gain.items()},
            "low_boost_db": round(self.low_boost, 2),
            "flags": {"mute_head": self.mute_head, "mute_tail": self.mute_tail,
                      "mute_preroll": self.force_mute_preroll,
                      "keep_preroll": self.disable_mute_preroll,
                      "dereverb": self.dereverb,
                      "dereverb_amount": round(self.dereverb_amount, 2),
                      "mono_bass": self.mono_bass,
                      "expander": round(self.expander, 2),
                      "master": round(self.master, 2),
                      "pitch_correct": self.pitch_correct},
            "unknowns": self.unknowns,
        }
        if self.tone:
            d["tone"] = self.tone
        if self.tune:
            d["tune"] = self.tune
        if self.extra_eq:
            d["extra_eq"] = self.extra_eq
        return d


# --------------------------------------------------------------------------
# 录制背景（RecordingContext）
# --------------------------------------------------------------------------
# 为什么需要它：听感反馈（--feedback）只说「哪里难听」，但「这素材是怎么来的」
# 决定了整条处理策略的基调 —— 同一个「闷」，内录和手机远距离直录要开完全不同的药。
# 所以处理前先问用户几句，把录制背景记下来，既指导决策、又写进报告留痕。


@dataclass
class RecordingContext:
    """用户提供的录制背景：内容类型 / 录音方式 / 设备条件 / 环境等。

    与 FeedbackIntent（听感）互补：feedback 说「问题在哪」，context 说「素材从哪来」。
    所有字段留空表示用户没提供，引擎一律按实测客观量兜底，绝不因缺信息而拒处理。
    """

    text: str = ""                    # 用户原始描述
    content_type: str = ""            # 内容类型：教学培训/乐队现场/独奏/排练/会议演讲/播客访谈/其它
    recording_method: str = ""        # 录音方式：现场拾音/内录+现场/纯内录/手机直录/未知
    gear: str = ""                    # 设备/条件：专业麦/手机(iPhone)/机内麦/录音笔/远距离单机位/近距离
    environment: str = ""             # 环境：室内/户外/有空调底噪/有回声/安静
    has_speech_intro: bool = False    # 开头有没有讲话/调试
    has_applause_tail: bool = False   # 结尾有没有掌声/讲话
    purpose: str = ""                 # 用途：发布/复盘/存档/教学
    known_noise: str = ""             # 已知噪声：空调/电流声/风噪/人群/无
    distance: str = ""                # 录音距离：近/中/远
    matched: List[dict] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.text.strip() and not self.matched

    def as_dict(self) -> dict:
        return {
            "text": self.text,
            "content_type": self.content_type,
            "recording_method": self.recording_method,
            "gear": self.gear,
            "environment": self.environment,
            "has_speech_intro": self.has_speech_intro,
            "has_applause_tail": self.has_applause_tail,
            "purpose": self.purpose,
            "known_noise": self.known_noise,
            "distance": self.distance,
            "matched": self.matched,
        }


# 内容类型：关键词 → 规范化标签（首个命中即返回）
_CONTENT_TYPES = [
    ("教学|培训|上课|课程|网课|录课|讲座|演示|示范|教程", "教学培训"),
    ("乐队|现场演出|live|演唱会|音乐节|舞台", "乐队现场"),
    ("排练|排练房|合练|jam", "排练"),
    ("独奏|solo|弹唱|翻唱|自弹自唱|演奏", "独奏/弹唱"),
    ("会议|开会|演讲|汇报|路演|答辩", "会议演讲"),
    ("播客|访谈|采访|对谈|聊天节目|电台", "播客访谈"),
    ("弹幕|游戏|游戏解说|解说|直播", "直播/解说"),
]

# 录音方式（顺序敏感：先精确匹配「混合」，再匹配单一方式）
_RECORDING_METHODS = [
    ("内录.{0,6}(加|带|混|合).{0,4}(现场|外录)|现场.{0,6}(加|带|混|合).{0,4}内录|内录.{0,4}现场|现场.{0,4}内录",
     "内录+现场混合"),
    ("分轨|多轨|调音台|混音台|多路|总线|bus|aux", "内录+现场混合"),
    ("手机|iPhone|安卓|ipad|平板|手机直出|手机收音", "手机直录"),
    ("内录|线路|line.?in|声卡|直接接|直插|插.{0,3}(调音台|声卡|line)", "纯内录"),
    ("现场|外录|环境声|机位|架.{0,3}(麦|话筒)|吊麦|现场.{0,4}(录|收|拾|拾音)", "现场拾音"),
]

# 设备/条件
_GEARS = [
    ("手机|iPhone|安卓|ipad|平板", "手机"),
    ("专业.{0,3}(麦|话筒)|电容麦|枪麦|枪式|领夹麦|小蜜蜂|无线麦|dpa|neumann|舒尔|rode|zoom|sony",
     "专业话筒"),
    ("录音笔|录音机|采访机|zoom h|h1n|h4n|h5|h6", "录音笔"),
    ("机内麦|内置麦|自带麦|机身麦|camera mic|机顶麦", "机内麦"),
    ("远距离|离得.{0,3}远|单机位|远机位|观众席|后排|老远", "远距离单机位"),
    ("近距离|离得.{0,3}近|近讲|贴.{0,3}(嘴|麦)|对着.{0,3}(麦|话筒)", "近距离"),
]

# 环境
_ENVIRONMENTS = [
    ("户外|室外|露天|广场|街上|马路边|风", "户外（有环境声）"),
    ("空调|风扇|换气|新风", "室内（有空调/风扇底噪）"),
    ("回声|回音|混响.{0,3}(重|大)|空.{0,3}(旷|荡)|大房间|礼堂|地下室|停车场", "室内（有回声/空旷）"),
    ("安静|安静.{0,3}(房间|环境)|录音棚|棚里|消音", "室内（安静）"),
    ("室内|房间|屋里|家里|办公室|教室|剧场|厅", "室内"),
]

# 用途
_PURPOSES = [
    ("发布|上线|投稿|上传|发.{0,2}(抖音|B站|b站|视频号|公众号|小红书)|公开", "发布"),
    ("复盘|回看|自己.{0,2}(看|听)|检查|纠错|对照", "复盘"),
    ("存档|留档|备份|记录|纪念|留.{0,3}(底|念)", "存档"),
    ("教学|给学生|给学员|课件|示范", "教学"),
]

# 已知噪声
_KNOWN_NOISES = [
    ("电流|嗡嗡|哼声|牛叫|变压器|工频|交流", "电流声/嗡嗡"),
    ("空调|风扇|换气", "空调/风扇"),
    ("风噪|风声|呼呼", "风噪"),
    ("人群|嘈杂|吵闹|说话声.{0,3}(杂|吵)|环境.{0,2}(吵|噪)", "人群/环境嘈杂"),
    ("没有|无|干净|安静", "无明显噪声"),
]

# 开头/结尾内容
_INTRO_PAT = re.compile(r"开头.{0,8}(说话|讲话|聊天|调试|试音|介绍|闲聊|寒暄)|开场.{0,4}(说话|介绍)|前.{0,3}(调试|试音)")
_TAIL_PAT = re.compile(r"结尾.{0,8}(掌声|说话|讲话|聊天|闲聊|欢呼)|末尾.{0,4}(掌声|说话)|最后.{0,4}(掌声|谢幕|说话)|谢幕")

# 录音距离
_DISTANCES = [
    ("远|离得.{0,3}远|观众席|后排|老远|单机位", "远"),
    ("近|离得.{0,3}近|近讲|贴.{0,3}(嘴|麦)|对着.{0,3}(麦|话筒)", "近"),
    ("适中|不远不近|两三米|几米|正常距离", "中"),
]


def parse_context(text: str) -> RecordingContext:
    """把用户对录制背景的口头描述解析成结构化字段。

    与 parse_feedback 平行：不设「没听懂就追问」的硬门槛，解析到什么算什么，
    解析不到就留空，引擎用实测兜底。用户原话永远原样存进 .text 留痕。
    """
    rc = RecordingContext(text=(text or "").strip())
    if not rc.text:
        return rc
    low = rc.text.lower()

    def _pick(pat_list, field_name):
        for pat, label in pat_list:
            if re.search(pat, low):
                setattr(rc, field_name, label)
                rc.matched.append({"field": field_name, "label": label, "term": pat})
                return

    _pick(_CONTENT_TYPES, "content_type")
    _pick(_RECORDING_METHODS, "recording_method")
    _pick(_GEARS, "gear")
    _pick(_ENVIRONMENTS, "environment")
    _pick(_PURPOSES, "purpose")
    _pick(_KNOWN_NOISES, "known_noise")
    _pick(_DISTANCES, "distance")

    if _INTRO_PAT.search(low):
        rc.has_speech_intro = True
        rc.matched.append({"field": "has_speech_intro", "label": "开头有讲话/调试", "term": "开头讲话"})
    if _TAIL_PAT.search(low):
        rc.has_applause_tail = True
        rc.matched.append({"field": "has_applause_tail", "label": "结尾有掌声/讲话", "term": "结尾掌声"})

    return rc


def context_prompt() -> str:
    """给 AI/交互式 CLI 用的「录制背景」访谈话术。"""
    return (
        "再补一两句「这段是怎么录的」（都可以跳过，说「不知道/随便」即可，引擎用实测兜底）：\n"
        "1. 这是什么内容？（教学培训 / 乐队现场 / 独奏弹唱 / 排练 / 会议演讲 / 播客访谈…）\n"
        "2. 怎么录的？（现场拾音 / 内录 / 内录+现场混合 / 手机直录）\n"
        "3. 用什么设备、离多远？（专业麦 / 手机 / 机内麦 / 录音笔；近距离 / 远距离单机位）\n"
        "4. 环境如何？（室内安静 / 有空调底噪 / 有回声 / 户外）\n"
        "5. 有没有要处理的结构？（开头有讲话调试、结尾有掌声）\n"
        "6. 用途？（发布 / 复盘 / 存档）\n"
        "用户原话原样传进 --context，引擎会据此调整策略并写进报告。"
    )


# (关键词, 维度, 数值, 人类可读的理由)
# 数值语义：维度用乘数；denoise/loudness 用增量；stem 用 dB
_RULES = [
    # ---- 频段平衡 ----
    (r"闷|发闷|糊|模糊|蒙|隔.{0,3}墙|像隔|不亮|暗|发暗|没有.{0,2}清晰|不透|清晰.{0,3}(化|一点|一些|点)",
     "presence", 1.45, "用户反馈“闷/糊” → 加强中高频存在感（并同步加深 300Hz 段衰减）"),
    (r"闷|发闷|糊|蒙", "mud", 1.35, "用户反馈“闷/糊” → 加强 150-500Hz 浑浊段衰减"),
    (r"太亮|过亮|刺|扎|尖|刮耳|齿音|嘶|sibilant|烦|累",
     "presence", 0.55, "用户反馈“刺/扎/齿音” → 压低 2-5kHz 与齿音频段"),
    (r"刺|扎|尖", "dynamic", 0.0, "用户反馈“刺” → 追加 2.5-5kHz 动态衰减（只压峰值不削整体）"),
    (r"轰|隆隆|低音.{0,3}(重|多|大|糊)|低频.{0,3}(重|多|糊|脏)|bass.{0,10}(boom|mud|heavy)",
     "low", 1.5, "用户反馈“轰/低频糊” → 加大 80-250Hz 衰减与高通"),
    (r"薄|单薄|没.{0,2}(低频|低音)|缺.{0,2}(低频|低音)|不够厚|低频.{0,3}(少|弱|不够|薄)",
     "low_boost", 1.5, "用户反馈“低频薄/不够厚” → 低频加厚（120Hz 附近正向补，抵消过度削减）"),
    (r"干|没有空气|发死|死板|不透亮|通透|空气感|亮一?点|高音.{0,2}(少|缺)|高频.{0,2}(少|缺)",
     "air", 1.8, "用户反馈“干/不够通透” → 提升 11kHz 以上空气感（底噪干净时才生效）"),
    (r"嗡嗡(声)?|工频|哼声|牛叫|变压器|电流声|滋啦|嗡鸣",
     "hum", 1.0, "用户提到“嗡嗡声/电流声” → 工频陷波（若实测无 50/60Hz 工频，改判低频隆隆并只做温和收束）"),
    (r"嘶声|沙沙|底噪|噪声|空调|环境.{0,2}吵",
     "denoise", 0.15, "用户反馈“底噪/嘶声” → 提高降噪强度"),

    # ---- 结构 / 内容 ----
    (r"(头尾|首尾|两头)|开头.{0,8}(结尾|末尾)|前后.{0,4}(说话|讲话|聊天|人声)",
     "flag_mute_both", 1.0, "用户要求处理头尾 → 开头与结尾的非演奏讲话段都静音（保留时长）"),
    (r"(结尾|末尾|收尾|最后).{0,8}(说话|讲话|聊天|谈话|人声|掌声|聊|吵)",
     "flag_mute_tail", 1.0, "用户要求去掉结尾讲话 → 结尾非演奏段静音（保留时长）"),
    (r"(前面|开头|开场|片头|起头|开始).{0,6}(说话|讲话|聊天|调试|人声|吵)",
     "flag_mute_head", 1.0, "用户要求去掉开头讲话 → 前置非演奏段静音（保留时长）"),
    (r"(去掉|去除|消除|静音|屏蔽|删掉|切掉|净化)[^，,。]{0,10}(说话|讲话|聊天|谈话|人声)",
     "flag_mute_both", 1.0, "用户要求去掉讲话 → 头尾的非演奏讲话段静音（保留时长）"),
    (r"前面.{0,4}(说话|聊天|闲聊|讲话)|说话声|聊天声|人声.{0,3}杂",
     "flag_mute_head", 1.0, "提到“前面说话” → 前置非演奏段静音（保留时长）"),
    (r"不要.{0,4}(静音|删除|裁掉)|保留.{0,4}(开头|前面)|开头.{0,3}(要|保留)",
     "flag_keep", 1.0, "用户要求保留开头 → 关闭前置段静音"),
    (r"回声|混响|反射音|反射声|房间声|空|山洞|空旷| reverber|echo|太湿|发飘",
     "flag_dereverb", 1.0, "用户反馈“混响重/空” → 启用去混响（尽力而为，Tier 2 效果更好）"),

    # ---- 分轨 / 声部 ----
    (r"人声[^，,。；;]{0,12}?(?:小|偏低|偏小|弱|听不清|不清楚|听不见|被盖|不明显"
     r"|音量[^，,。；;]{0,3}(?:小|低|弱))|主唱.{0,4}(?:小|听不清|不清楚|被盖)|唱.{0,3}听不清|vocal",
     "stem:vocals", 1.8, "用户反馈“人声偏小/听不清” → 人声分轨提升 + 中频让位（不改整体交付响度）"),
    (r"鼓.{0,4}(小|弱|不实|听不清|没力|不清楚)|kick|snare|鼓点.{0,3}不清",
     "stem:drums", 1.5, "用户反馈“鼓弱/不实” → 鼓分轨提升并收紧低频"),
    (r"贝斯|bass.{0,6}(小|听不清|糊|不清楚)|低音.{0,3}(听不清|不清楚)",
     "stem:bass", 1.5, "用户反馈“贝斯听不清” → 贝斯分轨提升并补定义感"),
    (r"吉他.{0,4}(小|听不清|糊|刺)|guitar", "stem:guitar", 1.5, "用户反馈提到吉他 → 吉他分轨按目标调整"),
    (r"钢琴|键盘|piano|keys|合成器", "stem:piano", 1.5, "用户反馈提到键盘/钢琴 → 键盘分轨按目标调整"),
    (r"分不开|混在一起|层次|分离|听不出|分不清|糊成一团|拆",
     "stem:__separate__", 1.0, "用户反馈“分不开/没层次” → 强制启用 6 分轨后逐轨处理再重混"),

    # ---- 电平 ----
    (r"太响|声音太大|爆|破音|削顶|clip|失真",
     "loudness", -3.0, "用户反馈“太响/破音” → 降低交付响度并加强峰值限制"),
    (r"太小声|声音小|音量.{0,3}(调)?(小|低)|听不见|响一?点|大声|大点声|音量.{0,2}(调)?(大|高)",
     "loudness", 3.0, "用户反馈“太小” → 提高交付响度"),

    # ---- 低频空间 ----
    (r"低音.{0,3}(散|飘|没方向)|低频.{0,3}(散|飘)", "flag_mono_bass", 1.0,
     "用户反馈“低频散” → 120Hz 以下做单声道化，收紧低频"),

    # ---- 下扩展器（收紧尾音 / 压低底噪串音）----
    (r"尾音.{0,3}(拖|长|糊|脏)|拖尾|残响.{0,2}拖|间隙.{0,3}(杂|吵|糊)|串音|漏音|窜音",
     "expander", 1.0, "用户反馈“尾音拖/间隙有杂音/串音” → 启用下扩展器，压低停顿处的串音与残响"),
    (r"停(下来|的时候).{0,6}(干净|静)|安静段.{0,3}(要|更).{0,3}(干净|静)|空隙.{0,2}(要|想)干净",
     "expander", 1.0, "用户要求停顿处更干净 → 启用下扩展器，让安静段真正沉下去"),

    # ---- 母带（mastering）+ 混音空间：听感诉求落点 ----
    (r"母带|master|干.{0,2}(声|吧|巴巴)|太干|没.{0,2}空间|空间感.{0,2}(差|不够)|散.{0,3}(不拢|开)|各说各话|不够整|太(空|散)",
     "master", 1.0, "用户反馈“干/散/没空间感/要母带” → 启用母带（压缩+响度+真峰值）与混音空间（极轻混响 + 立体声宽度）"),
    (r"要.{0,3}(空间|氛围|包围|录音棚|棚感|粘|黏|拢)",
     "master", 1.0, "用户要空间感/包围感 → 混音空间用极轻混响把整首歌拢起来（母带本身不加混响）"),

    # ---- 人声音高修正（只有用户明确要求才触发，默认不做）----
    (r"跑调|走音|跑音|音不准|音准|唱.{0,3}不准|调.{0,2}(不准|不对)|不在调上|对不上调|"
     r"音高.{0,4}(不准|修正|校正|调整|修|偏|跑)|修音(?!量|质|响|箱)|"
     r"修.{0,2}(音准|音高|跑调|走音)|"
     r"auto.?tune|pitch.?correct|off.?key|out.?of.?tune",
     "pitch_correct", 1.0,
     "用户明确要求修正音高/跑调 → 仅对 vocals 人声轨做音高修正（WORLD 声码器，只改基频、保留音色）"),
]

# 程度副词 → 强度缩放
_INTENSIFIERS = [
    (r"非常|特别|超级|太|极|很|严重|实在|完全", 1.35),
    (r"有点|稍微|略|有一点点|一点|些许|轻微", 0.6),
]

# 用户明确表示"不表态"，此时不该追问
_NO_OPINION = r"看着办|你决定|你看着|随意|随便|自己判断|你说了算|都行|不用问|没意见|听你的"

_DIMS = ("low", "mud", "presence", "air")


def _scale(term_text: str) -> float:
    s = 1.0
    for pat, k in _INTENSIFIERS:
        if re.search(pat, term_text):
            s = k
            break
    return s


_VOCAL_CLAUSE = re.compile(r"人声|主唱|歌声|演唱|唱|和声|vocal")
_CLAUSE_SEP = "，,。；;\n"


def _clause_at(text: str, pos: int) -> str:
    """取 pos 所在的分句（按中英文标点切），用于判断这个词说的是"谁"。"""
    left = max(text.rfind(ch, 0, pos) for ch in _CLAUSE_SEP)
    rights = [i for i in (text.find(ch, pos) for ch in _CLAUSE_SEP) if i != -1]
    right = min(rights) if rights else len(text)
    return text[left + 1:right]


def parse_feedback(text: str) -> FeedbackIntent:
    it = FeedbackIntent(text=text or "")
    if not text or not text.strip():
        return it
    low = text.lower()

    if re.search(_NO_OPINION, low):
        it.declined = True
        return it

    hit_any = False
    boost: Dict[str, float] = {}
    cut: Dict[str, float] = {}

    for pat, dim, val, note in _RULES:
        m = re.search(pat, low, flags=re.IGNORECASE)
        if not m:
            continue
        # 「人声开头音量太小」说的是声部平衡，不是整体交付响度：
        # 这句里的 音量小 不能把整首歌的目标响度一起抬高（交给 vocals 规则处理）。
        if dim == "loudness" and _VOCAL_CLAUSE.search(_clause_at(low, m.start())):
            continue
        hit_any = True
        scale = _scale(text)
        term = m.group(0)
        it.matched.append({"term": term, "target": dim, "note": note})

        if dim in _DIMS:
            eff = 1.0 + (val - 1.0) * scale
            if eff >= 1.0:
                boost[dim] = boost.get(dim, 1.0) * eff
            else:
                cut[dim] = cut.get(dim, 1.0) * eff
        elif dim == "low_boost":
            # 低频加厚：净 dB，程度副词缩放（"有点薄"≈+1，"很薄"≈+2）
            it.low_boost = round(it.low_boost + val * scale, 2)
        elif dim == "hum":
            # "一点点/稍微" → 0.42（只削最突出的一两个谐波、深度收敛）
            # 默认 1.0；"很明显的嗡嗡声" → 1.3
            k = 0.42 if scale <= 0.6 else (1.0 if scale <= 1.0 else 1.3)
            it.hum_mentioned = True
            it.hum = round(it.hum * k, 3)
        elif dim == "denoise":
            it.denoise += val * scale
        elif dim == "loudness":
            it.loudness_db += val * scale
        elif dim == "dynamic":
            it.matched.append({"term": term, "target": "dynamic_flag", "note": "启用动态 de-harsh"})
        elif dim == "flag_mute_both":
            it.mute_head = True
            it.mute_tail = True
            it.force_mute_preroll = True
        elif dim == "flag_mute_head":
            it.mute_head = True
            it.force_mute_preroll = True
        elif dim == "flag_mute_tail":
            it.mute_tail = True
        elif dim == "flag_keep":
            it.disable_mute_preroll = True
        elif dim == "flag_dereverb":
            it.dereverb = True
        elif dim == "flag_mono_bass":
            it.mono_bass = True
        elif dim == "expander":
            it.expander = round(max(it.expander, val * scale), 2)
        elif dim == "master":
            it.master = round(max(it.master, val * scale), 2)
        elif dim == "pitch_correct":
            it.pitch_correct = ("strong" if scale >= 1.2 else
                                ("gentle" if scale <= 0.7 else "medium"))
        elif dim.startswith("stem:"):
            name = dim.split(":", 1)[1]
            if name == "__separate__":
                it.matched.append({"term": term, "target": "force_stems", "note": "强制分轨"})
            else:
                # 直接换算成重混电平 dB（2dB 左右的移动是"听得出来但不突兀"的量级）
                it.stem_gain[name] = it.stem_gain.get(name, 0.0) + val * scale

    # 同一维度上"要更亮"与"太刺"同时出现时，不能相乘抵消：
    # 整体按"更清楚"走，反向诉求交给动态 EQ（只压峰值、不动整体音色）。
    for dim in _DIMS:
        if dim in boost and dim in cut:
            setattr(it, dim, round(boost[dim], 3))
            it.matched.append({
                "term": f"{dim}: 提升与压低并存", "target": "conflict",
                "note": f"{dim} 上同时出现「要更清楚」与「太刺/太厚」，整体取提升，反向交给动态处理",
            })
        elif dim in boost:
            setattr(it, dim, round(boost[dim], 3))
        elif dim in cut:
            setattr(it, dim, round(cut[dim], 3))

    if not hit_any:
        it.unknowns = [t for t in re.split(r"[，,。;；\s]+", text) if len(t) >= 2][:5]
    return it


def feedback_prompt() -> str:
    """给 AI/交互式 CLI 用的「听感访谈」话术。"""
    return (
        "不用懂音频术语，用大白话回答 3 句就行（不知道就说“你看着办”，我不会追问）：\n"
        "1. 最难受的是哪种感觉？（闷/糊、轰隆隆、刺耳、嘶声、底噪、人声听不清、鼓不实…）\n"
        "2. 有没有一定要去掉的内容？（开场说话、调试声、某段闲聊）\n"
        "3. 拿来干什么？（发网上 / 自己复盘 / 存档；决定音量做到多大）\n"
        "把用户原话原样传进 --feedback，引擎会翻译成处理动作。"
    )


# --------------------------------------------------------------------------
# 报告面板的结构化调参（--tune）
# --------------------------------------------------------------------------
# 为什么需要它：报告里用户拖动的是「再收 2dB」「嗡嗡关掉」这类**精确量**，
# 而自然语言通道只能表达方向（"再收一点"→乘数 1.3，收多少看原节点多大）。
# 二传手越多，误差越大。所以报告同时给两条通道：
#   --feedback  给人/AI 读的意图（近似）
#   --tune      给引擎读的结构（精确，零损失）
# 报告里明确写「以 --tune 为准」。

HUM_POLICY = {
    "off": 0.0,      # 完全不做嗡嗡声/低频隆起处理
    "soft": 0.42,    # 只要一点点
    "auto": 1.0,     # 按实测该多深就多深
    "strong": 1.3,   # 更彻底
}


def apply_tune(it: FeedbackIntent, tune: dict) -> FeedbackIntent:
    """把结构化调参合并进已有意图（可叠加在 --feedback 之上，结构化优先）。"""
    if not tune:
        return it
    it.tune = {**getattr(it, "tune", {}), **dict(tune)}
    note = str(tune.get("note") or "报告面板调参")
    it.matched.append({"term": note, "target": "tune", "note": note})

    for spec in tune.get("eq") or []:
        if not isinstance(spec, dict):
            continue
        it.extra_eq.append({
            "kind": str(spec.get("kind", "peaking")),
            "freq_hz": float(spec.get("freq_hz", spec.get("freq", 1000.0))),
            "gain_db": float(spec.get("gain_db", spec.get("gain", 0.0))),
            "q": float(spec.get("q", 0.707)),
        })

    if tune.get("denoise_delta") is not None:
        it.denoise = float(tune["denoise_delta"])
    if tune.get("lufs_delta") is not None:
        it.loudness_db = float(tune["lufs_delta"])

    policy = tune.get("hum")
    if policy is not None:
        it.hum = HUM_POLICY.get(str(policy), 1.0)
        # "auto" 等于没提过 → 不触发"低频隆起"补偿，行为与默认一致
        it.hum_mentioned = str(policy) in ("off", "soft", "strong")

    for name, g in (tune.get("stem_gain_db") or {}).items():
        it.stem_gain[str(name)] = float(g)
    if tune.get("force_stems"):
        it.matched.append({"term": "再分轨", "target": "force_stems",
                           "note": "报告面板要求再分轨一次"})

    mute = str(tune.get("mute") or "keep")
    if mute in ("head", "both"):
        it.mute_head = True
        it.force_mute_preroll = True
    if mute in ("tail", "both"):
        it.mute_tail = True
        if mute == "both":
            it.force_mute_preroll = True
    if mute == "none":
        it.disable_mute_preroll = True

    if tune.get("dynamic_tone"):
        it.tone = str(tune["dynamic_tone"])
    if tune.get("dereverb"):
        it.dereverb = True
        amt = tune.get("dereverb_amount")
        if amt is not None:
            it.dereverb_amount = min(max(float(amt), 0.05), 0.60)
    if tune.get("mono_bass"):
        it.mono_bass = True
    if tune.get("pitch_correct") is not None:
        v = str(tune["pitch_correct"]).strip().lower()
        it.pitch_correct = v if v in ("off", "gentle", "medium", "strong") else (
            "off" if v in ("false", "0", "no") else "medium")
    return it


def intent_from_tune(tune: dict) -> FeedbackIntent:
    return apply_tune(FeedbackIntent(), tune)


def load_tune(arg: str) -> dict:
    """--tune 支持内联 JSON 与 @文件 两种写法。"""
    if not arg:
        return {}
    raw = arg
    if arg.startswith("@"):
        with open(arg[1:], "r", encoding="utf-8") as f:
            raw = f.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"--tune 不是合法 JSON：{e}")
    if not isinstance(data, dict):
        raise ValueError("--tune 需要一个 JSON 对象")
    return data
