#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cookie cho Instagram / Facebook (định dạng Netscape cookies.txt).

Instagram (nhất là reel của người lạ) và Facebook (video trong nhóm/kín) thường
bắt đăng nhập. Bot cho phép nạp cookie 1 lần rồi tự dùng cho mọi lần tải:

    /cookie ig   (reply 1 file cookies.txt, hoặc dán nội dung)
    /cookie fb
    /cookie ig xem | /cookie ig xoa

File lưu tại  DATA_DIR/cookies_<site>.txt
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

import config

log = logging.getLogger("khoaan.cookie")

SITES = {
    "ig": "instagram.com",
    "fb": "facebook.com",
    "yt": "youtube.com",
}
# tên hiển thị cho panel /cookie
LABELS = {"ig": "Instagram", "fb": "Facebook", "yt": "YouTube"}
ALIAS = {
    "instagram": "ig", "ins": "ig", "ig": "ig",
    "facebook": "fb", "fb": "fb",
    "youtube": "yt", "ytb": "yt", "yt": "yt", "google": "yt",
}


def norm(site: str) -> str:
    key = (site or "").strip().lower().lstrip("/")
    return ALIAS.get(key, key)


def path(site: str) -> Path:
    site = norm(site)
    return Path(config.DATA_DIR) / f"cookies_{site}.txt"


def _lines(text: str) -> list[str]:
    return [ln for ln in (text or "").replace("\r\n", "\n").split("\n") if ln.strip()]


# Các cookie "chữ ký" để đoán site khi người dùng quên ghi tên
_HINTS = {
    "fb": ("facebook.com", "c_user=", "xs=", "datr=", "sb=", "fr="),
    "ig": ("instagram.com", "ds_user_id=", "sessionid=", "csrftoken="),
    "yt": ("youtube.com", "google.com", "sapisid=", "sid=", "__secure-3psid="),
}


def detect(text: str) -> str | None:
    """Đoán site từ nội dung cookie (để cho phép chỉ gửi file, không cần ghi tên)."""
    low = (text or "").lower()
    for site, hints in _HINTS.items():
        if any(h in low for h in hints):
            return site
    return None


def _from_json(site: str, text: str) -> str | None:
    """Đổi file JSON của extension (EditThisCookie / Cookie-Editor) sang Netscape."""
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(data, dict):
        data = data.get("cookies") or data.get("Cookies") or []
    if not isinstance(data, list) or not data:
        return None
    domain = "." + SITES.get(norm(site), "instagram.com")
    rows = []
    for c in data:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        dom = str(c.get("domain") or "").strip() or domain
        if not name:
            continue
        exp = c.get("expirationDate") or c.get("expires") or c.get("expiry") or 0
        try:
            exp = int(float(exp))
        except (TypeError, ValueError):
            exp = 0
        secure = "TRUE" if c.get("secure") else "FALSE"
        line = "\t".join([dom, "TRUE", str(c.get("path") or "/"), secure, str(exp), name, val])
        if c.get("httpOnly"):
            line = "#HttpOnly_" + line
        rows.append(line)
    return "\n".join(rows) if rows else None


def _from_header(site: str, text: str) -> str | None:
    """Đổi chuỗi 'name=value; name2=value2' (copy từ DevTools → Cookie) sang Netscape."""
    raw = " ".join(ln.strip() for ln in (text or "").replace("\r\n", "\n").split("\n") if ln.strip())
    raw = re.sub(r"(?i)^\s*cookie\s*:\s*", "", raw).strip()
    if "\t" in raw or not raw:
        return None
    if "=" not in raw or ";" not in raw and " " in raw.split("=", 1)[1]:
        return None
    domain = "." + SITES.get(norm(site), "instagram.com")
    rows, seen = [], set()
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, val = part.split("=", 1)
        name = name.strip()
        if not name or name.lower() in ("path", "domain", "expires", "max-age", "samesite"):
            continue
        if name in seen:
            continue
        seen.add(name)
        rows.append("\t".join([domain, "TRUE", "/", "TRUE", "0", name, val.strip()]))
    return "\n".join(rows) if rows else None


