#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tải video / ảnh / audio TikTok (chỉ TikTok).

Nguồn: tikwm.com (API công khai, không cần cookie) -> dự phòng yt-dlp.
"""

import asyncio
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlparse

import yt_dlp

from config import MAX_UPLOAD_MB, TMP_DIR
from core import pool
from core import http

log = logging.getLogger("khoaan.dl")


class _Quiet:
    """Nuốt log của yt-dlp (bot tự báo lỗi bằng tiếng Việt)."""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


_QUIET = _Quiet()

# Chỉ TikTok. (Douyin / IG / YouTube / FB / X… đã bỏ theo yêu cầu)
TIKTOK_HOSTS = ("tiktok.com", "tiktokv.com", "tiktokcdn.com")


@dataclass
class MediaItem:
    path: str
    kind: str = "video"          # video | audio | photo
    title: str = ""
    uploader: str = ""
    duration: int = 0
    views: int = 0
    thumbnail: str = ""
    platform: str = "tiktok"
    url: str = ""


@dataclass
class DlResult:
    items: list[MediaItem] = field(default_factory=list)
    error: str = ""
    fatal: bool = False          # lỗi vĩnh viễn (video bị xoá, link sai) -> không thử tiếp


# ------------------------------------------------------------------ nhận diện
def _host(url: str) -> str:
    try:
        host = (urlparse(url).netloc or "").lower().split("@")[-1].split(":")[0]
    except Exception:  # noqa: BLE001
        return ""
    for prefix in ("www.", "m.", "vm.", "vt.", "v.", "t."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def is_tiktok(url: str) -> bool:
    if not url or not url.lower().startswith(("http://", "https://")):
        return False
    host = _host(url)
    return any(host == h or host.endswith("." + h) for h in TIKTOK_HOSTS)


def is_supported(url: str) -> bool:
    return is_tiktok(url)


def _out_dir(tag: str) -> "os.PathLike":
    p = TMP_DIR / f"{tag}_{int(time.time() * 1000)}"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ------------------------------------------------------------------ tikwm API
API = "https://www.tikwm.com/api/"
API_HOSTS = ("https://www.tikwm.com/api/", "https://tikwm.com/api/")

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


async def _tikwm(url: str) -> dict | None:
    """Gọi tikwm — thử nhiều kiểu (POST hd=1 → POST → GET) và 2 host.

    tikwm hay trả 429 / quá thời gian khi bị gọi dồn; trước đây chỉ thử 1 lần
    nên bài dạng ẢNH (chỉ tikwm lấy được, yt-dlp không hỗ trợ) là hỏng luôn.
    """
    attempts = (
        (API_HOSTS[0], "POST", {"url": url, "hd": "1"}, None, 30),
        (API_HOSTS[1], "POST", {"url": url, "hd": "1"}, None, 20),
        (API_HOSTS[0], "GET", None, {"url": url, "hd": "1"}, 20),
        (API_HOSTS[1], "GET", None, {"url": url, "hd": "1"}, 15),
    )
    for api, method, data, params, tmo in attempts:
        target = api
        if params:      # http.fetch_json không có tham số params -> ghép query tay
            target += "?" + "&".join(f"{k}={quote(v)}" for k, v in params.items())
        try:
            data_req = await http.fetch_json(
                target,
                method=method,
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"} if data else None,
                timeout=tmo,
                retries=0,
            )
        except Exception as e:  # noqa: BLE001
            log.info("tikwm %s lỗi: %s", method, str(e)[:80])
            continue
        if isinstance(data_req, dict) and data_req.get("code") == 0 and data_req.get("data"):
            return data_req["data"]
        log.info("tikwm %s không được: %s", method, str(data_req)[:100] if data_req else "rỗng")
    return None


def _brace_slice(text: str, start: int) -> str | None:
    """Cắt 1 object JSON {...} bắt đầu ở `start` (đếm ngoặc, bỏ qua chuỗi)."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, min(len(text), start + 2_000_000)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


