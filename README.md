# BandLive Audio Cleaner

乐队现场/排练素材的整理、清理与成品制作工具（五条主线，见 `SKILL.md`）。

它不是"降噪插件"，而是模拟一次**受控的重混音**：
先诊断（哪里异常、多严重）→ 分轨（拆成可分别处理的成分）→ 逐轨修复 → 按混音逻辑重组 →
**输出与原素材严格等长的音频或视频**（画面原样复制），方便直接回贴原时间轴。

## 第一次用？先看这里

不用懂「分轨 / LUFS / 母带」这些词，先回一个数字，我按你的情况一步步来：

1. **修声音** —— 一条录像/录音闷、轰、有嗡嗡声、前面有人说话
2. **理素材** —— 多个机位视频 + 多条录音混在一起，要分清并按歌分好（**不修声音**）
3. **拼成品** —— 同一首歌有好几份录音，挑每样最好的合出一条干净成品
4. **指定声部合成** —— 我有几段分开录的音频，要自己指定哪段当鼓、哪段当人声
5. **配歌词** —— 给视频做同步歌词字幕

也可以直接打印选择题：`python3 scripts/audioclean.py guide`。
完整的小白访谈、填空模板与提示规范见 `references/onboarding.md`。

**选 4 时这样声明就行**（我会先给确认表，你说对了再合成，原文件一个都不改）：

```
鼓 = drum_take.wav
贝斯 = bass.m4a
人声 = 主唱.wav
底稿 = 现场混音.wav             # 可选：用它补齐没单独录的声部
鼓 = 底鼓麦.wav 60% + 吊镲麦.wav 40%   # 同一声部多段按比例分布
```

也可以直接说大白话：「第一段是鼓，第二段是贝斯，第三段是主唱」。

## 快速开始

```bash
# 1. 体检（不改文件）
python3 scripts/audioclean.py analyze 现场.mp4

# 2. 视频素材第一步：run 默认只出音频（--audio-only 可省略；纯音频直接出成品）
#    开工前先问「发到哪里」「要不要 Master」；发社交媒体默认 Master 统一到 -14 LUFS
#    只清理、不提响度时加 --master off；结果/分轨/定稿/中间文件默认落在素材旁边
python3 scripts/audioclean.py run 现场.mp4 --audio-only \
    --destination social --master on \
    --feedback "太闷，鼓听不清，前面有人在说话"

# 3. 试听确认 _clean.wav 合格后，再把这条音频原样贴回画面（画面 copy，不重算）
python3 scripts/audioclean.py mux 现场.mp4 现场_clean.wav

# 4. 看报告（HTML 是主报告：图 + 可调参 + 一键生成下一步指令 + 一键生成匿名报告图片）
open 现场_clean.report.html
```

目录、视频、纯音频都可以，递归批处理，单个失败不中断。

**产物一律保留，除非你明确要求清理**：

```
现场_clean.wav            # 母带后的成品
现场_premaster.wav        # 清理定稿（改母带时直接用它，不必重跑分轨与清理）
现场_stems/               # 分轨产物（<声部>.wav + stems.json）—— 全程产物，默认复用不重分
现场_work/                # 临时/中间文件（按素材独立成目录，绝不平铺）
现场_clean.report.html    # 主报告
```

临时文件默认建在素材所在目录下的 `<源名>_work/`；指定 `--out` / `--work` 时，
也在指定目录下按素材名另建 `<源名>_work/`（保留输入目录相对结构），不会把中间文件平铺到指定目录。

报告右上角可点「生成报告图片」，产出**单页一张**适合手机查看的垂直长图匿名 PNG：结论、分轨各处理、
总线处理（EQ 曲线）、频段变化（合并大组）、段落动态处理（热力图 + 时间轴）、局限；
不含本地路径与自述内容，底部带 Skill 仓库链接，右下角带仓库二维码。

```bash
python3 scripts/audioclean.py clean <目录>            # 只列清单（预演）
python3 scripts/audioclean.py clean <目录> --yes      # 确认后移入系统废纸篓
```

**清理与母带可以分开做**（改响度目标 / 换交付平台时不必重跑分轨与清理）：

```bash
python3 scripts/audioclean.py run 现场.wav --stage clean                 # 纯音频：只清理 → 现场_premaster.wav
python3 scripts/audioclean.py master 现场_premaster.wav                   # 只做母带 → 现场_master.wav
# 视频：先按上面「快速开始」用 --audio-only 出 WAV 试听；用户确认后才合成视频
python3 scripts/audioclean.py master 现场_premaster.wav --video 现场.mp4  # 确认后：母带直接落在最终 mp4
```

