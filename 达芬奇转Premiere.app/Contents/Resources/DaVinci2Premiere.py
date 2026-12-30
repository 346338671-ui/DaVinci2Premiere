#!/opt/homebrew/bin/python3.14
# -*- coding: utf-8 -*-
"""达芬奇 FCP7 XML → Premiere XML 转换器（图形界面 + 命令行）。

界面：双击 达芬奇转Premiere.app
命令行：python3 DaVinci2Premiere.py <达芬奇导出的.xml> [--out FILE] [--mono-dir DIR]
        [--map FILE] [--force-split] [--no-resolve]
"""

import argparse
import collections
import concurrent.futures
import json
import math
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET

try:
    import queue as _queue
    import threading as _threading
    import time as _time
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:
    tk = None

RESOLVE_API_DIR = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting"
RESOLVE_LIB = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/fusionscript.so"
CTRL = bytes(b for b in range(32) if b not in (9, 10, 13)) + b"\x7f"


def find_tool(name):
    p = shutil.which(name)
    if p:
        return p
    for d in ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"):
        c = os.path.join(d, name)
        if os.path.exists(c):
            return c
    return ""


def find_brew():
    p = find_tool("brew")
    if p:
        return p
    for c in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if os.path.exists(c):
            return c
    return ""


def refresh_tools():
    global FFMPEG, FFPROBE
    FFMPEG = find_tool("ffmpeg")
    FFPROBE = find_tool("ffprobe")
    return bool(FFMPEG and FFPROBE)


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


class ConvertError(Exception):
    pass


_logger = None


def set_logger(fn):
    global _logger
    _logger = fn


def log(*a):
    msg = " ".join(str(x) for x in a)
    if _logger is not None:
        _logger(msg)
    else:
        print(msg, flush=True)


def die(msg, code=2):
    raise ConvertError(msg)


def wan(path, reason):
    log("  ! %s" % reason)
    log("    " + path)


# ---------------------------------------------------------------- 解析输入

def load_tree(path):
    raw = open(path, "rb").read()
    raw = raw.translate(None, CTRL)
    try:
        return ET.fromstring(raw)
    except ET.ParseError as e:
        die("XML 解析失败（%s）。请确认这是达芬奇的 FCP7 XML/xmeml 导出。" % e)


def find_sequence(root):
    seq = root.find("sequence")
    if seq is None:
        seq = root.find(".//sequence")
    if seq is None:
        die("文件里没有 <sequence>，不是时间线 XML。")
    return seq


def fmt_frames(el, tag):
    return int(el.findtext(tag) or 0)


def media_paths_of(xml_path):
    root = load_tree(xml_path)
    seq = root.find("sequence")
    if seq is None:
        seq = root.find(".//sequence")
    if seq is None:
        return []
    out = []
    for f in seq.iter("file"):
        u = (f.findtext("pathurl") or "").strip()
        if not u:
            continue
        p = urllib.parse.unquote(u[7:]) if u.startswith("file://") else u
        if p and p not in out:
            out.append(p)
    return out


# ---------------------------------------------------------------- 规范化

CAM_RE = re.compile(r"^([^-]+)-([^-]*)-([^-]*)(?:-(.*))?$")
WAV_RE = re.compile(r"^([^_]+)_T(\d+)_")


def take_info(name):
    name = (name or "").strip()
    m = CAM_RE.match(name)
    if m:
        scene, shot, take, note = (g.strip() if g else "" for g in m.groups())
        return scene, shot, take, note
    m = WAV_RE.match(name)
    if m:
        scene_part, take = m.groups()
        bits = scene_part.split("-", 1)
        return bits[0], (bits[1] if len(bits) > 1 else ""), take.zfill(2), ""
    return "", "", "", ""


def normalize(root, seq):
    seq_name = re.sub(r"\s*\(Resolve\)\s*$", "", (seq.findtext("name") or "").strip()) or "Timeline"
    seq.find("name").text = seq_name

    tracks = []
    for mediatype, container in (("video", seq.find("./media/video")),
                                 ("audio", seq.find("./media/audio"))):
        if container is None:
            continue
        for ti, track in enumerate(container.findall("track"), 1):
            tracks.append((mediatype, ti, track, track.findall("clipitem")))

    clip_meta = {}
    for mediatype, ti, track, items in tracks:
        for ci, item in enumerate(items, 1):
            clip_meta[item.get("id")] = (mediatype, ti, ci, item)

    parent = {k: k for k in clip_meta}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for cid, (_, _, _, item) in clip_meta.items():
        for ref in item.findall("link/linkclipref"):
            if ref.text in clip_meta and find(cid) != find(ref.text):
                parent[find(ref.text)] = find(cid)

    components = collections.defaultdict(list)
    for cid in clip_meta:
        components[find(cid)].append(cid)
    for members in components.values():
        members.sort(key=lambda c: (clip_meta[c][0] != "video", clip_meta[c][1], clip_meta[c][2]))

    clip_ids = {cid: "clipitem-%d" % i for i, cid in enumerate(clip_meta, 1)}
    for old, new in clip_ids.items():
        clip_meta[old][3].set("id", new)

    for members in components.values():
        for cid in members:
            item = clip_meta[cid][3]
            for link in item.findall("link"):
                item.remove(link)
            comments = item.find("comments")
            anchor = list(item).index(comments) if comments is not None else len(item)
            for gi, member in enumerate(members, 1):
                mtype, mtrack, mclip, _ = clip_meta[member]
                link = ET.Element("link")
                ET.SubElement(link, "linkclipref").text = clip_ids[member]
                ET.SubElement(link, "mediatype").text = mtype
                ET.SubElement(link, "trackindex").text = str(mtrack)
                ET.SubElement(link, "clipindex").text = str(mclip)
                ET.SubElement(link, "groupindex").text = str(gi)
                item.insert(anchor, link)
                anchor += 1

    for cid, (_, _, _, item) in clip_meta.items():
        if item.find("logginginfo") is None:
            scene, shot, take, note = take_info(item.findtext("name") or "")
            info = ET.Element("logginginfo")
            ET.SubElement(info, "scene").text = scene
            ET.SubElement(info, "shottake").text = "-".join(p for p in (shot, take) if p)
            ET.SubElement(info, "lognote").text = note
            anchor = item.find("sourcetrack")
            if anchor is None:
                anchor = item.find("file")
            if anchor is None:
                anchor = item.find("out")
            idx = list(item).index(anchor) + 1 if anchor is not None else len(item)
            item.insert(idx, info)

    for cid, (_, _, _, item) in clip_meta.items():
        start, end = fmt_frames(item, "start"), fmt_frames(item, "end")
        length = end - start
        dur_el = item.find("duration")
        out_el = item.find("out")
        if dur_el is None:
            dur_el = ET.SubElement(item, "duration")
        if out_el is None:
            out_el = ET.SubElement(item, "out")
        dur_el.text = str(length)
        out_el.text = str(int(item.findtext("in") or 0) + length)

    file_ids = {}
    for f in root.iter("file"):
        old = f.get("id")
        if old not in file_ids:
            file_ids[old] = "file-%d" % (len(file_ids) + 1)
    for f in root.iter("file"):
        f.set("id", file_ids[f.get("id")])

    return seq_name, len(clip_meta), len(components)


