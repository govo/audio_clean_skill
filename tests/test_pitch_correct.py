#!/usr/bin/env python3
"""验收人声音高修正：默认关闭、明确要求才触发、只改 vocals、音准实测下降、时长不变。"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
from scipy import signal as ss
import scipy.io.wavfile as wavfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from ac_core import pitch                                  # noqa: E402
from ac_core.analyze import diagnose                       # noqa: E402
from ac_core.intent import parse_feedback                  # noqa: E402
from ac_core.pipeline import render_stems                  # noqa: E402
from ac_core.plan import VOCAL_PITCH_PRESETS, build_plan   # noqa: E402

FS = 44100


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _synth_voice(dur: float = 8.0) -> np.ndarray:
    """带跑音的人声模拟：4 个音，每个故意偏离半音 +30/−35/+25/−20 音分 + 颤音 + 噪声。"""
    rng = np.random.default_rng(7)
    t = np.arange(int(FS * dur)) / FS
    notes = [(0, 2, 220.00, +30), (2, 4, 277.18, -35),
             (4, 6, 329.63, +25), (6, 8, 220.00, -20)]
    f0 = np.full_like(t, 220.0)
    for a, b, f, cents in notes:
        f0[(t >= a) & (t < b)] = f * (2 ** (cents / 1200))
    f0 = ss.sosfiltfilt(ss.butter(2, 8, fs=FS, output="sos"), f0)
    f0 = f0 * (1 + 0.008 * np.sin(2 * np.pi * 5.5 * t))
    phase = 2 * np.pi * np.cumsum(f0) / FS
    x = np.zeros_like(t)
    for k in range(1, 26):
        x += np.sin(k * phase) / k * (1.0 if k < 10 else 0.3)
    body = ss.lfilter(*ss.butter(2, [250 / (FS / 2), 3000 / (FS / 2)], btype="band"), x)
    x = body + 0.15 * ss.lfilter(*ss.butter(2, 600 / (FS / 2), btype="low"), x)
    x = 0.2 * x / np.max(np.abs(x)) + rng.normal(0, 0.0005, len(x))
    return np.stack([x, x * 0.92], axis=1).astype(np.float32)


def _write_wav(path: Path, x: np.ndarray) -> None:
    wavfile.write(str(path), FS, x)


def _measure(path: Path) -> dict:
    """用子进程（venv 里的 pyworld + soundfile）实测音准偏差与输出规格。"""
    code = (
        "import json, sys, warnings, numpy as np, pyworld as pw, soundfile as sf\n"
        "warnings.filterwarnings('ignore')\n"
        "x, fs = sf.read(sys.argv[1], dtype='float64', always_2d=True)\n"
        "m = x.mean(axis=1)\n"
        "f0, t = pw.harvest(m, fs, f0_floor=65.0, f0_ceil=1000.0, frame_period=5.0)\n"
        "v = f0 > 0\n"
        "midi = 69 + 12*np.log2(f0[v]/440.0)\n"
        "print(json.dumps({'dev': float(np.mean(np.abs(midi - np.round(midi)))*100),"
        " 'frames': int(x.shape[0]), 'sr': int(fs), 'ch': int(x.shape[1])}))\n"
    )
    p = subprocess.run([pitch.worker_python(), "-c", code, str(path)],
                       capture_output=True, text=True)
    _check(p.returncode == 0, f"测量音高失败：{p.stderr[-300:]}")
    return json.loads(p.stdout.strip().splitlines()[-1])


def _cfg(mode: str, scale: str = "chromatic", key=None) -> dict:
    cfg = dict(VOCAL_PITCH_PRESETS[mode])
    cfg.update({"preset": mode, "scale": scale, "key": key,
                "max_shift_semitones": 1.0, "frame_period_ms": 5.0})
    return cfg


def test_intent_and_plan(tmp: Path) -> None:
    it = parse_feedback("人声有点跑调，帮我修一下音高")
    _check(it.pitch_correct in ("gentle", "medium"), f"跑调应触发音高修正：{it.pitch_correct}")
    it2 = parse_feedback("主唱音准非常不稳")
    _check(it2.pitch_correct == "strong", f"程度重应为 strong：{it2.pitch_correct}")
    for txt in ("太闷了，人声听不清", "帮我修一下音质", "结尾有人在说话"):
        _check(parse_feedback(txt).pitch_correct == "off",
               f"未提到音高不应触发音高修正：{txt}")

    _check(pitch.parse_key("F#") == 6 and pitch.parse_key("Bb") == 10, "调名解析错误")
    _check(set(pitch.allowed_pitch_classes("minor", "A")) == {9, 11, 0, 2, 4, 5, 7},
           "A 小调音级错误")

    wav = tmp / "voice.wav"
    _write_wav(wav, _synth_voice(4.0))
    diag = diagnose(str(wav), verbose=False)

    p0 = build_plan(diag)
    _check(p0.pitch_correct is None, "默认绝不应开启音高修正")
    _check(p0.as_dict().get("vocal_pitch") is None, "默认报告不应有音高修正")

    p1 = build_plan(diag, pitch_correct="medium")
    _check(p1.pitch_correct and p1.pitch_correct["preset"] == "medium", "CLI 显式档位未生效")

    fb = parse_feedback("人声有点跑调")
    p2 = build_plan(diag, feedback=fb)
    _check(p2.pitch_correct and p2.pitch_correct["preset"] == "gentle",
           f"反馈应开启 gentle：{p2.pitch_correct}")
    p3 = build_plan(diag, feedback=parse_feedback("人声跑调了"), pitch_correct="off")
    _check(p3.pitch_correct is None, "CLI 显式 off 应压过反馈")

    p4 = build_plan(diag, pitch_correct="strong", pitch_key="A", pitch_scale="minor")
    _check(p4.pitch_correct["key"] == "A" and p4.pitch_correct["scale"] == "minor",
           f"调性/音阶未写入计划：{p4.pitch_correct}")
    p5 = build_plan(diag, pitch_correct="medium", pitch_scale="major")
    _check(p5.pitch_correct["scale"] == "chromatic" and
           any("pitch-key" in w for w in p5.warnings), "缺调名应退回半音阶并告警")
    p6 = build_plan(diag, pitch_correct="medium", pitch_key="H", pitch_scale="major")
    _check(p6.pitch_correct["scale"] == "chromatic", "非法调名应退回半音阶并告警")
    print("OK 意图/计划：默认关闭、跑调触发、CLI 优先、调式解析")


def test_correct_vocals(tmp: Path) -> None:
    src = tmp / "vocal.wav"
    _write_wav(src, _synth_voice(8.0))
    src_m = _measure(src)
    before = src_m["dev"]
    _check(before > 20.0, f"测试素材本身应明显跑音：{before:.1f} 音分")

    results = {}
    for mode in ("gentle", "medium", "strong"):
        dst = tmp / f"vocal_{mode}.wav"
        res = pitch.correct_vocals(str(src), str(dst), _cfg(mode))
        _check(res.get("applied") is True, f"{mode} 应生效：{res}")
        _check(res["mean_abs_cents_after"] < res["mean_abs_cents_before"],
               f"{mode} 统计上偏差应下降：{res}")
        _check(dst.is_file(), f"{mode} 未生成输出")
        m = _measure(dst)
        _check(m["frames"] == src_m["frames"] and m["sr"] == FS and m["ch"] == 2,
               f"{mode} 输出规格变了：{m}")
        dev = m["dev"]
        _check(dev < before * 0.6, f"{mode} 实测音准未明显改善：{before:.1f} → {dev:.1f}")
        results[mode] = dev
    _check(results["medium"] < results["gentle"], "gentle 应比 medium 保留更多原始偏差")
    _check(results["strong"] <= results["medium"] + 1.0, "strong 应不弱于 medium")

    res_again = pitch.correct_vocals(str(src), str(tmp / "vocal_medium.wav"), _cfg("medium"))
    _check(res_again.get("cached") is True, "同参数重跑应命中缓存")
    print(f"OK 音高修正：偏差 {before:.1f} → gentle {results['gentle']:.1f} / "
          f"medium {results['medium']:.1f} / strong {results['strong']:.1f} 音分（等长）")

    # 音阶约束：C 大调下不会吸附到非音阶音
    dst_scale = tmp / "vocal_c_major.wav"
    res_sc = pitch.correct_vocals(str(src), str(dst_scale), _cfg("strong", "major", "C"))
    _check(res_sc.get("applied") is True and res_sc.get("key") == "C", f"调式修正失败：{res_sc}")

    # 静音轨：不生效且不产出文件
    silent = tmp / "silent.wav"
    _write_wav(silent, np.zeros((FS * 2, 2), dtype=np.float32))
    dst_s = tmp / "silent_out.wav"
    res_s = pitch.correct_vocals(str(silent), str(dst_s), _cfg("medium"))
    _check(res_s.get("applied") is False and not dst_s.exists(),
           f"静音轨不应产出文件：{res_s}")


def test_pipeline_and_cli(tmp: Path) -> None:
    src = tmp / "vocal_pipe.wav"
    _write_wav(src, _synth_voice(6.0))
    diag = diagnose(str(src), verbose=False)
    plan = build_plan(diag, pitch_correct="medium")
    raw = tmp / "render.f32"
    info = render_stems({"vocals": str(src)}, diag, plan, str(raw),
                        work_dir=str(tmp), stems_weight=0.85)
    pinfo = info.get("pitch") or {}
    _check(pinfo.get("applied") is True, f"管线里音高修正未生效：{pinfo}")
    _check((tmp / "vocals.pitch.wav").is_file(), "未写出修正后的人声轨")
    _check(info["rendered_frames"] == int(round(diag.duration * diag.sample_rate)),
           "渲染帧数不守恒（会改变时长）")

    # 默认计划走管线时不应产生音高修正
    plan_off = build_plan(diag)
    raw2 = tmp / "render2.f32"
    info2 = render_stems({"vocals": str(src)}, diag, plan_off, str(raw2),
                         work_dir=str(tmp), stems_weight=0.85)
    _check(info2.get("pitch") is None, "未要求时不应做音高修正")

    # CLI --dry-run：显式参数与自然语言都能进入方案
    for extra, expect in ((["--pitch-correct", "medium"], "人声音高修正 medium"),
                          (["--feedback", "人声有点跑调，帮我修一下音高"], "人声音高修正")):
        r = subprocess.run([sys.executable, str(SCRIPTS / "audioclean.py"), "run", str(src),
                            "--dry-run", *extra], capture_output=True, text=True)
        _check(r.returncode == 0, f"CLI dry-run 失败：{r.stderr[-300:]}")
        _check(expect in r.stdout, f"dry-run 方案应包含「{expect}」：{r.stdout[-400:]}")
    r = subprocess.run([sys.executable, str(SCRIPTS / "audioclean.py"), "run", str(src),
                        "--dry-run"], capture_output=True, text=True)
    _check("人声音高修正" not in r.stdout, "默认 dry-run 不应出现音高修正")
    print("OK 管线/CLI：只改 vocals 轨、默认不做、dry-run 方案正确")


def main() -> int:
    if pitch.worker_problem():
        print(f"SKIP：{pitch.worker_problem()}")
        return 0
    with tempfile.TemporaryDirectory(prefix="ac_pitch_") as td:
        tmp = Path(td)
        test_intent_and_plan(tmp)
        test_correct_vocals(tmp)
        test_pipeline_and_cli(tmp)
    print("test_pitch_correct.py 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
