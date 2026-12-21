---
name: band-live-audio-cleaner
description: 四条主线：①「音频清理」——清理乐队现场录音/录像的环境嗡声、低频轰鸣、频段失衡与头尾非演奏杂音（说话、调试、走动），接受音频或视频的单文件或目录，输出与原素材严格等长的音频或视频（画面原样复制），长度不变以便回贴原时间轴；需要时先做 6 分轨（htdemucs_6s）逐轨分析按实测开处方再重混，按 1 秒步长做时变均衡，支持按听感描述定向优化，能区分电源哼声与低频隆隆。②「多素材整理」——把同一场排练/演出的多个机位视频与多条独立录音按音频波峰对齐、识别 AB Roll 与重复机位、定位歌曲分段、按歌分组裁切并统一命名，不做分轨、不做任何音频处理，只按时间码截取原始素材供视频剪辑。③「多源择优合成」——从同一首歌的多个机位/录音里客观体检后择优单源或 6 分轨逐声部择优重组，再 Master 并提响度，输出干净丰满的成品音频。④「视频歌词生成」——按「用户给歌词 → 按歌名/原唱搜索同步歌词 → 试识别反查已知歌曲歌词 → 最后才全文识别」的优先级生成适用于视频剪辑的 LRC/SRT/ASS 歌词。当用户提到现场录音/排练录像/演出录像、嗡嗡声、底噪、嘶声、闷/轰/糊/刺、听不清、人声/鼓/贝斯被盖住、去掉头尾说话声、分轨、混音清理、录音救回来时使用主线①；当用户提到多机位、AB Roll、多素材整理、分清哪些是哪些、按歌分组、对轨、剪辑素材整理、把空白裁掉、统一文件名时使用主线②；当用户提到从多个视频/录音里抽出更好的音频、共同合成、择优、Master、提高响度时使用主线③；当用户提到给视频做歌词、歌词字幕、同步歌词、按歌名找歌词、识别歌词时使用主线④。
---

# 乐队现场录音清理与素材整理

本 Skill 有**四条独立主线**，先分清再动手，绝不能混用：

