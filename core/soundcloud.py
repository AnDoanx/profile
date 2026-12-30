#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""/sing — nguồn SOUNDCLOUD (api-v2 công khai, không cần key của người dùng).

Cách hoạt động
  1. lấy client_id công khai từ JS của soundcloud.com (cache RAM + đĩa)
  2. search:  api-v2.soundcloud.com/search/tracks
  3. tải:  transcoding "progressive" (mp3 trực tiếp, nhanh nhất) -> nếu không có
     thì lấy HLS (aac) rồi đổi sang mp3 bằng ffmpeg.

Track trả về dùng đúng cấu trúc mà music.search_songs đang dùng:
    {"id": "sc:123", "title", "channel", "duration", "thumb",
     "duration_text", "views_text", "url"}
id có tiền tố "sc:" để music.download_audio biết phải gọi soundcloud.download.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import time
import urllib.parse

from core import http

log = logging.getLogger("khoaan.soundcloud")

API = "https://api-v2.soundcloud.com"
UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
CID_RE = re.compile(r"""client_id\s*[:=]\s*["']([A-Za-z0-9]{16,64})["']""")
SCRIPT_RE = re.compile(r'src="(https://[^"]+\.js)"')
CID_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "sc_cid.txt")

_cid: str | None = None
_cid_ts: float = 0.0
_search_cache: dict[str, tuple[float, list[dict]]] = {}
SEARCH_TTL = 600  # 10 phút


# ---------------------------------------------------------------- client_id
async def client_id(force: bool = False) -> str:
    """Lấy (và cache RAM + đĩa) client_id công khai của web SoundCloud."""
    global _cid, _cid_ts
    if _cid and not force and time.time() - _cid_ts < 6 * 3600:
        return _cid

    # 0) cache trên đĩa (sống sót qua restart)
    if not force:
        try:
            v = open(CID_FILE, encoding="utf-8").read().strip()
            if v and time.time() - os.path.getmtime(CID_FILE) < 12 * 3600:
                _cid, _cid_ts = v, time.time()
                return _cid
        except OSError:
            pass

    # 1) nhúng sẵn trong HTML trang chủ
    html = await http.fetch_text("https://soundcloud.com/", timeout=15, retries=1) or ""
    m = CID_RE.search(html)
    if m:
        return _save_cid(m.group(1))

    # 2) quét TOÀN BỘ file JS của player (song song) — client_id nằm ở script thứ ~9
    scripts = list(dict.fromkeys(SCRIPT_RE.findall(html)))[:14]
    if not scripts:
        scripts = ["https://soundcloud.com/"]

    sem = asyncio.Semaphore(6)

    async def _probe(src: str) -> str:
        async with sem:
            js = await http.fetch_text(src, timeout=15, retries=1) or ""
        mm = CID_RE.search(js)
        return mm.group(1) if mm else ""

    tasks = [asyncio.create_task(_probe(u)) for u in scripts]
    try:
        for fut in asyncio.as_completed(tasks):
            try:
                got = await fut
            except Exception:  # noqa: BLE001
                got = ""
            if got:
                for t in tasks:
                    t.cancel()
                return _save_cid(got)
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    return _cid or ""


def _save_cid(cid: str) -> str:
    global _cid, _cid_ts
    _cid, _cid_ts = cid, time.time()
    try:
        os.makedirs(os.path.dirname(CID_FILE), exist_ok=True)
        with open(CID_FILE, "w", encoding="utf-8") as f:
            f.write(cid)
    except OSError:
        pass
    return cid


# ---------------------------------------------------------------- search
def _fmt_dur(ms: int) -> str:
    sec = int((ms or 0) / 1000)
    return f"{sec // 60}:{sec % 60:02d}"