# ---------------------------------------------------------------- 达芬奇映射

def connect_resolve():
    sys.path.insert(0, os.path.join(RESOLVE_API_DIR, "Modules"))
    os.environ.setdefault("RESOLVE_SCRIPT_API", RESOLVE_API_DIR)
    os.environ.setdefault("RESOLVE_SCRIPT_LIB", RESOLVE_LIB)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        return None, "无法加载达芬奇脚本模块：%s" % e
    r = dvr.scriptapp("Resolve")
    if not r:
        return None, "连接不上达芬奇。请先启动达芬奇，并在 首选项>系统>常规 里把外部脚本设为“本地”。"
    return r, None


def pick_timeline(resolve, seq_name, duration, n_audio):
    project = resolve.GetProjectManager().GetCurrentProject()
    if not project:
        return None, "达芬奇里没有打开的项目"
    cur = project.GetCurrentTimeline()
    all_tl = []
    for i in range(1, project.GetTimelineCount() + 1):
        t = project.GetTimelineByIndex(i)
        if t is not None:
            all_tl.append(t)
    ordered = ([cur] if cur is not None else []) + [t for t in all_tl if t is not cur]
    by_name = [t for t in ordered if t.GetName() == seq_name]
    pick = by_name[0] if by_name else (all_tl[0] if len(all_tl) == 1 else None)
    if pick is None:
        return None, "达芬奇里找不到名为「%s」的时间线（当前打开的是「%s」）" % (
            seq_name, cur.GetName() if cur else "无")
    real_dur = pick.GetEndFrame() - pick.GetStartFrame()
    if abs(real_dur - duration) > 2:
        return None, ("时间线对不上：XML 长度 %d 帧，达芬奇「%s」是 %d 帧。"
                      "请导出同一条时间线。" % (duration, pick.GetName(), real_dur))
    n_tracks = pick.GetTrackCount("audio")
    if n_audio and n_tracks != n_audio:
        return None, ("时间线对不上：XML 有 %d 条音轨，达芬奇「%s」有 %d 条。"
                      % (n_audio, pick.GetName(), n_tracks))
    return pick, None


def build_map_from_resolve(resolve, timeline, fps):
    base = timeline.GetStartFrame()
    rows = []
    for ti in range(1, timeline.GetTrackCount("audio") + 1):
        for item in timeline.GetItemListInTrack("audio", ti):
            raw = item.GetSourceAudioChannelMapping() or "{}"
            try:
                m = json.loads(raw)
            except ValueError:
                m = {}
            linked = m.get("linked_audio") or {}
            entry = linked.get(str(ti))
            if entry is None and len(linked) == 1:
                entry = next(iter(linked.values()))
            path = entry.get("path") if entry else None
            off = entry.get("offset") if entry else None
            ch = None
            if path:
                same = sorted(int(k) for k in linked if linked[k].get("path") == path)
                if ti in same:
                    ch = same.index(ti) + 1
                elif entry is not None:
                    ch = 1
            rows.append({
                "a": ti,
                "s": item.GetStart() - base,
                "e": item.GetEnd() - base,
                "name": item.GetName(),
                "path": path,
                "off": off,
                "ch": ch,
            })
    return rows


def load_map_file(path):
    data = json.load(open(path, encoding="utf-8"))
    rows = data.get("rows") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        die("映射文件格式不对：%s" % path)
    return rows, (data if isinstance(data, dict) else {})


def save_map_file(input_path, seq_name, fps, duration, n_audio, rows):
    dst = os.path.join(os.path.dirname(os.path.abspath(input_path)),
                       os.path.splitext(os.path.basename(input_path))[0] + ".audio_map.json")
    try:
        with open(dst, "w", encoding="utf-8") as f:
            json.dump({"seq": seq_name, "fps": fps, "duration": duration,
                       "tracks": n_audio, "rows": rows}, f,
                      ensure_ascii=False, indent=1)
        log("映射缓存：%s" % dst)
    except OSError as e:
        log("映射缓存写入失败（不影响转换）：%s" % e)


def get_mapping(input_path, map_path, seq_name, duration, n_audio, fps, allow_resolve):
    stem = os.path.splitext(os.path.basename(input_path))[0]
    for cand in (map_path,
                 os.path.join(os.path.dirname(input_path), stem + ".audio_map.json"),
                 os.path.join(os.path.dirname(input_path), "audio_map.json")):
        if not cand or not os.path.exists(cand):
            continue
        try:
            rows, meta = load_map_file(cand)
        except Exception as e:
            log("映射：读不了 %s（%s），跳过" % (cand, e))
            continue
        # 旧缓存可能对不上重新导出过的时间线，长度或轨数不符就不用
        if meta.get("duration") not in (None, duration) or \
                meta.get("tracks") not in (None, n_audio):
            log("映射：%s 和当前 XML 对不上，重新获取" % os.path.basename(cand))
            continue
        log("映射：使用 %s" % cand)
        return rows, None, True
    if not allow_resolve:
        return None, "没有可用的映射缓存文件，且已关闭读取达芬奇。", False
    resolve, err = connect_resolve()
    if not resolve:
        return None, err, False
    timeline, err = pick_timeline(resolve, seq_name, duration, n_audio)
    if not timeline:
        return None, err, False
    log("映射：从达芬奇读取「%s」" % timeline.GetName())
    return build_map_from_resolve(resolve, timeline, fps), None, False


# ---------------------------------------------------------------- 音频事实

class AudioFacts:
    def __init__(self, fps):
        self.fps = fps
        self.cache = {}

    def get(self, path):
        if path not in self.cache:
            r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "a:0",
                                "-show_entries", "stream=channels,sample_rate",
                                "-show_entries", "format=duration",
                                "-of", "json", path],
                               capture_output=True, text=True)
            try:
                d = json.loads(r.stdout)
                st = d["streams"][0]
                ch = int(st["channels"])
                rate = int(st["sample_rate"])
                dur = float(d["format"]["duration"])
                self.cache[path] = (ch, rate, int(round(dur * self.fps)))
            except Exception:
                self.cache[path] = (0, 0, 0)
        return self.cache[path]


# ---------------------------------------------------------------- 音频修补

