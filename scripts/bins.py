#!/usr/bin/env python3
"""Sort indexed footage into bins -- on paper only.

Nothing in raw_footage/ is moved, renamed or deleted. The result is a record,
work/bins.json, plus a readable view of it, work/bins.md, which /outline and /cut
read in place of footage_map.md.

  bins.py digest EP [--only SUBFOLDER] [--limit N] [--redo]
        register newly indexed clips, then write work/sort/digest.md: what the
        footage-sorter agent needs to sort the next N unsorted clips (shooting order).
        --only   just the clips under raw_footage/SUBFOLDER
        --redo   first clear what Claude sorted (the user's own choices stay)
  bins.py apply  EP PROPOSAL.json [--dry-run] [--force]
        check the agent's proposal and merge it in; all or nothing.
        Clips the user sorted by hand are left alone unless --force.
  bins.py set    EP CLIP... [--location 地點] [--type 類型] [--reject "原因" | --keep]
        CLIP is an index name or a quoted glob ("GX01*"). --keep takes a clip back
        out of the rejects. Add --by user|claude (default user) and --why "...":
        every change is appended to work/sort/sort_edits.jsonl for /learn.
  bins.py rename EP "舊地點" "新地點"     rename a location, or merge it into another
  bins.py layout EP location/type | type/location
  bins.py show   EP                      counts per bin, rejects, unsure, unsorted
  bins.py render EP                      rewrite bins.md (after /index adds clips)

EP is the episode folder (video_editor/<episode>).

A bin is a virtual subfolder: "<地點>/<類型>" by default; `layout` swaps the two
levels. Inside a bin a clip keeps its original path and file name. Clips are tracked
by file name (their index name), so the user may reorganise the subfolders of
raw_footage/: the next run picks up the new paths and keeps the sorting.
Types: 口白 / B-roll / 空景 / 縮時 / 空拍 / 環境音.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import math
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from omc_common import load_json, run, save_json, tc  # noqa: E402

TYPES = ["口白", "B-roll", "空景", "縮時", "空拍", "環境音"]
LAYOUTS = {"location/type": ("location", "type"), "type/location": ("type", "location")}
FIELDS = ("location", "type", "reject", "unsure")
LABEL = {"location": "地點", "type": "類型"}


# ---------- facts: what the index and the files say ----------
def parse_capture(tags: dict, mtime: float | None = None) -> dict:
    """Shooting time and GPS from container tags. The time is the clock reading as
    written, with no timezone maths: iPhones keep local time in creationdate, and most
    action cameras write their local clock into creation_time. That orders the clips
    of one camera; across cameras it is only a hint."""
    t = {str(k).lower(): str(v) for k, v in (tags or {}).items()}
    out = {"captured": None, "captured_src": "none"}
    for key, src in (("com.apple.quicktime.creationdate", "creationdate"),
                     ("creation_time", "creation_time")):
        m = re.match(r"(\d{4})-(\d\d-\d\d)[T ](\d\d:\d\d:\d\d)", t.get(key, ""))
        if m and int(m[1]) >= 2000:  # 1904 / 1970 = a camera whose clock was never set
            out = {"captured": f"{m[1]}-{m[2]}T{m[3]}", "captured_src": src}
            break
    if out["captured"] is None and mtime:
        out = {"captured": dt.datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
               "captured_src": "mtime"}
    for key in ("com.apple.quicktime.location.iso6709", "location", "location-eng"):
        m = re.match(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)", t.get(key, ""))
        if m:
            out["gps"] = [round(float(m[1]), 5), round(float(m[2]), 5)]
            break
    return out


def capture_info(path: Path) -> dict:
    tags, mtime = {}, None
    try:
        mtime = path.stat().st_mtime
        r = run(["ffprobe", "-v", "error", "-print_format", "json",
                 "-show_entries", "format_tags", path], check=False)
        tags = (json.loads(r.stdout or "{}").get("format") or {}).get("tags") or {}
    except (OSError, ValueError):  # no ffprobe, unreadable file: fall back to mtime
        pass
    return parse_capture(tags, mtime)


def clip_facts(idx: Path) -> dict:
    """Same facts as a footage_map.md row, plus the full summary and a few measured
    hints that a clip may be junk."""
    j = load_json(idx)
    m, t = j.get("meta") or {}, j.get("transcript") or {}
    summ = idx.with_name("summary.md")
    lines = ([x.rstrip() for x in summ.read_text(encoding="utf-8").splitlines() if x.strip()]
             if summ.exists() else [])
    dur = float(m.get("duration") or 0)
    sig = []
    if not m.get("has_video", True):
        sig.append("只有聲音")
    if 0 < dur < 1.5:
        sig.append(f"很短（{dur:.1f} 秒）")
    y = (j.get("color") or {}).get("brightness_yavg")
    if y is not None and y < 20:
        sig.append(f"幾乎全黑（平均亮度 {y:g}/255）")
    if y is not None and y > 230:
        sig.append(f"幾乎全白（平均亮度 {y:g}/255）")
    return {"duration": dur, "size": f"{m.get('width', '-')}x{m.get('height', '-')}",
            "chars": t.get("chars", 0), "shots": (j.get("shots") or {}).get("count", "-"),
            "summary": lines, "signals": sig, "index_src": j.get("src", "")}


def scan_raw(ep: Path) -> dict:
    """file name -> [paths relative to the episode], wherever it sits in raw_footage/."""
    found = defaultdict(list)
    for d, _, files in os.walk(ep / "raw_footage", followlinks=True):
        for f in files:
            if not f.startswith("."):
                found[f].append((Path(d) / f).relative_to(ep).as_posix())
    return found


def open_bins(ep: Path):
    """Load bins.json and bring it in line with the index: register new clips, follow
    files the user moved to another subfolder, read shooting time/GPS once per clip.
    Returns (bins, facts per indexed clip, notes to print)."""
    p = ep / "work" / "bins.json"
    b = load_json(p) if p.exists() else {"version": 1, "layout": "location/type", "clips": {}}
    raw, facts, notes = scan_raw(ep), {}, []
    for idx in sorted((ep / "work" / "index").glob("*/index.json")):
        name = idx.parent.name
        f = facts[name] = clip_facts(idx)
        e = b["clips"].setdefault(name, {})
        cands = sorted(raw.get(Path(f["index_src"]).name, []))
        if cands:
            src = e["src"] if e.get("src") in cands else cands[0]
        else:
            parts = Path(f["index_src"]).parts
            src = e.get("src") or (Path(*parts[parts.index("raw_footage"):]).as_posix()
                                   if "raw_footage" in parts else f["index_src"])
            f["missing"] = True
        if e.get("src") and e["src"] != src:
            notes.append(f"路徑更新：{name} {e['src']} → {src}")
        e["src"] = src
        if "captured_src" not in e and not f.get("missing"):
            e.update(capture_info(ep / src))
    gone = [n for n in b["clips"] if n not in facts]
    if gone:
        notes.append(f"索引裡已經沒有（紀錄保留、不顯示）：{', '.join(gone)}")
    return b, facts, notes


# ---------- reading the record ----------
def status(e: dict) -> str:
    if e.get("reject"):
        return "reject"
    return "ok" if e.get("location") and e.get("type") else "unsorted"


def order_key(name: str, e: dict):
    return (e.get("captured") or "9999", name)


def partition(b, facts):
    """Indexed clips in shooting order, split into (usable, rejects, unsorted)."""
    parts = {"ok": [], "reject": [], "unsorted": []}
    for n in sorted(facts, key=lambda n: order_key(n, b["clips"][n])):
        parts[status(b["clips"][n])].append(n)
    return parts["ok"], parts["reject"], parts["unsorted"]


def tree(b, names):
    """[(outer, [(inner, [clips])])]. Locations come in the order they were first
    shot; types in the fixed order."""
    outer_f, inner_f = LAYOUTS.get(b.get("layout"), LAYOUTS["location/type"])
    t = {}
    for n in names:
        e = b["clips"][n]
        t.setdefault(e[outer_f], {}).setdefault(e[inner_f], []).append(n)

    def ordered(keys, field):
        if field != "type":
            return list(keys)
        return sorted(keys, key=lambda k: TYPES.index(k) if k in TYPES else len(TYPES))
    return [(o, [(i, t[o][i]) for i in ordered(t[o], inner_f)]) for o in ordered(t, outer_f)]


def when(e: dict) -> str:
    c = e.get("captured")
    return f"{c[5:7]}/{c[8:10]} {c[11:16]}" if c else "時間不明"


def span(entries) -> str:
    cs = sorted(e["captured"] for e in entries if e.get("captured"))
    if not cs:
        return ""
    a, z = cs[0], cs[-1]
    start = f"{a[5:7]}/{a[8:10]} {a[11:16]}"
    if a[:16] == z[:16]:
        return start
    return f"{start}–" + (z[11:16] if a[:10] == z[:10] else f"{z[5:7]}/{z[8:10]} {z[11:16]}")


def mmss(sec: float) -> str:
    m, s = divmod(int(round(sec)), 60)
    return f"{m}:{s:02d}"


def bin_of(b, e: dict) -> str:
    return " / ".join(str(e.get(k) or "—") for k in LAYOUTS.get(b.get("layout"),
                                                                LAYOUTS["location/type"]))


def one_line(f: dict) -> str:
    s = f["summary"][0].lstrip("# ").strip() if f["summary"] else "（尚無摘要）"
    return s.replace("|", "｜")


def delta(prev: dict, cur: dict) -> str:
    """Gap between two consecutive clips: time, and distance when both have GPS."""
    parts = []
    if prev.get("captured") and cur.get("captured"):
        mins = abs((dt.datetime.fromisoformat(cur["captured"])
                    - dt.datetime.fromisoformat(prev["captured"])).total_seconds()) / 60
        parts.append("不到 1 分" if mins < 1 else f"{mins:.0f} 分" if mins < 120
                     else f"{mins / 60:.1f} 小時")
    if prev.get("gps") and cur.get("gps"):
        la1, lo1, la2, lo2 = map(math.radians, prev["gps"] + cur["gps"])
        h = (math.sin((la2 - la1) / 2) ** 2
             + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
        d = 6371000 * 2 * math.asin(math.sqrt(h))
        parts.append(f"{d:.0f} m" if d < 1000 else f"{d / 1000:.1f} km")
    return "・".join(parts)


# ---------- location names ----------
def clean_loc(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def loc_problem(s: str) -> str | None:
    if not s:
        return "沒有地點"
    if re.search(r"[/\\|]", s) or s[0] in "._":
        return f"地點「{s}」是虛擬子資料夾的名稱，不能含 / \\ | 或以 . _ 開頭"
    return None


def loc_key(s: str) -> str:
    return re.sub(r"[\s・·、，,\-－—_()（）]", "", s).lower()


def same_place(names) -> list:
    """Groups of location names that differ only by spacing or punctuation."""
    by_key = defaultdict(set)
    for s in names:
        if s:
            by_key[loc_key(s)].add(s)
    return [sorted(v) for v in by_key.values() if len(v) > 1]


# ---------- writing ----------
def render(ep: Path, b, facts):
    clips = b["clips"]
    ok, rej, uns = partition(b, facts)
    lay = b.get("layout", "location/type")

    def src(n):
        return clips[n]["src"] + ("（找不到原檔）" if facts[n].get("missing") else "")

    def total(names):
        return mmss(sum(facts[n]["duration"] for n in names))

    def row(n):
        e, f = clips[n], facts[n]
        note = f"（沒把握：{e['unsure']}）".replace("|", "｜") if e.get("unsure") else ""
        return (f"| {n} | {src(n)} | {tc(f['duration'])} | {f['size']} | "
                f"{'口白' if f['chars'] > 20 else '無口白'} | {f['shots']} | {one_line(f)}{note} |")

    out = [
        "# 素材分類（bins）", "",
        "主對話讀這份就好：內容涵蓋 footage_map.md，另外分了組。需要細節時才去讀 "
        "`work/index/<clip>/summary.md` 或 `transcript.txt`。", "",
        "這是紀錄，不是搬移：`raw_footage/` 沒有被動過。「原始路徑」相對於 episode 資料夾"
        "（就是 cut.json 的 `src`），檔名不變。紀錄本體是 `work/bins.json`，"
        "用 `scripts/bins.py set|rename|layout` 修改，不要手改。", "",
        f"排列：{' / '.join(LABEL[k] for k in LAYOUTS[lay])}｜可用 {len(ok)} 支（{total(ok)}）"
        f"｜疑似廢片 {len(rej)} 支｜未分類 {len(uns)} 支"]
    head = ("| clip | 原始路徑 | 長度 | 尺寸 | 聲音 | 鏡頭數 | 摘要 |\n"
            "|---|---|---|---|---|---|---|")
    for outer, inners in tree(b, ok):
        names = [n for _, ns in inners for n in ns]
        sp = span(clips[n] for n in names)
        out += ["", f"## {outer}（{len(names)} 支，{total(names)}" + (f"｜{sp}" if sp else "") + "）"]
        for inner, ns in inners:
            out += ["", f"### {outer} / {inner}（{len(ns)}）", "", head] + [row(n) for n in ns]
    if rej:
        out += ["", f"## 疑似廢片（{len(rej)} 支）", "",
                "預設不進大綱與粗剪，檔案原封不動。要救回來："
                "`scripts/bins.py set <EP> <clip> --keep`。", "",
                "| clip | 原始路徑 | 長度 | 地點 | 類型 | 原因 | 摘要 |", "|---|---|---|---|---|---|---|"]
        out += [f"| {n} | {src(n)} | {tc(facts[n]['duration'])} | {clips[n].get('location') or '—'} | "
                f"{clips[n].get('type') or '—'} | {clips[n]['reject'].replace('|', '｜')} | "
                f"{one_line(facts[n])} |" for n in rej]
    if uns:
        out += ["", f"## 未分類（{len(uns)} 支）", "", "分類之後才加進來的素材。執行 `/sort` 處理。", "",
                "| clip | 原始路徑 | 長度 | 聲音 | 摘要 |", "|---|---|---|---|---|"]
        out += [f"| {n} | {src(n)} | {tc(facts[n]['duration'])} | "
                f"{'口白' if facts[n]['chars'] > 20 else '無口白'} | {one_line(facts[n])} |" for n in uns]
    (ep / "work" / "bins.md").write_text("\n".join(out) + "\n", encoding="utf-8")


def commit(ep: Path, b, facts, notes):
    save_json(ep / "work" / "bins.json", b)
    render(ep, b, facts)
    for n in notes:
        print(n)


def log(ep: Path, rec: dict):
    p = ep / "work" / "sort" / "sort_edits.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": dt.datetime.now().isoformat(timespec="seconds"), **rec}
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def show(ep: Path, b, facts):
    clips = b["clips"]
    ok, rej, uns = partition(b, facts)
    print(f"bins：共 {len(facts)} 支｜可用 {len(ok)}（{mmss(sum(facts[n]['duration'] for n in ok))}）"
          f"｜疑似廢片 {len(rej)}｜未分類 {len(uns)}｜排列 {b.get('layout', 'location/type')}")
    for outer, inners in tree(b, ok):
        names = [n for _, ns in inners for n in ns]
        sp = span(clips[n] for n in names)
        print(f"  {outer}：{len(names)} 支 {mmss(sum(facts[n]['duration'] for n in names))}｜"
              + "・".join(f"{i} {len(ns)}" for i, ns in inners) + (f"｜{sp}" if sp else ""))
    if rej:
        print("疑似廢片：")
        for n in rej:
            print(f"  {n}  {tc(facts[n]['duration'])}  [{clips[n].get('location') or '—'}] "
                  f"{clips[n]['reject']}")
    unsure = [n for n in ok if clips[n].get("unsure")]
    if unsure:
        print("沒把握：")
        for n in unsure:
            print(f"  {n}  [{bin_of(b, clips[n])}] {clips[n]['unsure']}")
    if uns:
        print(f"未分類（{len(uns)}）：{', '.join(uns[:20])}" + (" …" if len(uns) > 20 else ""))
    print(f"→ {ep / 'work' / 'bins.md'}")


# ---------- commands ----------
def do_digest(ep: Path, a):
    b, facts, notes = open_bins(ep)
    clips = b["clips"]
    timeline = sorted(facts, key=lambda n: order_key(n, clips[n]))
    only = tuple(Path(a.only.strip("/")).parts) if a.only else ()
    if only[:1] == ("raw_footage",):
        only = only[1:]
    scope = [n for n in timeline if Path(clips[n]["src"]).parts[1:1 + len(only)] == only]
    if only and not scope:
        subs = sorted({Path(clips[n]["src"]).parts[1] for n in timeline
                       if len(Path(clips[n]["src"]).parts) > 2})
        raise SystemExit(f"raw_footage/{'/'.join(only)} 底下沒有已索引的素材。"
                         f"有素材的子資料夾：{'、'.join(subs) or '（沒有子資料夾）'}")
    if a.redo:
        cleared = [n for n in scope if clips[n].get("by") == "claude"]
        for n in cleared:
            for k in FIELDS + ("by",):
                clips[n].pop(k, None)
        notes.append(f"--redo：清掉 Claude 分的 {len(cleared)} 支重新分類（使用者指定的保留）")

    todo = [n for n in scope if status(clips[n]) == "unsorted"]
    nosum = [n for n in todo if not facts[n]["summary"]]
    todo = [n for n in todo if facts[n]["summary"]]
    batch, later = todo[:a.limit], len(todo[a.limit:])
    sort_dir = ep / "work" / "sort"
    sort_dir.mkdir(parents=True, exist_ok=True)
    commit(ep, b, facts, notes)
    if nosum:
        print(f"⚠ {len(nosum)} 支還沒有 summary.md，先完成 /index 的摘要："
              f"{', '.join(nosum[:10])}" + (" …" if len(nosum) > 10 else ""))
    if not batch:
        (sort_dir / "batch.json").unlink(missing_ok=True)
        print("digest：沒有待分類的素材")
        return

    known = defaultdict(list)
    for n in timeline:
        if clips[n].get("location"):
            known[clips[n]["location"]].append(clips[n])
    pos = {n: i for i, n in enumerate(timeline)}
    before = [n for n in timeline[:pos[batch[0]]] if status(clips[n]) != "unsorted"][-3:]
    L = [f"# 待分類素材：這一批 {len(batch)} 支" + (f"（之後還有 {later} 支）" if later else ""), "",
         f"類型只能用：{'、'.join(TYPES)}", "",
         "## 已有的地點（同一個地方沿用同一個名稱）"]
    L += [f"- {loc}：{len(es)} 支" + (f"，{span(es)}" if span(es) else "")
          for loc, es in known.items()] or ["（還沒有）"]
    if before:
        L += ["", "## 緊接在這一批之前、已經分好的素材"]
        L += [f"- {n}｜{when(clips[n])} → {bin_of(b, clips[n])}"
              + ("（廢片）" if clips[n].get("reject") else "") for n in before]
    L += ["", "## 素材（依拍攝時間）", "",
          "「距前一支」是和前一支素材的拍攝時間差，兩支都有 GPS 時加上距離。"
          "不同相機的時鐘可能不同步，時間只是提示。「訊號」是腳本量到的數值，是提示不是結論。", ""]
    for n in batch:
        e, f = clips[n], facts[n]
        d = delta(clips[timeline[pos[n] - 1]], e) if pos[n] else ""
        L += [f"### {n}", f"- 檔案：{e['src']}",
              "- 拍攝：" + when(e)
              + ("（檔案修改時間，僅供參考）" if e.get("captured_src") == "mtime" else "")
              + (f"｜距前一支 {d}" if d else "")
              + (f"｜GPS {e['gps'][0]:.4f},{e['gps'][1]:.4f}" if e.get("gps") else ""),
              f"- 長度 {tc(f['duration'])}｜口白 {f['chars']} 字｜鏡頭 {f['shots']}｜{f['size']}"]
        if f["signals"]:
            L.append("- 訊號：" + "、".join(f["signals"]))
        L += ["- 摘要："] + ["  " + x for x in f["summary"]] + [""]
    (sort_dir / "digest.md").write_text("\n".join(L), encoding="utf-8")
    save_json(sort_dir / "batch.json", batch)
    print(f"digest：這一批 {len(batch)} 支（依拍攝時間）"
          + (f"，之後還有 {later} 支" if later else "") + f" → {sort_dir / 'digest.md'}")


def do_apply(ep: Path, a):
    b, facts, notes = open_bins(ep)
    clips = b["clips"]
    try:
        prop = load_json(a.proposal)
    except (OSError, ValueError) as ex:
        raise SystemExit(f"讀不了 {a.proposal}：{ex}")
    items = prop.get("clips") if isinstance(prop, dict) and "clips" in prop else prop
    if not isinstance(items, dict) or not items:
        raise SystemExit('proposal 的格式：{"clips": {"<clip>": {"location": "…", "type": "…"}}}')

    errors, clean = [], {}
    for name, p in items.items():
        if name not in facts:
            errors.append(f"{name}：索引裡沒有這支素材")
            continue
        if not isinstance(p, dict):
            errors.append(f"{name}：要是一個物件")
            continue
        extra = sorted(set(p) - set(FIELDS))
        if extra:
            errors.append(f"{name}：不認得的欄位 {'、'.join(extra)}（只能有 {'、'.join(FIELDS)}）")
        loc = clean_loc(p.get("location"))
        if loc_problem(loc):
            errors.append(f"{name}：{loc_problem(loc)}")
        if p.get("type") not in TYPES:
            errors.append(f"{name}：type「{p.get('type')}」不在詞彙內（{'、'.join(TYPES)}）")
        texts = {}
        for key in ("reject", "unsure"):
            v = p.get(key)
            if v is None or v is False or v == "":
                texts[key] = ""
            elif isinstance(v, str):
                texts[key] = v.strip()
            else:
                errors.append(f"{name}：{key} 要寫成一句話；不適用就省略這個欄位")
        clean[name] = {"location": loc, "type": p.get("type"), **texts}
    batch_file = ep / "work" / "sort" / "batch.json"
    if batch_file.exists():
        missing = [n for n in load_json(batch_file)
                   if n in facts and n not in items and status(clips[n]) == "unsorted"]
        if missing:
            errors.append(f"這一批還有 {len(missing)} 支沒有分類：{', '.join(missing)}")
    kept = [n for n in clean if clips[n].get("by") == "user" and not a.force]
    after = ([e.get("location") for n, e in clips.items() if n not in clean or n in kept]
             + [c["location"] for n, c in clean.items() if n not in kept])
    for same in same_place(after):
        errors.append(f"同一個地點有兩種寫法：{'／'.join(same)}（統一成一個）")
    if errors:
        raise SystemExit("proposal 有問題，沒有寫入：\n  " + "\n  ".join(errors))

    todo = [n for n in clean if n not in kept]
    new_locs = sorted({clean[n]["location"] for n in todo}
                      - {e.get("location") for e in clips.values()})
    summary = (f"{len(todo)} 支"
               + (f"｜新地點 {len(new_locs)}：{'、'.join(new_locs)}" if new_locs else "")
               + f"｜疑似廢片 {len([n for n in todo if clean[n]['reject']])}"
               + f"｜沒把握 {len([n for n in todo if clean[n]['unsure']])}"
               + (f"｜保留使用者指定的 {len(kept)} 支：{', '.join(kept)}" if kept else ""))
    if a.dry_run:
        print("ok，可以套用：" + summary)
        return
    for n in todo:
        e, c = clips[n], clean[n]
        e.update(location=c["location"], type=c["type"], by="claude")
        for key in ("reject", "unsure"):
            if c[key]:
                e[key] = c[key]
            else:
                e.pop(key, None)
    batch_file.unlink(missing_ok=True)
    commit(ep, b, facts, notes)
    left = len(partition(b, facts)[2])
    print("apply：" + summary + f"｜還有 {left} 支未分類")


def pick(patterns, facts) -> list:
    names = []
    for p in patterns:
        hit = [p] if p in facts else [n for n in sorted(facts) if fnmatch.fnmatchcase(n, p)]
        if not hit:
            raise SystemExit(f"沒有這支素材：{p}")
        names += [n for n in hit if n not in names]
    return names


def do_set(ep: Path, a):
    if not (a.location or a.type or a.reject is not None or a.keep):
        raise SystemExit("要給 --location、--type、--reject 或 --keep 其中之一")
    b, facts, notes = open_bins(ep)
    clips = b["clips"]
    loc = clean_loc(a.location) if a.location else None
    if loc is not None:
        if loc_problem(loc):
            raise SystemExit(loc_problem(loc))
        existing = {e.get("location") for e in clips.values()} - {None}
        twin = [s for s in existing if s != loc and loc_key(s) == loc_key(loc)]
        if twin:
            raise SystemExit(f"地點「{loc}」和既有的「{twin[0]}」只差在空白或標點："
                             f"用既有的名稱，或先 rename")
    if a.reject is not None and not a.reject.strip():
        raise SystemExit("--reject 要寫原因")

    names, recs = pick(a.clips, facts), []
    for n in names:
        e = clips[n]
        old = {k: e.get(k) for k in ("location", "type", "reject", "by")}
        if loc:
            e["location"] = loc
        if a.type:
            e["type"] = a.type
        if a.reject is not None:
            e["reject"] = a.reject.strip()
        if a.keep:
            e.pop("reject", None)
        if status(e) == "unsorted":
            raise SystemExit(f"{n} 還沒分類：要同時給 --location 和 --type（或 --reject），沒有寫入")
        e.pop("unsure", None)
        e["by"] = a.by
        new = {k: e.get(k) for k in ("location", "type", "reject", "by")}
        if any(old[k] != new[k] for k in ("location", "type", "reject")):
            recs.append({"op": "set", "clip": n, "by": a.by, "why": a.why,
                         "before": old, "after": new})
    for r in recs:
        log(ep, r)
    commit(ep, b, facts, notes)
    print(f"set：{len(names)} 支，其中 {len(recs)} 支有變動" + (f"（{a.why}）" if a.why else ""))
    for r in recs:
        print(f"  {r['clip']}：{bin_of(b, r['before'])}" + ("（廢片）" if r["before"]["reject"] else "")
              + f" → {bin_of(b, r['after'])}" + ("（廢片）" if r["after"]["reject"] else ""))


def do_rename(ep: Path, a):
    b, facts, notes = open_bins(ep)
    clips = b["clips"]
    new = clean_loc(a.new)
    if loc_problem(new):
        raise SystemExit(loc_problem(new))
    existing = {e.get("location") for e in clips.values()} - {None}
    hits = [n for n, e in clips.items() if e.get("location") == a.old]
    if not hits:
        raise SystemExit(f"沒有地點「{a.old}」。現有：{'、'.join(sorted(existing)) or '（還沒有）'}")
    for n in hits:
        clips[n]["location"] = new
    merged = new in existing and new != a.old
    log(ep, {"op": "rename", "from": a.old, "to": new, "clips": len(hits), "merged": merged,
             "by": a.by, "why": a.why})
    commit(ep, b, facts, notes)
    print(f"rename：「{a.old}」→「{new}」{len(hits)} 支" + ("（併入既有的地點）" if merged else ""))


def do_layout(ep: Path, a):
    b, facts, notes = open_bins(ep)
    b["layout"] = a.layout
    commit(ep, b, facts, notes)
    print(f"layout：{' / '.join(LABEL[k] for k in LAYOUTS[a.layout])}")


def do_show(ep: Path, a):
    b, facts, notes = open_bins(ep)
    commit(ep, b, facts, notes)
    show(ep, b, facts)


def do_render(ep: Path, a):
    b, facts, notes = open_bins(ep)
    commit(ep, b, facts, notes)
    ok, rej, uns = partition(b, facts)
    print(f"bins.md 已更新：可用 {len(ok)}、疑似廢片 {len(rej)}、未分類 {len(uns)}"
          + ("（有新素材要分類：/sort）" if uns else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def cmd(name, who=False):
        p = sub.add_parser(name)
        p.add_argument("ep", help="episode folder, e.g. video_editor/2026-11-kyoto")
        if who:
            p.add_argument("--by", default="user", choices=["user", "claude"])
            p.add_argument("--why", default="")
        return p

    p = cmd("digest")
    p.add_argument("--only", metavar="SUBFOLDER", help="only clips under raw_footage/SUBFOLDER")
    p.add_argument("--limit", type=int, default=60, help="clips per batch (default 60)")
    p.add_argument("--redo", action="store_true")
    p = cmd("apply")
    p.add_argument("proposal")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p = cmd("set", who=True)
    p.add_argument("clips", nargs="+", metavar="CLIP")
    p.add_argument("--location")
    p.add_argument("--type", choices=TYPES)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--reject", metavar="原因")
    g.add_argument("--keep", action="store_true")
    p = cmd("rename", who=True)
    p.add_argument("old")
    p.add_argument("new")
    p = cmd("layout")
    p.add_argument("layout", choices=sorted(LAYOUTS))
    cmd("show")
    cmd("render")
    a = ap.parse_args()

    ep = Path(a.ep)
    if not (ep / "work" / "index").is_dir():
        raise SystemExit(f"找不到索引 {ep / 'work' / 'index'}：先執行 /index")
    if a.cmd in ("show", "render") and not (ep / "work" / "bins.json").exists():
        print("還沒有分類紀錄（work/bins.json）：先執行 /sort")
        return
    {"digest": do_digest, "apply": do_apply, "set": do_set, "rename": do_rename,
     "layout": do_layout, "show": do_show, "render": do_render}[a.cmd](ep, a)


if __name__ == "__main__":
    main()
