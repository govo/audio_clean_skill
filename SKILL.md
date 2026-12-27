---
name: band-live-audio-cleaner
description: 五条主线：①「音频清理」——清理乐队现场录音/录像的环境嗡声、低频轰鸣、频段失衡与头尾非演奏杂音（说话、调试、走动），接受音频或视频的单文件或目录，输出与原素材严格等长的音频或视频（画面原样复制），长度不变以便回贴原时间轴；需要时先做 6 分轨（htdemucs_6s）逐轨分析按实测开处方再重混，按 1 秒步长做时变均衡，支持按听感描述定向优化，能区分电源哼声与低频隆隆；**仅当用户明确要求修正音高/提到人声跑调走音时**，才用 WORLD 声码器（pyworld）对 vocals 人声轨做音高修正（默认关闭，只改人声基频、保留音色，乐器轨不动）。②「多素材整理」——把同一场排练/演出的多个机位视频与多条独立录音按音频波峰对齐、识别 AB Roll 与重复机位、定位歌曲分段、按歌分组裁切并统一命名，不做分轨、不做任何音频处理，只按时间码截取原始素材供视频剪辑。③「多源择优合成」——从同一首歌的多个机位/录音里客观体检后择优单源或 6 分轨逐声部择优重组，再 Master 并提响度，输出干净丰满的成品音频。④「视频歌词生成」——按「用户给歌词 → 按歌名/原唱搜索同步歌词 → 试识别反查已知歌曲歌词 → 最后才全文识别」的优先级生成适用于视频剪辑的 LRC/SRT/ASS 歌词。当用户提到现场录音/排练录像/演出录像、嗡嗡声、底噪、嘶声、闷/轰/糊/刺、听不清、人声/鼓/贝斯被盖住、去掉头尾说话声、分轨、混音清理、录音救回来时使用主线①；当用户提到多机位、AB Roll、多素材整理、分清哪些是哪些、按歌分组、对轨、剪辑素材整理、把空白裁掉、统一文件名时使用主线②；当用户提到从多个视频/录音里抽出更好的音频、共同合成、择优、Master、提高响度时使用主线③；当用户提到给视频做歌词、歌词字幕、同步歌词、按歌名找歌词、识别歌词时使用主线④；⑤「指定声部合成」——用户给了多段录音并声明哪段用于哪个声部（如「这段是鼓」「三段录音分别当鼓/贝斯/人声」「鼓用这个」）、要按比例分布同一声部的多段录音、或要从一条完整混音底稿补齐未单独录的声部，按确认表直接重混 Master，无需先对整条录音分轨。当用户不熟悉音频术语时，先用选择题确认意图、展示声部确认表后再执行，完整话术见 references/onboarding.md。
---

# 乐队现场录音清理与素材整理

本 Skill 有**五条独立主线**，先分清再动手，绝不能混用。

> **面向小白的交互总则（每次开工前必读）**：先用选择题确认主线，一次只问一个问题，
> 绝不要求用户懂 LUFS / 分轨 / `--tune` JSON；凡涉及「哪段音频归哪个声部」必须先展示
> **声部声明确认表**并等用户点头再动手；开工先说清「做什么 / 产出什么类型 / 动哪些文件」，
> 降级或没做到的事如实说明。完整话术、选择题、填空模板与错误提示见
> `references/onboarding.md`，可打印 `python3 scripts/audioclean.py guide` 给用户看。

> ### 两条不可违反的硬规则（视频素材）
>
> 1. **禁止改变播放速度**：清理/Master/回封全程只改音色、响度与噪声，绝不拉伸或压缩时间轴。
>    严禁使用 `atempo` / `asetrate` / `rubberband` / 变速重采样；裸流必须严格按渲染阶段
>    返回的 `(采样率, 交错声道数)` 读取（常见坑：单声道源走 6 分轨后裸流变立体声，
>    若仍按 1 声道读会把左右交错采样错当单声道，音频直接慢一倍）。
>    引擎在 `pipeline.finalize()` 做帧数契约 + `media.speed_check()` 包络相关性校验，
>    不通过即拒绝交付；报告里「速度 ✅ 不变」必须为通过状态。
>    **交付采样率必须跟随原素材**：6 分轨模型固定 44.1kHz，单独跑 `master <定稿>` 时
>    必须按 `<定稿>.stage.json` 的 `sample_rate` 还原（如 48kHz 原片 → 48kHz 成品），
>    否则成品在 48kHz 工程里会被按错采样率播放，听感就是「速度/音高变了」。
>    另外交付前跑 `fidelity.check_naturalness()`：频谱重心偏移、频带倾斜或对数谱相关
>    超标即判加工过度（听起来不自然、像变了音高），自动切保真档重做一次，仍不过就拒绝交付。
> 2. **先音频、后视频**：视频素材在 `run` 阶段**一律只输出 `<原名>_clean.wav`**
>    （`--audio-only` 已默认开启，显式写上也兼容），交用户试听确认；用户点头后才用
>    `python3 scripts/audioclean.py mux <原视频> <确认的_clean.wav> --out <输出目录>`
>    把已确认的 WAV 原样贴回画面（`copy`），或 `master <定稿> --video <原视频>` 直接封装。
>    **不可能跳过音频确认直接输出视频**：`run` 对视频输入强制走音频阶段（`--mux-video` 已停用），
>    `mux` / `master --video` 也会核对第一阶段已产出的 `_clean.wav`。
>    **纯音频输入不需要这一步流程**，直接产出成品即可。