处理链的固定顺序：清理（降噪/去混响/EQ/动态/静音）→ 混音空间（极轻混响 + 宽度）→ 母带（压缩/响度/真峰值）。
母带只动整体，落在最终交付文件上；未达标（响度偏差 > 0.6 LU 或真峰值超限）会拒绝交付。

需要 **6 分轨逐轨处理** 时（推荐，效果明显更好）：

```bash
python3 scripts/audioclean.py bootstrap          # 一次性安装，自动下载模型
python3 scripts/audioclean.py run 现场.mp4 --stems force
```

## 它做什么

| 能力 | 说明 |
|---|---|
| 去环境嗡声 | 工频哼声（50/60Hz 及谐波）自适应陷波、空调/变压器低频 drone、宽带嘶声 |
| 频段平衡 | 按乐队频段布局做宽 Q 修正；减法优先，衰减优先于提升 |
| 分轨逐轨修复 | 6 分轨（鼓/贝斯/人声/吉他/钢琴/其他）→ 各自针对性处理 → 重混 |
| 分轨质检 | 六分轨落盘/复用前自动质检（`ac_core/stems_qc.py`）：某段 ≥8s `vocals`≈静音且 `other` 占混音 >99% 判塌陷 → 作废并报错，默认不静默换模型（`--fallback-model` 可显式指定回退）；`stems.json` 无质检通过记录的分轨缓存不复用 |
| 人声单独压缩与提响度 | `--vocal-comp light/medium/strong` 仅对 vocals 轨做 2:1/3:1/4:1 动态压缩 + makeup，`--vocal-boost` 额外抬人声电平；乐器动态不动 |
| 人声乐句电平均衡 | `--vocal-level gentle/medium/strong` 仅对 vocals 轨做句级自动增益骑行（慢包络跟踪乐句电平，补开头/轻声句、压过响句，静音不抬底噪），先于压缩执行；`--vocal-level-db` 可覆盖目标电平，微调人声突出量 |
| 全曲段落电平均衡 | `--section-level auto/gentle/medium/strong/off`（默认 auto=medium）：按 4s 滑窗把各段拉向活跃电平中位数、长窗平滑、限幅 ±2.5~6dB，静音不抬底噪，消除「前小后大 / 段落忽大忽小」 |
| 人声局部提升 | `--vocal-boost-region START-END:dB`（可重复）仅对 vocals 轨指定时间段额外线性增益（两端淡变，其余时段与乐器不动），用于点名某几个字/某一句再大声些 |
| 人声音高修正（默认关闭） | **仅用户明确要求修音高时**才用 `--pitch-correct gentle/medium/strong`：只对 vocals 轨用 WORLD 声码器（pyworld）把基频吸附到最近半音或指定调式（`--pitch-key C --pitch-scale major/minor`），只改基频、保留共振峰音色、样本数不变，乐器轨不动；`--feedback "人声跑调/音不准/修一下音高"` 也能触发；未要求时禁止开启 |
| 分轨局部提升 | `--stem-boost-region STEM:START-END:dB`（可重复）对指定分轨某时段额外线性增益（进阶用，如某段吉他独奏） |
| 非演奏段静音 | 开场说话、调试、走动 → 静音但**保留时长**，不裁切 |
| 段落动态 | 按 1 秒步长扫全程切成段落，每段按自身偏离做 ±2.5dB 内的时变均衡（副歌/主歌不同处理） |
| 用户听感 | 直接吃口语描述（闷/轰/刺/糊/听不清），转换成处理动作 |
| 报告中调参 | HTML 里拖滑杆 → 曲线/听感/精确参数实时更新 → 生成可执行的下一步提示词 |
| 母带 Master | 默认开启：母线压缩 + 响度定标 + 过采样真峰值限幅，**全部落在最终交付文件上**；响度按实测闭环校正（偏差 ≤0.6 LU），真峰值超限即拒绝交付；`--master off` 时目标 = **清理后实测响度**。改母带不必重跑清理：`--stage clean` 出定稿文件，`audioclean.py master <定稿>` 只做母带 |
| 严格等长且不变速 | 样本数一致、**播放速度绝对不变**（帧数契约 + 包络相关性校验，异常拒绝交付）；交付采样率始终跟随原素材（分轨定稿 44.1kHz 单独母带时按交接单还原源采样率，避免 48kHz 工程误读成变速变调）；视频 `-c:v copy`，帧数/分辨率/编码逐项保持 |
| 音色保真与自然度门禁 | 方案阶段限制宽频 EQ 总倾斜与时变均衡幅度（`ProcessPlan.ensure_tone_fidelity`）；交付前对比源与成品的频谱重心、频带倾斜、对数谱相关（`ac_core/fidelity.py`），过度提亮/压平会**自动切保真档重做一次**，仍不合格则拒绝交付，防止听起来「不自然、像变了音高」 |
| 可解释 | 每条 EQ 决策都带依据，写进报告（含"为什么不做"） |

