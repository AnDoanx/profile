#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tải video / ảnh / audio TikTok (chỉ TikTok).

Thứ tự ưu tiên (bản nhanh):
  1. Đọc thẳng trang TikTok  (~0.3–0.7s)  -> bài dạng ẢNH lấy được ngay imagePost
  2. tikwm API (2 host chạy SONG SONG)    -> video không logo + nhạc nền
  3. yt-dlp (dự phòng cuối)

Bản cũ gọi tikwm trước (12–15s/lần, 4 lần nối tiếp = tới 85s) rồi mới đọc trang
(timeout 25s + retry) nên một bài ảnh mất 2–3 phút. Giờ ảnh xong trong 1–2s.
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


MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

PAGE_HEADERS = {
    "User-Agent": MOBILE_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
}

# ------------------------------------------------------------------ trang TikTok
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


def _unesc(u: str) -> str:
    return (u or "").replace("\\u002F", "/").replace("\\/", "/").replace("\\u0026", "&")


def _parse_page(html: str) -> dict:
    """Rút ảnh / video / tiêu đề từ HTML trang TikTok (không cần đăng nhập)."""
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
                    urls = [_unesc(u) for u in urls if isinstance(u, str) and u.startswith("http")]
                    if urls:
                        imgs.append(urls)
                if imgs:
                    out["images"] = imgs
            except Exception as e:  # noqa: BLE001
                log.info("parse imagePost lỗi: %s", str(e)[:80])

    # video (chỉ dùng khi tikwm fail)
    for pat in (r'"playAddr":"((?:[^"\\]|\\.)*)"',
                r'"playAddr"\s*:\s*"((?:[^"\\]|\\.)*)"',
                r'"downloadAddr":"((?:[^"\\]|\\.)*)"'):
        m = re.search(pat, html)
        if m:
            u = _unesc(m.group(1))
            if u.startswith("http"):
                out.setdefault("play", u)
                break
    m = re.search(r'"desc":"((?:[^"\\]|\\.){0,300})"', html)
    if m:
        try:
            out["title"] = _unesc(json.loads(f'"{m.group(1)}"'))
        except Exception:  # noqa: BLE001
            out["title"] = _unesc(m.group(1))
    m = re.search(r'"uniqueId":"([^"]{1,80})"', html)
    if m:
        out["author"] = {"unique_id": m.group(1)}
    # bài đã xoá / riêng tư / sai link: TikTok nhúng statusCode 10204 -> báo luôn,
    # khỏi chờ API 15s rồi yt-dlp 20s (trước đây link chết mất ~40s).
    if '"statusCode":10204' in html or "Couldn't find this video" in html \
            or "Video currently unavailable" in html:
        out["gone"] = True
    return out


async def _page_media(url: str) -> dict | None:
    """Đọc thẳng trang TikTok (theo redirect của link rút gọn). Rất nhanh (~0.3–0.7s)."""
    try:
        html = await asyncio.wait_for(
            http.fetch_text(url, headers=PAGE_HEADERS, timeout=7, retries=0),
            timeout=9,
        )
    except Exception as e:  # noqa: BLE001
        log.info("đọc trang lỗi: %s", str(e)[:80])
        return None
    if not html:
        return None
    out = _parse_page(html)
    return out or None


# ------------------------------------------------------------------ tikwm API
API = "https://www.tikwm.com/api/"
API_HOSTS = ("https://www.tikwm.com/api/", "https://tikwm.com/api/")
TIKWM_TIMEOUT = 15


async def _tikwm_one(api: str, url: str, hd: bool) -> dict | None:
    data = {"url": url}
    if hd:
        data["hd"] = "1"
    try:
        res = await http.fetch_json(
            api,
            method="POST",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TIKWM_TIMEOUT,
            retries=0,
        )
    except Exception as e:  # noqa: BLE001
        log.info("tikwm %s lỗi: %s", api, str(e)[:80])
        return None
    if isinstance(res, dict) and res.get("code") == 0 and res.get("data"):
        return res["data"]
    log.info("tikwm %s không được: %s", api, str(res)[:100] if res else "rỗng")
    return None