async def _scrape_page(url: str) -> dict | None:
    """Đọc HTML trang TikTok (UA mobile) → ảnh + video + tiêu đề.

    Dự phòng khi tikwm chết/rate-limit: trang công khai vẫn nhúng sẵn
    "imagePost":{"images":[{"imageURL":{"urlList":[...]}}]} cho bài dạng ảnh.
    """
    html = await http.fetch_text(
        url,
        headers={
            "User-Agent": MOBILE_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        },
        timeout=25,
        retries=1,
    )
    if not html:
        return None
    out: dict = {}
    idx = html.find('"imagePost"')
    if idx > 0:
        brace = html.find("{", idx)
        blob = _brace_slice(html, brace) if brace > 0 else None
        if blob:
            try:
                post = json.loads(blob)
                imgs = []
                for item in post.get("images") or []:
                    urls = ((item or {}).get("imageURL") or {}).get("urlList") or []
                    urls = [u for u in urls if isinstance(u, str) and u.startswith("http")]
                    if urls:
                        imgs.append(urls)
                if imgs:
                    out["images"] = imgs
            except Exception as e:  # noqa: BLE001
                log.info("parse imagePost lỗi: %s", str(e)[:80])
    # video (bài video bình thường) — chỉ dùng khi tikwm fail
    for pat in (r'"playAddr"\s*:\s*"(https:[^"]+)"',
                r'"downloadAddr"\s*:\s*"(https:[^"]+)"',
                r'"playAddr":"(https:\\u002F[^"]+)"'):
        m = re.search(pat, html)
        if m:
            u = m.group(1).replace("\\u002F", "/").replace("\\/", "/")
            if u.startswith("http"):
                out.setdefault("play", u)
                break
    m = re.search(r'"desc"\s*:\s*"([^"]{0,200})"', html)
    if m:
        try:
            out["title"] = json.loads(f'"{m.group(1)}"')
        except Exception:  # noqa: BLE001
            out["title"] = m.group(1)
    m = re.search(r'"uniqueId"\s*:\s*"([^"]{1,80})"', html)
    if m:
        out["author"] = {"unique_id": m.group(1)}
    return out or None


def _author(d: dict) -> str:
    a = d.get("author") or {}
    return a.get("nickname") or a.get("unique_id") or "TikTok"


# ------------------------------------------------------------------ ảnh
def _to_jpeg(raw: bytes) -> bytes | None:
    """Chuẩn hoá ảnh về JPEG (Telegram từ chối webp trong album / ảnh hỏng).

    Trả None nếu không đọc được ảnh.
    """
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        if raw[:2] == b"\xff\xd8":
            return raw
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if max(im.size) > 3000:                     # ảnh TikTok hay 1080x1920, quá to thì thu
            im.thumbnail((3000, 3000), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92, optimize=True)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        log.info("ảnh hỏng: %s", str(e)[:80])
        return None


async def _save_image(urls, out, idx: int) -> MediaItem | None:
    """Tải 1 ảnh (thử lần lượt các CDN trong urlList) → file .jpg thật."""
    if isinstance(urls, str):
        urls = [urls]
    for u in urls[:3]:
        if not isinstance(u, str) or not u.startswith("http"):
            continue
        raw = await http.download_bytes(
            u,
            max_bytes=16 * 1024 * 1024,
            headers={"Referer": "https://www.tiktok.com/", "Accept": "image/*,*/*"},
            timeout=45,
        )
        if not raw or len(raw) < 1024:
            continue
        jpg = await pool.run_cpu(_to_jpeg, raw)
        if not jpg:
            continue
        p = out / f"{idx:02d}.jpg"
        p.write_bytes(jpg)
        return MediaItem(str(p), "photo", "", "")
    return None



# ------------------------------------------------------------------ video / ảnh
MAX_PHOTOS = 20          # bài TikTok dạng ảnh thường 5–20 tấm


