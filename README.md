# BandLive Audio Cleaner

把「乐队现场录像 / 排练录音」救回可听状态的清理工具。

它不是"降噪插件"，而是模拟一次**受控的重混音**：
先诊断（哪里异常、多严重）→ 分轨（拆成可分别处理的成分）→ 逐轨修复 → 按混音逻辑重组 →
**输出与原素材严格等长的音频或视频**（画面原样复制），方便直接回贴原时间轴。

## 快速开始

```bash
# 1. 体检（不改文件）
python3 scripts/audioclean.py analyze 现场.mp4

# 2. 清理（告诉它你听到的问题）
python3 scripts/audioclean.py run 现场.mp4 --out ./cleaned \
    --feedback "太闷，鼓听不清，前面有人在说话"

# 3. 看报告（HTML 是主报告：图 + 可调参 + 一键生成下一步指令）
open cleaned/现场_clean.report.html
```

目录、视频、纯音频都可以，递归批处理，单个失败不中断。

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
| 非演奏段静音 | 开场说话、调试、走动 → 静音但**保留时长**，不裁切 |
| 段落动态 | 按 1 秒步长扫全程切成段落，每段按自身偏离做 ±2.5dB 内的时变均衡（副歌/主歌不同处理） |
| 用户听感 | 直接吃口语描述（闷/轰/刺/糊/听不清），转换成处理动作 |
| 报告中调参 | HTML 里拖滑杆 → 曲线/听感/精确参数实时更新 → 生成可执行的下一步提示词 |
| 严格等长 | 样本数一致；视频 `-c:v copy`，帧数/分辨率/编码逐项保持 |
| 可解释 | 每条 EQ 决策都带依据，写进报告（含"为什么不做"） |

## 目录结构

```
SKILL.md                        # Skill 定义与工作流（AI 执行入口）
docs/
  PRD.md                        # 产品需求文档
  sample-analysis.md            # 真实样片实测画像（参数依据来源）
references/
  mixing-playbook.md            # 混音/频段/诊断/处方知识库（决策规则的出处）
scripts/
  audioclean.py                 # CLI（analyze / run / bootstrap / feedback-help）
  bootstrap.sh                  # 分轨环境安装（demucs + torch + 模型预热）
  ac_core/
    media.py                    # 探测、流式解码、等长编码、视频回封、长度校验
    dsp.py                      # 滤波器、谱门限降噪、动态 EQ、LUFS、VAD、音阶判定
    analyze.py                  # 诊断（hum/窄峰/噪底/结构/问题清单）
    intent.py                   # 用户听感 → 处理意图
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

## 依赖

- **必需**：`ffmpeg` / `ffprobe`、Python 3.10+、`numpy`、`scipy`
- **分轨可选**：`demucs`（`bootstrap` 自动安装，首次下载模型约 1–2GB）
- **额外乐器模型可选**：`audio-separator`（`bootstrap --extra`）

缺失依赖时自动降级并在报告中说明，**不会假装成功**。