async def _tikwm(url: str) -> dict | None:
    """Gọi 2 host SONG SONG, trần cứng 15s.

    Bản cũ: 4 lần nối tiếp (30+20+20+15s) nên link hỏng là treo 1–1.5 phút.
    """
    try:
        return await asyncio.wait_for(_tikwm_race(url), timeout=TIKWM_TIMEOUT)
    except asyncio.TimeoutError:
        log.info("tikwm quá %ss", TIKWM_TIMEOUT)
        return None
    except Exception as e:  # noqa: BLE001
        log.info("tikwm lỗi: %s", str(e)[:80])
        return None


async def _tikwm_race(url: str) -> dict | None:
    tasks = [asyncio.create_task(_tikwm_one(a, url, True)) for a in API_HOSTS]
    try:
        for fut in asyncio.as_completed(tasks, timeout=TIKWM_TIMEOUT):
            data = await fut
            if data:
                return data
    except asyncio.TimeoutError:
        pass
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    # lớp cuối: GET (một số lúc POST bị chặn) — chỉ 1 host, 6s
    try:
        res = await http.fetch_json(API + "?url=" + quote(url, safe=""), timeout=6, retries=0)
        if isinstance(res, dict) and res.get("code") == 0 and res.get("data"):
            return res["data"]
    except Exception:  # noqa: BLE001
        pass
    return None


def _author(d: dict) -> str:
    a = d.get("author") or {}
    return a.get("nickname") or a.get("unique_id") or "TikTok"


# ------------------------------------------------------------------ cache metadata
# tikwm mất 12–15s cho MỖI lần gọi. Bấm "Tải audio (MP3)" ngay sau khi tải video là
# lại chờ thêm 12s -> nhớ 15 phút cho khỏi gọi lại.
_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_TTL = 900


def _ckey(url: str) -> str:
    m = re.search(r"/(?:video|photo)/(\d{6,})", url or "")
    return m.group(1) if m else (url or "").split("?")[0]


def _cget(key: str) -> dict | None:
    hit = _CACHE.get(key)
    if not hit:
        return None
    ts, data = hit
    if time.time() - ts > CACHE_TTL:
        _CACHE.pop(key, None)
        return None
    return data


def _cput(key: str, data: dict) -> None:
    if not data:
        return
    if len(_CACHE) > 300:
        _CACHE.clear()
    _CACHE[key] = (time.time(), data)