| | 主线 A：音频清理（下文主体） | 主线 B：多素材整理（[分支 B](#分支-b多素材整理剪辑素材整理)） | 主线 C：多源择优合成（[分支 C](#分支-c多源音频择优合成--master)） | 主线 E：指定声部合成（[分支 E](#分支-e指定声部合成声明式)） | 主线 D：视频歌词生成（[分支 D](#分支-d视频歌词生成)） |
|---|---|---|---|---|---|
| 场景 | 单条素材声音不好听 | 多个机位 + 多条录音混在一起，要做视频剪辑 | 已对齐的同源多份音频，要一条更好听的成品 | 多段录音，用户指定哪段归哪个声部 | 要给视频配歌词/字幕 |
| 核心 | 分轨 → 逐轨修复 → 重混 | 波峰对齐 → 定位歌曲 → 按歌分组裁切 → 统一命名 | 客观体检 → 择优单源或逐声部择优重组 → Master 提响度 | 声明 → 确认表 → 按声部/比例混合 → Master | 用户歌词 → 搜真歌词 → 识别反查 → 全文识别 |
| 声音 | **要改**（这是目的） | **绝对不改** | **要改**（这是目的） | **要改**（这是目的） | 不改声音，只出时间轴文本 |
| 分轨 | 常用 | **禁止** | 常用（逐声部择优） | **不需要**（除非用底稿补缺声部） | 不涉及 |
| 输出 | 与原素材严格等长 | 按歌裁短、去掉空白 | 一条成品音频（可附 A/B 对比版） | 一条成品音频 + 声明清单报告 | LRC / SRT / ASS / TXT |

> 主线 A 核心立场：现场录音是「一次错误的混音结果」，我们要做的是一次可控的「重混音」。
> 因此顺序永远是：**先拆解（分轨）→ 再逐个测量（逐轨分析）→ 再修复（逐轨处方）→ 再重组（重混）**，
> 而不是在混合物上盲目加 EQ。
> **「分轨」和「逐轨分析」是两件事，缺一不可。** 只分轨不看数据，等于把一张固定参数表
> 抄 6 遍；只有先量出每轨的频率分布、噪底、工频、低频占比，才谈得上"按素材处理"。

> 主线 B 核心立场：这是 **PM 式的素材整理**，不是音频工程。用户要的是「分清哪些是哪些」，
> 靠不同设备音频波峰能否对上，识别出 AB Roll / 重复机位 / 独立录音轨，再按歌成组。
> **禁止分轨、禁止降噪/EQ/响度处理、禁止生成音频成品**——只按时间码从原素材截取片段。
>
> 主线 C 核心立场：这是 **多源择优**，不是把几条音轨糊在一起。先量出各源的响度、动态、
> 削波、频段与立体声，再决定「只取最好的一条」还是「6 分轨逐声部各取最优重组」；
> 合成后必须走统一母带（`ac_core/master.py`：母线压缩 + 线性增益定响度 + 过采样真峰值限幅），
> 同时给 A/B 对比版让用户听；母带未达标一律拒绝交付。
>
> 主线 D 核心立场：**真歌词优先于机器识别**。实测 Whisper 会把「鼓点」听成「古典」，
> 所以只要能搜到同步歌词就绝不用识别全文顶替；识别只用来「确认这是哪首歌」或最后兜底。
>
> 主线 E 核心立场：**用户声明优先于机器猜测**。用户说「这段是鼓」时，这段录音本身就是鼓轨，
> 绝不再对整条做分轨、也不让模型去猜；先把「声部声明确认表」给人核对，得到确认再按权重混合
> 并 Master。缺的声部宁可留空并如实说明，也不编造。

---

## 什么时候用

**主线 A（音频清理）用**：
- 乐队排练 / 演出 / 大师课的单机位录像或录音，听起来闷、轰、糊、刺、远
- 有持续的空调/电器嗡嗡声、电源哼声、嘶声
- 开场有闲聊、调试、走动，需要"清掉但不改时长"
- 需要把各声部（鼓/贝斯/吉他/键盘/人声）分开处理后再合起来

**主线 B（多素材整理）用**：
- 同一场排练/演出有多个机位视频 + 多条独立录音，录制时间混乱、要"分清哪些是哪些"
- 提到 AB Roll、多机位对轨、按歌分组、整理剪辑素材、把空白裁掉、统一文件名
- 用户强调「不要分轨、不要音频处理、我只要视频」——**立刻切到分支 B**

**主线 C（多源择优合成）用**：
- 已经按 B 分好组（或本来就已对齐）的同一首歌有多个视频/录音，要「抽出更好的音频」「共同合成」「干净丰满」
- 要求 Master、提高响度、给剪辑用一条成品音轨

**主线 D（视频歌词生成）用**：
- 要给视频/歌曲配歌词、歌词字幕、同步歌词
- 用户给了歌词，或给了歌名/原唱，或只给了视频要识别歌词

**主线 E（指定声部合成）用**：
- 用户给了多段录音，并声明「哪段是鼓 / 哪段是贝斯 / 哪段是主唱」
- 同一声部有多段麦录（如底鼓麦 + 吊镲麦），要按比例分布或择优选一条
- 已有分轨录音，想直接合成一条成品，**不想再花钱分轨**
- 另有完整混音，声明为「底稿」用来补齐没单独录的声部

**组合诉求的常见顺序**：先 B（整理分组）→ 再 C 或 E（为某组做成品音频）→ 再 D（为该视频做歌词）。
一轮只走一条主线，不要在同一轮里既"禁止音频处理"又做合成。

**主线选择拿不准时**：运行 `python3 scripts/audioclean.py guide`，把 5 个选择题给用户回一个数字；
完整白话访谈与提示规范见 `references/onboarding.md`。

**不用**：
- 多轨分轨录音（棚内混音）——主线 A 不做棚内混音；若用户已分好轨并指定哪段归哪个声部，走分支 E
- 要求把单声道手机录音变成录音棚品质——物理上做不到
- 需要重新编曲、替换音色、变速变调
- 两类诉求同时出现 → 先做整理（分支 B），再做清理（主体），不要混在一轮里

---

## 工作流（严格按顺序）

### 第 0 步：先问听感 + 录制背景 + 发到哪里 + 要不要 Master（最重要，别跳）

**先确认主线**（用户不熟悉术语时，用 `python3 scripts/audioclean.py guide` 的 5 道选择题；
若用户要「指定哪段录音当哪个声部」，直接跳到[分支 E](#分支-e指定声部合成声明式)）。
开工先一句话交底：做什么、产出什么类型、会动哪些文件；完整话术见 `references/onboarding.md`。

**在跑任何命令之前，先问用户下面几件事**，用大白话、一次问完，答不上来就跳过，绝不追问：

1. 「最困扰你的是哪种感觉？」——闷/糊、轰隆隆、刺耳、嘶声、底噪、人声听不清、鼓不实、声音发远、没层次
2. 「有没有必须去掉的内容？」——开场说话、调试声、掌声、某段闲聊
3. **「这条要发到哪里？」**——社交媒体（抖音/视频号/B站/小红书/YouTube）/ 教学复盘 / 存档 / 自己听
4. **「最后要不要做母带 Master（统一响度、提响度）？」**——**默认做**；只有用户说
   「不用，只清理 / 不要 Master / 别提响度」时才不做

把用户原话**原样**传进 `--feedback`，不要自己翻译成术语；
去向传进 `--destination`（`social` / `teaching` / `archive` / `personal`），
Master 传进 `--master on`（默认）或 `--master off`（只清理，不提响度）。
用户说「你看着办」就直接自动模式（按 `social + --master on`），不要追问。

> **Master 硬规则**：Master = 清理之后的**母带处理**，只动整体：
> **母线压缩 + 响度定标 + 真峰值限幅**，而且三者都落在**最终交付文件**上。
> 默认开启（发社交媒体必然做，目标 -14 LUFS）。
> **母带里不许做修复、不许加空间**：降噪 / 陷波 / 去混响 / 静音属于**清理**阶段；
> 混响与立体声宽度属于**混音**阶段（渲染链里排在静音之后、母带之前）。
> **只有用户明确说不需要时才关掉**（`--master off`），此时**不提响度**，
> 目标以**清理后的实测响度**为准（不是原始素材的响度 —— 清理必然改变能量）。
> 录制背景和低 SNR 只收敛混音空间的混响湿声量，不许偷偷关掉 Master 或响度统一。
> **响度必须打满目标**：不许为躲瞬态峰值把增益砍到响度不足；瞬态交母带限幅器处理。
> **交付门禁（不可绕过）**：实测与目标差 > 0.6 LU、或真峰值超限 = 没做到 Master，
> 产物会被改名为 `.rejected` 并**拒绝交付**；定稿文件保留，可重做母带。
> **改母带不必重跑清理**：`run --stage clean` 只出定稿文件，
> `audioclean.py master <定稿>` 单独重跑母带（换响度目标、换交付平台）。

**再补一句录制背景**（决定整条策略基调，也写进报告留痕）：

> 「这是什么内容、怎么录的、用什么设备离多远、环境如何、用途？」
> 例：`手机直录的网课，室内有空调，用于复盘` / `乐队现场，专业麦现场拾音，结尾有掌声`

传进 `--context`。背景不推翻客观测量，只微调方向：
- **纯内录** → 降噪减半、不去混响（内录底噪少、无房间反射）
- **手机/机内麦直录** → 降噪收敛 70%、混音空间的混响湿声量收敛（底噪藏在压缩里，狠降易出水声），**但 Master 与响度统一照做**
- **现场远距离拾音 / 空旷回声环境** → 去混响 + 低频单声道化积极
- **乐队现场/排练** → 建议分轨；**发社交媒体** → 默认 Master + 统一到 -14 LUFS；**存档** → 保持原响度

用户不知道/随便就跳过，引擎按实测兜底。可打印完整话术：`python3 scripts/audioclean.py context-help`

> 为什么必须问：客观频谱只能说明"哪里异常"，说明不了"哪里难听"。
> 同一处 −3dB@280Hz，可能是"闷"也可能是"暖"，只有听的人知道。
> 实测中用户一句「鼓听不清」就直接决定了要走分轨，而频谱上看不出来。
> 而「怎么录的」决定了降噪该狠该稳、混响该加该减——手机直录和内录要开完全不同的药。

### 第 1 步：体检（不改文件）

```bash
python3 scripts/audioclean.py analyze "<文件或目录>"
```

先看清楚：响度、频谱重心、底噪/SNR、检出问题、是否有 hum、开场何时进入演奏。
把结论用一两句话说给用户听，**再**开始处理。

### 第 2 步：预演方案

```bash
python3 scripts/audioclean.py run "<输入>" --feedback "<用户原话>" --dry-run
```

确认「方案」那行是否符合预期（降噪强度、HPF、EQ 段数、只压人声/归零区间）。
有明显不对就调参数（见下方决策表），别硬跑。

> `--dry-run` **只预演整体（Tier 0）方案**——逐轨分析必须先分轨才能做，
> 而 dry-run 不跑分轨。要看逐轨处方，就正式跑一次（分轨 + 分析 + 处理），
> 日志里的「逐轨分析」表就是证据。

### 第 3 步：正式处理

```bash
python3 scripts/audioclean.py run "<文件或目录>" --feedback "<用户原话>"
```

- **结果默认写在源文件所在目录**（`--out <目录>` 可改）
- 单文件 → `<源目录>/<原名>_clean.<ext>`，同时留下 `<原名>_premaster.wav`（已定稿的混音）、
  `<原名>_stems/`（走了分轨就有）、`<原名>_work/`（临时/中间文件，默认保留）
- **临时文件按素材独立成目录，绝不平铺**：默认建在素材所在目录下的 `<原名>_work/`；
  指定 `--out` / `--work` 时，也在指定目录下按素材名（并保留输入目录相对结构）另建
  `<原名>_work/`，所有中间产物（裸流、分轨原始输出、未达标 `.rejected`）都进这个目录
- **视频素材例外**：`run` 一律只出 `<原名>_clean.wav` 供试听（此时 `<ext>` = `wav`），
  等用户点头后再用 `mux` 合成视频；**纯音频素材直接出 `<原名>_clean.wav`，不需要这一步**
- 目录 → 递归处理，保持相对目录结构，单文件失败不中断整批

**处理链的固定顺序**（不可颠倒，代码里就是这条链）：

```
〔仅用户明确要求时，vocals 轨整轨预处理〕人声音高修正（WORLD 声码器，只改基频）
清理：降噪 → 去混响 → 下扩展器 → 高通/hum/共振/平衡 EQ → 动态 EQ → 段落时变 EQ → 低频单声道化
     → 静音（头尾讲话 / 整段归零）
混音：极轻混响 + 立体声宽度            ← 必须在静音之后
母带：母线压缩 → 响度定标 → 真峰值限幅 → 编码   ← 落在最终交付文件上
```

> **一条不可违反的边界（人声音高修正）**：**默认永远不做**，只有用户明确说要修音高
> （「跑调 / 走音 / 音不准 / 音准不稳 / 修一下音高 / 修音 / autotune」或显式
> `--pitch-correct`）才开启；用户没提就**禁止主动加**（原唱可能故意走音/蓝调滑音/颤音）。
> 只在 `vocals` 人声轨上做（必须走分轨），乐器轨一个样本都不动；
> 只改基频曲线、不改频谱包络（保留共振峰/音色），输出样本数与速度不变。
> 档位：`gentle` 轻微（保留自然颤音）/ `medium` 标准 / `strong` 强修正；
> 可选 `--pitch-key C --pitch-scale major|minor` 按调式吸附（不给调就用最近半音）；
> 人声轨里没检测到演唱音高（纯器乐/无人唱）或本来就在调上 → 如实说「未做改动」并写进报告，
> **不许假装修过**；缺 pyworld 依赖 → 如实告知并给 `bootstrap` 修复命令。

> **两条边界**：静音必须在混音空间之前（否则混响延迟线会吃进讲话，尾巴漏进演奏段）；
> 渲染链不做整体增益、不做限幅（那是母带的事，且必须落在交付文件上）。

**想分两阶段做**（清理定稿后再母带，改母带不必重跑分轨）：

```bash
# 纯音频：清理定稿与母带分开（改母带不必重跑分轨）
python3 scripts/audioclean.py run 素材.wav --stage clean   # 只清理 → <源目录>/<名>_premaster.wav
python3 scripts/audioclean.py master <源目录>/<名>_premaster.wav           # 母带 → <名>_master.wav

# 视频：第一步 run 默认只出 _clean.wav 供试听；用户点头后才合成视频
python3 scripts/audioclean.py run 素材.mp4 --audio-only
python3 scripts/audioclean.py master <源目录>/<名>_premaster.wav --video 原视频.mp4   # 确认后：母带直接落在最终 mp4
```

分轨路径会依次打印：

```
分轨：要判断结尾是讲话还是掌声，必须先分轨（看人声轨是否还在、乐器是否已停）
分轨完成：bass, drums, guitar, other, piano, vocals
逐轨分析：
   轨            RMS    SNR      重心     低频占比     工频  处方
   vocals     -19.9   72.1     519    -34.2      0  [-] 电平+1 EQ3 降噪0.15
   ...
结构：乐器活跃 3.00–289.20s / 总长 292.85s；结尾 3.6s 判为讲话 → 只压人声
```

把这张表**转述给用户**：它说明"每一轨测到了什么、据此做了什么"，
这正是"不是固定调参"的证据。

### 第 4 步：验收（必须做，别只看日志）

1. 看输出的「校验」行：长度一致 + 速度不变 + 响度达标
   - 母带未达标（响度偏差 > 0.6 LU 或真峰值超限）时命令会**直接失败**（退出码 2），
     产物改名 `.rejected`，**不会交付**；定稿文件 `<名>_premaster.wav` 保留，可重做母带
2. **打开 `<输出>.report.html`** —— 这是主报告：十维覆盖网格 + EQ 曲线 + 频段对比 +
   结构时间轴 + 逐轨卡片 + 处理清单（每条带"凭什么"）+ 可以试听的成品
   （视频素材此时只有 `<名>_clean.wav` 试听音频，画面尚未合成；等用户点头后才 `mux` 回封）
3. 需要时打开 `.report.md` / `.report.json`（前者适合贴进聊天，后者给机器读）
4. 把报告里「局限与风险」的内容转述给用户（尤其降噪过度、削波、未分轨）
5. 提示用户按「复听建议」听四个点

### 第 5 步：按反馈迭代（用报告里的面板，不要凭感觉猜参数）

处理一次不可能刚好合听感。用户说"还是闷"时，**不要把同一句话再传一遍**——
上一轮已经按这句话做过一次乘数修正，再传是重复叠加。

正确做法：打开 HTML 报告 → 右侧面板拖到想的档位 → 点「生成下一步提示词」→
拿到的提示词里已经有：素材路径、上一轮做了什么、本轮改哪几档、可直接执行的命令。
视频素材生成的命令会自动带 `--audio-only`，并附「试听确认后 `mux` 回封」的第二步；
纯音频素材不含这一步。

```bash
# 报告面板给出的精确调参（优先级高于 --feedback）
python3 scripts/audioclean.py run 素材.wav --force \
  --tune '{"eq":[{"freq_hz":120,"gain_db":-2}],"hum":"off","lufs_delta":-1}' \
  --feedback "低频有点薄了，想厚一点点"

# 只想动嗡嗡声这一块
python3 scripts/audioclean.py run 素材.wav --hum soft        # 一点点
python3 scripts/audioclean.py run 素材.wav --hum off         # 别动低频
python3 scripts/audioclean.py run 素材.wav --hum strong      # 更彻底
```

> **两条通道各管一段**：`--feedback` 是自然语言（会被关键词解析成乘数，是近似值）；
> `--tune` 是结构化 dB 与开关（不过 NLP，零损失）。报告里已写明「以 `--tune` 为准」。
> 若两者冲突，`--tune` 生效。

**只改母带时不要重跑清理**（换响度目标 / 换交付平台 / 改压缩档位）——
直接对定稿文件重跑母带，分轨与清理一律不用重做：

```bash
python3 scripts/audioclean.py master <源目录>/<名>_premaster.wav --lufs -16 --tp -1.5 --comp light
python3 scripts/audioclean.py master <源目录>/<名>_premaster.wav --video 原视频.mp4   # 仅在试听确认后：母带直接落在最终 mp4
```

### 人声音高修正（默认关闭，**仅在用户明确要求时**）

触发条件只有两类：用户原话明确提到音高问题（「跑调 / 走音 / 音不准 / 音准不稳 / 修音 /
修一下音高 / autotune」），或显式传 `--pitch-correct gentle|medium|strong`。
**用户没提就绝不主动做**；也不要在没修音需求时把 `--pitch-correct` 当成"顺手优化"。

```bash
# 标准档（只对 vocals 轨；乐器轨不动；自动走分轨）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force --pitch-correct medium
# 轻微档（保留更多自然颤音）/ 强档（贴得更死）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --pitch-correct gentle
python3 scripts/audioclean.py run 素材.mp4 --audio-only --pitch-correct strong
# 按调式吸附（例：C 大调 / A 小调；不给 --pitch-key 就是吸附最近半音）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --pitch-correct medium \
  --pitch-key C --pitch-scale major
# 小白说法直接传原话即可
python3 scripts/audioclean.py run 素材.mp4 --audio-only --feedback "主唱有点跑调，帮我修一下音高"
```

- **引擎**：WORLD 声码器（`pyworld`，工具环境 `scripts/bootstrap.sh` 安装）——harvest 估基频、
  CheapTrick 估频谱包络、D4C 估非周期成分；**只改 f0 基频曲线，不动频谱包络**，所以共振峰/音色
  基本不变；输出样本数与输入一致（逐样本核对），绝不改变速度。
- **作用范围**：只有 `vocals` 轨在进入逐轨处理前整轨修正一次；`drums/bass/guitar/piano/other`
  以及总线一概不动。所以音高修正**必须走分轨**（`_decide_stems` 会自动要求分轨；
  用户硬要 `--stems off` 时会在报告里写明「未执行」，不假装修过）。
- **档位**：`gentle` 修正 55%（平滑 90ms，保留自然颤音）/ `medium` 85%（35ms）/
  `strong` 100%（10ms，最贴音高）。
- **报告与日志**：`方案` 行含「人声音高修正 {档位}（仅 vocals 轨）」；处理后打印
  `人声音高修正（档位，WORLD）：只动 vocals 轨，修正 N 帧，平均音准偏差 X → Y 音分`；
  `.report.html` / `.report.md` / `.report.json`（`vocal_pitch`、`pitch`）均留记录。
- **跳过/降级要如实说**：人声轨没有稳定演唱音高（纯器乐/无人声）或本来就在调上 → 不改文件，
  日志/报告写「未生效：原因」；缺 pyworld 依赖 → 同样如实记录并提示
  `python3 scripts/audioclean.py bootstrap`，不得声称已修正。
- **交付话术**：说清「只改了人声轨的音高，乐器没动；时长/速度不变；修后仍有个别滑音/颤音」，
  并提醒用户重点复听：人声是否更准、是否出现电子味/机械感（太强就换 `gentle`）。

### 分轨质检（脚本内置，必过）

6 分轨结果在落盘 / 复用前，脚本会自动做质检（`scripts/ac_core/stems_qc.py`，按 1s 块）：

- **塌陷判定**：某段连续 ≥8 秒 `vocals` 轨近似静音（<-65 dBFS）且 `other` 占六轨之和的能量 >99%
  （`other` ≈ 整段混音）→ 模型把整段人声+伴奏整块并进了 `other`（错误分轨）。
- **处理**：该次分轨**直接作废**（坏产物不留在输出目录、不写质检通过记录）并报错；
  默认保持用户指定模型 `bs_6stem`，**不静默换模型**（避免不同模型导致分轨口径差异）；
  确实需要换模型时用 `--fallback-model <模型>` 显式指定并复检。
- **缓存复用**：`<源名>_stems/stems.json` 必须带 `separation_qc.ok = true` 才复用；没有质检记录的旧
  分轨目录一律视为不可信，自动重新分轨（`--re-separate` 仍可强制重分）。
- **排查口诀**：人声「前面怎么加都不响」先看 `stems.json` 的 `separation_qc` 与 `model_used`。
  人声一律在 `vocals` 轨；分轨分错属于分轨阶段的问题，`--re-separate` 重分，
  不要拿 `--stem-boost-region` 去给 `other` 里的「人声」加增益——那是在给整段伴奏加增益。

---

## 分支 B：多素材整理（剪辑素材整理）

> **硬边界（违反即错）**：不做分轨、不做降噪/EQ/响度/去混响、不生成任何音频处理产物。
> 只按时间码从原素材截取，视频保留原音轨（重编码只为精确起点）。原素材只读。
> 完整原理与踩坑见 `references/material-organization.md`。

### 第 B0 步：先确认意图与落盘位置

动手前用一句话说清：做什么、产物类型（按歌分组的素材目录）、会动哪些文件。
**临时目录和输出必须建在原素材所在目录**（常是外接硬盘），不在当前工程目录、不占系统盘；
且临时文件必须按素材建立独立子目录，不能平铺——默认脚本就会这样做，也可用 `--work`
显式指定根目录（指定后仍按素材名在其下建子目录，不平铺）。

### 第 B1 步：波峰对齐（核心）

```bash
python3 scripts/material_organize.py self-test
python3 scripts/material_organize.py align <素材文件...或目录> --work "<素材目录>/_整理工作"
```

- 用起音包络 + 慢能量包络**双特征**分块归一化互相关，把每个素材定位到主时间轴。
- 主时间轴优先由**文件名带时间戳的连续录音**按开始时间拼接（覆盖全场）；否则用最长单条素材。
- 只信音频内容，元数据仅作交叉验证（实测两台 mp4 元数据差 16 分钟、音频实际只差 3.43s）。
- 产出 `alignment.json`。**未解决数必须为 0**；有素材未命中时传递求解，并如实告知可信度。
- **优先显式列出用户给定的素材文件**，不要直接丢整个目录——目录里常有场次无关或用户未提供的素材混进来。

### 第 B2 步：定位歌曲分段

```bash
python3 scripts/material_organize.py segments --work "<素材目录>/_整理工作"
# 可调：--min-sec 25（最短歌曲段） --gap 6（合并的空洞秒数）
```

按 1s 总能量 + 低频能量自适应定阈值，去掉空白/纯说话，产出 `cut_points.json`。
**把分段表给用户核对**：短段（<40s）可能是误拆，长段（>180s）可能含多首歌；用户可手工改这个文件再重跑 B3。

### 第 B3 步：预览分组 → 执行裁切

```bash
# 先预览，确认每组有哪些素材、各自本地起点
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles

# 确认无误后执行
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles --run
```

- `--auto-roles` 按画面相似度自动分机位（同画面归同一机位，如 `机位1` / `机位2`；无重叠时按分辨率兜底），其余为 `录音`。
- 组内所有素材用**同一个主轴区间**换算本地时间码，起点终点一致，可直接对轨。
- 输出 `<work>/output/歌曲NN_钟点/歌曲NN_钟点_<角色>_<来源名>.<ext>` + `00_整理清单.md`。
- **某首歌缺某个机位就照实输出**，不要编造、不要强凑「两视频一音频」；清单里写明客观覆盖情况。

### 第 B4 步：验收与交付

- [ ] `self-test` 通过；`align` 全部命中
- [ ] 分段表已给用户核对（尤其是短段/长段）
- [ ] 机位分组正确（同画面的两台设备归同一机位）
- [ ] 抽样 `ffprobe` 核对时长（视频/录音起点终点误差 <0.05s）
- [ ] 输出在原素材所在盘，原素材未被改动；目录里没有任何分轨/音频处理产物
- [ ] 清单说明了未覆盖机位的客观原因

---

## 分支 C：多源音频择优合成 + Master

> **前提**：所有输入必须是**同一首歌、时间已对齐**的素材（通常来自分支 B 的同一歌曲目录）。
> 未对齐先跑 `material_organize.py align` 并按同一主轴区间裁切；`analyze` 会拦截 >0.15s 的偏差。
> 临时目录与输出默认建在**原素材所在盘**，不占系统盘；原素材只读。

### 第 C0 步：确认意图

一句话说清：做什么（从 N 个同源素材挑/合成一条成品音频）、产物类型（Master 后的 WAV，附 A/B 对比）、
会动哪些文件（成品写到原素材所在目录，中间文件写到同盘 `_multisource_master`）。

### 第 C1 步：客观体检与对齐校验

```bash
python3 scripts/multisource_master.py self-test
python3 scripts/multisource_master.py analyze --work "<素材目录>/_master" <素材1> <素材2> <素材3>
```

测量每源的 LUFS / LRA / 真峰值 / 削波 ppm / SNR 代理 / 频段分布 / 立体声宽度，
并做出音包络成对对齐校验。产出 `analysis.json`。
**注意**：不同机位的声波到达差（几毫秒到十几毫秒）属正常声学现象，不是对齐错误；
起音包络的 ±0.15s 是特征分辨率，不是亚毫秒时差。

### 第 C2 步：分轨与逐声部择优

```bash
python3 scripts/multisource_master.py stems --work "<素材目录>/_master" <素材1> <素材2> <素材3>
python3 scripts/multisource_master.py select --work "<素材目录>/_master"
```

- 用 `bs_6stem`（BS-RoFormer 6 分轨，用户指定权重，精度高于 `htdemucs_6s`）对每个源做 6 分轨（drums / bass / other / vocals / guitar / piano）。
- 逐声部按 `0.55×活跃电平 + 0.45×SNR − 削波惩罚` 打分，选最优来源，产出 `selection.json`。
- **不做盲目平均**：同源不同机位存在亚毫秒时差，平均会梳状滤波；逐轨硬选最稳。
- 若某轨 measured 与听感不符（例如想要竖屏的鼓底鼓），用 `--map drums=02_vertical` 手工覆写。

### 第 C3 步：重组 + Master + 提响度

```bash
python3 scripts/multisource_master.py master --work "<素材目录>/_master" \
  --out "<歌曲目录>/<歌曲名>_母带_多源择优.wav" --lufs -14 --tp -1.5 --compare-single
```

- 重组各声部最优来源（超 0dBFS 只做**线性缩放**，绝不硬削波）→ 28Hz 高通去隆隆（**修复**）→
  轻微立体声宽度（**混音**）→ 统一母带（`ac_core/master.py`：母线压缩 → 线性增益定响度 →
  过采样真峰值限幅；默认 -14 LUFS / -1.5 dBTP）。
- **母带不压动态**：`--lra` 只作记录；母带用线性增益而不是 loudnorm（loudnorm 在受真峰值限制时
  会回退动态模式，把现场动态压扁）。
- **人声偏硬/顶在乐器前时**：先量各轨 RMS 与 2–6k / 6–16k 频段（独立录音常比机位拾音亮 10–20dB 且电平更高），
  再用 `--vocal-soften 1.0~1.5` 对选中的人声轨单独柔化（220Hz 微暖、3.2k 临场与 7.5k 齿音宽 Q 衰减、
  按强度回落 1.2dB/档），配合 `--glue-ratio 1.3~1.4` 放宽母带压缩；不改乐器轨的空气感与响度目标。
  **若只是人声略靠前、音色本身可接受，只用 `--vocal-gain -1.0~-1.5` 压低人声轨电平**，
  不做 EQ/压缩改动——EQ 削多了会让人声发糊，比发硬更难救。
- `--compare-single` 同时输出响度对齐后的「最佳单源」版，方便用户 A/B 试听。
- 产出 `master_report.json`：逐轨来源、母带链、输入/输出实测响度、每轮闭环记录。
- **交付门禁**：母带未达标（响度偏差 > 0.6 LU 或真峰值超限）时直接失败，产物改名 `.rejected`。
- 响度精度用 ffmpeg ebur128（BS.1770 参考实现）测量，不用自算 LUFS 定增益。

### 第 C4 步：验收

- [ ] `self-test` 通过，`analyze` 最大偏移 ≤0.15s
- [ ] `selection.json` 的逐轨来源已讲给用户（证明是择优，不是随便选一条）
- [ ] 输出 LUFS 与目标偏差 ≤1 LU、真峰值 ≤ 目标；时长与原素材误差 <0.05s
- [ ] 频谱对比：成品相对最佳单源在高频/空气感、立体声宽度上确有改善（不是反而更闷）
- [ ] 已提供 A/B 对比版并说明各自差异；若用户反馈人声偏硬，已核对人声轨电平/高频并柔化后复测

---

## 分支 E：指定声部合成（声明式）

> **适用**：用户给了多段录音，要自己指定「哪段是鼓 / 哪段是贝斯 / 哪段是主唱」，
> 或同一声部多段按比例分布（如两个鼓麦 60%/40%），或声明一条完整混音为「底稿」补齐缺的声部。
> **与分支 C 的区别**：C 假设每个输入都是完整混音、先分轨再择优；E 以**用户声明为准**，
> 不需要对整条录音分轨，也不让模型猜声部。
> 完整访谈话术、填空模板与错误提示见 `references/onboarding.md` §四。

### 第 E0 步：交底 + 列出真实文件

一句话说清：做什么（按声明把 N 段录音合成一条成品）、产物类型（WAV + 声明清单报告）、
会动哪些文件（成品与原素材同目录，原文件只读）。随后**按用户给的顺序**列出真实文件名与编号，
不改名、不虚构。临时目录与输出默认建在原素材所在盘。

### 第 E1 步：让用户声明（给填空模板，不要求懂术语）

```bash
python3 scripts/stem_assign.py template <文件...>      # 按现有文件生成填空表
python3 scripts/stem_assign.py guide                   # 需要时打印完整引导
```

给用户的选择题式话术（可直接抄）：

> 「照下面填就行（不知道的留空，我按文件名猜后给你确认）：
> `1. drum_take.wav = ???` / `2. bass.m4a = ???` / `3. vocal.wav = ???`
> 声部可选：**鼓 / 贝斯 / 人声 / 吉他 / 键盘(钢琴) / 其他**；也可以直接说
> 「第一段是鼓，第二段是贝斯，第三段是主唱」。
> 同一声部多段写比例：`鼓 = 底鼓麦.wav 60% + 吊镲麦.wav 40%`；
> 或写「择优选一条」只挑最好的一段。
> 另有完整混音想补齐没单独录的声部，加一句 `底稿 = 现场混音.wav`。」

### 第 E2 步：解析 + 确认表（动手前必经，绝不跳过）

```bash
python3 scripts/stem_assign.py parse --declare "<用户原话>" --files <文件...>
```

把 `声部声明确认表` **原样转述给用户**，再问一句「有没有配错？回『对』我就开始合成」。
- 有 `errors`（找不到文件、声部不认识）→ 用人话解释并让用户改正，**不猜着跑**；
- 有 `warnings`（同一文件分给两个声部、未分配文件、未声明声部）→ 逐条念给用户确认；
- 用户改口（「把第 2 段改成贝斯」）→ 改声明后**重新出确认表**，再确认一次。

### 第 E3 步：按确认表合成

```bash
python3 scripts/stem_assign.py run \
  --declare "<确认过的用户原话>" --files <文件...> \
  --out "<原素材目录>/声明合成_成品.wav"
# 已有 JSON 清单时：--manifest map.json；只想预览：--dry-run
# 各声部电平差很大时加 --balance（±6dB 内自动拉平）
```

- 按起音波峰自动对齐各轨（相关度低时不冒险平移），以底稿或最长声明轨为主轴铺满；
- 同声部多段按权重混合，`择优选一条` 时按活跃电平挑一段；
- 混合后超 0dBFS 只做**线性缩放**（绝不硬削波：削波失真母带修不回来）；
- 28Hz 高通（**修复**）+ 微宽（**混音**）→ 统一母带（`ac_core/master.py`：母线压缩 → 线性增益定响度 →
  过采样真峰值限幅；默认 -14 LUFS / -1.5 dBTP）；母带未达标会拒绝交付（产物改名 `.rejected`）；
- 声明了「底稿」且缺声部时，用 `bs_6stem` 从底稿分轨补齐；**分轨环境缺失就明确告知没补齐哪些声部**，
  不假装成功（安装：`python3 scripts/audioclean.py bootstrap`）。

### 第 E4 步：验收与人话交付

- [ ] 确认表已由用户点头，成品里每个声部来源与声明一致
- [ ] `<成品>_assignment_report.json` 已生成：声明原文、声部来源、对齐偏移、各轨电平、响度、降级说明齐全
- [ ] 时长与主轴一致；未声明声部留空且已如实告知（不编造）
- [ ] 原文件未改动；输出在原素材所在盘
- [ ] 交付时说人话：「X 用了哪段、Y 用了哪段，Z 没有单独录音所以留空；成品在 <路径>，原文件没动。」

---

## 分支 D：视频歌词生成

> **优先级硬规则（不可跳级）**：
> 1. 用户直接提供歌词（`--lyrics` .txt/.lrc/.srt）
> 2. 知道歌名与原唱（`--title` / `--artist`）→ **先搜同步歌词**
> 3. 不知道歌名 → 用 ASR 试识别一小段 → 由 WebSearch/歌词库反查确认为已知歌曲 → 取同步歌词
> 4. 确实找不到 → 全文 ASR 生成歌词
>
> 理由：机器识别会错字（实测把「鼓点」听成「古典」），已知歌曲的现成同步歌词永远比识别更准。
> 用户未给歌名时，**先试识别，再由助手用 WebSearch 按识别片段确认歌名/原唱，然后带 `--title/--artist` 重跑**，
> 比脚本的 `--auto-match` 更准（LRCLIB 主要按歌名/歌手搜，不按歌词全文反查）。

### 第 D0 步：首次安装识别环境（仅兜底识别需要）

```bash
uv venv ~/.workbuddy/toolenvs/lyrics/.venv
uv pip install --python ~/.workbuddy/toolenvs/lyrics/.venv/bin/python mlx-whisper soundfile
```
首次转写会自动下载 `mlx-community/whisper-large-v3-turbo`（~1.6GB，粤语/口音明显优于 small）。仅搜现成歌词时不需要安装。

### 第 D1 步：按优先级生成

```bash
python3 scripts/video_lyrics.py self-test

# ① 用户给歌词（带 [mm:ss.xx] 的 LRC 或 SRT 直接对时；纯文本用 ASR 对齐）
python3 scripts/video_lyrics.py build <视频> --lyrics <歌词文件> --out-dir "<视频目录>"

# ② 已知歌名/原唱：先搜同步歌词
python3 scripts/video_lyrics.py fetch --title "歌名" --artist "原唱"
python3 scripts/video_lyrics.py build <视频> --title "歌名" --artist "原唱" --out-dir "<视频目录>"

# ③/④ 不知道歌名：先试识别 → 助手 WebSearch 确认歌名 → 回到 ②；实在找不到再全文识别
python3 scripts/video_lyrics.py build <视频> --lang zh --out-dir "<视频目录>"
```

- `--offset` 整体平移时间轴；`--ass` 额外输出带样式的 `.ass`；`--stem` 指定输出前缀；`--model` 换识别模型。
- 粤语/方言/口音识别容易错字时：主识别结果自动落盘 `_lyrics_work/asr_cache.json`，可用 `--asr-cache` 复用、并用 `--asr-extra <另一份识别json>` 交叉合并两套识别（按时间排序取最优文本匹配），时间轴更准。脚本已自动做繁简统一、空段/超短碎片与连续重复幻觉过滤，且插值不会把字幕铺满间奏停顿。
- 临时目录默认 `<视频目录>/<视频名>_lyrics_work/`，指定 `--work` 时也在其下按视频名建同名子目录，绝不平铺；输出默认 `<视频目录>/<视频名>_歌词.{lrc,srt,txt}`。
- SRT 可直接导入剪映 / Premiere / Final Cut / DaVinci；LRC 用于带时间轴的歌词播放/插件；ASS 样式更可控。
- 纯文本歌词用「词级相似度单调 DP」贴到 ASR 时间戳上，并消除行间重叠。
- 每份输出附 `<stem>_report.json`：来源方式、置信度、匹配到的歌名/原唱、匹配候选。

### 第 D2 步：验收

- [ ] `self-test` 通过
- [ ] 来源优先级没有被跳过（有歌名却直接全文识别 = 错）
- [ ] 抽样核对首行/末行时间码与视频时长（不越界、不重叠）
- [ ] `report.json` 已把置信度与「是否来自识别」如实告知用户

---

## 命令速查

```bash
# 只体检
python3 scripts/audioclean.py analyze 素材.mp4

# 标准清理（自动判断是否分轨；结果/分轨/定稿默认落在素材旁边）
python3 scripts/audioclean.py run 素材.mp4

# 带听感
python3 scripts/audioclean.py run 素材.mp4 --feedback "太闷，鼓听不清，前面有人说话"

# 带录制背景（决定策略基调，也写进报告）
python3 scripts/audioclean.py run 素材.mp4 --context "手机直录的网课，室内有空调，用于复盘"

# 听感 + 录制背景一起给
python3 scripts/audioclean.py run 素材.mp4 \
  --feedback "太闷，人声听不清" \
  --context "乐队现场，专业麦现场拾音，结尾有掌声"

# 只要「一点点」嗡嗡声 + 去掉头尾讲话（会自动先分轨判断）
python3 scripts/audioclean.py run 素材.mp4 --feedback "稍微去掉一点点嗡嗡声，去掉头尾一些人讲话的声音"

# 只想稍减房间反射（强度 0.15；只作用 300Hz 以上，不抽薄贝斯）
python3 scripts/audioclean.py run 素材.wav --tune '{"dereverb":true,"dereverb_amount":0.15}'

# 用报告面板生成的精确调参（推荐用于第二轮）
python3 scripts/audioclean.py run 素材.mp4 --force \
  --tune '{"eq":[{"freq_hz":120,"gain_db":-2,"q":0.9}],"hum":"off"}'

# 只调嗡嗡声档位
python3 scripts/audioclean.py run 素材.mp4 --hum soft        # 一点点 / off / auto / strong

# 段落动态（跟着歌曲走势做时变 EQ）
python3 scripts/audioclean.py run 素材.mp4 --dynamic-tone strong   # 更积极（±4dB）
python3 scripts/audioclean.py run 素材.mp4 --dynamic-tone off      # 退回整首一刀切
python3 scripts/audioclean.py run 素材.mp4 --section-sec 4         # 段落窗口放粗

# 下扩展器（收紧尾音 / 压低停顿处的底噪串音）
python3 scripts/audioclean.py run 素材.mp4 --expander on    # 强制启用
python3 scripts/audioclean.py run 素材.mp4 --expander off   # 关闭（保留原始尾音/氛围）
python3 scripts/audioclean.py run 素材.mp4 --expander auto  # 按实测底噪/动态范围自动判断（默认）

# 母带（母线压缩 + 响度定标 + 真峰值限幅，落在交付文件上）
python3 scripts/audioclean.py run 素材.mp4 --destination social --master on  # 发社交媒体：默认，统一到 -14 LUFS
python3 scripts/audioclean.py run 素材.mp4 --master medium  # 混音空间更强（混响 -18dB + 加宽）+ 压缩 medium
python3 scripts/audioclean.py run 素材.mp4 --master off     # 只清理：不提响度，目标 = 清理后实测
python3 scripts/audioclean.py run 素材.mp4 --master-comp off  # 母带不做母线压缩

# 两阶段：先清理定稿，再单独做母带（改母带不必重跑分轨；纯音频示例）
python3 scripts/audioclean.py run 素材.wav --stage clean                     # → <名>_premaster.wav
python3 scripts/audioclean.py master <名>_premaster.wav --lufs -16            # 只重做母带
python3 scripts/audioclean.py master <名>_premaster.wav --video 素材.mp4      # 仅在试听确认后：母带直接落在最终 mp4

# 明确要「结尾」的说话声消失（开头不动）
python3 scripts/audioclean.py run 素材.mp4 --feedback "结尾有人在说话" --mute-scope pre-roll

# 开头+结尾的说话声都去掉（只压人声，音乐与掌声保留；结尾仍需"人声还在"才动手）
python3 scripts/audioclean.py run 素材.mp4 --mute-scope head-tail

# 先只出音频供试听确认，确认后再合成视频
python3 scripts/audioclean.py run 素材.mp4 --audio-only --destination social --master on

# 人声突出 + 只给人声加一点混响
python3 scripts/audioclean.py run 素材.mp4 --vocal-boost 2.5 --vocal-reverb -15

# 人声单独压缩并提响度（只动 vocals 轨，乐器动态不动）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --vocal-comp medium --vocal-boost 3

# 人声音高修正（仅用户明确要求修音高/说人声跑调时；只动 vocals 轨，乐器不动）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --pitch-correct medium                # gentle 轻微 / medium 标准 / strong 强修正
# 按调式吸附（例：C 大调 / A 小调；不填调则吸附到最近半音）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --pitch-correct medium --pitch-key C --pitch-scale major
# 也可以直接说原话（由 --feedback 识别并触发）：
python3 scripts/audioclean.py run 素材.mp4 --audio-only --feedback "人声有点跑调，帮我修一下音高"

# 人声整句电平不齐（如开头第一句特别小声）：乐句级自动电平均衡 + 压缩 + 提响度
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --vocal-level medium --vocal-comp medium --vocal-boost 3

# 人声局部（某几个字/某一句）还要更响：在整体链路之上只给该时段额外线性增益
# 格式 START-END:dB（秒），可重复传多次；两端 60ms 淡变，其余时段与乐器轨不动
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --vocal-level medium --vocal-comp medium --vocal-boost 3 \
  --vocal-boost-region 63.15-65.95:4.0

# 其它分轨的局部提升（进阶用；人声一律在 vocals 轨，不会被分到 other）
# STEM:START-END:dB，如给 guitar 轨某段独奏额外 +2dB（其它轨/其它时段不动）
python3 scripts/audioclean.py run 素材.mp4 --audio-only --stems force \
  --stem-boost-region guitar:63.15-65.95:2.0

# 强制 6 分轨 + 点名声部（分轨自动落盘到 <源名>_stems/，第二次跑自动复用）
python3 scripts/audioclean.py run ./素材 --stems force --extract guitar,piano

# 只做六分轨（不清理）：独立入口 scripts/separate.py，与清理流程共用同一套分轨+质检
# 默认落 <素材目录>/<名>_stems/（含 stems.json + separation.json）；已过质检的缓存自动复用
python3 scripts/separate.py 素材.mp4 --out-dir 素材_stems --device mps        # GPU 加速（mps/cuda）
python3 scripts/separate.py 素材.mp4 --re-separate --device mps               # 忽略缓存强制重分
# 注意：分轨/质检 与 清理 是分开的模块（ac_core/separation.py + stems_qc.py / pipeline.py）

# 分轨产物位置 / 强制重分（清理流程里改名参数）
python3 scripts/audioclean.py run 素材.mp4 --stems force --stems-dir <目录>   # 指定分轨目录
python3 scripts/audioclean.py run 素材.mp4 --stems force --re-separate         # 忽略已有分轨，重分一次

# 中间文件：默认保留在 <源名>_work/；要清就明确说
python3 scripts/audioclean.py run 素材.mp4 --clean-temp                       # 跑完即删中间文件
python3 scripts/audioclean.py clean <目录> --yes                              # 事后清理（先列清单，走废纸篓）
python3 scripts/audioclean.py clean <目录> --what stems --yes                  # 连分轨一起清（谨慎）

# 只要人声/伴奏两轨
python3 scripts/audioclean.py run 素材.wav --stems force --two-stems vocals

# 保守处理（怕改坏）
python3 scripts/audioclean.py run 素材.mp4 --profile gentle --denoise 0.25

# 存档（保持原响度）
python3 scripts/audioclean.py run 素材.wav --profile archive

# 安装分轨环境（只需一次）
python3 scripts/audioclean.py bootstrap

# 小白入口：5 道选择题定位主线 + 声部声明示例
python3 scripts/audioclean.py guide

# 听感访谈话术
python3 scripts/audioclean.py feedback-help

# 录制背景访谈话术
python3 scripts/audioclean.py context-help
```

### 多素材整理（分支 B，不做音频处理）

```bash
# 对齐算法自检（方向 + 归一化 + 大数值包络）
python3 scripts/material_organize.py self-test

# 波峰对齐（临时目录默认建在素材所在目录）
python3 scripts/material_organize.py align <素材文件...或目录> --work "<素材目录>/_整理工作"

# 定位歌曲分段（产出 cut_points.json，可手工改）
python3 scripts/material_organize.py segments --work "<素材目录>/_整理工作" --min-sec 25 --gap 6

# 预览分组（不裁切）
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles

# 执行按歌分组裁切
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles --run
```

### 多源择优合成（分支 C，要改声音）

```bash
python3 scripts/multisource_master.py self-test
python3 scripts/multisource_master.py analyze --work "<素材目录>/_master" <素材...>
python3 scripts/multisource_master.py stems   --work "<素材目录>/_master" <素材...>
python3 scripts/multisource_master.py select  --work "<素材目录>/_master"
python3 scripts/multisource_master.py master  --work "<素材目录>/_master" \
  --out "<歌曲目录>/<歌曲名>_母带_多源择优.wav" --lufs -11 --compare-single
# 手工指定某声部来源：在 select / master / run 上加 --map drums=02_vertical
# 人声偏硬：--vocal-soften 1.5 --glue-ratio 1.3
# 仅人声略靠前（不改音色）：--vocal-gain -1.2
# 一键跑完：multisource_master.py run --work "<素材目录>/_master" <素材...> --compare-single
```

### 指定声部合成（分支 E，用户声明声部）

```bash
python3 scripts/stem_assign.py guide                                  # 小白引导
python3 scripts/stem_assign.py template <文件...>                     # 生成填空声明表
python3 scripts/stem_assign.py parse --declare "鼓=a.wav 贝斯=b.wav" --files a.wav b.wav
python3 scripts/stem_assign.py run --declare "鼓=a.wav 贝斯=b.wav" --files a.wav b.wav \
  --out "<原素材目录>/声明合成_成品.wav"
# 同一声部按比例分布：--declare "鼓 = 底鼓.wav 60% + 吊镲.wav 40%"
# 择优选一条：      --declare "鼓 = 鼓麦A.wav + 鼓麦B.wav 择优选一条"
# 底稿补齐缺声部：  --declare "鼓=a.wav 底稿=现场混音.wav"（需 bootstrap 分轨环境）
# 结构化清单：      --manifest map.json；只预览：--dry-run
```

### 视频歌词生成（分支 D，不改声音）

```bash
python3 scripts/video_lyrics.py self-test
python3 scripts/video_lyrics.py fetch --title "歌名" --artist "原唱"
python3 scripts/video_lyrics.py build <视频> --lyrics <歌词文件>
python3 scripts/video_lyrics.py build <视频> --title "歌名" --artist "原唱" --ass
python3 scripts/video_lyrics.py build <视频> --lang zh   # 最后兜底：全文识别
python3 scripts/video_lyrics.py build <视频> --title "歌名" --artist "原唱" --asr-extra <旧的asr_cache.json>  # 粤语交叉校对
```

---

## 参数决策表

| 情况 | 参数 |
|---|---|
| 只想改善整体、不冒险 | `--profile gentle --denoise 0.25` |
| 明显糊成一团、要分层次 | `--stems force` |
| 只想分离某个声部 | `--stems force --extract piano` 或 `--two-stems vocals` |
| 分轨后有"乐器忽有忽无"的幻觉感 | 降低分轨权重 `--stems-weight 0.6`（更多保留原混合） |
| 想单独拿某一轨练琴/做伴奏 | 分轨默认就落盘在 `<源名>_stems/`（`stems.json` 记来源与模型），直接取用 |
| 降噪后出现水声/金属味 | `--denoise 0.3` 或更低 |
| 发社交媒体（默认） | `--destination social --master on`，统一到 -14 LUFS |
| 教学/培训交付 | `--destination teaching`（-16 LUFS） |
| 只清理、不要母带/不要提响度 | `--master off`（目标 = 清理后实测响度，不做压缩） |
| 存档不再加工 | `--profile archive` |
| 想保留开场说话 | `--mute-scope none` 或 `--feedback "保留开头"` |
| 去掉结尾讲话 | `--feedback "结尾有人在说话"`（会自动分轨，用人声轨确认） |
| 头尾的人声都想清（音乐保留） | `--feedback "去掉头尾一些人讲话的声音"` 或 `--mute-scope head-tail` |
| 纯器乐 / FREE JAM / 没有演唱 | `--mute-scope none`（禁止把乐器误当人声压掉），低 SNR 时配 `--stems-weight 0.6` 保留更多原混合；单声道异常时改用 `--stems off` |
| 人声要突出一点 | `--vocal-boost 2.5`（只提 vocals 轨，乐器不动） |
| 人声忽大忽小、要压住并提响度 | `--vocal-comp medium --vocal-boost 3`（仅 vocals 轨 3:1 压缩 + makeup 抬响度，乐器动态不动；档位 off/light/medium/strong） |
| 人声整句忽大忽小 / 开头一段明显小声，要整体平衡 | `--vocal-level medium`（仅 vocals 轨按乐句电平做慢速增益骑行：补小声句最多 +12dB、压过响句最多 −3dB，静音不抬底噪，再接 `--vocal-comp medium`；档位 off/gentle/medium/strong）。人声只需「稍微突出一点点」时调高 `--vocal-level-db`（如 −17.5），比加大 `--vocal-boost` 更有效（前置增益会被均衡器抵消） |
| 整体前小后大 / 各段忽大忽小、乐器也不均 | `--section-level auto`（默认开启，=medium，±4dB 慢速段落电平均衡，消除前后落差、静音不抬底噪；档位 gentle/medium/strong/off） |
| 人声某个字/某一句还要更响（如开头三个字） | `--vocal-boost-region 63.15-65.95:4`（START-END:dB，仅 vocals 轨该时段额外线性增益，两端 60ms 淡变，可重复传多段）；配合 `--vocal-level medium --vocal-comp medium` 使用 |
| 只给人声加一点混响 | `--vocal-reverb -15`（湿声 dB，只作用 vocals 轨，不糊乐器与底噪） |
| 用户明确说人声跑调/音不准/要修音高 | `--pitch-correct medium`（只动 vocals 轨；轻微 `gentle` / 强 `strong`；`--feedback "人声跑调，帮我修一下音高"` 也能触发；按调式吸附加 `--pitch-key C --pitch-scale major`） |
| 用户没说音高问题 | **不要开启** `--pitch-correct`（默认关闭；原唱可能故意走音/有颤音） |
| 修完觉得机械味/电子味重 | 降档 `--pitch-correct gentle`（保留更多自然颤音/滑音），或改用调式吸附减少大跳 |
| 先试听音频再合成视频（视频必走，音频无需） | 第一步 `run` 默认只出 `<原名>_clean.wav`（`--audio-only` 可省略）；用户确认后第二步 `audioclean.py mux <原视频> <确认的_clean.wav> --out <输出目录>` 原样贴回画面 |
| 只要"一点点"嗡嗡声/只削轻微 | 原话带上「一点点 / 稍微」——引擎会把强度降到 0.42 倍 |
| 只想稍减房间反射（不抹干） | `--tune '{"dereverb":true,"dereverb_amount":0.15}'`（0.05–0.6；只作用 300Hz 以上） |
| 反射很重、要更彻底 | `dereverb_amount` 0.3–0.4，或改用分离式去混响模型（Tier 2） |
| 嗡嗡声很明显，想彻底压 | 原话带上「很明显 / 很严重」——强度升到 1.3 倍 |
| 用户说"嗡嗡声别动了" | `--hum off`（连工频陷波一起关掉） |
| 第二轮微调（听了报告后） | 用报告面板生成的 `--tune '<JSON>'`，比再传一遍原话准 |
| 前后段差别大（副歌轰/主歌空） | 默认已开（`--dynamic-tone auto`）；想更狠用 `strong` |
| 不想让处理随时间变 | `--dynamic-tone off`（整首一条静态曲线） |
| 停顿处有杂音/串音、尾音拖 | `--expander on`（或原话「间隙有杂音/串音」）；要保留原始氛围就 `--expander off` |
| 发社交媒体 / 要统一响度提响度 | 默认已做（`--destination social --master on`）；`--master medium` 空间感更强 |
| 只清理、不要 Master、不要提响度 | `--master off`（目标 = 清理后实测响度） |
| 段落切得太碎/太粗 | `--section-sec 2`（默认）→ 4 更粗；1 更细（代价是段更多） |
| 分轨很慢 | `--device mps`（Apple Silicon）/ `--device cpu` |
| 只要方案不落盘 | `--dry-run` |
| 批量重跑覆盖 | `--force` |

---

## 引擎怎么想（判断依据）

完整知识见 `references/mixing-playbook.md`，这里只列**必须知道的硬规则**：

1. **不预设问题**。没有 hum 就不加陷波，20–40Hz 干净就不加高通。
   实测素材 50Hz 突出度只有 +0.3dB，硬加陷波会挖掉贝斯基频。
2. **窄峰先问"这是不是一个音"**。40–400Hz 的窄峰若落在十二平均律 ±40 音分内，
   判为乐器基频，**禁止静态陷波**（实测 82/88/94/105/246Hz 全是音阶）。
3. **噪底必须用谱域最小统计**。全程演奏的素材没有静音段，帧 RMS 百分位会把
   「最轻的演奏」当噪声，SNR 低估十几 dB，降噪强度被错误推高。
4. **降噪在 EQ 之前**。噪声轮廓来自原始信号；先 EQ 会让掩码失配，
   提亮频段被当信号放过、衰减频段被过度压制。
5. **减法优先**。"闷"的主因通常是 80–300Hz 过量，不是高频不足。
   只提亮会得到"刺耳的闷声"。总提升 ≤ +6dB、总衰减 ≤ −9dB。
6. **底噪不干净就不加空气感**。SNR < 38dB 时提升 11kHz 以上等于放大嘶声。
7. **响度要两遍**。EQ/降噪会改变整体能量，一次算好的增益必然偏 1–3dB，
   必须渲染后测实际 LUFS 再补差值（否则目标 −16 会得到 −18）。
8. **去声音不裁时间**。长度一个样本都不动，淡变 40ms 防咔哒。
   但更重要的是**只压该压的那一轨**：讲话段压 vocals / other，
   drums/bass/guitar/piano 原样保留 —— 否则"开头有伴奏+有人说话"会被整段抹平。
9. **分轨路径分三层，各管各的**（曾踩过的坑：只在每轨做 EQ，结果整体比 Tier0 还暗，
   因为「中高频缺失」这种全局问题被丢了；hum 陷波也没继承）：
   - 保底层（原混合 × 0.15）：gate + 卫兵链（高通/hum/共振）
   - 分轨层（Σ stem × 0.85）：gate + 卫兵链 + **该乐器音色 EQ** + 该轨电平
   - 总线（混音后一次）：**全局平衡 EQ** + 动态 EQ + 低频单声道化 + 总增益
10. **母带响度闭环，禁止为躲限幅而砍增益**。排练录音峰值因数高（鼓点/拍手尖峰），
    若按「峰值 + 目标增益 > 限幅阈值」就把整体增益一刀切退回去，响度会卡在
    −17~−18 LUFS、用户听感明显不足（实测踩过）。正确做法：由 lookahead limiter
    （`alimiter attack=0.5ms, level=false, limit=true_peak_limit`）管理瞬态尖峰，
    增益按 `target_lufs - 实测 LUFS` 给足（单次上限 +9dB 防放大爆音），
    编码后复测 LUFS，偏差 > 0.6 LU 再闭环补差（最多 2 轮）。
    **交付条件：实测响度距目标 ≤ 0.6 LU，且 True Peak ≤ -1.0 dBTP；
    响度不足一律视为未达标，不得交付。**
11. **分轨之后必须逐轨分析，否则等于套表**。每轨独立测：频段、频谱重心、
    噪底/SNR、工频突出度、<80Hz 能量占比、活跃度。处方只从这些数字里来。
    - "150–300Hz 堆积"是**总线**的事：整曲如此时每轨看也都如此，
      6 轨各削 3dB + 总线再削 3dB，中低频会被直接挖空。
      分轨层只抓「相对本轨自身频谱趋势」的异常隆起。
    - 分轨层与总线同向节点重叠时，分轨层只补「本轨特有部分」（×0.35）。
12. **"嗡嗡声"先判性质，再决定动作**。实测 50/60Hz 无突出 → 不是电源哼声，
    真正的隆起常常在 80–150Hz（PA 低频 + 房间增益）。
    此时做工频陷波会挖掉贝斯基频；正确做法是在实测隆起处做宽 Q 温和收束。
    用户说"一点点/稍微"时强度降到 0.42 倍（只削最突出的谐波、深度收敛）。
13. **一首歌不是均匀的，静态 EQ 一定一头对一头错**。副歌低频爆发、主歌安静、
    间奏只剩贝斯时，同一组参数会让"副歌轰、主歌空"。所以按 1s 步长扫全程，
    切成若干段（默认 min 4s、最多 24 段），每段只按「相对整首的频段偏离」做
    ±2.5dB 内的 4 带微调；单段变化受步进限制（≤1.5dB）、边界 0.6s 斜坡，
    免得声音"跳"。**安静段不准提亮**（那是放大嘶声），**也不准削薄低频**。
    这就是「秒级到数秒级跟随」，不需要精细到每一帧。

14. **头尾处理要分清"讲话 / 掌声 / 音乐"**。只按总电平判会失败——掌声往往比演唱还响。
    用分轨能量曲线判三件事：人声在不在（vocals 绝对电平 vs 本轨噪底）、
    音乐在不在（乐器 4 轨绝对电平）、有没有环境声（other）。
    三种落法：只在人声 → 压 vocals+other；有音乐 → **只压人声，音乐一条轨都不动**；
    真正空白 → 才整段归零。**没有分轨就不做任何整段静音**，宁可不动也不误杀。
    另外 music_span 的终点是回溯 1.5s 给的，评估尾段要 trim 掉开头那段余音。

15. **下扩展器（expander）和谱门限降噪是两码事，别混用**。降噪在频域按噪声轮廓做掩码，
    对付"持续的宽带底噪"；expander 在时域按整体电平做增益，低于阈值按比例压低，
    对付"乐器停下来的尾音残响 / 段落间漏进来的串音 / 话筒常开的房间底噪"。
    它比一刀切静音更"音乐"——声音是慢慢收进去的，不掐掉自然衰减。
    只在**总线**上做一次（逐轨各做一次会叠成 6 倍，同段落动态）。
    触发看 SNR/动态范围：SNR<35dB 或 DR<20dB 才启用，否则宁可不动，
    避免把正常的轻声演奏也压下去。

16. **母带只动整体：母线压缩 + 响度定标 + 真峰值限幅，三者都落在最终交付文件上**。
    母带里**不许做修复**（降噪 / 陷波 / 去混响 / 静音属于清理阶段），
    **不许加空间**（混响与立体声宽度属于**混音**阶段）。
    混音空间排在**静音之后**：先静音再进混响延迟线，否则头尾讲话的尾巴会漏进演奏段
    （实测泄漏量很小 —— 把讲话抬高 30dB 后演奏段开头也只多 +0.02dB —— 但职责必须分清）。
    立体声宽度用 Mid/Side，只放大 Side 不动 Mid，保单声道兼容。
    真峰值用**过采样限幅**（4 倍过采样 + `alimiter` + latency 补偿），不是采样峰值；
    最终要封装成有损 AAC 的视频素材额外留 0.5dB 余量。
    **默认必须做 Master**（发社交媒体统一到 -14 LUFS）；只有用户明确说
    「只清理、不要 Master / 不要提响度」时才 `--master off`，此时目标以**清理后实测**为准。
    **母带可独立重跑**：`run --stage clean` 出定稿文件，`audioclean.py master <定稿>` 只做母带，
    换响度目标 / 换交付平台都不必重跑分轨与清理。

17. **去混响有三条硬约束**：① 只在总线做一次（逐轨做会叠 6 层、把尾音切碎）；
    ② 只作用 **300Hz 以上**（低频是直达声与贝斯基频，全频段谱减会把低频抽薄、变空洞）；
    ③ 两声道共用同一个 Mid 掩码（各自独立算会让尾音左右衰减不一致、声像漂移）。
    实现是"50ms 延迟 + 0.3s 余响"的谱减，**只能压尾巴的绝对能量，不会改变直达/反射比**
    ——实测密集连续演奏里，tail 与 direct 几乎同比例下降（各约 -0.7dB），比值只改善 0.2dB。
    所以强度必须保守（默认 0.35，"一点点" 0.15）：加大强度的第一后果是音色变闷，
    不是"更干"。真要彻底去反射，得上分离式模型（Tier 2），不要靠把 amount 拉满。

---

## 输出物

**默认全部落在源文件所在目录**（`--out` 可改；指定后分轨与中间文件一起跟过去）。

```
<结果根>/<原名>_clean.<ext>            # 成品：纯音频直接是 .wav；视频第一阶段只出 .wav，
                                      # 用户确认后 mux 才生成 <原名>_clean.mp4（画面 -c:v copy）
<结果根>/<原名>_premaster.wav          # 清理定稿（float WAV，母带阶段的输入）—— 必留
<结果根>/<原名>_premaster.stage.json   # 交接单：定稿路径 / 目标 / 实测 / 分轨目录
<结果根>/<原名>_clean.master.json      # 母带记录（每轮闭环、最终 LUFS / dBTP）
<结果根>/<原名>_stems/                 # 分轨产物：6 个 <声部>.wav + stems.json 清单 —— 必留
<结果根>/<原名>_work/                  # 临时/中间文件（渲染裸流、未达标 .rejected）——
                                      # 按素材独立成目录，默认落在素材原目录，指定目录时也在其下按素材建目录
<结果根>/<原名>_clean.report.html      # 主报告（每次必出）：能看、能听、能调
<结果根>/<原名>_clean.report.json      # 全量技术记录（参数/检测值/EQ/校验/调参记录）
<结果根>/<原名>_clean.report.md        # 人读摘要（适合贴进聊天）
```

### HTML 报告是「固定模板 + 数据填充」

版式、CSS、交互全在 `templates/report.template.html`；`report_html.py` 只负责算数据、
填 `{{占位符}}`。因此：

- 改版式/加图**只改模板**，不用碰 Python；
- **加新乐器/新分轨不用改任何代码**——声部卡片、声部滑杆、逐轨表都从实测数据长出来
  （`stem_profiles` 里有什么就画什么，未知声部退化成 `--tune.stem_gain_db` 精确通道，
  不会硬编一句引擎听不懂的口语）。

报告固定七个部分（分轨在前、总线在后，其余折叠进附录）：

| 区块 | 图/表形态 | 回答什么 |
|---|---|---|
| 一 结论 | 指标卡 + LUFS 响度尺（处理前/后/目标刻度，贴太近就合并成一句） | 成不成 |
| 二 各轨处理 | **逐轨卡片**：电平条 + RMS/SNR/重心 + <80Hz 占比条 + 「做了什么」一行 + EQ/问题 chips；人声卡额外标「说话段压 -80dB」 | 每一轨各自动了什么 |
| 三 总线处理 | **EQ 曲线**（0 线 + 节点标注 + 陷波虚线 + 调参预览 + 段落浮动包络）+ 处方 chips | 合起来之后统一动了哪些频段 |
| 四 频段平衡变化 | 双条对比 + ΔdB | 平衡改善了没有 |
| 五 段落动态 | **段落条**（高度=电平）+ **4×N 热力图**（每段每带增益） | 哪个时间点做了什么、为什么 |
| 六 结构与去人声 | **时间轴**（演奏段 + 紫色斜纹=只压人声 + 橙色斜纹=整段归零） | 讲话怎么去的、音乐留没留 |
| 七 局限与复听 | 警示框 + 四条复听 | 还差什么、怎么验 |
| 附（折叠） | 十维覆盖 / 编号动作 / 逐条依据 / 原始诊断 | 要查细节时展开 |

右侧常驻**调参面板**：滑杆拖动 → EQ 曲线/听感句子/`--tune` JSON/命令同步更新 →
「生成下一步提示词」弹窗（复制 / 下载 .md）。滑杆与引擎维度严格一一对应，
不出现"调了但引擎不认识"的控件。

**一键「生成报告图片」（离线 Canvas，无外链）**：右上角按钮生成**单页一张**适合手机查看的
垂直长图 PNG（720px 宽，可预览并直接下载）。一页内自上而下依次呈现
① 结论（指标卡 + 重点改动优先）、② 分轨各处理（逐轨电平条与实测处方）、
③ 总线处理（总线 EQ 响应曲线 + 关键动作）、④ 频段变化（合并大组前后对比，省略细节频段）、
⑤ 段落动态处理（段落电平与增益热力图 + 结构时间轴）、⑥ 局限（有局限则直接写明结论）。
图片**默认匿名**：只挑重要实测结论，剔除本地绝对路径、录制背景自述、反馈原文与邮箱/手机号；
底部左侧放 Skill 仓库链接 `https://github.com/govo/audio_clean_skill`，
右下角放该仓库二维码（运行时离线生成并内嵌，扫码即可打开 Skill）。

**长度与速度契约（硬性）**：输出音频样本数与输入完全一致，**播放速度绝对不变**；
视频回封以视频流时长对齐（`apad` + `-shortest`），且必须按裸流真实采样率/声道数读取。
每一条输出都要通过「长度校验 ✅ / 速度 ✅ 不变 / 自然度 ✅」，不通过不得交付；
交付采样率必须与原素材一致（单独母带按交接单还原）。
不建议用其它工具再裁切，否则回贴时间轴会偏。

**落盘契约（硬性）**：
- 结果、分轨、定稿、临时文件**默认全部建在源素材所在目录**（常是外接硬盘），不占系统盘、不落 `/tmp`；
  `--out` / `--stems-dir` / `--work` 可显式改位置，但也应指向源盘。
- **临时文件必须按素材独立建目录，禁止平铺**：默认 `<素材目录>/<源名>_work/`；
  即使指定 `--out` / `--work` / `--out-dir`，也在指定目录下按素材名（以及输入目录的相对结构）
  建立 `<源名>_work/` 等对应子目录，再放裸流、解码中间文件与未达标 `.rejected`。
  多素材流程（整理 / 多源母带 / 声明合成）同理：共享工作根下按每个素材名建子目录，
  跨步骤清单（如 `alignment.json`、`selection.json`）方可留在工作根。
- **分轨是全程产物，必须落盘并保留**：跑完立刻写成 `<结果根>/<源名>_stems/`（6 个 `<声部>.wav` +
  `stems.json` 清单）。之后换权重、重跑母带、声明合成一律复用该目录；**默认不重跑分轨**
  （清单校验通过就复用，`--re-separate` 才强制重分）。
- **清理后的结果必须保留**：`<名>_premaster.wav`（定稿）与母带成品都不许删——用户要听最终结果。
- **中间文件默认也保留**（`<名>_work/`）；只有用户明确要求才清理：运行中加 `--clean-temp`，
  或事后 `python3 scripts/audioclean.py clean <目录> --yes`（先列清单、需确认、走系统废纸篓）。
  **禁止在用户没有明确要求时删除任何产物。**

## 分层能力与降级

| 层级 | 能力 | 依赖 |
|---|---|---|
| Tier 0 | 去 hum/drone/hiss、EQ、动态 EQ、响度、视频回封（**做不了"只去人声"**，也不整段静音） | ffmpeg + numpy/scipy（开箱可用） |
| Tier 1 | 6 分轨（drums/bass/other/vocals/guitar/piano）+ 逐轨修复 + 重混 | BS-RoFormer `bs_6stem`（`bs6_legacy` 原生推理，`bootstrap` 一键装；`htdemucs_6s` 需显式回退） |
| Tier 2 | 额外乐器模型（UVR/MDX） | `bootstrap --extra`（audio-separator） |
| 音高修正 | 人声轨（vocals）音高修正（WORLD 声码器：harvest/CheapTrick/D4C） | toolenv 内的 `pyworld`（`bootstrap` 一并安装；缺失时只跳过音高修正并在报告写明） |

任一层失败自动回退上一层，并在 report 的「局限与风险提示」里写明未做到什么、为什么。
**不要把降级说成成功**。

## 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `找不到 ffmpeg` | `brew install ffmpeg` |
| `未找到分轨后端` | 跑 `python3 scripts/audioclean.py bootstrap`；BS-RoFormer 模型缓存在 `AUDIOCLEAN_MODEL_DIR`；demucs 回退可设 `AUDIOCLEAN_DEMUCS` |
| 分轨很慢 | 首次要下模型；之后用 `--device mps`；长素材可 `--stems off` |
| 输出没变短但"感觉不对" | 看 report 的频段表；多半是降噪过强或提升过量，调 `--denoise` |
| 视频没声音 | 容器不支持（如 webm 里放 aac）→ `--audio-codec libopus` |
| 长度校验 ❌ | 源文件 VFR/时长异常；用 `--debug` 看日志，报告里会写明偏差 |
| 批处理中断 | 单个失败不会中断整批；看最后汇总的失败列表 |
| 报告说「人声音高修正未生效」 | 看原因：① 缺 pyworld → `python3 scripts/audioclean.py bootstrap`；② 没检测到演唱音高（纯器乐/无人声）或人声本来就在调上 → 属正常，不假装修过；③ 未走分轨 → 加 `--stems force` |
| 音高修正后听着像机器人/电子味 | 降档到 `--pitch-correct gentle`；或只对局部跑调段处理；原唱故意走音/蓝调滑音时不要开启 |

## 交付前自检

- [ ] 开工前已问「发到哪里」「要不要 Master」；发社交媒体默认 Master + -14 LUFS，用户说只清理则不提响度
- [ ] 视频素材已走两阶段：`run` 只出 WAV 给用户确认，确认后才 `mux` 回封视频；纯音频素材已直接交付成品
- [ ] 长度校验 ✅ 且「速度 ✅ 不变」（禁止任何变速；不得因声道/采样率声明错位导致音频变慢/变快；交付采样率与原素材一致）
- [ ] 自然度 ✅（频谱重心/倾斜/谱相关未越过护栏；若触发保真档重做，以最终报告 `naturalness_check` 为准）
- [ ] `.report.html` 已生成，双击能开（file:// 下不报错），曲线/时间轴/声部卡片有内容
- [ ] 附录里「处理了 N 维」没有该做却标成"无需处理"的项
- [ ] Master 打开时实测响度与目标偏差 ≤ 0.6 LU、True Peak ≤ -1.0 dBTP（不许为躲峰值砍增益导致响度不足）
- [ ] 没有"压人声边界咔哒"（40ms 淡变，仍建议听 0–5s 和最后 5s）
- [ ] 讲话没了，但同段的伴奏/掌声**还在**（这是最关键的一条，别把音乐一起抹了）
- [ ] 低频降了但没变空洞
- [ ] 中高频相对抬了但没变刺
- [ ] report 里的警告已转述给用户
- [ ] 若走了分轨：把「逐轨分析」表的关键行讲给用户听（证明是按实测处理）
- [ ] 人声音高修正只应用户明确要求开启；若做了，报告里已核对 vocals 轨音准偏差（前→后）与「只动 vocals 轨」说明，未生效原因已如实转述；没要求时报告中无音高修正记录

### 若走的是分支 B（多素材整理）
- [ ] `self-test` 通过，`align` 未解决数为 0，主时间轴由时间戳录音拼接（若有）
- [ ] 分段表已交用户核对，机位分组已核对
- [ ] 输出在原素材所在盘，原素材只读；目录里没有分轨/音频处理产物
- [ ] `00_整理清单.md` 说明了各组素材与未覆盖机位的客观原因

### 若走的是分支 C（多源择优合成）
- [ ] `self-test` 通过，`analyze` 最大偏移 ≤0.15s
- [ ] 逐轨来源已交代清楚，输出响度/真峰值/时长达标，已给 A/B 对比版

### 若走的是分支 D（视频歌词生成）
- [ ] 来源优先级没有被跳过；LRC/SRT/TXT 及 `_report.json` 齐全，时间码不越界不重叠
- [ ] 逐行核对最长行时长与间奏留白（无单行跨十几秒空白），粤语/口音建议两套识别交叉校对

### 若走的是分支 E（指定声部合成）
- [ ] 开工已交底，且先展示了「声部声明确认表」并得到用户确认（改口后重新确认）
- [ ] `parse` 无未处理的 errors；warnings 已逐条告知用户
- [ ] 成品各声部来源与确认表一致，未声明声部留空且已如实说明
- [ ] `<成品>_assignment_report.json` 齐全（声明原文、来源、对齐偏移、电平、响度、降级说明）
- [ ] 输出与原素材同盘、原文件只读；时长与主轴一致
