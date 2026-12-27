#!/usr/bin/env python3
"""视频歌词生成（分支 D）：用户歌词 → 搜真歌词 → 识别后反查 → 最后才全文识别。

优先级（严格按此顺序，不跳级）：
  1. 用户直接提供歌词（--lyrics 纯文本 / .lrc / .srt）
  2. 已知歌名与原唱（--title / --artist）→ 先搜歌词库拿同步歌词
  3. 不知道歌名：用 ASR 抽取一小段试识别 → 由 WebSearch/歌词反查确认为已知歌曲 → 取同步歌词
     （比把 ASR 全文当歌词更准确：实测 Whisper 会把「鼓点」听成「古典」）
  4. 确实找不到现成歌词：全文 ASR，用字/词级时间戳生成歌词

输出适配视频剪辑：.lrc（时间轴歌词）、.srt（剪映/PR/FCP/DaVinci 通用）、
.txt（纯文本）、lyrics_report.json（来源、置信度、匹配依据）。可选 .ass。

依赖：解析/对齐/输出仅需 Python 标准库；ASR 需 ~/.workbuddy/toolenvs/lyrics/.venv
（mlx-whisper，安装见 SKILL.md 分支 D）。歌词搜索走 LRCLIB 公共接口。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import urllib.parse
import urllib.request
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path

LYRICS_ENV = Path.home() / ".workbuddy/toolenvs/lyrics/.venv/bin/python"
LRCLIB = "https://lrclib.net/api/search"
CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
WORD = re.compile(r"[a-z0-9]+(?:'[a-z0-9]+)?", re.I)


# --------------------------------------------------------------------------
# 时间格式
# --------------------------------------------------------------------------

def fmt_lrc(t: float) -> str:
    t = max(0.0, t)
    m, s = divmod(t, 60)
    return f"[{int(m):02d}:{s:05.2f}]"


def fmt_srt(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d},{int(round((s - int(s)) * 1000)):03d}"


def fmt_ass(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def parse_lrc(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        tags = re.findall(r"\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]", line)
        if not tags:
            continue
        body = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", line).strip()
        if not body:
            continue
        for mi, si, ms in tags:
            frac = float("0." + ms) if ms else 0.0
            out.append(dict(start=int(mi) * 60 + int(si) + frac, text=body))
    out.sort(key=lambda x: x["start"])
    for i, item in enumerate(out):
        nxt = out[i + 1]["start"] if i + 1 < len(out) else item["start"] + 4.0
        item["end"] = max(item["start"] + 0.5, min(nxt, item["start"] + 12.0))
    return out


def parse_srt(text: str) -> list[dict]:
    out = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
        if ti is None:
            continue
        a, b = lines[ti].split("-->", 1)
        def sec(s):
            m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)", s)
            return (int(m.group(1)) * 3600 + int(m.group(2)) * 60 +
                    int(m.group(3)) + int(m.group(4)) / 1000) if m else 0.0
        out.append(dict(start=sec(a), end=sec(b), text=" ".join(lines[ti + 1:])))
    return out


def parse_plain(text: str) -> list[dict]:
    return [dict(start=None, end=None, text=l.strip())
            for l in text.splitlines() if l.strip()]


def parse_lyrics_file(path: Path) -> tuple[list[dict], str]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    if path.suffix.lower() == ".lrc" or re.search(r"\[\d{1,2}:\d{2}", raw):
        return parse_lrc(raw), "lrc"
    if path.suffix.lower() == ".srt" or "-->" in raw:
        return parse_srt(raw), "srt"
    return parse_plain(raw), "plain"


# --------------------------------------------------------------------------
# 文本切词与对齐
# --------------------------------------------------------------------------

def tokens(s: str) -> list[str]:
    s = s.lower()
    parts = []
    for seg in re.split(r"([a-z0-9']+)", s):
        if CJK.search(seg):
            parts.extend(CJK.findall(seg))
        elif WORD.fullmatch(seg):
            parts.append(seg)
    return parts


_CC = None
try:
    from opencc import OpenCC
    _CC = OpenCC("t2s")
except Exception:
    pass


def sim(a: str, b: str) -> float:
    # 繁简统一：歌词库多为繁体，识别结果多为简体
    if _CC is not None:
        a, b = _CC.convert(a), _CC.convert(b)
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    ca, cb = Counter(ta), Counter(tb)
    overlap = sum((ca & cb).values())
    return overlap / max(len(ta), len(tb))


def align_lyrics(lyric_lines: list[dict], asr_segs: list[dict]) -> list[dict]:
    """用单调 DP 把纯歌词行贴到 ASR 的时间戳上；已带时间戳的行直接返回。"""
    if all(x.get("start") is not None for x in lyric_lines):
        return lyric_lines
    if not asr_segs:
        return lyric_lines
    M, N = len(lyric_lines), len(asr_segs)
    S = [[sim(lyric_lines[i]["text"], asr_segs[j]["text"]) for j in range(N)]
         for i in range(M)]
    NEG = -1e9
    dp = [[NEG] * (N + 1) for _ in range(M + 1)]
    bt = [[None] * (N + 1) for _ in range(M + 1)]
    dp[0][0] = 0.0
    for i in range(M + 1):
        for j in range(N + 1):
            if i == 0 and j == 0:
                continue
            best, move = NEG, None
            if i > 0 and j > 0 and dp[i - 1][j - 1] > NEG:
                v = dp[i - 1][j - 1] + 2.0 * S[i - 1][j - 1] - 0.15
                if v > best:
                    best, move = v, "diag"
            if i > 0 and dp[i - 1][j] > NEG:
                v = dp[i - 1][j] - 0.18
                if v > best:
                    best, move = v, "up"
            if j > 0 and dp[i][j - 1] > NEG:
                v = dp[i][j - 1] - 0.18
                if v > best:
                    best, move = v, "left"
            dp[i][j], bt[i][j] = best, move

    # 回溯：把每句歌词映射到对应 ASR 段（可多句对应一段，按字符比例切分）
    pairs = [[] for _ in range(M)]
    i, j = M, N
    while i > 0 or j > 0:
        move = bt[i][j]
        if move == "diag":
            pairs[i - 1].append(j - 1)
            i -= 1
            j -= 1
        elif move == "up":
            i -= 1
        elif move == "left":
            j -= 1
        else:
            break
    for row in pairs:
        row.reverse()

    anchors = {}
    for li, js in enumerate(pairs):
        if not js:
            continue
        # 只取时间上连续的识别段：不跨 ASR 断档（间奏/停顿），避免一句歌词横跨十几秒空白
        js = sorted(set(js))
        runs, cur = [], [js[0]]
        for j in js[1:]:
            gap = float(asr_segs[j]["start"]) - float(asr_segs[cur[-1]]["end"])
            if j == cur[-1] + 1 and gap <= 2.5:
                cur.append(j)
            else:
                runs.append(cur)
                cur = [j]
        runs.append(cur)
        run = max(runs, key=lambda r: sum(S[li][j] for j in r) / len(r))
        # 粤语/口音识别字面重合低，阈值放宽到 0.05，仍由单调 DP 约束顺序
        if max(S[li][j] for j in run) >= 0.05:
            anchors[li] = (run[0], run[-1])
    out = [dict(x) for x in lyric_lines]
    for li, (j0, j1) in anchors.items():
        out[li]["start"] = float(asr_segs[j0]["start"])
        out[li]["end"] = float(asr_segs[j1]["end"])

    # 未锚定的行按相邻锚点插值
    for li in range(M):
        if out[li]["start"] is not None:
            continue
        l = max((k for k in anchors if k < li), default=None)
        r = min((k for k in anchors if k > li), default=None)
        if l is not None and r is not None:
            t0, t1 = out[l]["end"], out[r]["start"]
            span = li - l
            weights = [len(tokens(out[k]["text"])) + 1 for k in range(l + 1, r)]
            tot = sum(weights) or 1
            gap = t1 - t0
            # 单行不超过按字数估计的合理时长，余量留成间奏空白，不把字幕铺满停顿
            caps = [max(1.2, 0.45 * w) for w in weights]
            alloc = [min(caps[m], gap * weights[m] / tot) for m in range(len(weights))]
            pad = max(0.0, gap - sum(alloc)) / (len(alloc) + 1)
            cur = t0 + pad
            for m, k in enumerate(range(l + 1, r)):
                d = alloc[m]
                out[k]["start"], out[k]["end"] = cur, cur + d
                cur += d + pad
        elif l is not None:
            d = max(1.5, len(tokens(out[li]["text"])) * 0.35)
            out[li]["start"], out[li]["end"] = out[l]["end"], out[l]["end"] + d
        elif r is not None:
            d = max(1.5, len(tokens(out[li]["text"])) * 0.35)
            out[li]["start"], out[li]["end"] = max(0, out[r]["start"] - d), out[r]["start"]
    return out


def tidy(lines: list[dict], duration: float | None = None, offset: float = 0.0) -> list[dict]:
    out = []
    for x in lines:
        s = x.get("start")
        e = x.get("end")
        if s is None:
            continue
        s, e = float(s) + offset, (float(e) if e is not None else s + 3.0) + offset
        if duration:
            s, e = max(0.0, s), min(float(duration), e)
        if e <= s:
            continue
        out.append(dict(start=s, end=e, text=" ".join(str(x["text"]).split())))
    out.sort(key=lambda x: x["start"])
    # 消除重叠 / 过短间隔
    for i in range(len(out) - 1):
        if out[i]["end"] > out[i + 1]["start"]:
            out[i]["end"] = max(out[i]["start"] + 0.05, out[i + 1]["start"] - 0.02)
    return out


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------

def write_outputs(lines: list[dict], out_dir: Path, stem: str, ass: bool = False) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    lrc = out_dir / f"{stem}.lrc"
    srt = out_dir / f"{stem}.srt"
    txt = out_dir / f"{stem}.txt"
    lrc.write_text("".join(f"{fmt_lrc(x['start'])}{x['text']}\n" for x in lines),
                   encoding="utf-8")
    srt.write_text("\n".join(
        f"{i}\n{fmt_srt(x['start'])} --> {fmt_srt(x['end'])}\n{x['text']}\n"
        for i, x in enumerate(lines, 1)), encoding="utf-8")
    txt.write_text("\n".join(x["text"] for x in lines) + "\n", encoding="utf-8")
    paths = dict(lrc=str(lrc), srt=str(srt), txt=str(txt))
    if ass:
        p = out_dir / f"{stem}.ass"
        head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1920\nPlayResY: 1080\n\n"
                "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, "
                "BackColour, Bold, Alignment, MarginV, Encoding\n"
                "Style: Default,PingFang SC,54,&H00FFFFFF,&H00000000,&H80000000,1,2,90,1\n\n"
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
        p.write_text(head + "".join(
            f"Dialogue: 0,{fmt_ass(x['start'])},{fmt_ass(x['end'])},Default,,0,0,0,,{x['text']}\n"
            for x in lines), encoding="utf-8")
        paths["ass"] = str(p)
    return paths


# --------------------------------------------------------------------------
# 歌词库搜索（LRCLIB）
# --------------------------------------------------------------------------

def lrclib_search(title: str, artist: str | None = None, limit: int = 10) -> list[dict]:
    q = {"q": title}
    if artist:
        q["artist_name"] = artist
    url = LRCLIB + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": "workbuddy-video-lyrics/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"  歌词库请求失败：{e}")
        return []
    if artist and len(data) > 1:
        data.sort(key=lambda x: sim(artist, x.get("artistName") or ""), reverse=True)
    data.sort(key=lambda x: (bool(x.get("syncedLyrics")),
                             sim(title, x.get("trackName") or "")), reverse=True)
    return data[:limit]


def pick_lyrics(cands: list[dict], title: str, artist: str | None = None) -> tuple[dict | None, str]:
    if not cands:
        return None, "none"
    for c in cands:
        if c.get("syncedLyrics"):
            return c, "synced"
    for c in cands:
        if c.get("plainLyrics"):
            return c, "plain"
    return None, "none"


# --------------------------------------------------------------------------
# ASR（mlx-whisper）
# --------------------------------------------------------------------------

def _asr_bin() -> str:
    if not LYRICS_ENV.exists():
        raise SystemExit(f"缺少识别环境 {LYRICS_ENV}，请按 SKILL.md 分支 D 安装 mlx-whisper")
    return str(LYRICS_ENV)


DEFAULT_ASR_MODEL = "mlx-community/whisper-large-v3-turbo"


def clean_asr_segments(segs: list[dict]) -> list[dict]:
    """滤掉空段、超短碎片与 Whisper 连续重复幻觉（保留首次出现）。"""
    out: list[dict] = []
    for s in segs:
        if float(s["end"]) - float(s["start"]) < 0.2:
            continue
        t = str(s["text"]).strip()
        if not tokens(t):
            continue
        if out and sim(out[-1]["text"], t) >= 0.85:
            continue
        out.append(dict(s, text=t))
    return out


def asr_transcribe(wav: Path, lang: str | None = None, model: str = DEFAULT_ASR_MODEL) -> dict:
    code = (
        "import json,sys,mlx_whisper\n"
        "r=mlx_whisper.transcribe(sys.argv[1], path_or_hf_repo=sys.argv[2], "
        "language=(sys.argv[3] if sys.argv[3]!='auto' else None), word_timestamps=True)\n"
        "segs=[{'start':float(s['start']),'end':float(s['end']),'text':s['text'].strip(),\n"
        "       'words':[{'word':w['word'],'start':float(w['start']),'end':float(w['end'])} "
        "                for w in s.get('words',[])]} for s in r['segments']]\n"
        "print(json.dumps({'text':r['text'].strip(),'language':r.get('language'),'segments':segs},"
        "ensure_ascii=False))\n"
    )
    p = subprocess.run([_asr_bin(), "-c", code, str(wav), model, lang or "auto"],
                       capture_output=True, text=True, check=True)
    r = json.loads(p.stdout.strip().splitlines()[-1])
    r["segments"] = clean_asr_segments(r.get("segments", []))
    return r


def extract_audio(src: Path, dst: Path, start: float | None = None,
                  dur: float | None = None) -> None:
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]
    if dur is not None:
        cmd += ["-t", f"{dur:.3f}"]
    cmd.append(str(dst))
    subprocess.run(cmd, check=True)


def probe_duration(src: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(src)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def asr_probe(src: Path, work: Path, dur: float, lang: str | None, model: str = DEFAULT_ASR_MODEL) -> dict:
    """抽 3 段各 20s 试识别，用于确认「这是哪首歌」，不花全文识别的时间。"""
    texts, segs = [], []
    for i, frac in enumerate((0.15, 0.5, 0.8)):
        st = max(0.0, dur * frac - 10.0)
        w = work / f"_probe_{i}.wav"
        extract_audio(src, w, st, 20.0)
        r = asr_transcribe(w, lang, model)
        texts.append(r["text"])
        for s in r["segments"]:
            segs.append(dict(start=s["start"] + st, end=s["end"] + st, text=s["text"]))
    return dict(text="\n".join(t for t in texts if t), segments=segs)


def get_asr(args, wav: Path) -> dict:
    """全文识别；支持缓存复用与多模型结果交叉合并（粤语/口音更稳）。"""
    cache = getattr(args, "asr_cache", None)
    if cache:
        r = json.loads(Path(cache).read_text(encoding="utf-8"))
        segs = clean_asr_segments(r.get("segments", []))
    else:
        r = asr_transcribe(wav, getattr(args, "lang", "auto"),
                           getattr(args, "model", DEFAULT_ASR_MODEL))
        segs = list(r.get("segments", []))
        (wav.parent / "asr_cache.json").write_text(
            json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    for p in (getattr(args, "asr_extra", None) or []):
        r2 = json.loads(Path(p).read_text(encoding="utf-8"))
        segs += clean_asr_segments(r2.get("segments", []))
    segs.sort(key=lambda s: float(s["start"]))
    return dict(text=r.get("text", ""), language=r.get("language"), segments=segs)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def cmd_build(args) -> None:
    src = Path(args.input).resolve()
    if not src.exists():
        raise SystemExit(f"找不到输入：{src}")
    # 临时文件默认建在视频所在目录下、按素材名独立成目录；
    # 指定 --work 时也在其下按素材名建子目录，绝不平铺在工作根里。
    root = Path(args.work).resolve() if args.work else src.parent
    work = root / (src.stem + "_lyrics_work")
    work.mkdir(parents=True, exist_ok=True)
    out_dir = Path(args.out_dir).resolve() if args.out_dir else src.parent
    stem = args.stem or (src.stem + "_歌词")
    dur = probe_duration(src)
    report = dict(input=str(src), duration_s=round(dur, 2), method=None,
                  confidence=None, matched=None, asr_probe=None)

    # 1) 用户提供歌词
    if args.lyrics:
        lp = Path(args.lyrics).resolve()
        lines, kind = parse_lyrics_file(lp)
        if kind == "plain":
            # 纯文本歌词需要 ASR 时间戳才能对时
            extract_audio(src, work / "_full.wav")
            asr = get_asr(args, work / "_full.wav")
            lines = align_lyrics(lines, asr["segments"])
            report.update(method="user_lyrics+asr_align", confidence="medium",
                          source=str(lp), note="用户歌词无时间轴，已用识别结果对齐")
        else:
            report.update(method=f"user_lyrics_{kind}", confidence="high", source=str(lp))
        timed = tidy(lines, dur, args.offset)

    # 2) 已知歌名/原唱 → 先搜歌词
    elif args.title:
        cands = lrclib_search(args.title, args.artist)
        hit, kind = pick_lyrics(cands, args.title, args.artist)
        report["candidates"] = [(c.get("trackName"), c.get("artistName"),
                                 bool(c.get("syncedLyrics"))) for c in cands[:5]]
        if hit:
            raw = hit["syncedLyrics"] or hit["plainLyrics"]
            lines, src_kind = parse_lyrics_file_args(raw)
            if src_kind == "plain":
                extract_audio(src, work / "_full.wav")
                asr = get_asr(args, work / "_full.wav")
                lines = align_lyrics(lines, asr["segments"])
            timed = tidy(lines, dur, args.offset)
            report.update(method=f"search_{kind}", confidence="high",
                          matched=dict(title=hit.get("trackName"), artist=hit.get("artistName")))
        else:
            print("歌词库未命中，按优先级转入识别流程")
            timed = _fallback_recognize(args, src, work, dur, report)

    # 3/4) 不知道歌名 → 先试识别反查，找不到再全文识别
    else:
        timed = _fallback_recognize(args, src, work, dur, report)

    if not timed:
        print("⚠ 没有落在视频时长内的歌词行（可检查 --offset 或歌词是否与视频匹配）")
    paths = write_outputs(timed, out_dir, stem, ass=args.ass)
    report["lines"] = len(timed)
    report["outputs"] = paths
    (out_dir / f"{stem}_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源：{report['method']}（置信度 {report['confidence']}）"
          + (f"  匹配：{report['matched']}" if report.get("matched") else ""))
    print(f"共 {len(timed)} 行，输出：")
    for k, v in paths.items():
        print(f"  {k:4s} {v}")


def parse_lyrics_file_args(raw: str) -> tuple[list[dict], str]:
    if re.search(r"\[\d{1,2}:\d{2}", raw):
        return parse_lrc(raw), "lrc"
    return parse_plain(raw), "plain"


def _fallback_recognize(args, src: Path, work: Path, dur: float, report: dict) -> list[dict]:
    """第 3 级：试识别 → 反查已知歌曲；第 4 级：全文识别。"""
    prob = asr_probe(src, work, dur, args.lang, args.model)
    report["asr_probe"] = dict(text=prob["text"][:600])
    print(f"试识别片段：{prob['text'][:160]}")
    # agent 可用 WebSearch 按此片段确认歌名后，再以 --title/--artist 重跑拿更准的歌词
    if args.auto_match:
        # 用识别文本里最长的连续片段当 query 搜索（LRCLIB 主要按歌名/歌手匹配）
        query = prob["text"].strip().splitlines()[0][:60] if prob["text"].strip() else ""
        cands = lrclib_search(query, None) if query else []
        hit, kind = pick_lyrics(cands, query, None)
        if hit:
            lines, src_kind = parse_lyrics_file_args(hit["syncedLyrics"] or hit["plainLyrics"])
            report.update(method=f"probe_match_{kind}", confidence="medium",
                          matched=dict(title=hit.get("trackName"), artist=hit.get("artistName")))
            return tidy(lines, dur, args.offset)
    print("未自动反查到已知歌曲 → 全文识别生成歌词")
    extract_audio(src, work / "_full.wav")
    asr = get_asr(args, work / "_full.wav")
    report.update(method="full_asr", confidence="low")
    # 以 ASR 句段为歌词行，过滤极短/纯标点
    lines = [dict(start=s["start"], end=s["end"], text=s["text"])
             for s in asr["segments"] if len(tokens(s["text"])) >= 2]
    return tidy(lines, dur, args.offset)


def cmd_self_test() -> None:
    lrc = "[00:01.50]第一句\n[00:05.00]第二句\n[00:09.25]第三句\n"
    a = parse_lrc(lrc)
    assert len(a) == 3 and abs(a[0]["start"] - 1.5) < 1e-6 and a[0]["end"] == 5.0
    srt = "1\n00:00:01,500 --> 00:00:04,000\nHello world\n\n2\n00:00:04,000 --> 00:00:07,000\nSecond line\n"
    b = parse_srt(srt)
    assert len(b) == 2 and abs(b[0]["start"] - 1.5) < 1e-6
    asr = [dict(start=0.2, end=3.1, text="今晚我们一起排练这手歌"),
           dict(start=3.5, end=7.0, text="鼓点从第一拍开始")]
    ly = parse_plain("今晚我们一起排练这首歌\n鼓点从第一拍开始")
    al = align_lyrics(ly, asr)
    assert al[0]["start"] == 0.2 and al[1]["start"] == 3.5, "歌词对齐失败"
    t = tidy(al, 10.0)
    assert len(t) == 2 and t[0]["end"] <= t[1]["start"]
    print("self-test OK: LRC/SRT 解析、词级相似度对齐、时间轴消重叠")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="视频歌词生成（优先级：用户歌词→搜→识别反查→全文识别）")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="生成适配剪辑的歌词（LRC/SRT/TXT）")
    b.add_argument("input", help="视频或音频文件")
    b.add_argument("--lyrics", help="用户提供的歌词（.txt/.lrc/.srt）")
    b.add_argument("--title", help="已知歌名")
    b.add_argument("--artist", help="已知原唱（配合 --title）")
    b.add_argument("--auto-match", action="store_true",
                   help="试识别后用识别文本自动反查歌词库（默认只输出试识别文本，交 WebSearch 确认更准）")
    b.add_argument("--lang", default="auto", help="识别语言 zh / en / auto")
    b.add_argument("--model", default=DEFAULT_ASR_MODEL, help="离线识别模型")
    b.add_argument("--asr-cache", help="复用已有识别结果 JSON，不重跑识别")
    b.add_argument("--asr-extra", action="append", default=[],
                   help="额外合并一份识别结果 JSON（可多次传，用于粤语/口音交叉校对）")
    b.add_argument("--offset", type=float, default=0.0, help="整体时间偏移（秒）")
    b.add_argument("--work", help="临时文件根目录（默认输入文件所在目录；指定时也按素材名在其下建 <视频名>_lyrics_work/，不平铺）")
    b.add_argument("--out-dir", help="输出目录（默认输入文件所在目录）")
    b.add_argument("--stem", help="输出文件名前缀（默认 <视频名>_歌词）")
    b.add_argument("--ass", action="store_true", help="额外输出 .ass 字幕")
    b.set_defaults(func=cmd_build)
    s = sub.add_parser("fetch", help="仅按歌名/原唱搜索同步歌词")
    s.add_argument("--title", required=True)
    s.add_argument("--artist")
    def _fetch(a):
        c = lrclib_search(a.title, a.artist)
        for x in c:
            print(f"{x.get('trackName')} | {x.get('artistName')} | "
                  f"{'同步LRC' if x.get('syncedLyrics') else ('纯文本' if x.get('plainLyrics') else '无')} | "
                  f"id={x.get('id')}")
    s.set_defaults(func=_fetch)
    sub.add_parser("self-test").set_defaults(func=lambda a: cmd_self_test())
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    a.func(a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
