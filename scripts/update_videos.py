#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
琵琶ちゃぷ動画ガチャ: 新着動画の自動CSV更新スクリプト

仕組み:
  1. チャンネルのRSSフィードで新着動画を検知する
  2. 公式プレイリスト（企画/ゲーム/お話）への収録状況でカテゴリを判定する
  3. 該当カテゴリのCSVへ行を追加し、番号を振り直す（新しい順）
  4. 判定できない動画は state.json の pending に記録し、次回以降も再判定する

対象外:
  - 配信アーカイブ（生配信）: スキップして state.json の skipped に記録
  - Shorts（60秒以下）: スキップして skipped に記録
  - プレイリスト未収録の通常動画: pending（プレイリストに入れば自動で追加される）

GitHub Actions から定期実行される想定。ローカルでも実行可能（要: yt-dlp）。
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

# ---------------------------------------------------------------- 設定
CHANNEL_ID = "UCwoNg7oZww0idMuX7Walakw"  # 〖琵琶ちゃぷ〗なな湖なな湖
RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"

# カテゴリCSV -> 公式プレイリストID
PLAYLISTS = {
    "youtube_challenge_videos.csv": "PLxXUPHhVqTYpK8RrX6JNIS6jPa1z0JOKg",  # 企画
    "youtube_game_videos.csv":      "PLxXUPHhVqTYo2vQBbA599Hirn8zIfgZ3A",  # ゲーム
    "youtube_talk_videos.csv":      "PLxXUPHhVqTYqGqGeeq1BnVs-L2zJG-VqT",  # お話
}

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(REPO_ROOT, "scripts", "state.json")
JST = timezone(timedelta(hours=9))
SHORTS_MAX_SECONDS = 60

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept-Language": "en-US"}


def log(msg):
    print(msg, flush=True)


def fetch(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


# ---------------------------------------------------------------- 状態
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"added": {}, "pending": {}, "skipped": {}}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------------------------------------------------------------- CSV
def csv_path(name):
    return os.path.join(REPO_ROOT, name)


def load_csv(name):
    path = csv_path(name)
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return rows


def video_id_of(url):
    m = re.search(r"v=([\w-]{11})", url or "")
    return m.group(1) if m else None


def write_csv(name, rows):
    """published の新しい順に並べ、number を 1..N に振り直して書き出す。"""
    rows = sorted(rows, key=lambda r: r["published"], reverse=True)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")  # QUOTE_MINIMAL: 必要な場合のみ引用
    w.writerow(["number", "title", "url", "duration", "published"])
    for i, r in enumerate(rows, 1):
        w.writerow([i, r["title"], r["url"], r["duration"], r["published"]])
    with open(csv_path(name), "w", encoding="utf-8", newline="") as f:
        f.write(buf.getvalue())


# ---------------------------------------------------------------- 検知
def fetch_rss_entries():
    xml = fetch(RSS_URL)
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(xml)
    entries = []
    for e in root.findall("atom:entry", ns):
        vid = e.findtext("yt:videoId", namespaces=ns)
        title = e.findtext("atom:title", namespaces=ns) or ""
        published = e.findtext("atom:published", namespaces=ns) or ""
        if vid:
            entries.append({"id": vid, "title": title, "published": published})
    return entries


def fetch_playlist_ids(playlist_id):
    """yt-dlp でプレイリスト内の全動画IDを取得する。失敗時は None。"""
    base = ["--flat-playlist", "--no-warnings", "--print", "%(id)s",
            f"https://www.youtube.com/playlist?list={playlist_id}"]
    for cmd in (["yt-dlp"] + base, [sys.executable, "-m", "yt_dlp"] + base):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            ids = [ln.strip() for ln in out.stdout.splitlines() if re.fullmatch(r"[\w-]{11}", ln.strip())]
            if ids:
                return set(ids)
        except Exception as ex:
            log(f"  playlist fetch error ({cmd[0]}): {ex}")
    return None


# ---------------------------------------------------------------- 動画情報
def _info_from_watch_page(video_id):
    """watchページから動画情報を取る。情報が欠けていれば None。"""
    html = fetch(f"https://www.youtube.com/watch?v={video_id}")
    m = re.search(r"ytInitialPlayerResponse\s*=\s*", html)
    if not m:
        return None
    try:
        pr, _ = json.JSONDecoder().raw_decode(html[m.end():])
    except Exception:
        return None
    if pr.get("playabilityStatus", {}).get("status") not in (None, "OK"):
        return None  # LOGIN_REQUIRED 等の一時的な応答は失敗扱いにして再試行する
    details = pr.get("videoDetails", {})
    micro = pr.get("microformat", {}).get("playerMicroformatRenderer", {})
    title = details.get("title") or ""
    try:
        length = int(details.get("lengthSeconds") or micro.get("lengthSeconds") or 0)
    except ValueError:
        length = 0
    upload_iso = micro.get("publishDate") or micro.get("uploadDate") or ""
    published_jst = ""
    if upload_iso:
        dt = datetime.fromisoformat(upload_iso.replace("Z", "+00:00"))
        published_jst = dt.astimezone(JST).strftime("%Y-%m-%d")
    dm = re.search(r'"dateText":\{"simpleText":"([^"]+)"', html)
    date_text = dm.group(1) if dm else ""
    is_stream = date_text.startswith("Streamed")
    if not title or length <= 0 or not published_jst:
        return None
    return {"title": title, "length": length, "published": published_jst,
            "is_stream": is_stream, "date_text": date_text}