def build_wav_def(path, facts, fps, tb, ntsc, existing_id=None):
    ch, rate, frames = facts.get(path)
    f = ET.Element("file", {"id": existing_id or ("wav-%d" % (abs(hash(path)) % 10 ** 9))})
    ET.SubElement(f, "name").text = os.path.basename(path)
    ET.SubElement(f, "pathurl").text = "file://" + urllib.parse.quote(path, safe="/")
    r = ET.SubElement(f, "rate")
    ET.SubElement(r, "timebase").text = str(tb)
    ET.SubElement(r, "ntsc").text = "TRUE" if ntsc else "FALSE"
    ET.SubElement(f, "duration").text = str(frames)
    tc = ET.SubElement(f, "timecode")
    ET.SubElement(tc, "string").text = "00:00:00:00"
    ET.SubElement(tc, "frame").text = "0"
    ET.SubElement(tc, "displayformat").text = "NDF"
    tr = ET.SubElement(tc, "rate")
    ET.SubElement(tr, "timebase").text = str(tb)
    ET.SubElement(tr, "ntsc").text = "TRUE" if ntsc else "FALSE"
    m = ET.SubElement(f, "media")
    a = ET.SubElement(m, "audio")
    sc = ET.SubElement(a, "samplecharacteristics")
    ET.SubElement(sc, "depth").text = "24"
    ET.SubElement(sc, "samplerate").text = str(rate or 48000)
    ET.SubElement(a, "channelcount").text = str(ch or 1)
    return f


def file_path_of(f):
    url = f.findtext("pathurl") or ""
    return urllib.parse.unquote(url[7:]) if url.startswith("file://") else ""


def patch_audio(seq, rows, facts, fps, tb, ntsc, stats, issues):
    """换素材、算入出点。轨道位置 start/end 一律保留达芬奇原值，绝不移动。"""
    spf = 48000.0 / fps
    audio = seq.find("media/audio")
    if audio is None:
        die("XML 里没有音频轨。")
    total_clips = sum(len(t.findall("clipitem")) for t in audio.findall("track"))

    by_key = {}
    for r in rows:
        by_key[(r.get("a"), r.get("s"), r.get("e"))] = r

    defs = {}
    for f in seq.iter("file"):
        if f.find("media") is not None:
            defs[f.get("id")] = f

    clips_by_id = {c.get("id"): c for c in seq.iter("clipitem") if c.get("id")}

    def linked_video(c):
        for link in c.findall("link"):
            if (link.findtext("mediatype") or "").strip() != "video":
                continue
            v = clips_by_id.get(link.findtext("linkclipref"))
            if v is not None:
                return v
        return None

    SNAP = 15
    kept = collections.Counter()

    wav_defs = {}
    next_id = [0]

    def wav_def(path):
        if path not in wav_defs:
            next_id[0] += 1
            wav_defs[path] = build_wav_def(path, facts, fps, tb, ntsc, existing_id="file-w%d" % next_id[0])
        return wav_defs[path]

    def set_text(parent, tag, val):
        el = parent.find(tag)
        if el is None:
            el = ET.SubElement(parent, tag)
        el.text = str(val)

    plans = []
    needs = {}

    def need(path, ch, in_f, out_f):
        lo, hi = needs.get((path, ch), (in_f, out_f))
        needs[(path, ch)] = (min(lo, in_f), max(hi, out_f))

    for ti, track in enumerate(audio.findall("track"), 1):
        for c in list(track.findall("clipitem")):
            s, e = fmt_frames(c, "start"), fmt_frames(c, "end")
            dur = e - s
            fe = c.find("file")
            src_path = file_path_of(defs.get(fe.get("id"))) if fe is not None else ""
            is_xml_wav = src_path.lower().endswith((".wav", ".bwf", ".aif", ".aiff"))

            if is_xml_wav:
                path = src_path
                ch = int(c.findtext("sourcetrack/trackindex") or 1)
                in_f = int(c.findtext("in") or 0)
                total_ch, _, _ = facts.get(path)
                if ch < 1 or ch > total_ch:
                    issues.append(("通道越界", ti, s, e, path, "ch%d/%d" % (ch, total_ch)))
                stats["直连WAV"] += 1
            else:
                row = by_key.get((ti, s, e))
                path = (row or {}).get("path")
                if not path:
                    track.remove(c)
                    stats["丢弃_无外部音频"] += 1
                    continue
                ch = int(row.get("ch") or 1)
                off = row.get("off")
                # 映射里带了 sin 时以它为准（达芬奇 API 的素材入点，比 XML 精确一帧）
                in_f = int(row["sin"]) if row.get("sin") is not None else int(c.findtext("in") or 0)
                if off is not None:
                    in_f = int(round(float(off) / spf + in_f))
                total_ch, _, _ = facts.get(path)
                if ch < 1 or ch > total_ch:
                    issues.append(("通道越界", ti, s, e, path, "ch%d/%d" % (ch, total_ch)))
                stats["外接WAV"] += 1

            v = linked_video(c)
            if v is not None:
                vs, ve = fmt_frames(v, "start"), fmt_frames(v, "end")
                if (vs, ve) != (s, e):
                    ns, ne = s, e
                    if abs(vs - s) <= SNAP:
                        ns = vs
                        if abs(ve - e) <= SNAP:
                            ne = ve
                        elif e < ve and ve - e <= 300:
                            # 画面比声音长一点：尾部用静音补足，超过 10 秒的交给人耳确认
                            ne = ve
                    if (ns, ne) != (s, e):
                        # 位置平移多少，入点就跟着平移多少，声音内容不变
                        in_f += ns - s
                        s, e = ns, ne
                        dur = e - s
                        set_text(c, "start", s)
                        set_text(c, "end", e)
                        stats["对齐微调"] += 1
                    if (vs, ve) != (s, e):
                        kept[(vs - s, ve - e)] += 1

            need(path, ch, in_f, in_f + dur)
            plans.append({"el": c, "path": path, "ch": ch, "in_f": in_f, "dur": dur})

            d = wav_def(path)
            old = c.find("file")
            idx = list(c).index(old) if old is not None else list(c).index(c.find("out")) + 1
            if old is not None:
                c.remove(old)
            c.insert(idx, ET.Element("file", {"id": d.get("id")}))
            st = c.find("sourcetrack")
            if st is None:
                st = ET.Element("sourcetrack")
                c.insert(idx + 1, st)
            set_text(st, "mediatype", "audio")
            set_text(st, "trackindex", ch)
            for flt in c.findall("filter"):
                set_text(flt, "start", 0)
                set_text(flt, "end", dur)

    for track in audio.findall("track"):
        if track.find("enabled") is None:
            ET.SubElement(track, "enabled").text = "TRUE"
            ET.SubElement(track, "locked").text = "FALSE"

    if audio.find("format") is None:
        fmt = ET.Element("format")
        sc = ET.SubElement(fmt, "samplecharacteristics")
        ET.SubElement(sc, "depth").text = "24"
        ET.SubElement(sc, "samplerate").text = "48000"
        audio.insert(0, fmt)
    if audio.find("numOutputChannels") is None:
        ET.SubElement(audio, "numOutputChannels").text = "2"
    for tag, idx in (("numOutputChannels", 0), ("format", 1)):
        el = audio.find(tag)
        if el is not None:
            audio.remove(el)
            audio.insert(idx, el)

    all_ids = {c.get("id") for c in seq.iter("clipitem")}
    for c in seq.iter("clipitem"):
        seen = set()
        for link in list(c.findall("link")):
            ref = link.findtext("linkclipref")
            if ref not in all_ids or ref in seen:
                c.remove(link)
            else:
                seen.add(ref)

    wav_ids = {f.get("id"): f for f in wav_defs.values()}
    placed = set()
    for c in seq.iter("clipitem"):
        f = c.find("file")
        if f is not None and f.get("id") in wav_ids and f.get("id") not in placed:
            full = wav_ids[f.get("id")]
            idx = list(c).index(f)
            c.remove(f)
            c.insert(idx, full)
            placed.add(f.get("id"))
    stats["WAV定义"] = len(wav_ids)
    for (ds, de), n in sorted(kept.items(), key=lambda kv: -kv[1])[:8]:
        issues.append(("音画错位(保持原样)", "音频比画面 起点%+d帧 / 终点%+d帧" % (ds, de),
                       "%d 条片段" % n))
    lost = stats["丢弃_无外部音频"]
    if lost > max(30, 0.05 * total_clips):
        die("映射和 XML 对不上：%d/%d 条音频找不到外部录音（%d%%）。"
            "通常是这份映射不是这条时间线的，请让达芬奇打开对应时间线后重转。"
            % (lost, total_clips, round(100.0 * lost / max(total_clips, 1))))
    log("  音频：外接 WAV %d 条，直连 WAV %d 条，丢弃无外部音频 %d 条"
        % (stats["外接WAV"], stats["直连WAV"], lost))
    return wav_defs, plans, needs