def _fmt_views(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _track_dict(t: dict) -> dict | None:
    tid = t.get("id")
    if not tid or t.get("streamable") is False:
        return None
    art = t.get("artwork_url") or ""
    if not art:
        u = (t.get("user") or {}).get("avatar_url") or ""
        art = u.replace("-large.", "-t500x500.") if u else ""
    if art:
        art = art.replace("-large.", "-t500x500.")
    return {
        "id": f"sc:{tid}",
        "title": (t.get("title") or "Không rõ")[:120],
        "channel": ((t.get("user") or {}).get("username") or "SoundCloud")[:60],
        "duration": int((t.get("duration") or 0) / 1000),
        "duration_text": _fmt_dur(t.get("duration") or 0),
        "views_text": _fmt_views(t.get("playback_count") or 0) + " lượt nghe",
        "thumb": art,
        "url": t.get("permalink_url") or "",
    }


async def search(keyword: str, limit: int = 10) -> list[dict]:
    """Tìm bài trên SoundCloud. Trả [] nếu có lỗi (music sẽ tự thử nguồn khác)."""
    keyword = (keyword or "").strip()
    if not keyword:
        return []

    key = keyword.lower()
    hit = _search_cache.get(key)
    if hit and time.time() - hit[0] < SEARCH_TTL:
        return hit[1][:limit]

    cid = await client_id()
    if not cid:
        return []

    q = urllib.parse.quote(keyword)
    url = f"{API}/search/tracks?q={q}&client_id={cid}&limit={limit}&offset=0&linked_partitioning=0"
    data = await http.fetch_json(url, timeout=15, retries=1,
                                headers={"User-Agent": UA_MOBILE, "Accept": "application/json"})
    if not data:
        # client_id có thể đã chết -> lấy lại 1 lần rồi thử tiếp
        cid = await client_id(force=True)
        if not cid:
            return []
        url = f"{API}/search/tracks?q={q}&client_id={cid}&limit={limit}&offset=0"
        data = await http.fetch_json(url, timeout=15, retries=1,
                                    headers={"User-Agent": UA_MOBILE, "Accept": "application/json"})
        if not data:
            return []

    out: list[dict] = []
    for t in (data.get("collection") or []):
        d = _track_dict(t)
        if d:
            out.append(d)
        if len(out) >= limit:
            break
    if out:
        _search_cache[key] = (time.time(), out)
        if len(_search_cache) > 200:
            _search_cache.clear()
    return out


# ---------------------------------------------------------------- download
async def _pick_transcoding(tid: str, cid: str) -> tuple[str, str]:
    """Chọn luồng tải từ metadata bài hát -> (url, 'progressive'|'hls')."""
    meta = await http.fetch_json(
        f"{API}/tracks/{tid}?client_id={cid}", timeout=12, retries=1,
        headers={"User-Agent": UA_MOBILE, "Accept": "application/json"},
    )
    if not meta:
        return "", ""
    return _pick_from_meta(meta, cid)[:2]


def _pick_from_meta(meta: dict, cid: str) -> tuple[str, str, dict]:
    trs = ((meta.get("media") or {}).get("transcodings") or [])
    best_p, best_h = "", ""
    for t in trs:
        u = t.get("url") or ""
        fmt = t.get("format") or {}
        proto = (fmt.get("protocol") or "").lower()
        mime = (fmt.get("mime_type") or "").lower()
        if not u or ("mpeg" not in mime and "mp3" not in mime and "mp4" not in mime and "aac" not in mime):
            continue
        full = f"{u}{'&' if '?' in u else '?'}client_id={cid}"
        if proto == "progressive" and "mpeg" in mime:
            return full, "progressive", meta
        if proto == "progressive" and not best_p:
            best_p = full
        if proto == "hls" and not best_h:
            best_h = full
    if best_p:
        return best_p, "progressive", meta
    if best_h:
        return best_h, "hls", meta
    return "", "", meta


async def _hls_to_mp3(m3u8: str, tmp_dir: str) -> bytes | None:
    """Tải HLS (fMP4 init + .m4s song song) rồi ghép thành mp3."""
    base = m3u8.rsplit("/", 1)[0] + "/"
    hdr = {"User-Agent": UA_MOBILE, "Accept": "*/*", "Referer": "https://soundcloud.com/"}
    raw = await _get_bytes(m3u8, hdr, timeout=20)
    if not raw:
        return None
    try:
        lines = [ln.strip() for ln in raw.decode("utf-8", "ignore").splitlines()]
    except Exception:  # noqa: BLE001
        return None

    init_url = ""
    segs: list[str] = []
    for ln in lines:
        if not ln:
            continue
        if ln.startswith("#EXT-X-MAP"):
            m = re.search(r'URI="([^"]+)"', ln)
            if m:
                init_url = m.group(1)
        elif not ln.startswith("#"):
            segs.append(ln)
    if not segs and not init_url:
        return None

    def _abs(u: str) -> str:
        return u if u.startswith("http") else urllib.parse.urljoin(base, u)

    blobs: list[bytes] = []
    if init_url:
        b = await _get_bytes(_abs(init_url), hdr)
        if b:
            blobs.append(b)
    got = await asyncio.gather(*[_get_bytes(_abs(u), hdr) for u in segs[:120]],
                              return_exceptions=True)
    for b in got:
        if isinstance(b, (bytes, bytearray)) and b:
            blobs.append(bytes(b))
    if not blobs:
        return None

    src = os.path.join(tmp_dir, "sc_src.bin")
    out = os.path.join(tmp_dir, "sc_out.mp3")
    with open(src, "wb") as f:
        for b in blobs:
            f.write(b)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vn", "-b:a", "192k",
           "-f", "mp3", out]
    code = await asyncio.to_thread(_run, cmd, 180)
    if code != 0 or not os.path.exists(out):
        return None
    with open(out, "rb") as f:
        return f.read()


