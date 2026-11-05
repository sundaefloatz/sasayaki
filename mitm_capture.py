#!/usr/bin/env python3
r"""
mitm_capture.py -- the UNIVERSAL acquisition layer. A mitmproxy addon: route your browser through
mitmproxy (it decrypts your OWN https with its cert), PLAY the ASMR you're entitled to, and the
actual media bytes streaming to your player get saved automatically. Beats every per-site defence
(ci-en signed URLs, Bilibili WBI, paywalled players) because it captures the decrypted stream itself.

PRIVACY/SCOPE: only touches a small allow-list of ASMR media hosts — never your banking/general
traffic. Whole media files are saved; segmented streams (HLS/DASH) just have their manifest/signed
URL LOGGED so yt-dlp/ffmpeg can finish the job. Personal tool — capture of your own paid streams.

  pip install mitmproxy   (done)
  mitmdump -s mitm_capture.py --listen-port 8080
  then point your browser/phone proxy at <thisPC>:8080 and install the mitmproxy cert once
  (http://mitm.it while proxied). Play something -> it lands in _data/capture/.
"""
import os, re, json, sys, time
from mitmproxy import http

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths

ROOT = paths.ROOT
CAP = os.path.join(paths.DATA, "capture")
LOG = os.path.join(CAP, "capture_log.jsonl")

# allow-list: only these hosts are ever touched (privacy). Add sources as needed.
TARGETS = ("media.ci-en.jp", "ci-en.jp", "ci-en.dlsite", "bilivideo.c", "bilivideo.com", "akamaized.net",
           "bilibili.com", "googlevideo.com", "dlsite.com", "dlsite.jp", "twitcasting", "booth.pm", "pximg.net")
MEDIA_CT = ("audio/", "video/", "application/octet-stream")
MEDIA_EXT = re.compile(r'\.(mp3|m4a|wav|flac|aac|mp4|m4v|webm|mov|ogg)(\?|$)', re.I)
MANIFEST = re.compile(r'\.(m3u8|mpd)(\?|$)|/manifest|video-web\.mp4', re.I)
MIN_BYTES = 300_000          # ignore thumbnails / tiny segments
SEG_EXT = re.compile(r'\.(ts|m4s)(\?|$)', re.I)


def _scoped(host):
    return any(t in host for t in TARGETS)


def _note(rec):
    os.makedirs(CAP, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def response(flow: http.HTTPFlow):
    try:
        host = flow.request.host
        if not _scoped(host):
            return
        url = flow.request.pretty_url
        ct = (flow.response.headers.get("content-type", "") or "").lower()
        path = flow.request.path

        # always log manifests / signed media URLs so yt-dlp/ffmpeg can be pointed at them
        if MANIFEST.search(path):
            _note({"t": time.strftime("%H:%M:%S"), "kind": "manifest", "host": host, "url": url,
                   "ref": flow.request.headers.get("referer", "")})
            return
        if SEG_EXT.search(path):
            return  # segments are noise; the manifest above is what matters

        is_media = any(ct.startswith(m) for m in MEDIA_CT) or MEDIA_EXT.search(path)
        if not is_media:
            return
        body = flow.response.content
        if not body or len(body) < MIN_BYTES:
            return

        ext = os.path.splitext(path.split("?")[0])[1].lower() or (".m4a" if ct.startswith("audio") else ".mp4")
        if ext not in (".mp3", ".m4a", ".wav", ".flac", ".aac", ".mp4", ".m4v", ".webm", ".mov", ".ogg"):
            ext = ".m4a" if ct.startswith("audio") else ".mp4"
        d = os.path.join(CAP, re.sub(r'[^a-zA-Z0-9.\-]', "_", host))
        os.makedirs(d, exist_ok=True)
        name = time.strftime("%Y%m%d_%H%M%S_") + (re.sub(r'[\\/:*?"<>|]', "_", os.path.basename(path.split("?")[0])) or "capture")
        if not name.lower().endswith(ext):
            name += ext
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(body)
        _note({"t": time.strftime("%H:%M:%S"), "kind": "media", "host": host, "bytes": len(body),
               "ct": ct, "saved": os.path.relpath(p, ROOT), "ref": flow.request.headers.get("referer", "")})
        print(f"[capture] {len(body)//1024//1024}MB  {host}  -> {name}")
    except Exception as e:
        print(f"[capture] err {e}")