def compute_pads(needs, facts, spf, cap_seconds=300):
    """每条 WAV/声道要补多少静音（采样数），好让片段位置不动也能拿到素材。"""
    pads = {}
    for (path, ch), (lo, hi) in needs.items():
        _, _, frames = facts.get(path)
        cap = int(cap_seconds * 48000)
        head = min(int(math.ceil(max(0, -lo) * spf)), cap)
        tail = min(int(math.ceil(max(0, hi - frames) * spf)), cap)
        pads[(path, ch)] = (head, tail)
    return pads


def apply_placements(plans, pads, spf, stats, issues):
    """片段位置保持达芬奇原值，只写入点/出点。"""
    loud = collections.Counter()
    for p in plans:
        head, tail = pads.get((p["path"], p["ch"]), (0, 0))
        c = p["el"]
        in_f = p["in_f"] + int(round(head / spf))
        out_f = in_f + p["dur"]
        if head:
            stats["补齐静音_头"] += 1
        if tail:
            stats["补齐静音_尾"] += 1
        if max(head, tail) > 48000:
            loud[(p["path"], head, tail)] += 1
        el = c.find("in")
        if el is None:
            el = ET.SubElement(c, "in")
        el.text = str(in_f)
        el = c.find("out")
        if el is None:
            el = ET.SubElement(c, "out")
        el.text = str(out_f)
        el = c.find("duration")
        if el is None:
            el = ET.SubElement(c, "duration")
        el.text = str(p["dur"])
        for flt in c.findall("filter"):
            for tag, val in (("start", 0), ("end", p["dur"])):
                f = flt.find(tag)
                if f is None:
                    f = ET.SubElement(flt, tag)
                f.text = str(val)
    for (path, head, tail), n in sorted(loud.items(), key=lambda kv: -max(kv[0][1], kv[0][2])):
        parts = []
        if head:
            parts.append("头补静音 %.1fs" % (head / 48000.0))
        if tail:
            parts.append("尾补静音 %.1fs" % (tail / 48000.0))
        issues.append(("录音比画面短", os.path.basename(path), " / ".join(parts),
                       "%d 条片段" % n))


# ---------------------------------------------------------------- 单声道拆分

def default_mono_dir(wav_paths, input_path):
    dirs = {os.path.dirname(p) for p in wav_paths}
    if len(dirs) == 1:
        d = next(iter(dirs))
        if not d.rstrip("/").endswith("_Mono"):
            return d + "_Mono"
    stem = os.path.splitext(os.path.basename(input_path))[0]
    return os.path.join(os.path.dirname(input_path), stem + "_Mono")


def mono_path(mono_dir, src, ch, head=0, tail=0):
    stem = os.path.splitext(os.path.basename(src))[0]
    if head or tail:
        return os.path.join(mono_dir, "%s_ch%02d_p%07d_%07d.wav" % (stem, ch, head, tail))
    return os.path.join(mono_dir, "%s_ch%02d.wav" % (stem, ch))


def split_mono(items, mono_dir, stats, jobs=8, force=False):
    """items: (src, ch, head_pad_samples, tail_pad_samples)"""
    os.makedirs(mono_dir, exist_ok=True)

    def make(item):
        src, ch, head, tail = item
        out = mono_path(mono_dir, src, ch, head, tail)
        if not force and os.path.exists(out) and os.path.getsize(out) > 1000:
            return out, "skip", ""
        filters = ["pan=mono|c0=c%d" % (ch - 1)]
        if head:
            filters.append("adelay=delays=%dS:all=1" % head)
        if tail:
            filters.append("apad=pad_len=%d" % tail)
        cmd = [FFMPEG, "-y", "-v", "error", "-i", src,
               "-af", ",".join(filters),
               "-c:a", "pcm_s24le", "-ar", "48000", out]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) <= 1000:
            return out, "fail", (r.stderr or "")[-300:]
        return out, "ok", ""

    done = 0
    result = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as ex:
        for item, (out, status, err) in zip(sorted(items), ex.map(make, sorted(items))):
            result[(item[0], item[1])] = out
            stats["单声道_新建" if status == "ok" else
                  ("单声道_复用" if status == "skip" else "单声道_失败")] += 1
            if item[2] or item[3]:
                stats["单声道_补静音"] += 1
            if status == "fail":
                wan(out, "ffmpeg 拆分失败：" + err)
            done += 1
            if done % 100 == 0:
                log("  拆分进度 %d/%d" % (done, len(items)))
    return result