async def _get_bytes(url: str, headers: dict, timeout: int = 40) -> bytes:
    import aiohttp

    try:
        t = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=t) as s:
            async with s.get(url, headers=headers) as r:
                if r.status != 200:
                    return b""
                return await r.read()
    except Exception:  # noqa: BLE001
        return b""


def _run(cmd: list[str], timeout: int) -> int:
    import subprocess

    try:
        return subprocess.run(cmd, timeout=timeout, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode
    except Exception:  # noqa: BLE001
        return 1


async def download(track_id: str) -> tuple[io.BytesIO | None, dict]:
    """Tải 1 bài SoundCloud -> (BytesIO mp3, info). track_id = 'sc:123' hoặc '123'."""
    tid = str(track_id).split(":", 1)[-1].strip()
    info: dict = {"title": "", "performer": "", "ext": "mp3", "source": "soundcloud"}
    if not tid.isdigit():
        return None, info

    cid = await client_id()
    if not cid:
        return None, info

    meta = await http.fetch_json(
        f"{API}/tracks/{tid}?client_id={cid}", timeout=12, retries=1,
        headers={"User-Agent": UA_MOBILE, "Accept": "application/json"},
    )
    if meta:
        info["title"] = meta.get("title") or ""
        info["performer"] = ((meta.get("user") or {}).get("username") or "")
        info["duration"] = int(meta.get("duration") or 0)

    url, kind, _m = _pick_from_meta(meta or {}, cid)
    if not url:
        cid = await client_id(force=True)
        if meta is None:
            meta = await http.fetch_json(
                f"{API}/tracks/{tid}?client_id={cid}", timeout=12, retries=1,
                headers={"User-Agent": UA_MOBILE, "Accept": "application/json"})
        url, kind, _m = _pick_from_meta(meta or {}, cid)
    if not url:
        return None, info

    if kind == "progressive":
        data = await http.download_bytes(url, max_bytes=60 * 1024 * 1024, timeout=120,
                                         headers={"User-Agent": UA_MOBILE})
        if not data:
            return None, info
        buf = io.BytesIO(data)
        buf.name = "soundcloud.mp3"
        return buf, info

    # HLS: xin link m3u8 rồi tự tải segment ghép thành mp3
    pl = await http.fetch_json(url, timeout=15, retries=1,
                               headers={"User-Agent": UA_MOBILE, "Accept": "application/json"})
    m3u8 = (pl or {}).get("url") or ""
    if not m3u8:
        return None, info

    import tempfile

    tmp_dir = tempfile.mkdtemp(prefix="sc_")
    try:
        data = await _hls_to_mp3(m3u8, tmp_dir)
    finally:
        for f in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, f))
            except OSError:
                pass
        try:
            os.rmdir(tmp_dir)
        except OSError:
            pass
    if not data:
        return None, info
    buf = io.BytesIO(data)
    buf.name = "soundcloud.mp3"
    return buf, info
