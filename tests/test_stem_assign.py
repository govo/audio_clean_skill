#!/usr/bin/env python3
"""验收「声明式声部分配」：解析、确认表、错误提示与端到端合成。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import scipy.io.wavfile as wf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

from ac_core import assignment as asg          # noqa: E402
from ac_core import media                      # noqa: E402


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_parsing() -> None:
    files = ["/tmp/鼓录音.wav", "/tmp/bass_track.m4a", "/tmp/主唱.wav", "/tmp/现场混音.wav"]

    m = asg.parse_declaration(
        "鼓 = 鼓录音.wav 70% + bass_track.m4a 30%\n"
        "主唱.wav 是主唱\n底稿 = 现场混音.wav", files)
    _check(m.valid, f"应解析成功：{m.errors}")
    d = m.stems["drums"].sources
    _check(len(d) == 2 and abs(d[0].weight - 0.7) < 1e-6 and abs(d[1].weight - 0.3) < 1e-6,
           f"权重分布应为 70/30：{d}")
    _check("vocals" in m.stems and m.stems["vocals"].sources[0].path == "/tmp/主唱.wav", "人声声明错误")
    _check(m.reference == "/tmp/现场混音.wav" and m.fill_missing == "from_reference", "底稿识别错误")
    table = asg.render_confirmation(m)
    _check("70%" in table and "30%" in table and "主唱.wav" in table, "确认表缺内容")

    m2 = asg.parse_declaration("第一段是鼓，第二段是贝斯，第三段是主唱", files)
    _check(m2.valid, f"序号声明应成功：{m2.errors}")
    _check(m2.stems["drums"].sources[0].path == "/tmp/鼓录音.wav"
           and m2.stems["bass"].sources[0].path == "/tmp/bass_track.m4a"
           and m2.stems["vocals"].sources[0].path == "/tmp/主唱.wav", "序号映射错误")

    m3 = asg.parse_declaration("鼓 = 鼓录音.wav 60% + 主唱.wav 40% 择优选一条", files)
    _check(m3.stems["drums"].mode == "best", "择优模式未识别")

    m4 = asg.parse_declaration("底鼓 = 不存在的.wav", files)
    _check(not m4.valid and "找不到文件" in "".join(m4.errors), "找不到文件应报错")

    m5 = asg.parse_declaration("打鼓用 鼓录音.wav，贝斯用 现场混音.wav", files)
    _check(m5.valid and "drums" in m5.stems and "bass" in m5.stems, "口语别名解析失败")

    m6 = asg.load_manifest({"drums": ["鼓录音.wav"], "bass": {"sources": ["/tmp/bass_track.m4a"],
                                                              "gain_db": -1.5}}, files)
    _check(m6.valid and abs(m6.stems["bass"].gain_db + 1.5) < 1e-6, "JSON 清单解析失败")

    assert "鼓" in asg.template_text(["a.wav"])
    assert "声部可选" in asg.help_text()
    print("OK 解析 / 权重 / 序号 / 别名 / 择优 / JSON / 错误提示 / 确认表")


def test_end_to_end() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="test_stem_assign_"))
    sr = 48000
    t = np.arange(sr * 3) / sr
    paths = []
    for name, freq in (("drum.wav", 80), ("bass.wav", 110), ("vocal.wav", 440)):
        p = tmp / name
        x = 0.2 * np.sin(2 * np.pi * freq * t) * (0.5 + 0.5 * np.sin(2 * np.pi * 2 * t))
        wf.write(str(p), sr, np.stack([x, x], 1).astype(np.float32))
        paths.append(str(p))

    decl = "鼓 = drum.wav\n贝斯 = bass.wav\n主唱 = vocal.wav"
    out = tmp / "成品.wav"

    # 先只解析，不落盘成品
    r = subprocess.run([sys.executable, str(SCRIPTS / "stem_assign.py"), "parse",
                        "--declare", decl, "--files", *paths],
                       capture_output=True, text=True)
    _check(r.returncode == 0 and "声部声明确认表" in r.stdout, f"parse 失败：{r.stdout}{r.stderr}")
    _check(not out.exists(), "parse 不应生成成品")

    # 正式合成
    r = subprocess.run([sys.executable, str(SCRIPTS / "stem_assign.py"), "run",
                        "--declare", decl, "--files", *paths, "--out", str(out)],
                       capture_output=True, text=True)
    _check(r.returncode == 0, f"run 失败：{r.stdout}{r.stderr}")
    _check(out.exists(), "成品未生成")
    dur = media.probe(str(out)).duration
    _check(abs(dur - 3.0) < 0.05, f"时长不对：{dur}")
    loud = media.measure_loudness(str(out))
    _check(loud.get("lufs") is not None and abs(loud["lufs"] - (-14.0)) <= 1.0,
           f"响度未达标：{loud}")

    rep = json.loads((tmp / "成品_assignment_report.json").read_text(encoding="utf-8"))
    _check(rep["chosen_sources"]["drums"] == ["drum.wav"], "报告声部来源错误")
    _check(rep["length_ok"] is True, "报告长度校验应为 True")
    _check("未声明声部留空" in " ".join(rep["degraded"]), "应如实说明未声明声部留空")
    _check(rep["declaration"] == decl, "报告未记录原始声明")

    # dry-run 不应覆盖成品
    mtime = out.stat().st_mtime_ns
    r = subprocess.run([sys.executable, str(SCRIPTS / "stem_assign.py"), "run",
                        "--declare", decl, "--files", *paths, "--out", str(out), "--dry-run"],
                       capture_output=True, text=True)
    _check(r.returncode == 0 and out.stat().st_mtime_ns == mtime, "dry-run 不应改动成品")
    print("OK 端到端：parse → run → 时长/响度/报告 → dry-run")


def main() -> int:
    test_parsing()
    test_end_to_end()
    print("test_stem_assign.py 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