def _info_from_ytdlp(video_id):
    """yt-dlp によるフォールバック取得。"""
    url = f"https://www.youtube.com/watch?v={video_id}"
    fmt = "%(title)s\t%(duration)s\t%(timestamp)s\t%(live_status)s"
    for cmd in (["yt-dlp"], [sys.executable, "-m", "yt_dlp"]):
        try:
            out = subprocess.run(cmd + ["--no-warnings", "--print", fmt, url],
                                 capture_output=True, text=True, timeout=180)
            parts = out.stdout.strip().split("\t")
            if len(parts) == 4 and parts[1].isdigit() and parts[2].isdigit():
                title, dur, ts, live = parts
                published = datetime.fromtimestamp(int(ts), JST).strftime("%Y-%m-%d")
                return {"title": title, "length": int(dur), "published": published,
                        "is_stream": live in ("is_live", "was_live"), "date_text": ""}
        except Exception as ex:
            log(f"  ytdlp info error ({cmd[0]}): {ex}")
    return None


def fetch_video_info(video_id):
    """watchページ（最大2回）→ yt-dlp の順に試す。完全な情報が取れなければ None。"""
    for _ in range(2):
        info = _info_from_watch_page(video_id)
        if info:
            return info
    return _info_from_ytdlp(video_id)


def fmt_duration(seconds):
    h, rem = divmod(int(seconds), 3600)
    mi, s = divmod(rem, 60)
    return f"{h:02d}:{mi:02d}:{s:02d}"


# ---------------------------------------------------------------- 本体
def main():
    state = load_state()
    state.setdefault("added", {})
    state.setdefault("pending", {})
    state.setdefault("skipped", {})

    csvs = {name: load_csv(name) for name in PLAYLISTS}
    known = {}
    for name, rows in csvs.items():
        for r in rows:
            vid = video_id_of(r["url"])
            if vid:
                known.setdefault(vid, set()).add(name)

    entries = fetch_rss_entries()
    log(f"RSS entries: {len(entries)}")

    # 候補: CSV未収録 かつ skipped でないもの + pending の再判定
    candidates = {}
    for e in entries:
        if e["id"] not in known and e["id"] not in state["skipped"]:
            candidates[e["id"]] = e["title"]
    for vid, info in state["pending"].items():
        if vid not in known:
            candidates.setdefault(vid, info.get("title", ""))
    log(f"candidates: {len(candidates)}")
    if not candidates:
        save_state(state)
        return

    # プレイリスト取得（カテゴリ判定）。全滅したら今回は追加しない。
    playlist_map = {}
    ok_any = False
    for name, pid in PLAYLISTS.items():
        ids = fetch_playlist_ids(pid)
        if ids is None:
            log(f"WARNING: playlist fetch failed for {name}; treating as empty this run")
            ids = set()
        else:
            ok_any = True
        playlist_map[name] = ids
        log(f"playlist {name}: {len(ids)} videos")
    if not ok_any:
        log("ERROR: all playlist fetches failed; no additions this run.")
        return

    changed_csvs = set()
    for vid, rss_title in candidates.items():
        info = fetch_video_info(vid)
        if info is None:
            log(f"  {vid}: watch page parse failed -> pending")
            state["pending"].setdefault(vid, {"title": rss_title, "first_seen": datetime.now(JST).strftime("%Y-%m-%d")})
            continue
        title = info["title"] or rss_title
        if info["is_stream"]:
            state["skipped"][vid] = {"title": title, "reason": "stream", "date": info["published"]}
            state["pending"].pop(vid, None)
            log(f"  {vid}: stream -> skipped ({title[:40]})")
            continue
        if 0 < info["length"] <= SHORTS_MAX_SECONDS:
            state["skipped"][vid] = {"title": title, "reason": "shorts", "date": info["published"]}
            state["pending"].pop(vid, None)
            log(f"  {vid}: shorts ({info['length']}s) -> skipped")
            continue
        cats = [name for name, ids in playlist_map.items() if vid in ids]
        if not cats:
            state["pending"][vid] = {"title": title, "published": info["published"],
                                      "first_seen": state["pending"].get(vid, {}).get("first_seen",
                                                                           datetime.now(JST).strftime("%Y-%m-%d"))}
            log(f"  {vid}: not in any playlist -> pending ({title[:40]})")
            continue
        row = {"title": title,
               "url": f"https://www.youtube.com/watch?v={vid}",
               "duration": fmt_duration(info["length"]),
               "published": info["published"]}
        for name in cats:
            if name not in known.get(vid, set()):
                csvs[name].append(dict(row))
                changed_csvs.add(name)
        state["added"][vid] = {"title": title, "csvs": cats, "published": info["published"]}
        state["pending"].pop(vid, None)
        log(f"  {vid}: added to {cats} ({title[:40]})")

    for name in changed_csvs:
        write_csv(name, csvs[name])
        log(f"updated {name}: {len(csvs[name])} rows")
    save_state(state)
    log(f"pending now: {len(state['pending'])}; skipped total: {len(state['skipped'])}")


if __name__ == "__main__":
    main()