# ------------------------------------------------------------------ ảnh
def _to_jpeg(raw: bytes) -> bytes | None:
    """Chuẩn hoá ảnh cho Telegram.

    Ảnh TikTok vốn đã là JPEG -> trả nguyên (khỏi encode lại, nhanh hơn ~0.1s/tấm
    và không làm ảnh nặng thêm). Chỉ convert khi là webp/heic/hỏng hoặc quá lớn.
    """
    if raw[:3] == b"\xff\xd8\xff" and len(raw) <= 9 * 1024 * 1024:
        return raw
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return raw if raw[:2] == b"\xff\xd8" else None
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if max(im.size) > 3000:
            im.thumbnail((3000, 3000), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        log.info("ảnh hỏng: %s", str(e)[:80])
        return None


_IMG_SEM = asyncio.Semaphore(10)


async def _save_image(urls, out, idx: int) -> MediaItem | None:
    """Tải 1 ảnh (thử lần lượt các CDN trong urlList) → file .jpg thật."""
    if isinstance(urls, str):
        urls = [urls]
    async with _IMG_SEM:
        for u in urls[:2]:
            if not isinstance(u, str) or not u.startswith("http"):
                continue
            raw = await http.download_bytes(
                u,
                max_bytes=16 * 1024 * 1024,
                headers={"Referer": "https://www.tiktok.com/", "Accept": "image/*,*/*"},
                timeout=12,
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


async def _fetch_images(images: list, out) -> list[MediaItem]:
    jobs = [asyncio.create_task(_save_image(u, out, i))
            for i, u in enumerate(images[:MAX_PHOTOS])]
    got = await asyncio.gather(*jobs, return_exceptions=True)
    items = [it for it in got if isinstance(it, MediaItem)]
    items.sort(key=lambda it: it.path)      # giữ đúng thứ tự slide
    return items


# ------------------------------------------------------------------ video / ảnh
MAX_PHOTOS = 20          # bài TikTok dạng ảnh thường 5–20 tấm

# Video: lấy luồng phát của trang (nhanh ~1–3s) thay vì chờ API không-logo (~12s).
# Nếu thấy video bị dính logo TikTok -> đặt biến môi trường TIKTOK_FAST_VIDEO=0.
FAST_VIDEO = os.getenv("TIKTOK_FAST_VIDEO", "1").strip() != "0"


async def _video_from_stream(play_url: str, url: str, meta: dict) -> DlResult | None:
    """Tải video thẳng từ luồng của trang (nhanh). Không được thì trả None."""
    try:
        raw = await asyncio.wait_for(
            http.download_bytes(
                play_url,
                max_bytes=MAX_UPLOAD_MB * 1024 * 1024,
                headers={"Referer": "https://www.tiktok.com/", "Accept": "*/*"},
                timeout=8,
            ),
            timeout=10,
        )
    except Exception as e:  # noqa: BLE001
        log.info("luồng trang lỗi: %s", str(e)[:70])
        return None
    if not raw or len(raw) < 32 * 1024 or raw[4:8] != b"ftyp":
        return None
    p = _out_dir("tt") / "video.mp4"
    p.write_bytes(raw)
    return DlResult(items=[MediaItem(
        str(p), "video",
        (meta.get("title") or "TikTok").strip(),
        _author(meta),
        duration=int(meta.get("duration") or 0),
        views=int(meta.get("play_count") or 0),
        thumbnail=meta.get("origin_cover") or meta.get("cover") or "",
        url=url,
    )])


async def tiktok_media(url: str) -> DlResult:
    """Tải video HOẶC bộ ảnh (photo post) TikTok — đường nhanh nhất trước."""
    d: dict = {}

    # 1) Đọc thẳng trang: bài dạng ảnh có sẵn imagePost -> xong trong ~1s
    page = await _page_media(url)
    if page and page.get("gone") and not page.get("images"):
        return DlResult(
            error="Bài này đã bị xoá hoặc để chế độ riêng tư nên không tải được.",
            fatal=True,
        )
    if page:
        d.update({k: v for k, v in page.items() if v})
        if page.get("images"):
            out = _out_dir("tt")
            items = await _fetch_images(page["images"], out)
            if items:
                title = (page.get("title") or "TikTok").strip()
                author = _author(page)
                for it in items:
                    it.title = title
                    it.uploader = author
                    it.url = url
                return DlResult(items=items)
            log.info("trang có %d ảnh nhưng tải 0 tấm -> thử tikwm", len(page["images"]))

    # 2) Video: thử luồng của trang trước (nhanh), không được mới chờ tikwm
    if FAST_VIDEO and not d.get("images") and d.get("play"):
        quick = await _video_from_stream(d["play"], url, d)
        if quick:
            return quick

    # 3) tikwm (video không logo / nhạc nền) — chỉ gọi khi trang không có ảnh
    if not d.get("images"):
        key = _ckey(url)
        tw = _cget(key) or await _tikwm(url)
        if tw:
            _cput(key, tw)
            d.update({k: v for k, v in tw.items() if v})

    if not d:
        # Không đọc được trang mới thử yt-dlp; trang đọc được mà rỗng thì TikTok
        # đang chặn IP -> yt-dlp cũng tèo, trả lỗi luôn cho nhanh.
        if page is None:
            log.info("không đọc được trang -> yt-dlp")
            return await _ytdlp(url, "video")
        return DlResult(error="TikTok không trả dữ liệu cho bài này. Thử lại sau 1 phút.")

    title = (d.get("title") or "TikTok").strip()
    author = _author(d)

    # bài dạng ẢNH: ưu tiên ảnh (tikwm cũng trả kèm "play" cho bài ảnh -> bỏ qua)
    images = [u for u in (d.get("images") or []) if u]
    if images:
        out = _out_dir("tt")
        items = await _fetch_images(images, out)
        if items:
            for it in items:
                it.title = title
                it.uploader = author
                it.url = url
            return DlResult(items=items)
        if not (d.get("hdplay") or d.get("play")):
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
        headers={"Referer": "https://www.tiktok.com/", "Accept": "*/*"},
        timeout=90,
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
            capture_output=True, timeout=120,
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
    """Lấy âm thanh bài TikTok — lớp nào được trước lấy trước."""
    key = _ckey(url)
    d = _cget(key)
    if not d:
        d = await _tikwm(url)
        _cput(key, d or {})
    out = _out_dir("ta")
    meta_title = (d or {}).get("title") or "TikTok audio"
    meta_author = _author(d or {}) or ""
    meta_cover = (d or {}).get("origin_cover") or (d or {}).get("cover") or ""

    # --- lớp 1: nhạc nền riêng do tikwm trả về
    if d:
        music = d.get("music_info") or {}
        music_url = music.get("play")
        if music_url:
            raw = await http.download_bytes(music_url, max_bytes=MAX_UPLOAD_MB * 1024 * 1024, timeout=60)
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

        # --- lớp 2: tải video rồi tách mp3
        video_url = d.get("hdplay") or d.get("play") or d.get("wmplay")
        if video_url:
            tmp = out / "src.mp4"
            raw = await http.download_bytes(
                video_url, max_bytes=MAX_UPLOAD_MB * 1024 * 1024, timeout=90,
                headers={"Referer": "https://www.tiktok.com/"},
            )
            if raw and len(raw) > 4096:
                tmp.write_bytes(raw)
                mp3 = out / "audio.mp3"
                ok = await pool.run_cpu(_ffmpeg_to_mp3, str(tmp), str(mp3))
                if ok:
                    try:
                        tmp.unlink()
                    except Exception:  # noqa: BLE001
                        pass
                    return DlResult(items=[MediaItem(
                        str(mp3), "audio", title=meta_title[:120],
                        uploader=meta_author,
                        duration=int(d.get("duration") or 0),
                        thumbnail=meta_cover, url=url,
                    )])

    # --- lớp 3: yt-dlp
    res = await _ytdlp(url, "audio")
    if res.items:
        return res
    return DlResult(error=res.error or "Không lấy được âm thanh bài này")


# ------------------------------------------------------------------ yt-dlp dự phòng
def _ytdlp_sync(url: str, kind: str) -> DlResult:
    out_dir = tempfile.mkdtemp(dir=str(TMP_DIR))
    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _QUIET,
        "socket_timeout": 12,
        "retries": 1,
        "noplaylist": True,
        "nocheckcertificate": True,
        # 3 client hay dùng nhất — bản cũ thử dài hơn nhưng chậm gấp mấy lần
        "extractor_args": {"tiktok": {"api_hostname": ["api16-normal-c-useast1a.tiktokv.com"]}},
    }
    if kind == "audio":
        opts["format"] = "bestaudio/best"
    else:
        opts["format"] = "mp4/best"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if not info:
                return DlResult(error="yt-dlp không đọc được bài này")
            if info.get("entries"):
                info = info["entries"][0]
            path = ydl.prepare_filename(info)
            if not os.path.exists(path):
                base = os.path.splitext(path)[0]
                for f in os.listdir(out_dir):
                    if os.path.splitext(f)[0] == os.path.basename(base):
                        path = os.path.join(out_dir, f)
                        break
            if not os.path.exists(path):
                return DlResult(error="yt-dlp không tải được tệp")
            item = MediaItem(
                path, "audio" if kind == "audio" else "video",
                title=(info.get("title") or "TikTok")[:120],
                uploader=info.get("uploader") or "",
                duration=int(info.get("duration") or 0),
                views=int(info.get("view_count") or 0),
                url=url,
            )
            return DlResult(items=[item])
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        low = msg.lower()
        if "unsupported url" in low:
            return DlResult(error="Bài này là dạng ẢNH — đang thử lại nguồn khác…")
        log.info("yt-dlp fail: %s", msg[:120])
        return DlResult(error=f"Không tải được: {msg[:120]}")


async def _ytdlp(url: str, kind: str) -> DlResult:
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(None, _ytdlp_sync, url, kind), timeout=12,
        )
    except asyncio.TimeoutError:
        return DlResult(error="Nguồn dự phòng phản hồi quá chậm")


# ------------------------------------------------------------------ entry
async def download(url: str, kind: str = "video") -> DlResult:
    url = (url or "").strip()
    if not is_tiktok(url):
        return DlResult(error="Bot chỉ tải TikTok")
    if kind == "audio":
        return await tiktok_audio(url)
    return await tiktok_media(url)


def cleanup(items: list[MediaItem]) -> None:
    for it in items:
        try:
            os.unlink(it.path)
        except Exception:  # noqa: BLE001
            pass
    # dọn thư mục tạm cũ (>2h) — tránh đầy đĩa trên Railway
    try:
        now = time.time()
        for d in TMP_DIR.iterdir():
            try:
                if d.is_dir() and now - d.stat().st_mtime > 7200:
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