## 目录结构

```
SKILL.md                        # Skill 定义与工作流（AI 执行入口）
references/
  onboarding.md                 # 小白交互手册：选择题、声明模板、进度与错误提示
  mixing-playbook.md            # 混音/频段/诊断/处方知识库（决策规则的出处）
  material-organization.md      # 多素材整理：波峰对齐原理、踩坑与验收记录
docs/
  PRD.md                        # 产品需求文档
  sample-analysis.md            # 真实样片实测画像（参数依据来源）
scripts/
  audioclean.py                 # 主线 A CLI（guide / analyze / run / mux / bootstrap / feedback-help）
  material_organize.py          # 主线 B CLI（self-test / align / segments / cut）
  multisource_master.py         # 主线 C CLI（analyze / stems / select / master / run）
  stem_assign.py                # 主线 E CLI（guide / template / parse / run / self-test）
  video_lyrics.py               # 主线 D CLI（build / fetch / self-test）
  separate.py                   # 六分轨独立 CLI（只分轨不清理：GPU 加速 + 质检 + 显式回退）
  bootstrap.sh                  # 分轨环境安装（BS-RoFormer + demucs + torch + 模型预热）
  ac_core/
    bs6_legacy.py               # bs_6stem 旧版 BSRoformer 原生推理（use_shared_bias + ZFTurbo 重叠相加）
    separation.py               # 六分轨：后端选择 / GPU / 质检 / stems.json 落盘与缓存复用
    stems_qc.py                 # 六分轨质检（塌陷判定：vocals≈静音且 other≈整段混音）
    pitch.py                    # 人声音高修正（WORLD/pyworld 声码器；仅用户要求时改 vocals 轨基频）
    fidelity.py                 # 成品自然度自检（频谱重心/倾斜/对数谱相关，防过度处理）
    media.py                    # 探测、流式解码、等长编码、视频回封、长度/速度校验
    dsp.py                      # 滤波器、谱门限降噪、动态 EQ、LUFS、VAD、音阶判定
    analyze.py                  # 诊断（hum/窄峰/噪底/结构/问题清单）
    intent.py                   # 用户听感 → 处理意图
    assignment.py               # 声部声明解析、权重分布、校验与确认表
    plan.py                     # 诊断+听感 → 处理计划（带 rationale）
    pipeline.py                 # 渲染（Tier0 / 分轨重混）、编码、限幅
    sections.py                 # 段落分析（1s 步长）+ 时变均衡增益曲线
    report.py                   # JSON + Markdown 报告
    report_html.py              # HTML 报告（算数据、填模板）
templates/
  report.template.html          # 报告版式 / 图表 / 调参面板（唯一版式来源）
tests/
  fixtures/                     # 合成测试素材（含人工注入的 hum）
  verify_pipeline.py            # 客观验收脚本
  verify_report_html.py         # 报告 + 调参闭环 + 段落动态验收
  test_pitch_correct.py         # 人声音高修正验收（默认关闭、只动 vocals、音准实测下降、等长）
  regen_report.py               # 开发用：不重跑音频，只重渲染 HTML
```

## 实测（真实样片，4分53秒，48k 立体声）

| 指标 | 处理前 | 处理后 |
|---|---|---|
| 样本数 | 14,056,738 | 14,056,738 |
| 响度 | −9.8 LUFS | −16.0 LUFS |
| 频谱重心 | 423Hz | 704Hz |
| 段落 | — | 20 段（±2.5dB 时变均衡） |
| 前置非演奏段 | −33 dBFS | −240 dBFS（静音） |
| 工频（合成素材 50Hz） | +36.4dB 突出 | −0.7dB（降 37dB） |

详细分析见 `docs/sample-analysis.md`。

## 报告怎么用（两轮就能收敛）

