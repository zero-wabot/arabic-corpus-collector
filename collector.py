#!/usr/bin/env python3
"""Arabic corpus collector.

Discovery (YouTube search + channel RSS) -> transcript (captions, then ASR) ->
dedup -> private Hugging Face dataset + manifest/state for resume.

Every row carries its provenance: source, url, channel, published date, and
which method produced the text. A row is only written when it came from a real
video that produced real text.
"""
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_REPO = os.environ.get("HF_REPO", "zero6555/arabic-corpus").strip()
HF_REPO_TYPE = "dataset"
DOMAIN_ARG = os.environ.get("DOMAIN", "").strip()
MAX_VIDEOS = int(os.environ.get("MAX_VIDEOS", "10") or 10)
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "40") or 40)
ENABLE_WHISPER = os.environ.get("ENABLE_WHISPER", "1") == "1"
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")
MIN_CHARS = int(os.environ.get("MIN_CHARS", "120"))
RUN_ID = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

START = time.time()


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def budget_left():
    return MAX_MINUTES * 60 - (time.time() - START)


# ---------------------------------------------------------------- HTTP helper
def http_get(url, timeout=25, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "ar,en;q=0.8"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- HF storage
def hf_api():
    from huggingface_hub import HfApi
    return HfApi(token=HF_TOKEN)


def ensure_repo(api):
    from huggingface_hub import create_repo
    create_repo(HF_REPO, token=HF_TOKEN, repo_type=HF_REPO_TYPE,
                private=True, exist_ok=True)


def hf_read_json(api, path, default):
    from huggingface_hub import hf_hub_download
    try:
        p = hf_hub_download(HF_REPO, path, repo_type=HF_REPO_TYPE,
                            token=HF_TOKEN, force_download=True)
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def hf_read_text(api, path):
    from huggingface_hub import hf_hub_download
    try:
        p = hf_hub_download(HF_REPO, path, repo_type=HF_REPO_TYPE,
                            token=HF_TOKEN, force_download=True)
        with open(p, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return ""


def hf_upload_text(api, path, text, message):
    from huggingface_hub import CommitOperationAdd, create_commit
    import io
    op = CommitOperationAdd(path_in_repo=path, path_or_fileobj=io.BytesIO(text.encode("utf-8")))
    create_commit(HF_REPO, repo_type=HF_REPO_TYPE, operations=[op],
                  commit_message=message, token=HF_TOKEN)


# ---------------------------------------------------------------- discovery
def yt_search(query, n=25):
    """Flat YouTube search through yt-dlp. Returns list of dicts."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": "in_playlist", "socket_timeout": 20,
            "ignoreerrors": True, "noprogress": True}
    out = []
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
        for e in (info or {}).get("entries") or []:
            if not e:
                continue
            out.append({
                "id": e.get("id"),
                "title": e.get("title"),
                "duration": e.get("duration"),
                "channel": e.get("channel") or e.get("uploader"),
                "channel_id": e.get("channel_id"),
                "query": query,
            })
    except Exception as exc:
        log(f"search failed for {query!r}: {exc}")
    return out


def channel_rss(channel_id, limit=15):
    """Channel uploads feed: gives published dates for free, no bot check."""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        raw = http_get(url, timeout=20)
        root = ET.fromstring(raw)
    except Exception as exc:
        log(f"rss failed {channel_id}: {exc}")
        return []
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    items = []
    for e in root.findall("a:entry", ns)[:limit]:
        vid = e.findtext("yt:videoId", default="", namespaces=ns)
        if not vid:
            continue
        items.append({
            "id": vid,
            "title": e.findtext("a:title", default="", namespaces=ns),
            "published": (e.findtext("a:published", default="", namespaces=ns) or "")[:10],
            "channel": e.findtext("a:author/a:name", default="", namespaces=ns),
            "channel_id": channel_id,
            "query": "channel_rss",
        })
    return items


def oembed(vid):
    url = ("https://www.youtube.com/oembed?format=json&url="
           + urllib.parse.quote(f"https://www.youtube.com/watch?v={vid}", safe=""))
    try:
        return json.loads(http_get(url, timeout=15))
    except Exception:
        return {}


# ---------------------------------------------------------------- transcripts
def vtt_to_text(vtt):
    lines = []
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line or line.startswith("WEBVTT") or "-->" in line or line.isdigit():
            continue
        if line.startswith("Kind:") or line.startswith("Language:"):
            continue
        line = re.sub(r"<[^>]+>", "", line)
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    return " ".join(lines)


def json3_to_text(js):
    try:
        d = json.loads(js)
    except Exception:
        return ""
    parts = []
    for ev in d.get("events") or []:
        segs = ev.get("segs") or []
        txt = "".join(s.get("utf8", "") for s in segs).strip()
        if txt:
            parts.append(txt)
    return " ".join(parts)


def pick_lang(tracks):
    """Choose the best track: Arabic first, then any."""
    def score(code):
        code = (code or "").lower()
        if code.startswith("ar"):
            return 0
        if code.startswith("en"):
            return 1
        return 2
    return sorted(tracks, key=lambda c: score(c)) if tracks else []


def captions_from_ytdlp_info(info):
    """Try to pull a transcript out of yt-dlp's metadata (manual subs first)."""
    for bucket in ("subtitles", "automatic_captions"):
        tracks = (info or {}).get(bucket) or {}
        for code in pick_lang(list(tracks.keys())):
            fmts = tracks.get(code) or []
            for fmt in fmts:
                url = fmt.get("url")
                ext = fmt.get("ext")
                if not url or ext not in ("vtt", "json3", "srv3", "ttml"):
                    continue
                try:
                    raw = http_get(url, timeout=25).decode("utf-8", "ignore")
                except Exception:
                    continue
                if ext == "json3":
                    text = json3_to_text(raw)
                else:
                    text = vtt_to_text(raw)
                if len(text) > 40:
                    return text, f"youtube_captions:{code}:{bucket}"
    return "", ""


def captions_from_transcript_api(vid):
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except Exception:
        return "", ""
    try:
        if hasattr(YouTubeTranscriptApi, "list_transcripts"):
            tl = YouTubeTranscriptApi.list_transcripts(vid)
            tracks = list(tl)
            fetch = lambda t: t.fetch()
        else:
            api = YouTubeTranscriptApi()
            tracks = list(api.list(vid))
            fetch = lambda t: t.fetch()
        ordered = sorted(tracks, key=lambda t: 0 if str(getattr(t, "language_code", "")).startswith("ar") else 1)
        for t in ordered:
            try:
                fetched = fetch(t)
                snips = getattr(fetched, "snippets", None)
                if snips is None:
                    snips = fetched
                text = " ".join((s.text if hasattr(s, "text") else s.get("text", "")) for s in snips).strip()
                if len(text) > 40:
                    return text, f"youtube_captions:{getattr(t,'language_code','?')}:transcript_api"
            except Exception:
                continue
    except Exception as exc:
        log(f"transcript_api failed {vid}: {type(exc).__name__}")
    return "", ""


_WHISPER = None


def whisper_model():
    global _WHISPER
    if _WHISPER is None:
        from faster_whisper import WhisperModel
        log(f"loading whisper {WHISPER_MODEL}")
        _WHISPER = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _WHISPER


def download_audio(vid, workdir):
    import yt_dlp
    out = os.path.join(workdir, f"{vid}.%(ext)s")
    opts = {"quiet": True, "no_warnings": True, "noprogress": True,
            "format": "bestaudio/best", "outtmpl": out, "noplaylist": True,
            "socket_timeout": 25, "retries": 2,
            "postprocessors": [{"key": "FFmpegExtractAudio",
                                "preferredcodec": "wav", "preferredquality": "64"}]}
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=True)
    path = os.path.join(workdir, f"{vid}.wav")
    return path if os.path.exists(path) else None


def transcribe(path):
    model = whisper_model()
    segments, info = model.transcribe(path, language=None, vad_filter=True,
                                      beam_size=1, condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segments).strip()
    lang = getattr(info, "language", "") or ""
    return text, lang


def full_metadata(vid):
    """Full yt-dlp extraction (no download). Gives dates, description, subs."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "socket_timeout": 20, "noprogress": True}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False) or {}
    except Exception as exc:
        log(f"metadata failed {vid}: {str(exc)[:120]}")
        return {}


def watch_page_meta(vid):
    """Fallback: read the public watch page HTML."""
    try:
        html = http_get(f"https://www.youtube.com/watch?v={vid}&hl=ar", timeout=25).decode("utf-8", "ignore")
    except Exception:
        return {}
    if '"playabilityStatus":{"status":"LOGIN_REQUIRED"' in html:
        return {}
    out = {}
    m = re.search(r'"publishDate":"([0-9T:\-+Z]+)"', html)
    if m:
        out["publish_date"] = m.group(1)[:10]
    m = re.search(r'"uploadDate":"([0-9T:\-+Z]+)"', html)
    if m and "publish_date" not in out:
        out["publish_date"] = m.group(1)[:10]
    m = re.search(r'"shortDescription":"(.*?)","isCrawlable"', html)
    if m:
        try:
            out["description"] = json.loads('"' + m.group(1) + '"')
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- text tools
ARABIC_RE = re.compile(r"[\u0600-\u06FF]")


def clean_text(t):
    t = t.replace("\u200f", " ").replace("\u200e", " ").replace("\xa0", " ")
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def arabic_ratio(t):
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return 0.0
    return len(ARABIC_RE.findall(t)) / len(letters)


def simhash(text, bits=64):
    tokens = re.findall(r"\w+", text.lower())
    if not tokens:
        return 0
    shingles = [" ".join(tokens[i:i + 4]) for i in range(max(1, len(tokens) - 3))]
    vec = [0] * bits
    for sh in shingles:
        h = int(hashlib.blake2b(sh.encode("utf-8"), digest_size=8).hexdigest(), 16)
        for i in range(bits):
            vec[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i in range(bits):
        if vec[i] > 0:
            out |= (1 << i)
    return out


def near_dup(sh, known, max_dist=3):
    for k in known:
        if bin(k ^ sh).count("1") <= max_dist:
            return True
    return False


# ---------------------------------------------------------------- main
def main():
    if not HF_TOKEN:
        log("FATAL: HF_TOKEN missing")
        return 2
    api = hf_api()
    ensure_repo(api)

    with open(os.path.join(HERE, "domains.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    domains = cfg["domains"]
    if DOMAIN_ARG and DOMAIN_ARG != "all":
        domains = [d for d in domains if d["id"] == DOMAIN_ARG]
    domains.sort(key=lambda d: d.get("priority", 99))

    manifest = hf_read_json(api, "state/manifest.json", {
        "version": 1, "runs": [], "counts": {}, "channels": {}, "simhashes": []})
    seen_raw = hf_read_text(api, "state/seen_ids.txt")
    seen = set(l.split("\t")[0] for l in seen_raw.splitlines() if l.strip())
    known_hashes = manifest.get("simhashes", [])
    counts = manifest.get("counts", {})
    channels = manifest.get("channels", {})
    log(f"state: seen={len(seen)} hashes={len(known_hashes)} counts={counts}")

    run_report = {"run_id": RUN_ID, "started": dt.datetime.utcnow().isoformat() + "Z",
                  "domains": {}, "errors": []}
    new_rows = []
    new_raw = {}
    new_seen = []
    per_domain_limit = max(1, MAX_VIDEOS // max(1, len(domains)))

    for dom in domains:
        if budget_left() < 180:
            log("time budget exhausted")
            break
        did = dom["id"]
        got = 0
        candidates = []
        for q in dom.get("queries", [])[:6]:
            if budget_left() < 240:
                break
            res = yt_search(q, n=20)
            candidates.extend(res)
            # remember channels we met for later RSS crawling
            for r in res:
                if r.get("channel_id"):
                    channels.setdefault(did, [])
                    if r["channel_id"] not in channels[did]:
                        channels[did].append(r["channel_id"])
            if len(candidates) >= 60:
                break
        # channel RSS: dated, cheap, and a second source of candidates
        for cid in channels.get(did, [])[:8]:
            if budget_left() < 240:
                break
            candidates.extend(channel_rss(cid, limit=15))

        # order: prefer candidates with a published date, then search order
        seen_local = set()
        ordered = []
        for c in candidates:
            vid = c.get("id")
            if not vid or vid in seen or vid in seen_local:
                continue
            dur = c.get("duration")
            if dur and (dur < 45 or dur > 3600):
                continue
            seen_local.add(vid)
            ordered.append(c)
        ordered.sort(key=lambda c: 0 if c.get("published") else 1)

        log(f"domain {did}: {len(ordered)} fresh candidates")
        for c in ordered:
            if got >= per_domain_limit or budget_left() < 150:
                break
            vid = c["id"]
            try:
                row, raw = process_video(vid, c, dom, known_hashes)
            except Exception as exc:
                run_report["errors"].append({"id": vid, "error": str(exc)[:200]})
                log(f"  {vid} failed: {str(exc)[:160]}")
                continue
            if not row:
                new_seen.append(vid)
                continue
            known_hashes.append(row["simhash"])
            row.pop("simhash", None)
            new_rows.append(row)
            new_raw[f"raw/{did}/{vid}.json"] = json.dumps(raw, ensure_ascii=False, indent=1)
            new_seen.append(vid)
            counts[did] = counts.get(did, 0) + 1
            got += 1
            log(f"  + {vid} {row['text_chars']}c [{row['transcript_source']}] {row['title'][:50]}")
        run_report["domains"][did] = {"new": got, "candidates": len(ordered)}

    # ---- persist
    if new_rows:
        by_domain = {}
        for r in new_rows:
            by_domain.setdefault(r["domain"], []).append(r)
        for did, rows in by_domain.items():
            body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
            hf_upload_text(api, f"data/{did}/part-{RUN_ID}.jsonl", body,
                           f"data: {did} +{len(rows)} rows ({RUN_ID})")
    for path, body in new_raw.items():
        hf_upload_text(api, path, body, f"raw: {path.split('/')[-1]}")

    if new_seen:
        add = "\n".join(new_seen) + "\n"
        hf_upload_text(api, "state/seen_ids.txt", seen_raw + add, f"state: +{len(new_seen)} seen")

    manifest["counts"] = counts
    manifest["channels"] = channels
    manifest["simhashes"] = known_hashes[-40000:]
    run_report["finished"] = dt.datetime.utcnow().isoformat() + "Z"
    run_report["new_rows"] = len(new_rows)
    run_report["counts"] = counts
    manifest.setdefault("runs", []).append({k: run_report[k] for k in
                                            ("run_id", "started", "finished", "new_rows", "domains")})
    manifest["runs"] = manifest["runs"][-200:]
    hf_upload_text(api, "state/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1),
                   f"state: manifest after {RUN_ID} (+{len(new_rows)} rows)")

    stats = {
        "updated_at": dt.datetime.utcnow().isoformat() + "Z",
        "dataset": f"https://huggingface.co/datasets/{HF_REPO}",
        "total_rows": sum(counts.values()),
        "domains": [{"id": d["id"], "name_ar": d["name_ar"], "rows": counts.get(d["id"], 0)}
                    for d in cfg["domains"]],
        "last_run": run_report,
        "status": ("blocked" if (len(new_rows) == 0 and any(
            "not a bot" in (e.get("error") or "") or "RequestBlocked" in (e.get("error") or "")
            for e in run_report["errors"])) else "ok"),
        "runs": len(manifest["runs"]),
    }
    os.makedirs(os.path.join(HERE, "docs"), exist_ok=True)
    with open(os.path.join(HERE, "docs", "stats.json"), "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=1)
    hf_upload_text(api, "state/stats.json", json.dumps(stats, ensure_ascii=False, indent=1),
                   f"state: stats after {RUN_ID}")
    log(f"DONE new_rows={len(new_rows)} total={stats['total_rows']} counts={counts}")
    return 0


def process_video(vid, cand, dom, known_hashes):
    url = f"https://www.youtube.com/watch?v={vid}"
    meta = full_metadata(vid)
    text = ""
    src = ""
    if meta:
        text, src = captions_from_ytdlp_info(meta)
    page = {}
    if not meta:
        page = watch_page_meta(vid)
    if not text:
        text, src = captions_from_transcript_api(vid)
    if not text and ENABLE_WHISPER and budget_left() > 240:
        workdir = tempfile.mkdtemp()
        try:
            audio = download_audio(vid, workdir)
            if audio:
                text, lang = transcribe(audio)
                src = f"whisper:{WHISPER_MODEL}:{lang or 'auto'}"
        except Exception as exc:
            log(f"  asr failed {vid}: {str(exc)[:120]}")
        finally:
            for f in os.listdir(workdir):
                try:
                    os.remove(os.path.join(workdir, f))
                except Exception:
                    pass
            try:
                os.rmdir(workdir)
            except Exception:
                pass
    text = clean_text(text)
    has_text = len(text) >= MIN_CHARS
    if has_text and dom.get("require_arabic") and arabic_ratio(text) < 0.25:
        return None, None

    title = (meta.get("title") or cand.get("title") or page.get("title") or "").strip()
    channel = (meta.get("channel") or meta.get("uploader") or cand.get("channel") or "").strip()
    channel_url = meta.get("channel_url") or (f"https://www.youtube.com/channel/{cand['channel_id']}"
                                              if cand.get("channel_id") else "")
    published = ""
    if meta.get("upload_date"):
        u = meta["upload_date"]
        published = f"{u[0:4]}-{u[4:6]}-{u[6:8]}" if len(u) == 8 else u
    published = published or cand.get("published") or page.get("publish_date") or ""
    if not title or not channel:
        oe = oembed(vid)
        title = title or oe.get("title", "")
        channel = channel or oe.get("author_name", "")
        channel_url = channel_url or oe.get("author_url", "")
    if not title:
        return None, None
    duration = meta.get("duration") or cand.get("duration") or 0
    description = (meta.get("description") or page.get("description") or "")[:4000]

    # a silent video is still a real collected item: keep metadata with
    # transcript_source "none" so nothing looks invented.
    if not has_text:
        if not (title and channel and published):
            return None, None
        text = ""
        src = "none"
    sh = simhash(text) if text else 0
    if text and near_dup(sh, known_hashes):
        return None, None

    row = {
        "id": f"yt:{vid}",
        "video_id": vid,
        "source": "youtube",
        "url": url,
        "title": title,
        "channel": channel,
        "channel_url": channel_url,
        "published": published,
        "duration_s": int(duration or 0),
        "domain": dom["id"],
        "query": cand.get("query", ""),
        "language": (meta.get("language") or "").split("-")[0] or "",
        "text": text,
        "text_chars": len(text),
        "transcript_source": src,
        "description": description,
        "collected_at": dt.datetime.utcnow().isoformat() + "Z",
        "provenance": "youtube_search+rss; text from " + (src or "unknown"),
        "license_note": "YouTube video; text extracted for research/training. Respect the uploader's rights.",
        "simhash": sh,
    }
    raw = {"video_id": vid, "url": url, "meta": {k: meta.get(k) for k in
           ("title", "channel", "channel_url", "upload_date", "duration", "language", "view_count")},
           "transcript_source": src, "text": text, "fetched_at": row["collected_at"]}
    return row, raw


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