async def tiktok_media(url: str) -> DlResult:
    """Tải video HOẶC bộ ảnh (photo post) TikTok.

    3 nguồn cho bài dạng ảnh: tikwm → HTML trang TikTok → (video) yt-dlp.
    """
    d: dict = await _tikwm(url) or {}

    # tikwm không trả ảnh (rate limit / bài mới) -> đọc thẳng trang
    if not d.get("images") or not d.get("play"):
        page = await _scrape_page(url)
        if page:
            if page.get("images") and not d.get("images"):
                d["images"] = page["images"]
                log.info("ảnh lấy từ trang TikTok (%d tấm)", len(page["images"]))
            if page.get("play") and not d.get("play"):
                d["play"] = page["play"]
            if page.get("title") and not d.get("title"):
                d["title"] = page["title"]
            if page.get("author") and not d.get("author"):
                d["author"] = page["author"]

    if not d:
        log.info("tikwm + trang đều fail -> yt-dlp")
        return await _ytdlp(url, "video")

    title = (d.get("title") or "TikTok").strip()
    author = _author(d)

    images = [u for u in (d.get("images") or []) if u]
    if images:
        out = _out_dir("tt")
        jobs = [
            asyncio.create_task(_save_image(u, out, i))
            for i, u in enumerate(images[:MAX_PHOTOS])
        ]
        got = await asyncio.gather(*jobs, return_exceptions=True)
        items = [it for it in got if isinstance(it, MediaItem)]
        if items:
            for it in items:
                it.title = title
                it.uploader = author
                it.url = url
            return DlResult(items=items)
        return DlResult(
            error="Bài dạng ảnh nhưng không tải được tấm nào (TikTok chặn CDN). Thử lại sau 1 phút."
        )

    video_url = d.get("hdplay") or d.get("play") or d.get("wmplay")
    if not video_url:
        # bài dạng ảnh mà API trả rỗng -> báo rõ để người dùng không tưởng bot chết
        return DlResult(error="Không thấy video/ảnh trong bài này (bài đã xoá hoặc riêng tư)")
    raw = await http.download_bytes(
        video_url,
        max_bytes=MAX_UPLOAD_MB * 1024 * 1024,
        headers={"Referer": "https://www.tiktok.com/"},
        timeout=180,
    )
    if not raw:
        got = await _ytdlp(url, "video")
        if got.items:
            return got
        return DlResult(error="Video quá lớn hoặc CDN chặn")
    p = _out_dir("tt") / "video.mp4"
    p.write_bytes(raw)
    return DlResult(items=[MediaItem(
        str(p), "video", title, author,
        duration=int(d.get("duration") or 0),
        views=int(d.get("play_count") or 0),
        thumbnail=d.get("origin_cover") or d.get("cover") or "",
        url=url,
    )])



# ------------------------------------------------------------------ audio
def _ffmpeg_to_mp3(src: str, dst: str) -> bool:
    """Tách audio từ video -> mp3 bằng ffmpeg. Trả về True nếu ra file thật."""
    exe = shutil.which("ffmpeg")
    if not exe:
        return False
    try:
        r = subprocess.run(
            [exe, "-y", "-loglevel", "error", "-i", src, "-vn",
             "-acodec", "libmp3lame", "-b:a", "192k", dst],
            capture_output=True, timeout=180,
        )
        return r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 1024
    except Exception as e:  # noqa: BLE001
        log.info("ffmpeg lỗi: %s", str(e)[:80])
        return False


def _sniff_ext(raw: bytes, default: str = ".mp3") -> str:
    """Đoán đuôi file theo magic bytes để Telegram không từ chối."""
    head = raw[:12]
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head[:4] == b"RIFF":
        return ".wav"
    if head[:4] == b"OggS":
        return ".ogg"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return ".mp3"
    return default