1. 跑一次 `run`，得到 `xxx_clean.report.html`（双击即可打开，无外链、离线可用）；
2. 页面右侧是调参面板，滑杆表示"相对上一轮还要再动多少"：
   低频、清晰度、空气感、降噪、响度、嗡嗡声档位、头尾静音、分轨、逐轨电平、段落动态；
3. 拖动时左边 EQ 曲线会同步画出"调参后的预计曲线"，下面实时生成一句听得懂的话；
4. 点「生成下一步提示词」——弹窗里已经是可直接照抄的命令：
   素材路径、上一轮做了什么、本轮 `--tune` 精确参数、硬约束都在里面（可复制 / 下载 .md）。

提示词里有两条通道：`--feedback` 是自然语言（近似，给 AI 读懂方向），
`--tune` 是精确 dB 与开关（**以它为准**）。所以"再收 2dB"不会被悄悄解析成"再乘 1.3"。

## 另一条主线：多素材整理（视频剪辑用）

同一场排练有多个机位视频 + 多条独立录音、素材混在一起时，走 `SKILL.md` 的**分支 B**：
按音频波峰对齐 → 定位歌曲分段 → 按歌分组裁切 → 统一命名。**不做分轨、不做任何音频处理**，
只按时间码截取原始素材，临时目录与输出都建在原素材所在盘。

```bash
python3 scripts/material_organize.py self-test
python3 scripts/material_organize.py align <素材...或目录> --work "<素材目录>/_整理工作"
python3 scripts/material_organize.py segments --work "<素材目录>/_整理工作"
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles       # 预览
python3 scripts/material_organize.py cut --work "<素材目录>/_整理工作" --auto-roles --run  # 执行
```

详见 `references/material-organization.md`。

## 主线 E：指定声部合成（声明式，指定哪段录音归哪个声部）

手上已有分开录的音频（或想自己指定），不用再对整条做 AI 分轨。先出确认表让你核对，确认后才合成：

```bash
python3 scripts/stem_assign.py template drum.wav bass.m4a vocal.wav   # 生成填空声明
python3 scripts/stem_assign.py parse --declare "鼓=drum.wav 贝斯=bass.m4a 人声=vocal.wav" \
  --files drum.wav bass.m4a vocal.wav                                # 只确认，不处理
python3 scripts/stem_assign.py run --declare "鼓=drum.wav 贝斯=bass.m4a 人声=vocal.wav" \
  --files drum.wav bass.m4a vocal.wav --out "<原素材目录>/声明合成_成品.wav"
```

支持「第一段是鼓，第二段是贝斯」这类大白话、同一声部按比例分布（`60% + 40%`）、
「择优选一条」、以及声明 `底稿 = 现场混音.wav` 补齐未单独录的声部（补齐需要分轨环境）。
原文件只读，成品附 `_assignment_report.json` 记录声明、来源、对齐、响度与降级说明。

## 其余主线：多源择优合成 / 视频歌词生成

**分支 C：多源择优合成 + Master** —— 同一首歌已有多个对齐的机位/录音时，
客观体检后择优单源或 6 分轨逐声部择优重组，再走统一母带（母线压缩 + 线性增益定响度 + 过采样真峰值限幅）：

```bash
python3 scripts/multisource_master.py run --work "<素材目录>/_master" \
  <素材1> <素材2> <素材3> --out "<歌曲目录>/<歌曲名>_母带_多源择优.wav" --compare-single
```

**分支 D：视频歌词生成** —— 严格按「用户歌词 → 按歌名/原唱搜同步歌词 → 试识别反查已知歌曲 → 最后全文识别」，
输出可导入剪映/PR/FCP 的 `.srt`、`.lrc`、`.txt`（可选 `.ass`）：

```bash
python3 scripts/video_lyrics.py build <视频> --title "歌名" --artist "原唱"
python3 scripts/video_lyrics.py build <视频> --lyrics <歌词文件>
```

## 依赖

- **必需**：`ffmpeg` / `ffprobe`、Python 3.10+、`numpy`、`scipy`
- **分轨可选**：BS-RoFormer `bs_6stem`（`bs_6stem.ckpt` + `bs_6stem_config.yaml`，默认，原生推理）+ `audio-separator`/`demucs` 可选（`bootstrap` 自动安装，首次下载模型约 1–2GB）
- **额外乐器模型可选**：`audio-separator`（`bootstrap --extra`）
- **歌词识别兜底可选**：`mlx-whisper`（`~/.workbuddy/toolenvs/lyrics/.venv`，默认模型 `whisper-large-v3-turbo` 约 1.6GB）

缺失依赖时自动降级并在报告中说明，**不会假装成功**。