def normalize(site: str, text: str) -> str:
    """Chuẩn hoá mọi kiểu cookie người dùng dán/send về đúng Netscape cookies.txt.

    Nhận 3 kiểu: file cookies.txt (Netscape), JSON export của extension,
    hoặc header Cookie copy từ DevTools. Không nhận ra thì trả nguyên văn.
    """
    body = (text or "").replace("\r\n", "\n").strip()
    if not body:
        return ""
    site = norm(site)
    # cookie của trang khác thì để nguyên -> valid() báo đúng lỗi
    guess = detect(body)
    if guess and guess != site:
        return body
    first = body.lstrip()[:1]
    if first in ("[", "{"):
        got = _from_json(site, body)
        if got:
            return got
    # Netscape thật: dòng dữ liệu có >= 7 cột tab
    for ln in body.split("\n"):
        probe = ln[11:] if ln.startswith("#HttpOnly_") else ln
        if not probe.startswith("#") and len(probe.split("\t")) >= 7:
            return body
    got = _from_header(site, body)
    if got:
        return got
    return body


def valid(site: str, text: str) -> tuple[bool, str]:
    """Kiểm tra nội dung có phải cookies.txt Netscape đúng site không."""
    site = norm(site)
    domain = SITES.get(site, "")
    text = normalize(site, text)
    rows = _lines(text)
    if not rows:
        return False, "Nội dung rỗng."
    hits = 0
    for ln in rows:
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        if ln.startswith("#"):
            continue
        fields = ln.split("\t")
        if len(fields) < 7:
            continue
        if domain and domain not in fields[0]:
            continue
        if not fields[5]:
            continue
        hits += 1
    if hits == 0:
        return False, f"Không thấy cookie nào của {domain}. Cần file cookies.txt (Netscape)."
    return True, f"{hits} cookie"


def save(site: str, text: str) -> tuple[int, str]:
    site = norm(site)
    text = normalize(site, text)
    ok, info = valid(site, text)
    if not ok:
        return 0, info
    p = path(site)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text.replace("\r\n", "\n").strip() + "\n", encoding="utf-8")
    try:
        p.chmod(0o600)
    except Exception:  # noqa: BLE001
        pass
    return len(_lines(text)), info


def get(site: str) -> str | None:
    """Đường dẫn cookie còn dùng được (None nếu chưa nạp)."""
    p = path(site)
    if not p.exists() or p.stat().st_size < 20:
        return None
    return str(p)


def count(site: str) -> int:
    p = path(site)
    if not p.exists():
        return 0
    ok, _ = valid(site, p.read_text(encoding="utf-8", errors="replace"))
    if not ok:
        return 0
    return len(_lines(p.read_text(encoding="utf-8", errors="replace")))


def age_days(site: str) -> float:
    p = path(site)
    if not p.exists():
        return 0.0
    return (time.time() - p.stat().st_mtime) / 86400


def clear(site: str) -> bool:
    p = path(site)
    if p.exists():
        p.unlink()
        return True
    return False


def header(site: str, domains: tuple[str, ...] = ()) -> dict[str, str]:
    """Header Cookie để gửi kèm request HTTP (FB/IG chặn IP máy chủ nếu thiếu).

    Trả {} nếu chưa nạp cookie. Chỉ lấy cookie thuộc domain liên quan để
    header gọn và không dính cookie của site khác trong cùng file.
    """
    p = path(site)
    if not p.exists() or p.stat().st_size < 20:
        return {}
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return {}
    want = tuple(d.lower() for d in domains)
    pairs: list[str] = []
    seen: set[str] = set()
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") and not ln.startswith("#HttpOnly_"):
            continue
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        f = ln.split("\t")
        if len(f) < 7:
            continue
        dom, _flag, _p, _sec, _exp, name, val = f[-7:]
        if want and not any(w in dom.lower() for w in want):
            continue
        if not name or name in seen:
            continue
        seen.add(name)
        pairs.append(f"{name}={val}")
    return {"Cookie": "; ".join(pairs)} if pairs else {}


def status_line(site: str) -> str:
    """Câu mô tả ngắn để in trong panel /cookie."""
    n = count(site)
    if not n:
        return "chưa nạp"
    return f"{n} cookie · {age_days(site):.0f} ngày"
