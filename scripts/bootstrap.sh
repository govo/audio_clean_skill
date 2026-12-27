#!/usr/bin/env bash
# 安装分轨环境（demucs + torch）。只需运行一次。
#
# 可选环境变量：
#   AUDIOCLEAN_VENV        安装位置（默认 ~/.workbuddy/toolenvs/audioclean）
#   AUDIOCLEAN_PIP_INDEX   PyPI 镜像，例如 https://pypi.tuna.tsinghua.edu.cn/simple
#   AUDIOCLEAN_MODEL       预热模型（默认 bs_6stem，用户指定的 BS-RoFormer 6 分轨）
#   AUDIOCLEAN_MODEL_DIR   BS-RoFormer 权重缓存目录（默认 $VENV/models）
#
# 用法：bash scripts/bootstrap.sh [--extra]
set -uo pipefail

VENV="${AUDIOCLEAN_VENV:-$HOME/.workbuddy/toolenvs/audioclean}"
MODEL="${AUDIOCLEAN_MODEL:-bs_6stem}"
INDEX_URL="${AUDIOCLEAN_PIP_INDEX:-}"
WITH_EXTRA=0
for arg in "$@"; do
  [ "$arg" = "--extra" ] && WITH_EXTRA=1
done

step() { echo; echo "== $*"; }

if ! command -v uv >/dev/null 2>&1; then
  echo "✗ 未找到 uv。请先安装：curl -LsSf https://astral.sh/uv/install.sh | sh"
  echo "  （或改用 pip：python3 -m venv \$VENV/.venv && \$VENV/.venv/bin/pip install torch torchaudio demucs）"
  exit 1
fi

step "环境目录：$VENV"
mkdir -p "$VENV"
if [ ! -x "$VENV/.venv/bin/python" ]; then
  uv venv "$VENV/.venv" || { echo "✗ 创建 venv 失败"; exit 1; }
fi
PY="$VENV/.venv/bin/python"
echo "   Python: $("$PY" -V 2>&1)"

PIP_ARGS=()
if [ -n "$INDEX_URL" ]; then
  PIP_ARGS+=(--index-url "$INDEX_URL")
  echo "   使用镜像：$INDEX_URL"
else
  echo "   使用官方 PyPI（国内网络较慢，可设置 AUDIOCLEAN_PIP_INDEX 换镜像）"
fi
export UV_HTTP_TIMEOUT="${UV_HTTP_TIMEOUT:-120}"

step "安装 torch / torchaudio（体积大，首次可能数分钟）"
if ! VIRTUAL_ENV="$VENV/.venv" uv pip install --python "$PY" "${PIP_ARGS[@]}" \
      "torch>=2.2" "torchaudio>=2.2"; then
  echo "✗ torch 安装失败。"
  echo "  国内网络建议：AUDIOCLEAN_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple bash scripts/bootstrap.sh"
  exit 1
fi

step "安装 demucs"
# numpy / soundfile 必须显式装：demucs 的依赖声明不保证它们存在，
# 缺 numpy 时 torch 会报 "Failed to initialize NumPy"，demucs 直接 ImportError。
if ! VIRTUAL_ENV="$VENV/.venv" uv pip install --python "$PY" "${PIP_ARGS[@]}" \
      "demucs>=4.0.1" "audio-separator>=0.49" "numpy" "soundfile"; then
  echo "✗ demucs / audio-separator 安装失败（常见原因：julius/openunmix 在新 Python 上编译失败）"
  echo "  可尝试 Python 3.12：uv venv --python 3.12 \$VENV/.venv 后重跑"
  exit 1
fi

step "安装音高修正依赖（pyworld / WORLD 声码器）"
# pyworld 运行时 import pkg_resources，需要 setuptools<81（>=81 已移除该模块）。
if ! VIRTUAL_ENV="$VENV/.venv" uv pip install --python "$PY" "${PIP_ARGS[@]}" \
      "pyworld>=0.3" "setuptools<81"; then
  echo "⚠ pyworld 安装失败：人声音高修正（--pitch-correct）不可用，其余功能不受影响"
fi

if [ "$WITH_EXTRA" = "1" ]; then
  step "安装 audio-separator（UVR/MDX 额外乐器模型）"
  VIRTUAL_ENV="$VENV/.venv" uv pip install --python "$PY" "${PIP_ARGS[@]}" \
    "audio-separator[cpu]>=0.28" || echo "⚠ audio-separator 安装失败，额外模型功能不可用"
fi

step "预热模型 ${MODEL} （首次会下载权重）"
"$PY" - "$MODEL" "$(dirname "$0")" <<'PYEOF'
import os, sys
model = sys.argv[1] if len(sys.argv) > 1 else "bs_6stem"
sys.path.insert(0, os.path.abspath(os.path.join(sys.argv[2], "ac_core")))
try:
    from bs_roformer import is_bs6_model, ensure_model, STEMS
    if is_bs6_model(model):
        ckpt, cfg = ensure_model(model)
        print("✓ BS-RoFormer 模型就绪：", model, "→", ", ".join(STEMS))
        print("  ", ckpt, cfg)
    else:
        from demucs.pretrained import get_model
        m = get_model(model)
        print("✓ 模型就绪：", model, "→", ", ".join(getattr(m, "sources", [])))
except Exception as e:
    print("✗ 模型预热失败：", repr(e)[:300])
    raise SystemExit(1)
PYEOF
if [ $? -ne 0 ]; then
  echo "⚠ 模型未预热，首次分轨时仍会自动尝试下载"
fi

step "完成"
echo "✓ 分轨就绪：$VENV/.venv/bin/demucs"
echo "  引擎会自动识别；也可指定：export AUDIOCLEAN_DEMUCS=$VENV/.venv/bin/demucs"
"$VENV/.venv/bin/demucs" --version 2>/dev/null || true