| | 主线 A：音频清理（下文主体） | 主线 B：多素材整理（[分支 B](#分支-b多素材整理剪辑素材整理)） | 主线 C：多源择优合成（[分支 C](#分支-c多源音频择优合成--master)） | 主线 D：视频歌词生成（[分支 D](#分支-d视频歌词生成)） |
|---|---|---|---|---|
| 场景 | 单条素材声音不好听 | 多个机位 + 多条录音混在一起，要做视频剪辑 | 已对齐的同源多份音频，要一条更好听的成品 | 要给视频配歌词/字幕 |
| 核心 | 分轨 → 逐轨修复 → 重混 | 波峰对齐 → 定位歌曲 → 按歌分组裁切 → 统一命名 | 客观体检 → 择优单源或逐声部择优重组 → Master 提响度 | 用户歌词 → 搜真歌词 → 识别反查 → 全文识别 |
| 声音 | **要改**（这是目的） | **绝对不改** | **要改**（这是目的） | 不改声音，只出时间轴文本 |
| 分轨 | 常用 | **禁止** | 常用（逐声部择优） | 不涉及 |
| 输出 | 与原素材严格等长 | 按歌裁短、去掉空白 | 一条成品音频（可附 A/B 对比版） | LRC / SRT / ASS / TXT |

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
> 合成后必须 Master 并用 ffmpeg 两遍 loudnorm 定响度，同时给 A/B 对比版让用户听。
>
> 主线 D 核心立场：**真歌词优先于机器识别**。实测 Whisper 会把「鼓点」听成「古典」，
> 所以只要能搜到同步歌词就绝不用识别全文顶替；识别只用来「确认这是哪首歌」或最后兜底。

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

**组合诉求的常见顺序**：先 B（整理分组）→ 再 C（为某组做成品音频）→ 再 D（为该视频做歌词）。
一轮只走一条主线，不要在同一轮里既"禁止音频处理"又做合成。

**不用**：
- 多轨分轨录音（棚内混音）——那属于混音工程，不是"清理"
- 要求把单声道手机录音变成录音棚品质——物理上做不到
- 需要重新编曲、替换音色、变速变调
- 两类诉求同时出现 → 先做整理（分支 B），再做清理（主体），不要混在一轮里

---

## 工作流（严格按顺序）

### 第 0 步：先问听感 + 录制背景（最重要，别跳）

**在跑任何命令之前，先问用户 1–3 个问题**，并鼓励用大白话：

1. 「最困扰你的是哪种感觉？」——闷/糊、轰隆隆、刺耳、嘶声、底噪、人声听不清、鼓不实、声音发远、没层次
2. 「有没有必须去掉的内容？」——开场说话、调试声、掌声、某段闲聊
3. 「这条素材拿来做什么？」——教学复盘 / 直接发布 / 存档（决定目标响度）

把用户原话**原样**传进 `--feedback`，不要自己翻译成术语。
用户说「你看着办」就直接自动模式，不要追问。

**再补一句录制背景**（决定整条策略基调，也写进报告留痕）：

> 「这是什么内容、怎么录的、用什么设备离多远、环境如何、用途？」
> 例：`手机直录的网课，室内有空调，用于复盘` / `乐队现场，专业麦现场拾音，结尾有掌声`

传进 `--context`。背景不推翻客观测量，只微调方向：
- **纯内录** → 降噪减半、不去混响（内录底噪少、无房间反射）
- **手机/机内麦直录** → 降噪收敛 70%、母带 glue 关闭（底噪藏在压缩里，狠降易出水声）
- **现场远距离拾音 / 空旷回声环境** → 去混响 + 低频单声道化积极
- **乐队现场/排练** → 建议分轨；**发布** → 目标响度提到 -14 LUFS；**存档** → 保持原响度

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
python3 scripts/audioclean.py run "<输入>" --out ./cleaned --feedback "<用户原话>" --dry-run
```

确认「方案」那行是否符合预期（降噪强度、HPF、EQ 段数、只压人声/归零区间）。
有明显不对就调参数（见下方决策表），别硬跑。

> `--dry-run` **只预演整体（Tier 0）方案**——逐轨分析必须先分轨才能做，
> 而 dry-run 不跑分轨。要看逐轨处方，就正式跑一次（分轨 + 分析 + 处理），
> 日志里的「逐轨分析」表就是证据。

### 第 3 步：正式处理

```bash
python3 scripts/audioclean.py run "<文件或目录>" --out ./cleaned --feedback "<用户原话>"
```

- 单文件 → 输出 `<out>/<原名>_clean.<ext>`
- 目录 → 递归处理，保持相对目录结构，单文件失败不中断整批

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

1. 看输出的「校验」行：长度一致 + 响度是否达标
2. **打开 `<输出>.report.html`** —— 这是主报告：十维覆盖网格 + EQ 曲线 + 频段对比 +
   结构时间轴 + 逐轨卡片 + 处理清单（每条带"凭什么"）+ 可以试听的成品
3. 需要时打开 `.report.md` / `.report.json`（前者适合贴进聊天，后者给机器读）
4. 把报告里「局限与风险」的内容转述给用户（尤其降噪过度、削波、未分轨）
5. 提示用户按「复听建议」听四个点

### 第 5 步：按反馈迭代（用报告里的面板，不要凭感觉猜参数）

处理一次不可能刚好合听感。用户说"还是闷"时，**不要把同一句话再传一遍**——
上一轮已经按这句话做过一次乘数修正，再传是重复叠加。

正确做法：打开 HTML 报告 → 右侧面板拖到想的档位 → 点「生成下一步提示词」→
拿到的提示词里已经有：素材路径、上一轮做了什么、本轮改哪几档、可直接执行的命令。

```bash
# 报告面板给出的精确调参（优先级高于 --feedback）
python3 scripts/audioclean.py run 素材.wav --out ./cleaned --force \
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

---

## 分支 B：多素材整理（剪辑素材整理）

> **硬边界（违反即错）**：不做分轨、不做降噪/EQ/响度/去混响、不生成任何音频处理产物。
> 只按时间码从原素材截取，视频保留原音轨（重编码只为精确起点）。原素材只读。
> 完整原理与踩坑见 `references/material-organization.md`。

### 第 B0 步：先确认意图与落盘位置

动手前用一句话说清：做什么、产物类型（按歌分组的素材目录）、会动哪些文件。
**临时目录和输出必须建在原素材所在目录**（常是外接硬盘），不在当前工程目录、不占系统盘；
默认脚本就会这样做，也可用 `--work` 显式指定。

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

- 用 `htdemucs_6s` 对每个源做 6 分轨（drums / bass / other / vocals / guitar / piano）。
- 逐声部按 `0.55×活跃电平 + 0.45×SNR − 削波惩罚` 打分，选最优来源，产出 `selection.json`。
- **不做盲目平均**：同源不同机位存在亚毫秒时差，平均会梳状滤波；逐轨硬选最稳。
- 若某轨 measured 与听感不符（例如想要竖屏的鼓底鼓），用 `--map drums=02_vertical` 手工覆写。

### 第 C3 步：重组 + Master + 提响度

```bash
python3 scripts/multisource_master.py master --work "<素材目录>/_master" \
  --out "<歌曲目录>/<歌曲名>_母带_多源择优.wav" --lufs -11 --tp -1.0 --compare-single
```

- 重组各声部最优来源 → 28Hz 高通去隆隆 → 轻胶水压缩（2:1）→ 轻微立体声宽度 →
  **ffmpeg 两遍 loudnorm**（默认 -11 LUFS / -1.0 dBTP / LRA 11；发布用 -14，剪辑用 -11）。
- `--compare-single` 同时输出响度对齐后的「最佳单源」版，方便用户 A/B 试听。
- 产出 `master_report.json`：逐轨来源、母带链、输入/输出实测响度。
- 响度精度必须用 ffmpeg ebur128 / two-pass loudnorm，不用自算 LUFS 定增益。

### 第 C4 步：验收

- [ ] `self-test` 通过，`analyze` 最大偏移 ≤0.15s
- [ ] `selection.json` 的逐轨来源已讲给用户（证明是择优，不是随便选一条）
- [ ] 输出 LUFS 与目标偏差 ≤1 LU、真峰值 ≤ 目标；时长与原素材误差 <0.05s
- [ ] 频谱对比：成品相对最佳单源在高频/空气感、立体声宽度上确有改善（不是反而更闷）
- [ ] 已提供 A/B 对比版并说明各自差异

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
- 临时目录默认 `<视频目录>/_lyrics_work`，输出默认 `<视频目录>/<视频名>_歌词.{lrc,srt,txt}`。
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

# 标准清理（自动判断是否分轨）
python3 scripts/audioclean.py run 素材.mp4 --out ./cleaned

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
python3 scripts/audioclean.py run 素材.mp4 --out ./cleaned --force \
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

# 母带（最后的 glue 混响 + 立体声宽度 + 响度提升）
python3 scripts/audioclean.py run 素材.mp4 --master on      # 轻量 glue（默认）
python3 scripts/audioclean.py run 素材.mp4 --master medium  # 中等空间感（更明显混响+加宽）
python3 scripts/audioclean.py run 素材.mp4 --master off     # 不加混响/宽度（最保守）
python3 scripts/audioclean.py run 素材.mp4 --master auto    # 按实测底噪自动判断（默认）

# 明确要「结尾」的说话声消失（开头不动）
python3 scripts/audioclean.py run 素材.mp4 --feedback "结尾有人在说话" --mute-scope pre-roll

# 开头+结尾的说话声都去掉（只压人声，音乐与掌声保留；结尾仍需"人声还在"才动手）
python3 scripts/audioclean.py run 素材.mp4 --mute-scope head-tail

# 强制 6 分轨 + 点名声部
python3 scripts/audioclean.py run ./素材 --stems force --extract guitar,piano

# 分轨后把各轨 wav 留下来（练琴/做伴奏用）
python3 scripts/audioclean.py run 素材.mp4 --stems force --save-stems

# 只要人声/伴奏两轨
python3 scripts/audioclean.py run 素材.wav --stems force --two-stems vocals

# 保守处理（怕改坏）
python3 scripts/audioclean.py run 素材.mp4 --profile gentle --denoise 0.25

# 存档（保持原响度）
python3 scripts/audioclean.py run 素材.wav --profile archive

# 安装分轨环境（只需一次）
python3 scripts/audioclean.py bootstrap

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
# 一键跑完：multisource_master.py run --work "<素材目录>/_master" <素材...> --compare-single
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
| 想单独拿某一轨练琴/做伴奏 | `--save-stems`（输出到 `<输出名>_stems/`） |
| 降噪后出现水声/金属味 | `--denoise 0.3` 或更低 |
| 教学/培训交付 | `--target-lufs -16`（默认） |
| 网络发布 | `--target-lufs -14` |
| 存档不再加工 | `--profile archive` |
| 想保留开场说话 | `--mute-scope none` 或 `--feedback "保留开头"` |
| 去掉结尾讲话 | `--feedback "结尾有人在说话"`（会自动分轨，用人声轨确认） |
| 头尾的人声都想清（音乐保留） | `--feedback "去掉头尾一些人讲话的声音"` 或 `--mute-scope head-tail` |
| 只要"一点点"嗡嗡声/只削轻微 | 原话带上「一点点 / 稍微」——引擎会把强度降到 0.42 倍 |
| 只想稍减房间反射（不抹干） | `--tune '{"dereverb":true,"dereverb_amount":0.15}'`（0.05–0.6；只作用 300Hz 以上） |
| 反射很重、要更彻底 | `dereverb_amount` 0.3–0.4，或改用分离式去混响模型（Tier 2） |
| 嗡嗡声很明显，想彻底压 | 原话带上「很明显 / 很严重」——强度升到 1.3 倍 |
| 用户说"嗡嗡声别动了" | `--hum off`（连工频陷波一起关掉） |
| 第二轮微调（听了报告后） | 用报告面板生成的 `--tune '<JSON>'`，比再传一遍原话准 |
| 前后段差别大（副歌轰/主歌空） | 默认已开（`--dynamic-tone auto`）；想更狠用 `strong` |
| 不想让处理随时间变 | `--dynamic-tone off`（整首一条静态曲线） |
| 停顿处有杂音/串音、尾音拖 | `--expander on`（或原话「间隙有杂音/串音」）；要保留原始氛围就 `--expander off` |
| 声音发干、没空间感、太散 | `--master on`（或原话「太干/要空间感」）；`--master medium` 更明显；`--master off` 不加 |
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
10. **峰值保护**。重混后峰值可能超 0dBFS，先退增益再让 limiter 兜底，
    避免 limiter 硬压十几 dB 产生失真（宁可响度略低）。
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

16. **母带（mastering）是"加法"，去混响是"减法"，顺序不能反**。现场录音的混响是
    房间的、糊的、散的，先去混响（dereverb）削脏尾巴；最后一步才加**极轻**的母线
    glue 混响（Schroeder，湿声 -24dB ≈ 4%），让分轨重混后"各轨各说各话"的听感重新
    拢成一首。加多了会"假、糊"，所以默认 light、SNR<25dB 时干脆关掉（glue 会把底噪
    也糊一遍）。立体声宽度用 Mid/Side，只放大 Side 不动 Mid，保单声道兼容。响度提升
    沿用 target_lufs + 两遍校正 + limiter，不另设母带响度目标。master 只在总线做一次。

17. **去混响有三条硬约束**：① 只在总线做一次（逐轨做会叠 6 层、把尾音切碎）；
    ② 只作用 **300Hz 以上**（低频是直达声与贝斯基频，全频段谱减会把低频抽薄、变空洞）；
    ③ 两声道共用同一个 Mid 掩码（各自独立算会让尾音左右衰减不一致、声像漂移）。
    实现是"50ms 延迟 + 0.3s 余响"的谱减，**只能压尾巴的绝对能量，不会改变直达/反射比**
    ——实测密集连续演奏里，tail 与 direct 几乎同比例下降（各约 -0.7dB），比值只改善 0.2dB。
    所以强度必须保守（默认 0.35，"一点点" 0.15）：加大强度的第一后果是音色变闷，
    不是"更干"。真要彻底去反射，得上分离式模型（Tier 2），不要靠把 amount 拉满。

---

## 输出物

```
<out>/<原名>_clean.<ext>            # 成品（视频画面 -c:v copy 原样保留）
<out>/<原名>_clean.report.html     # 主报告（每次必出）：能看、能听、能调
<out>/<原名>_clean.report.json     # 全量技术记录（参数/检测值/EQ/校验/调参记录）
<out>/<原名>_clean.report.md       # 人读摘要（适合贴进聊天）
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

**长度契约**：输出音频样本数与输入完全一致；视频回封以视频流时长对齐（`apad` + `-shortest`）。
不建议用其它工具再裁切，否则回贴时间轴会偏。

## 分层能力与降级

| 层级 | 能力 | 依赖 |
|---|---|---|
| Tier 0 | 去 hum/drone/hiss、EQ、动态 EQ、响度、视频回封（**做不了"只去人声"**，也不整段静音） | ffmpeg + numpy/scipy（开箱可用） |
| Tier 1 | 6 分轨（drums/bass/other/vocals/guitar/piano）+ 逐轨修复 + 重混 | demucs（`bootstrap` 一键装） |
| Tier 2 | 额外乐器模型（UVR/MDX） | `bootstrap --extra`（audio-separator） |

任一层失败自动回退上一层，并在 report 的「局限与风险提示」里写明未做到什么、为什么。
**不要把降级说成成功**。

## 故障排查

| 现象 | 原因 / 处理 |
|---|---|
| `找不到 ffmpeg` | `brew install ffmpeg` |
| `未找到 demucs` | 跑 `python3 scripts/audioclean.py bootstrap`；或设 `AUDIOCLEAN_DEMUCS` |
| 分轨很慢 | 首次要下模型；之后用 `--device mps`；长素材可 `--stems off` |
| 输出没变短但"感觉不对" | 看 report 的频段表；多半是降噪过强或提升过量，调 `--denoise` |
| 视频没声音 | 容器不支持（如 webm 里放 aac）→ `--audio-codec libopus` |
| 长度校验 ❌ | 源文件 VFR/时长异常；用 `--debug` 看日志，报告里会写明偏差 |
| 批处理中断 | 单个失败不会中断整批；看最后汇总的失败列表 |

## 交付前自检

- [ ] 长度校验 ✅
- [ ] `.report.html` 已生成，双击能开（file:// 下不报错），曲线/时间轴/声部卡片有内容
- [ ] 附录里「处理了 N 维」没有该做却标成"无需处理"的项
- [ ] 响度与目标偏差 ≤ 1 LU
- [ ] 没有"压人声边界咔哒"（40ms 淡变，仍建议听 0–5s 和最后 5s）
- [ ] 讲话没了，但同段的伴奏/掌声**还在**（这是最关键的一条，别把音乐一起抹了）
- [ ] 低频降了但没变空洞
- [ ] 中高频相对抬了但没变刺
- [ ] report 里的警告已转述给用户
- [ ] 若走了分轨：把「逐轨分析」表的关键行讲给用户听（证明是按实测处理）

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