async def tiktok_audio(url: str) -> DlResult:
    """Lấy âm thanh bài TikTok — 4 lớp dự phòng, lớp nào được trước lấy trước."""
    d = await _tikwm(url)
    out = _out_dir("ta")
    meta_title = (d or {}).get("title") or "TikTok audio"
    meta_author = _author(d or {}) or ""
    meta_cover = (d or {}).get("origin_cover") or (d or {}).get("cover") or ""

    # --- lớp 1: nhạc nền riêng do tikwm trả về
    if d:
        music = d.get("music_info") or {}
        music_url = music.get("play")
        if music_url:
            raw = await http.download_bytes(music_url, max_bytes=MAX_UPLOAD_MB * 1024 * 1024, timeout=120)
            if raw and len(raw) > 1024:
                ext = _sniff_ext(raw)
                p = out / f"audio{ext}"
                p.write_bytes(raw)
                return DlResult(items=[MediaItem(
                    str(p), "audio",
                    title=(music.get("title") or meta_title).strip()[:120],
                    uploader=(music.get("author") or meta_author),
                    duration=int(music.get("duration") or d.get("duration") or 0),
                    thumbnail=meta_cover, url=url,
                )])
            log.info("nhạc nền tikwm tải hụt -> tách từ video")

    # --- lớp 2: tải luôn video rồi tách mp3 (không cần yt-dlp)
    if d:
        video_url = d.get("hdplay") or d.get("play") or d.get("wmplay")
        if video_url:
            raw = await http.download_bytes(video_url, max_bytes=MAX_UPLOAD_MB * 1024 * 1024, timeout=180)
            if raw and len(raw) > 1024:
                src = out / "src.mp4"
                src.write_bytes(raw)
                dst = out / "audio.mp3"
                if _ffmpeg_to_mp3(str(src), str(dst)):
                    try:
                        src.unlink()
                    except OSError:
                        pass
                    return DlResult(items=[MediaItem(
                        str(dst), "audio", title=meta_title.strip()[:120],
                        uploader=meta_author, duration=int(d.get("duration") or 0),
                        thumbnail=meta_cover, url=url,
                    )])
            log.info("tách mp3 từ video hụt -> yt-dlp")

    # --- lớp 3 + 4: yt-dlp (tự tách mp3 nếu máy có ffmpeg)
    res = await _ytdlp(url, "audio")
    return res


# ------------------------------------------------------------------ yt-dlp dự phòng
def _ytdlp_sync(url: str, kind: str) -> DlResult:
    out_dir = tempfile.mkdtemp(dir=str(TMP_DIR))
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "logger": _QUIET,
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "no_cache_dir": True,
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 25,
        "max_filesize": MAX_UPLOAD_MB * 1024 * 1024,
        "restrictfilenames": True,
        "concurrent_fragment_downloads": 4,
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
        },
    }
    if kind == "audio":
        opts["format"] = "ba[ext=m4a]/ba/bestaudio"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        opts["format"] = (
            f"b[ext=mp4][filesize<{MAX_UPLOAD_MB}M]/"
            f"bv*[filesize<{MAX_UPLOAD_MB}M]+ba/b[ext=mp4]/b"
        )
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(out_dir, ignore_errors=True)
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e) or "")
        first = msg.splitlines()[0] if msg else "lỗi không rõ"
        if "Private" in first or "private" in first:
            return DlResult(error="Video ở chế độ riêng tư")
        return DlResult(error=first[:160])

    files = [f for f in os.listdir(out_dir) if not f.endswith((".part", ".ytdl"))]
    if not files:
        shutil.rmtree(out_dir, ignore_errors=True)
        return DlResult(error="Không tải được file (quá lớn hoặc bị chặn)")

    ext = files[0].rsplit(".", 1)[-1].lower()
    if kind == "audio":
        k = "audio"
    elif ext in ("jpg", "jpeg", "png", "webp"):
        k = "photo"
    else:
        k = "video"
    item = MediaItem(
        path=os.path.join(out_dir, files[0]),
        kind=k,
        title=(info.get("title") or "") if isinstance(info, dict) else "",
        uploader=(info.get("uploader") or "") if isinstance(info, dict) else "",
        duration=int((info.get("duration") or 0) if isinstance(info, dict) else 0),
        views=int((info.get("view_count") or 0) if isinstance(info, dict) else 0),
        thumbnail=(info.get("thumbnail") or "") if isinstance(info, dict) else "",
        url=url,
    )
    return DlResult(items=[item])


async def _ytdlp(url: str, kind: str) -> DlResult:
    loop = asyncio.get_running_loop()
    return await pool.run_io(_ytdlp_sync, url, kind)


# ------------------------------------------------------------------ entry
async def download(url: str, kind: str = "video") -> DlResult:
    url = (url or "").strip()
    if not is_tiktok(url):
        return DlResult(error="Bot chỉ hỗ trợ TikTok")
    if kind == "audio":
        return await tiktok_audio(url)
    return await tiktok_media(url)


def cleanup(items: list[MediaItem]) -> None:
    for it in items:
        try:
            d = os.path.dirname(it.path)
            if d and str(TMP_DIR) in d:
                shutil.rmtree(d, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