def rewrite_to_mono(seq, mono_map, tb, ntsc, facts, stats, issues):
    audio = seq.find("media/audio")
    mono_defs = {}
    next_id = [0]

    def mono_def(src, ch):
        key = mono_map[(src, ch)]
        if key not in mono_defs:
            next_id[0] += 1
            _, rate, frames = facts.get(key)
            f = ET.Element("file", {"id": "mono-%d" % next_id[0]})
            ET.SubElement(f, "name").text = os.path.basename(key)
            ET.SubElement(f, "pathurl").text = "file://" + urllib.parse.quote(key, safe="/")
            r = ET.SubElement(f, "rate")
            ET.SubElement(r, "timebase").text = str(tb)
            ET.SubElement(r, "ntsc").text = "TRUE" if ntsc else "FALSE"
            ET.SubElement(f, "duration").text = str(frames)
            tc = ET.SubElement(f, "timecode")
            ET.SubElement(tc, "string").text = "00:00:00:00"
            ET.SubElement(tc, "frame").text = "0"
            ET.SubElement(tc, "displayformat").text = "NDF"
            tr = ET.SubElement(tc, "rate")
            ET.SubElement(tr, "timebase").text = str(tb)
            ET.SubElement(tr, "ntsc").text = "TRUE" if ntsc else "FALSE"
            m = ET.SubElement(f, "media")
            a = ET.SubElement(m, "audio")
            sc = ET.SubElement(a, "samplecharacteristics")
            ET.SubElement(sc, "depth").text = "24"
            ET.SubElement(sc, "samplerate").text = str(rate or 48000)
            ET.SubElement(a, "channelcount").text = "1"
            mono_defs[key] = f
        return mono_defs[key]

    defs = {}
    for f in seq.iter("file"):
        if f.find("media") is not None and f.find("pathurl") is not None:
            defs[f.get("id")] = f

    placed = set()
    for track in audio.findall("track"):
        for c in list(track.findall("clipitem")):
            fe = c.find("file")
            d = defs.get(fe.get("id")) if fe is not None else None
            src = file_path_of(d) if d is not None else ""
            ch = int(c.findtext("sourcetrack/trackindex") or 1)
            out = mono_map.get((src, ch))
            if not out or not os.path.exists(out):
                track.remove(c)
                stats["丢弃_缺少单声道"] += 1
                issues.append(("缺少单声道", src, ch))
                continue
            nd = mono_def(src, ch)
            idx = list(c).index(fe)
            c.remove(fe)
            if nd.get("id") in placed:
                c.insert(idx, ET.Element("file", {"id": nd.get("id")}))
            else:
                c.insert(idx, nd)
                placed.add(nd.get("id"))
            st = c.find("sourcetrack")
            for t in list(st):
                st.remove(t)
            ET.SubElement(st, "mediatype").text = "audio"
            ET.SubElement(st, "trackindex").text = "1"
    stats["单声道_定义"] = len(placed)


# ---------------------------------------------------------------- 链接表重建

def rebuild_links(seq):
    """按最终片段顺序重写 link 表：clipindex 必须等于片段在本轨的序号，
    否则 Premiere 会按序号把音频配到下一条画面上。"""
    meta = {}
    for kind in ("video", "audio"):
        cont = seq.find("media/" + kind)
        if cont is None:
            continue
        for ti, track in enumerate(cont.findall("track"), 1):
            for ci, c in enumerate(track.findall("clipitem"), 1):
                cid = c.get("id")
                if cid:
                    meta[cid] = (kind, ti, ci, c)

    parent = {k: k for k in meta}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for cid, (_, _, _, item) in meta.items():
        for ref in item.findall("link/linkclipref"):
            other = ref.text
            if other in meta and find(cid) != find(other):
                parent[find(other)] = find(cid)

    groups = collections.defaultdict(list)
    for cid in meta:
        groups[find(cid)].append(cid)

    for members in groups.values():
        members.sort(key=lambda c: (meta[c][0] != "video", meta[c][1], meta[c][2]))
        for cid in members:
            item = meta[cid][3]
            for link in item.findall("link"):
                item.remove(link)
            comments = item.find("comments")
            anchor = list(item).index(comments) if comments is not None else len(item)
            for member in members:
                kind, ti, ci, _ = meta[member]
                link = ET.Element("link")
                ET.SubElement(link, "linkclipref").text = member
                ET.SubElement(link, "mediatype").text = kind
                ET.SubElement(link, "trackindex").text = str(ti)
                ET.SubElement(link, "clipindex").text = str(ci)
                ET.SubElement(link, "groupindex").text = "1"
                item.insert(anchor, link)
                anchor += 1
    return len(groups)


# ---------------------------------------------------------------- 校验 + 输出

def validate(seq, stats):
    problems = []
    audio_clips = video_clips = 0
    full_defs = {f.get("id"): f for f in seq.iter("file") if f.find("pathurl") is not None}
    for mediatype in ("video", "audio"):
        container = seq.find("media/" + mediatype)
        if container is None:
            continue
        for ti, track in enumerate(container.findall("track"), 1):
            for c in track.findall("clipitem"):
                if mediatype == "video":
                    video_clips += 1
                else:
                    audio_clips += 1
                s, e = fmt_frames(c, "start"), fmt_frames(c, "end")
                dur = int(c.findtext("duration") or 0)
                if dur != e - s:
                    problems.append(("duration!=end-start", mediatype, ti, c.findtext("name")))
                ref = c.find("file")
                d = full_defs.get(ref.get("id")) if ref is not None else None
                path = file_path_of(d) if d is not None else ""
                if not path:
                    problems.append(("空文件引用", mediatype, ti, c.findtext("name")))
                    continue
                if not os.path.exists(path):
                    problems.append(("素材不存在", path))
                if mediatype == "audio":
                    if d.findtext("media/audio/channelcount") != "1":
                        problems.append(("channelcount!=1", path))
                    if c.findtext("sourcetrack/trackindex") != "1":
                        problems.append(("trackindex!=1", path))
                    in_f, out_f = int(c.findtext("in") or 0), int(c.findtext("out") or 0)
                    if in_f < 0 or out_f < in_f:
                        problems.append(("in/out异常", path, in_f, out_f))
                    frames = int(d.findtext("duration") or 0)
                    if frames and out_f > frames:
                        problems.append(("超出素材长度", path, out_f, frames))
    stats["视频片段"] = video_clips
    stats["音频片段"] = audio_clips
    return problems


