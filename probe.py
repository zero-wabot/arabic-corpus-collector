#!/usr/bin/env python3
"""Connectivity probe: what can this runner actually reach on YouTube?"""
import json, subprocess, sys, urllib.request, urllib.parse

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
out = {}

def http(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ar,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()

# 1. yt-dlp search
try:
    p = subprocess.run([sys.executable, "-m", "yt_dlp", "ytsearch3:لغة الإشارة المصرية",
                        "--flat-playlist", "--skip-download", "--print", "%(id)s"],
                       capture_output=True, text=True, timeout=90)
    ids = [l for l in p.stdout.split() if l]
    out["ytdlp_search"] = {"ok": bool(ids), "n": len(ids), "err": (p.stderr or "")[-200:] if not ids else ""}
except Exception as e:
    out["ytdlp_search"] = {"ok": False, "err": str(e)[:200]}

# 2. full metadata on a known video
try:
    p = subprocess.run([sys.executable, "-m", "yt_dlp", "https://www.youtube.com/watch?v=mxHICfk1Hj0",
                        "--skip-download", "--print", "%(title).40s|%(upload_date)s|%(subtitles.keys)s|%(automatic_captions.keys)s"],
                       capture_output=True, text=True, timeout=120)
    out["ytdlp_meta"] = {"ok": p.returncode == 0, "line": (p.stdout or "").strip()[:300],
                         "err": (p.stderr or "").strip()[-300:] if p.returncode else ""}
except Exception as e:
    out["ytdlp_meta"] = {"ok": False, "err": str(e)[:200]}

# 3. watch page HTML
try:
    st, body = http("https://www.youtube.com/watch?v=mxHICfk1Hj0&hl=ar")
    h = body.decode("utf-8", "ignore")
    out["watch_html"] = {"status": st, "bytes": len(h),
                         "login_required": "LOGIN_REQUIRED" in h,
                         "has_publish_date": '"publishDate"' in h}
except Exception as e:
    out["watch_html"] = {"err": str(e)[:200]}

# 4. transcript api
try:
    from youtube_transcript_api import YouTubeTranscriptApi
    got = 0
    if hasattr(YouTubeTranscriptApi, "list_transcripts"):
        tl = YouTubeTranscriptApi.list_transcripts("mxHICfk1Hj0")
        for t in tl:
            got = len(list(t.fetch()))
            break
    else:
        tl = YouTubeTranscriptApi().list("mxHICfk1Hj0")
        for t in tl:
            got = len(list(t.fetch().snippets))
            break
    out["transcript_api"] = {"ok": got > 0, "segments": got}
except Exception as e:
    out["transcript_api"] = {"ok": False, "err": f"{type(e).__name__}: {str(e)[:200]}"}

# 5. oembed + channel rss
try:
    st, body = http("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
        "https://www.youtube.com/watch?v=mxHICfk1Hj0", safe=""))
    out["oembed"] = {"status": st, "title": json.loads(body).get("title", "")[:60]}
except Exception as e:
    out["oembed"] = {"err": str(e)[:200]}
try:
    st, body = http("https://www.youtube.com/feeds/videos.xml?channel_id=UC1a4rF2rA0d4M2T0dQ0F0Yg", timeout=15)
    out["rss"] = {"status": st, "bytes": len(body)}
except Exception as e:
    out["rss"] = {"err": str(e)[:200]}

print("PROBE " + json.dumps(out, ensure_ascii=False))
