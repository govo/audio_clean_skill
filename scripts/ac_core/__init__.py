"""音频清理核心引擎。

分层设计（见 docs/PRD.md §6）：
  Tier 0  纯 DSP：去 hum / drone / hiss、EQ、静音、响度、视频回封 —— 零额外依赖
  Tier 1  6 分轨（BS-RoFormer bs_6stem_fixed，demucs 回退）+ 逐轨修复 + 重混
  Tier 2  额外乐器模型（UVR/MDX 等）

硬约束：任何处理都不得改变总样本数（长度契约）。
"""

__version__ = "1.0.0"

SAMPLE_RATE = 48000
CHUNK_SEC = 30.0
OVERLAP_SEC = 0.25