def write_xml(root, dst):
    raw = ET.tostring(root, encoding="UTF-8")
    raw = raw.translate(None, CTRL)
    with open(dst, "wb") as fh:
        fh.write(b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n')
        fh.write(raw)


# ---------------------------------------------------------------- 主流程

def default_out_path(input_path):
    stem = os.path.splitext(os.path.basename(input_path))[0]
    return os.path.join(os.path.dirname(input_path), stem + "_Premiere.xml")


def run_conversion(input_path, out_path=None, mono_dir=None, map_path=None,
                   force_split=False, allow_resolve=True):
    if not os.path.exists(input_path):
        die("文件不存在：%s" % input_path)
    if not FFMPEG or not os.path.exists(FFMPEG):
        die("找不到 ffmpeg。请先安装：brew install ffmpeg")

    log("读取 %s" % input_path)
    root = load_tree(input_path)
    seq = find_sequence(root)
    seq_name, n_clips, n_links = normalize(root, seq)
    duration = int(seq.findtext("duration") or 0)
    audio_container = seq.find("media/audio")
    if audio_container is None or not audio_container.findall("track"):
        die("XML 里没有音频轨，无法换用外接录音。")
    n_audio = len(audio_container.findall("track"))
    video_container = seq.find("media/video")
    n_video = len(video_container.findall("track")) if video_container is not None else 0

    rate = seq.find("media/video/format/samplecharacteristics/rate")
    tb = int(rate.findtext("timebase") or 30) if rate is not None else 30
    ntsc = (rate.findtext("ntsc") or "TRUE").upper() == "TRUE" if rate is not None else True
    fps = tb * 1000.0 / 1001.0 if ntsc else float(tb)
    log("时间线：%s | %d 帧 | %.2f fps | %d 视频轨 / %d 音频轨"
        % (seq_name, duration, fps, n_video, n_audio))

    rows, err, _ = get_mapping(input_path, map_path, seq_name, duration,
                                       n_audio, fps, allow_resolve)
    if rows is None:
        die(err + "\n提示：在达芬奇里打开这条时间线后重试，或指定映射缓存文件。")
    save_map_file(input_path, seq_name, fps, duration, n_audio, rows)

    facts = AudioFacts(fps)
    stats = collections.Counter()
    issues = []

    log("修补音频引用…")
    wav_defs, plans, needs = patch_audio(seq, rows, facts, fps, tb, ntsc, stats, issues)

    spf = 48000.0 / fps
    pads = compute_pads(needs, facts, spf)
    items = sorted({(p["path"], p["ch"]) + pads.get((p["path"], p["ch"]), (0, 0))
                    for p in plans})
    mono_dir = mono_dir or default_mono_dir({p for p, *_ in items}, input_path)
    padded = sum(1 for it in items if it[2] or it[3])
    log("拆分单声道 → %s（%d 路%s%s）"
        % (mono_dir, len(items), "，补静音 %d 路" % padded if padded else "",
           "，强制重做" if force_split else ""))
    mono_map = split_mono(items, mono_dir, stats, force=force_split)

    apply_placements(plans, pads, spf, stats, issues)
    log("改写为单声道引用…")
    rewrite_to_mono(seq, mono_map, tb, ntsc, facts, stats, issues)

    n_groups = rebuild_links(seq)
    log("链接表：%d 组" % n_groups)

    ET.indent(root, space="    ")
    out = out_path or default_out_path(input_path)
    parent = os.path.dirname(out)
    if parent:
        os.makedirs(parent, exist_ok=True)
    write_xml(root, out)

    log("校验…")
    problems = validate(seq, stats)
    log("校验：%d 个问题" % len(problems) if problems else "校验：通过")

    return {
        "out": out,
        "seq_name": seq_name,
        "mono_dir": mono_dir,
        "stats": dict(stats),
        "issues": issues,
        "problems": problems,
        "duration": duration,
        "fps": fps,
        "n_video": n_video,
        "n_audio": n_audio,
    }


def cli(argv):
    ap = argparse.ArgumentParser(description="达芬奇 FCP7 XML → Premiere XML")
    ap.add_argument("input")
    ap.add_argument("--out", help="输出 XML 路径")
    ap.add_argument("--mono-dir", help="单声道 WAV 输出目录")
    ap.add_argument("--map", help="音频映射 json（不给则找同名缓存或从达芬奇读取）")
    ap.add_argument("--force-split", action="store_true", help="强制重新拆分单声道")
    ap.add_argument("--no-resolve", action="store_true", help="只用映射文件，不连达芬奇")
    args = ap.parse_args(argv)
    try:
        res = run_conversion(args.input, args.out, args.mono_dir, args.map,
                             args.force_split, not args.no_resolve)
    except ConvertError as e:
        print("错误：%s" % e, flush=True)
        return 2
    print("")
    print("完成：%s" % res["out"], flush=True)
    print("概要：" + " / ".join("%s %d" % (k, v) for k, v in sorted(res["stats"].items())),
          flush=True)
    if res["issues"]:
        print("需要留意 %d 条：" % len(res["issues"]), flush=True)
        for it in res["issues"][:12]:
            print("  · " + " / ".join(str(x) for x in it), flush=True)
        if len(res["issues"]) > 12:
            print("  … 另有 %d 条" % (len(res["issues"]) - 12), flush=True)
    return 0 if not res["problems"] else 1


# ---------------------------------------------------------------- 界面

class App:
    def __init__(self, root, initial_input=None):
        self.root = root
        self.running = False
        self.installing = False
        self.out_manual = False
        self.last = None
        self.path_win = None
        self.q = _queue.Queue()
        self.widgets = []
        self._build()
        if initial_input:
            self.input_var.set(initial_input)
            if os.path.exists(initial_input):
                self.out_var.set(default_out_path(initial_input))
                self.root.after(600, lambda: self.show_media_paths(initial_input))
        self.root.after(250, self.ensure_deps)

    def _build(self):
        self.root.title("达芬奇 → Premiere")
        w, h = 860, 740
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(0, (self.root.winfo_screenheight() - h) // 2 - 30)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.root.minsize(740, 660)
        self.root.configure(bg="#f4f4f2")
        self.style = ttk.Style(self.root)
        try:
            self.style.theme_use("aqua")
        except tk.TclError:
            pass

        outer = ttk.Frame(self.root, padding=(22, 18, 22, 14))
        outer.pack(fill="both", expand=True)

        ttk.Label(outer, text="达芬奇 → Premiere",
                  font=("PingFang SC", 20, "bold")).pack(anchor="w")
        ttk.Label(outer,
                  text="导入达芬奇导出的时间线 XML，导出 Premiere 可直接导入的 XML；"
                       "机内音自动换成外接 WAV 单声道。",
                  font=("PingFang SC", 12), foreground="#5a5a5a",
                  wraplength=790, justify="left").pack(anchor="w", pady=(2, 16))

        form = ttk.Frame(outer)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        self.input_var = tk.StringVar()
        self.out_var = tk.StringVar()
        self.mono_var = tk.StringVar()
        self.force_split = tk.BooleanVar(value=False)
        self.allow_resolve = tk.BooleanVar(value=True)

        def add_row(r, label, var, cmd):
            ttk.Label(form, text=label, width=8, anchor="e").grid(
                row=r * 2, column=0, sticky="e", padx=(0, 10), pady=(6, 0))
            e = ttk.Entry(form, textvariable=var, font=("PingFang SC", 12))
            e.grid(row=r * 2, column=1, sticky="ew", pady=(6, 0))
            b = ttk.Button(form, text="选择…", width=7, command=cmd)
            b.grid(row=r * 2, column=2, padx=(10, 0), pady=(6, 0))
            self.widgets += [e, b]
            return e

        def add_hint(r, text):
            ttk.Label(form, text=text, font=("PingFang SC", 11),
                      foreground="#8a8a8a").grid(
                row=r * 2 + 1, column=1, sticky="w", pady=(1, 2))

        self.input_entry = add_row(0, "达芬奇 XML", self.input_var, self.choose_input)
        add_hint(0, "达芬奇里：文件 → 导出 → 时间线（FCP7 XML）")
        self.out_entry = add_row(1, "导出到", self.out_var, self.choose_out)
        add_hint(1, "给 Premiere 导入的新 XML；留空 = 原文件旁加 _Premiere")
        self.mono_entry = add_row(2, "单声道目录", self.mono_var, self.choose_mono)
        add_hint(2, "留空 = 自动放在音频素材旁的 _Mono 文件夹")

        self.adv_btn = ttk.Button(outer, text="高级选项 ▾", width=10,
                                  command=self.toggle_advanced)
        self.adv_btn.pack(anchor="w", pady=(10, 0))

        self.adv = ttk.Frame(outer)
        adv_form = ttk.Frame(self.adv)
        adv_form.pack(fill="x")
        adv_form.columnconfigure(0, weight=1)
        ttk.Checkbutton(adv_form, text="强制重新拆分单声道",
                        variable=self.force_split).grid(
            row=0, column=0, sticky="w", pady=(4, 0))
        ttk.Label(adv_form, text="平时不用勾；只有想重新生成已经存在的单声道 WAV 时才勾。",
                  font=("PingFang SC", 11), foreground="#8a8a8a").grid(
            row=1, column=0, sticky="w", pady=(1, 6), padx=(20, 0))
        ttk.Checkbutton(adv_form, text="从达芬奇读取音频映射",
                        variable=self.allow_resolve).grid(
            row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Label(adv_form, text="没找到 .audio_map.json 缓存时，从正在运行的达芬奇里读；"
                                 "取消勾选就只用缓存。",
                  font=("PingFang SC", 11), foreground="#8a8a8a").grid(
            row=3, column=0, sticky="w", pady=(1, 6), padx=(20, 0))

        logf = ttk.Frame(outer)
        logf.pack(fill="both", expand=True, pady=(14, 0))
        self.log = tk.Text(logf, height=12, wrap="word", font=("Menlo", 11),
                           bg="#ffffff", relief="solid", bd=1, padx=10, pady=8,
                           state="disabled")
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.bar = ttk.Progressbar(outer, mode="indeterminate")
        self.bar.pack(fill="x", pady=(12, 0))

        bottom = ttk.Frame(outer)
        bottom.pack(fill="x", pady=(10, 0))
        left = ttk.Frame(bottom)
        left.pack(side="left", fill="x", expand=True)
        self.status = ttk.Label(left, text="准备就绪", font=("PingFang SC", 13, "bold"))
        self.status.pack(anchor="w")
        self.detail = ttk.Label(left, text="先选择达芬奇导出的 XML",
                                font=("PingFang SC", 11), foreground="#666",
                                wraplength=450, justify="left")
        self.detail.pack(anchor="w")

        right = ttk.Frame(bottom)
        right.pack(side="right", padx=(12, 0))
        self.btn_open = ttk.Button(right, text="在访达中显示", command=self.reveal,
                                   state="disabled")
        self.btn_open.pack(side="left", padx=(0, 8))
        self.btn_start = ttk.Button(right, text="开始转换", command=self.start)
        self.btn_start.pack(side="left")

        self.input_var.trace_add("write", self.on_input_changed)
        self.out_entry.bind("<KeyRelease>", lambda e: setattr(self, "out_manual", True))
        self.root.bind("<Return>", lambda e: self.start())
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---- 事件

    def on_input_changed(self, *_):
        p = self.input_var.get().strip()
        if p and not self.out_manual:
            self.out_var.set(default_out_path(p))

    def toggle_advanced(self):
        if self.adv.winfo_manager():
            self.adv.pack_forget()
            self.adv_btn.configure(text="高级选项 ▾")
        else:
            self.adv.pack(fill="x", after=self.adv_btn, pady=(8, 0))
            self.adv_btn.configure(text="高级选项 ▴")

    def choose_input(self):
        p = filedialog.askopenfilename(
            title="选择达芬奇导出的 XML",
            filetypes=[("FCP7 XML", "*.xml"), ("所有文件", "*.*")])
        if p:
            self.out_manual = False
            self.input_var.set(p)
            self.log_line("已选择：%s" % p)
            self.show_media_paths(p)

    def show_media_paths(self, xml_path):
        try:
            paths = media_paths_of(xml_path)
        except ConvertError:
            return
        if not paths:
            return
        if self.path_win is not None and self.path_win.winfo_exists():
            self.path_win.destroy()
        missing = [p for p in paths if not os.path.exists(p)]
        dirs = sorted({os.path.dirname(p) or "/" for p in paths})

        win = tk.Toplevel(self.root)
        self.path_win = win
        win.title("XML 里的素材路径")
        win.configure(bg="#f4f4f2")
        win.transient(self.root)
        win.geometry("820x500")
        win.minsize(560, 360)

        box = ttk.Frame(win, padding=(20, 16, 20, 14))
        box.pack(fill="both", expand=True)

        ttk.Label(box, text="这个 XML 用绝对路径引用素材",
                  font=("PingFang SC", 15, "bold")).pack(anchor="w")
        ttk.Label(box, text="共 %d 个文件，分布在 %d 个文件夹；换电脑或硬盘没挂载就会找不到。"
                            % (len(paths), len(dirs)),
                  font=("PingFang SC", 11), foreground="#5a5a5a").pack(anchor="w", pady=(2, 8))

        textf = ttk.Frame(box)
        textf.pack(fill="both", expand=True)
        body = tk.Text(textf, height=16, wrap="char", font=("Menlo", 10),
                       bg="#ffffff", relief="solid", bd=1, padx=10, pady=8,
                       state="normal")
        sb = ttk.Scrollbar(textf, orient="vertical", command=body.yview)
        body.configure(yscrollcommand=sb.set)
        body.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        for d in dirs:
            body.insert("end", d + "\n")
        body.insert("end", "\n文件：\n")
        for p in paths:
            body.insert("end", ("  " if os.path.exists(p) else "✗ ") + p + "\n")
        body.configure(state="disabled")

        if missing:
            ttk.Label(box, text="✗ 有 %d 个找不到，转换会跳过这些，Premiere 导入后会离线"
                                % len(missing),
                      font=("PingFang SC", 11, "bold"), foreground="#a03030").pack(
                anchor="w", pady=(8, 0))
        else:
            ttk.Label(box, text="✓ 这些文件现在都能找到", font=("PingFang SC", 11, "bold"),
                      foreground="#1c6b3a").pack(anchor="w", pady=(8, 0))

        ttk.Label(box, text="Premiere 导入和实际剪辑都按这些绝对路径取素材；移动素材后请重新导出 XML。",
                  font=("PingFang SC", 11), foreground="#5a5a5a").pack(anchor="w", pady=(2, 8))
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Button(row, text="知道了", command=win.destroy).pack(side="right")
        win.bind("<Escape>", lambda e: win.destroy())
        win.lift()
        win.focus_force()

    def choose_out(self):
        cur = self.out_var.get().strip()
        init_dir = os.path.dirname(cur) if cur else os.path.expanduser("~")
        init_name = os.path.basename(cur) if cur else "Timeline_Premiere.xml"
        p = filedialog.asksaveasfilename(
            title="导出到", defaultextension=".xml", initialdir=init_dir,
            initialfile=init_name, filetypes=[("FCP7 XML", "*.xml")])
        if p:
            self.out_manual = True
            self.out_var.set(p)

    def choose_mono(self):
        p = filedialog.askdirectory(title="选择单声道 WAV 输出目录")
        if p:
            self.mono_var.set(p)

    def on_close(self):
        if self.running:
            self.set_status("转换进行中，请等它完成再关闭窗口", "#a03030")
            return
        self.root.destroy()

    # ---- 日志 / 状态

    def log_line(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def set_status(self, text, color="#1c1c1c"):
        self.status.configure(text=text, foreground=color)

    # ---- 环境

    def ensure_deps(self):
        if refresh_tools():
            resolve_ok = os.path.exists(RESOLVE_API_DIR)
            self.log_line("环境：ffmpeg 已就绪 · " +
                          ("达芬奇脚本接口已就绪" if resolve_ok
                           else "没检测到达芬奇（有映射缓存时不影响转换）"))
            return
        brew = find_brew()
        if not brew:
            self.log_line("环境：没找到 ffmpeg，也没有 Homebrew。")
            messagebox.showwarning(
                "缺少 ffmpeg",
                "转换需要 ffmpeg，这台电脑上没找到，也没有 Homebrew。\n\n"
                "请先安装 Homebrew（https://brew.sh），再重新打开本软件，"
                "它会自动装好 ffmpeg。")
            return
        self.installing = True
        self.log_line("环境：没找到 ffmpeg，正在用 Homebrew 安装（第一次要几分钟）…")
        self.set_status("正在安装 ffmpeg…")
        self.bar.start(14)
        _threading.Thread(target=self._install_ffmpeg, args=(brew,),
                          daemon=True).start()
        self.root.after(150, self._poll)

    def _install_ffmpeg(self, brew):
        try:
            env = dict(os.environ)
            env["PATH"] = os.path.dirname(brew) + ":" + env.get("PATH", "/usr/bin:/bin")
            p = subprocess.Popen([brew, "install", "ffmpeg"], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, bufsize=1, env=env)
            for line in p.stdout:
                line = line.rstrip()
                if line:
                    self.q.put(("log", "  " + line))
            p.wait()
            if p.returncode == 0 and refresh_tools():
                self.q.put(("dep-ok", None))
            else:
                self.q.put(("dep-err", "Homebrew 返回 %d" % p.returncode))
        except Exception as e:
            self.q.put(("dep-err", "%s: %s" % (type(e).__name__, e)))

    # ---- 运行

    def start(self):
        if self.running:
            return
        if self.installing:
            self.set_status("正在安装 ffmpeg，装好再开始", "#a03030")
            return
        inp = self.input_var.get().strip()
        if not inp:
            self.set_status("请先选择达芬奇导出的 XML", "#a03030")
            self.detail.configure(text="点右上角「选择…」或把路径粘到输入框")
            return
        if not os.path.exists(inp):
            self.set_status("找不到这个文件", "#a03030")
            self.detail.configure(text=inp)
            return
        out = self.out_var.get().strip() or default_out_path(inp)
        if not out.lower().endswith(".xml"):
            out += ".xml"
        self.out_var.set(out)
        mono = self.mono_var.get().strip() or None

        self.running = True
        self.last = None
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")
        self.set_status("正在转换…", "#1c1c1c")
        self.detail.configure(text=os.path.basename(inp) + "  →  " + out)
        self.btn_start.configure(state="disabled")
        self.btn_open.configure(state="disabled")
        for w in self.widgets:
            w.configure(state="disabled")
        self.bar.start(14)

        _threading.Thread(target=self._worker,
                          args=(inp, out, mono, None,
                                self.force_split.get(), self.allow_resolve.get()),
                          daemon=True).start()
        self.root.after(120, self._poll)

    def _worker(self, inp, out, mono, mapf, force_split, allow_resolve):
        set_logger(lambda m: self.q.put(("log", m)))
        t0 = _time.time()
        try:
            res = run_conversion(inp, out, mono, mapf, force_split, allow_resolve)
            res["elapsed"] = _time.time() - t0
            self.q.put(("ok", res))
        except ConvertError as e:
            self.q.put(("err", str(e)))
        except Exception as e:
            self.q.put(("err", "%s: %s" % (type(e).__name__, e)))
        finally:
            set_logger(None)
            self.q.put(("done", None))

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log_line(payload)
                elif kind == "ok":
                    self.on_success(payload)
                elif kind == "err":
                    self.on_error(payload)
                elif kind == "done":
                    self.running = False
                    self.bar.stop()
                    self.btn_start.configure(state="normal")
                    for w in self.widgets:
                        w.configure(state="normal")
                elif kind == "dep-ok":
                    self.installing = False
                    self.bar.stop()
                    self.set_status("准备就绪")
                    self.log_line("环境：ffmpeg 装好了（%s）" % FFMPEG)
                elif kind == "dep-err":
                    self.installing = False
                    self.bar.stop()
                    self.set_status("ffmpeg 不可用", "#a03030")
                    self.log_line("环境：ffmpeg 安装失败（%s）" % payload)
                    messagebox.showwarning(
                        "ffmpeg 安装失败",
                        "%s\n\n可以在终端手动运行：brew install ffmpeg" % payload)
        except _queue.Empty:
            pass
        if self.running or self.installing or not self.q.empty():
            self.root.after(120, self._poll)

    def on_success(self, res):
        self.last = res
        st = res["stats"]
        self.set_status("✓ 导出成功")
        self.detail.configure(text=res["out"])
        self.log_line("")
        self.log_line("导出成功：%s" % res["out"])
        self.log_line("用时 %.1f 秒 | 视频 %d 条 · 音频 %d 条 · 单声道 %d 个 · 丢弃 %d 条 · 音画微调 %d 处"
                      % (res["elapsed"], st.get("视频片段", 0), st.get("音频片段", 0),
                         st.get("单声道_定义", 0), st.get("丢弃_无外部音频", 0),
                         st.get("对齐微调", 0)))
        if res["issues"]:
            self.log_line("需要留意 %d 条：" % len(res["issues"]))
            for it in res["issues"][:12]:
                self.log_line("  · " + " / ".join(str(x) for x in it))
            if len(res["issues"]) > 12:
                self.log_line("  … 另有 %d 条" % (len(res["issues"]) - 12))
        if res["problems"]:
            self.log_line("校验发现 %d 个问题。" % len(res["problems"]))
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(res["out"])
            self.log_line("输出路径已复制到剪贴板。")
        except tk.TclError:
            pass
        self.btn_open.configure(state="normal")

    def on_error(self, msg):
        self.set_status("✗ 转换未完成", "#a03030")
        first = msg.split("\n")[0]
        self.detail.configure(text=first[:180])
        self.log_line("")
        for line in msg.split("\n"):
            self.log_line(line)

    # ---- 结果操作

    def reveal(self):
        if self.last:
            subprocess.run(["open", "-R", self.last["out"]])


def gui_main(initial=None):
    if tk is None:
        print("这台机器上的 python3 没有 tkinter，界面无法启动。", flush=True)
        return 2
    root = tk.Tk()
    App(root, initial)
    root.lift()
    root.focus_force()
    try:
        root.attributes("-topmost", True)
        root.after(700, lambda: root.attributes("-topmost", False))
    except tk.TclError:
        pass
    root.mainloop()
    return 0


def main():
    argv = [a for a in sys.argv[1:] if not a.startswith("-psn_")]
    if argv:
        return cli(argv)
    return gui_main()


if __name__ == "__main__":
    sys.exit(main())
