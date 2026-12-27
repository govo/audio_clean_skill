"""六分轨（分轨）模块：后端选择、GPU 加速、质检回退、落盘与缓存复用。

职责边界（与清理/母带/报告分开）：
  · 本文件只管「把混音拆成 6 条分轨并保证结果可信」：
      跑后端（BS-RoFormer / demucs）→ 质检（stems_qc）→ 不合格自动回退重跑 →
      写 separation.json / stems.json 清单 → 给复用方一个校验过的分轨目录。
  · 清理、EQ、压缩、母带等一律不在这里，见 pipeline.py / dsp.py / master.py。

命令行入口见 scripts/separate.py（只做分轨，不做清理）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Dict, List, Optional

from . import media

# 默认六分轨模型：用户指定的 BS-RoFormer bs_6stem（bs_6stem.ckpt + bs_6stem_config.yaml）
DEMUCS_MODEL = "bs_6stem"
DEMUCS_STEMS = ["drums", "bass", "other", "vocals", "guitar", "piano"]

# 可选的显式回退后端（仅在用户主动指定 --fallback-model 时使用，默认不静默换模型）
SIX_STEM_FALLBACK = "htdemucs_6s"
SEPARATION_INFO_FILE = "separation.json"
STEM_MANIFEST = "stems.json"


def separator_available() -> bool:
    """至少有一个 6 分轨后端可用（bs_6stem 原生 / audio-separator / demucs）。"""
    from . import bs_roformer
    try:
        import torch, soundfile, yaml  # noqa: F401
        return True
    except Exception:
        pass
    return bs_roformer.backend_available() or find_demucs() is not None


def find_demucs() -> Optional[List[str]]:
    """返回可执行的 demucs 命令前缀（list），找不到返回 None。"""
    env = os.environ.get("AUDIOCLEAN_DEMUCS")
    if env:
        if os.path.exists(env):
            return [env]
        if shutil.which(env):
            return [env]
    base = os.path.expanduser("~/.workbuddy/toolenvs/audioclean")
    for bindir in (os.path.join(base, ".venv", "bin"), os.path.join(base, "bin")):
        exe = os.path.join(bindir, "demucs")
        if os.path.exists(exe):
            return [exe]
        py = os.path.join(bindir, "python")
        if os.path.exists(py):
            # 用 python -m 更稳：不依赖 console_scripts 的 shebang 解释器
            probe = subprocess.run([py, "-c", "import demucs"], capture_output=True)
            if probe.returncode == 0:
                return [py, "-m", "demucs"]
    exe = shutil.which("demucs")
    if exe:
        return [exe]
    return None


def _run_demucs(src: str, out_dir: str, model: str, two_stems: Optional[str],
                device: str, progress=None) -> Dict[str, str]:
    """跑 demucs 后端；GPU（mps/cuda）失败时自动退回 CPU 重试。"""
    cmd_prefix = find_demucs()
    if not cmd_prefix:
        raise media.MediaError(
            "未找到可用的分轨后端。请先运行 scripts/bootstrap.sh 安装分轨环境，"
            "或设置 AUDIOCLEAN_DEMUCS 指向 demucs 可执行文件。")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(src))[0]

    def _run(dev: str):
        # 显式指定 filename 模板：输出 <out>/<model>/<track>/<stem>.wav
        cmd = list(cmd_prefix) + ["-n", model, "-o", out_dir,
                                  "--filename", "{track}/{stem}.{ext}", "--int24"]
        if two_stems:
            cmd += ["--two-stems", two_stems]
        if dev != "auto":
            cmd += ["-d", dev]
        cmd.append(src)
        return subprocess.run(cmd, capture_output=True, text=True)

    if progress:
        progress(f"分轨中（{model}，{device}）… 首次运行会下载模型，可能需要几分钟")
    proc = _run(device)
    if proc.returncode != 0 and device in ("mps", "cuda"):
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        if progress:
            progress(f"{model} 在 {device} 上失败（{tail}），改用 CPU 重试…")
        proc = _run("cpu")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise media.MediaError(f"分轨失败：{tail}")

    # demucs 输出目录结构：out_dir/<model>/<track_name>/<stem>.wav
    stem_dir = os.path.join(out_dir, model, base)
    if not os.path.isdir(stem_dir):
        # 兼容不同 demucs 版本的目录命名
        for root, _dirs, files in os.walk(out_dir):
            if any(f.endswith(".wav") for f in files):
                stem_dir = root
                break
    found = {}
    for f in sorted(os.listdir(stem_dir)) if os.path.isdir(stem_dir) else []:
        if f.endswith(".wav"):
            found[os.path.splitext(f)[0]] = os.path.join(stem_dir, f)
    if not found:
        raise media.MediaError(f"分轨没有产生 wav 文件：{stem_dir}")
    return found


def _run_separator_backend(src: str, out_dir: str, model: str,
                           two_stems: Optional[str], device: str,
                           progress=None) -> Dict[str, str]:
    """只负责跑一个分轨后端并返回 {stem: wav_path}；不做质检。"""
    from . import bs_roformer
    if bs_roformer.is_bs6_model(model):
        try:
            return bs_roformer.run_cli(src, out_dir, model=model,
                                       two_stems=two_stems, device=device,
                                       progress=progress)
        except Exception as e:
            raise media.MediaError(f"BS-RoFormer 分轨失败：{e}") from e
    return _run_demucs(src, out_dir, model, two_stems, device, progress)


def separate(src: str, out_dir: str, model: str = DEMUCS_MODEL,
             two_stems: Optional[str] = None, device: str = "auto",
             progress=None, fallback_model: Optional[str] = None) -> Dict[str, str]:
    """跑分轨（强制质检），返回 {stem_name: wav_path}。

    六分轨结果必须先过 `stems_qc`：若模型在某整段塌陷（vocals 轨近似静音、
    整段人声+伴奏被并进 other），本次结果直接作废（不落盘、不进入后续处理）。
    默认保持用户指定模型并报错，不静默换模型造成分轨口径差异；
    显式传入 fallback_model 才改用该后端重跑并复检。
    实际用的模型与质检报告写入 <out_dir>/separation.json。
    """
    from . import bs_roformer, stems_qc

    def _write_info(info: dict) -> None:
        os.makedirs(out_dir, exist_ok=True)
        try:
            with open(os.path.join(out_dir, SEPARATION_INFO_FILE), "w", encoding="utf-8") as fh:
                json.dump(info, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass

    found = _run_separator_backend(src, out_dir, model, two_stems, device, progress)
    info = {"requested_model": model, "model_used": model, "fallback": False,
            "device": device, "qc": None}

    if two_stems is None and all(s in found for s in stems_qc.SIX_STEMS):
        report = stems_qc.check_six_stems(found)
        if report["ok"]:
            info["qc"] = report
        else:
            msg = stems_qc.summarize(report)
            bad_dir = os.path.join(out_dir, model, os.path.splitext(os.path.basename(src))[0])
            if os.path.isdir(bad_dir):
                shutil.rmtree(bad_dir, ignore_errors=True)
            if not fallback_model:
                raise media.MediaError(
                    f"{msg}（已拒绝 {model} 分轨结果；保持指定模型不静默替换，"
                    f"如需换模型请用 --fallback-model 显式指定）")
            if progress:
                progress(f"⚠ {msg} → 作废本次分轨，改用 {fallback_model} 重跑")
            found = _run_separator_backend(src, out_dir, fallback_model, None, device, progress)
            report2 = stems_qc.check_six_stems(found)
            if not report2["ok"]:
                raise media.MediaError(
                    f"{msg}；回退 {fallback_model} 仍不合格：{stems_qc.summarize(report2)}")
            info = {"requested_model": model, "model_used": fallback_model,
                    "fallback": True, "device": device,
                    "primary_qc": report, "qc": report2}
            if progress:
                progress(f"回退 {fallback_model} 分轨质检通过：{stems_qc.summarize(report2)}")

    _write_info(info)
    return found


def probe_stems(stems: Dict[str, str]) -> tuple:
    """取统一采样率/声道/样本数（demucs 一般为 44100 立体声）。"""
    infos = [media.probe(p) for p in stems.values()]
    fs = infos[0].sample_rate
    ch = max(i.channels for i in infos)
    n = max(int(round(i.duration * i.sample_rate)) for i in infos)
    return fs, ch, n


def persist_stems(stems: Dict[str, str], stem_dir: str, src: str,
                  model: str = DEMUCS_MODEL, two_stems: Optional[str] = None,
                  device: str = "auto", sep_info: Optional[dict] = None) -> Dict[str, str]:
    """把分轨从临时目录转成正式产物：<stem_dir>/<声部>.wav + stems.json 清单。

    只有通过了质检的分轨才应该被调用到这里；清单里会记下实际用的模型
    （model_used）、是否回退（separation_fallback）与质检报告（separation_qc），
    没有这些记录的旧清单会被 load_cached_stems 拒绝复用。
    """
    os.makedirs(stem_dir, exist_ok=True)
    saved: dict = {}
    for name, p in stems.items():
        dst = os.path.join(stem_dir, f"{name}.wav")
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-nostdin", "-i", p,
                            "-c:a", "pcm_s24le", dst], capture_output=True, text=True)
        if r.returncode != 0:
            raise media.MediaError(f"保存分轨 {name} 失败：{r.stderr.strip()[:200]}")
        saved[name] = dst
    manifest = {
        "source": os.path.abspath(src),
        "source_name": os.path.basename(src),
        "model": model,
        "two_stems": two_stems,
        "device": device,
        "stems": saved,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "note": "分轨是全程产物：换权重、重跑母带、做声明合成都直接复用本目录，不要删。",
    }
    if sep_info:
        manifest["model_used"] = sep_info.get("model_used")
        manifest["separation_fallback"] = bool(sep_info.get("fallback"))
        manifest["separation_qc"] = sep_info.get("qc")
    try:
        with open(os.path.join(stem_dir, STEM_MANIFEST), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    except OSError:
        pass
    if sep_info:
        try:
            with open(os.path.join(stem_dir, SEPARATION_INFO_FILE), "w", encoding="utf-8") as fh:
                json.dump(sep_info, fh, ensure_ascii=False, indent=2)
        except OSError:
            pass
    return saved


def load_cached_stems(stem_dir: str, src: str, model: str = DEMUCS_MODEL,
                      two_stems: Optional[str] = None) -> Dict[str, str]:
    """已有分轨能复用就复用。校验：清单存在、文件齐全、源文件与模型一致、时长对得上、
    六分轨必须带质检通过记录（separation_qc.ok=true 且无塌陷区段）。"""
    mf = os.path.join(stem_dir, STEM_MANIFEST)
    if not os.path.isfile(mf):
        return {}
    try:
        with open(mf, encoding="utf-8") as fh:
            m = json.load(fh)
    except (OSError, ValueError):
        return {}
    files = m.get("stems") or {}
    if not files or not all(os.path.isfile(p) for p in files.values()):
        return {}
    if m.get("source_name") != os.path.basename(src):
        return {}
    if m.get("model") != model:
        return {}
    if m.get("two_stems") != two_stems:
        return {}
    if not two_stems:
        qc = m.get("separation_qc") or {}
        if qc.get("ok") is not True or qc.get("collapsed_spans"):
            return {}
    try:
        dur_src = media.probe(src).duration
        dur_st = min(media.probe(p).duration for p in files.values())
    except Exception:
        return {}
    if abs(dur_src - dur_st) > 0.25:
        return {}
    return files
