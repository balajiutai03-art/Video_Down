import html
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import imageio_ffmpeg
import yt_dlp
import yt_dlp.extractor as _yte_mod
import yt_dlp.extractor.xhamster as _xh_mod
from curl_cffi import requests as cffi_requests
from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.utils import download_range_func

BASE_DIR = Path(__file__).resolve().parent
BIN_DIR = BASE_DIR / "bin"
DOWNLOAD_TMP_DIR = BASE_DIR / "downloads_tmp"
COOKIES_DIR = BASE_DIR / "cookies_tmp"
COOKIES_FILE = COOKIES_DIR / "cookies.txt"
SETTINGS_FILE = BASE_DIR / "settings.json"

JOB_TTL_SECONDS = 1800  # 30 minutes
INFO_CACHE_TTL_SECONDS = 300  # 5 minutes
INFO_HARD_TIMEOUT_SECONDS = 45

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/135.0.0.0 Safari/537.36"
)

app = Flask(__name__)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


@app.context_processor
def inject_asset_version() -> dict[str, Any]:
    """Append file mtime to static assets so browsers never serve stale CSS/JS."""
    def asset_url(filename: str) -> str:
        file_path = BASE_DIR / "static" / filename
        v = int(file_path.stat().st_mtime) if file_path.exists() else 1
        return f"/static/{filename}?v={v}"

    return {"asset_url": asset_url}


JOBS: dict[str, dict[str, Any]] = {}
JOBS_LOCK = threading.Lock()

INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
INFO_CACHE_LOCK = threading.Lock()

STREAM_CACHE: dict[str, dict[str, Any]] = {}
STREAM_CACHE_LOCK = threading.Lock()

SETTINGS_LOCK = threading.Lock()


def load_settings() -> dict[str, Any]:
    """Load persisted app settings (save folder & browser cookies option)."""
    defaults = {
        "save_folder": "",
        "auto_save_folder": False,
        "browser_cookies": "",
    }
    with SETTINGS_LOCK:
        if SETTINGS_FILE.exists():
            try:
                data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    defaults.update(
                        {
                            "save_folder": str(data.get("save_folder") or "").strip(),
                            "auto_save_folder": bool(data.get("auto_save_folder", False)),
                            "browser_cookies": str(data.get("browser_cookies") or "").strip().lower(),
                        }
                    )
            except Exception:
                pass
    return defaults


def save_settings(new_data: dict[str, Any]) -> dict[str, Any]:
    """Persist validated settings to settings.json."""
    current = load_settings()
    if "save_folder" in new_data:
        current["save_folder"] = str(new_data.get("save_folder") or "").strip()
    if "auto_save_folder" in new_data:
        current["auto_save_folder"] = bool(new_data.get("auto_save_folder"))
    if "browser_cookies" in new_data:
        bc = str(new_data.get("browser_cookies") or "").strip().lower()
        current["browser_cookies"] = bc if bc in {"", "chrome", "edge", "firefox", "brave"} else ""

    with SETTINGS_LOCK:
        SETTINGS_FILE.write_text(json.dumps(current, indent=2), encoding="utf-8")
    return current


def ensure_ffmpeg_binary() -> str:
    """Locate system ffmpeg or copy bundled imageio-ffmpeg binary with OS-appropriate name."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    exe_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    target = BIN_DIR / exe_name
    if not target.exists():
        src = Path(imageio_ffmpeg.get_ffmpeg_exe())
        shutil.copy2(src, target)
        if os.name != "nt":
            target.chmod(0o755)
    bin_str = str(BIN_DIR)
    if bin_str not in os.environ.get("PATH", ""):
        os.environ["PATH"] = bin_str + os.pathsep + os.environ.get("PATH", "")
    return str(target)


FFMPEG_PATH = ensure_ffmpeg_binary()
DOWNLOAD_TMP_DIR.mkdir(parents=True, exist_ok=True)
COOKIES_DIR.mkdir(parents=True, exist_ok=True)

XHAMSTER_EXTRA_DOMAINS: set[str] = {
    "xhaccess.com",
    "xhopen.com",
    "xhwide.com",
    "xhchannel.com",
    "xhamster.live",
    "xhamster.tv",
    "xhamster.porn",
    "xhamster.xxx",
}
XHAMSTER_PATCH_LOCK = threading.Lock()


def register_xhamster_domains(extra_host: str | None = None) -> None:
    """Extend yt-dlp's XHamsterIE (lazy + real) to recognize mirror domains like xhaccess.com."""
    with XHAMSTER_PATCH_LOCK:
        if extra_host:
            clean = re.sub(r"^www\.", "", extra_host.lower().strip())
            if clean:
                XHAMSTER_EXTRA_DOMAINS.add(clean)
        escaped = "|".join(re.escape(d) for d in sorted(XHAMSTER_EXTRA_DOMAINS))
        domains_re = (
            r"(?:xhamster\.(?:com|one|desi)|xhms\.pro|xhamster\d+\.(?:com|desi|one)|"
            rf"xhday\.com|xhvid\.com|{escaped})"
        )
        valid_url = (
            rf"(?x)https?://(?:[^/?#]+\.)?{domains_re}/"
            r"(?:movies/(?P<id>[\dA-Za-z]+)/(?P<display_id>[^/]*)\.html|"
            r"videos/(?P<display_id_2>[^/]*)-(?P<id_2>[\dA-Za-z]+))"
        )
        compiled_re = (re.compile(valid_url),)
        for target_cls in (_yte_mod.XHamsterIE, _xh_mod.XHamsterIE):
            target_cls._DOMAINS = domains_re
            target_cls._VALID_URL = valid_url
            target_cls._VALID_URL_RE = compiled_re


register_xhamster_domains()


def cleanup_expired_jobs() -> None:
    """Remove temporary download directories and job records older than JOB_TTL_SECONDS."""
    now = time.time()
    expired_ids: list[str] = []
    with JOBS_LOCK:
        for job_id, job in JOBS.items():
            if now - job.get("updated_at", now) > JOB_TTL_SECONDS and job.get("status") in {
                "ready",
                "error",
                "cancelled",
            }:
                expired_ids.append(job_id)
        for job_id in expired_ids:
            JOBS.pop(job_id, None)

    for job_id in expired_ids:
        shutil.rmtree(DOWNLOAD_TMP_DIR / job_id, ignore_errors=True)

    with STREAM_CACHE_LOCK:
        stale_tokens = [
            tok for tok, meta in STREAM_CACHE.items() if now - meta.get("created_at", now) > JOB_TTL_SECONDS
        ]
        for tok in stale_tokens:
            STREAM_CACHE.pop(tok, None)

    if DOWNLOAD_TMP_DIR.exists():
        for child in DOWNLOAD_TMP_DIR.iterdir():
            if child.is_dir():
                try:
                    age = now - child.stat().st_mtime
                    if age > JOB_TTL_SECONDS * 2 and child.name not in JOBS:
                        shutil.rmtree(child, ignore_errors=True)
                except OSError:
                    pass


def normalize_url(raw_url: str) -> str:
    """Clean user input and unwrap Google redirect links when present."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Please paste a video URL.")

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        if "." in url and " " not in url:
            url = "https://" + url
        else:
            raise ValueError("Invalid URL format. Paste a valid website or video link.")

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Only valid http:// and https:// video links are supported.")

    host = parsed.netloc.lower()
    if "google." in host and parsed.path in {"/url", "/imgres"}:
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("url", "q", "imgrefurl"):
            if key in qs and qs[key]:
                candidate = qs[key][0].strip()
                if candidate.startswith(("http://", "https://")):
                    return candidate

    return url


def is_playlist_url(url: str) -> bool:
    """Detect whether a URL explicitly points to a playlist or collection."""
    parsed = urllib.parse.urlparse(url)
    path_lower = parsed.path.lower()
    qs = urllib.parse.parse_qs(parsed.query)
    if "youtube." in parsed.netloc.lower() and path_lower == "/playlist" and "list" in qs:
        return True
    if "/playlist/" in path_lower or "/playlists/" in path_lower:
        return True
    return False


def build_ydl_opts(
    extra: dict[str, Any] | None = None,
    *,
    fast_info: bool = False,
    impersonate: bool = False,
    allow_playlist: bool = False,
) -> dict[str, Any]:
    """Construct yt-dlp options with IPv4 binding, cookies, Node.js runtime, and bundled ffmpeg."""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": not allow_playlist,
        "source_address": "0.0.0.0",
        "socket_timeout": 8 if fast_info else 20,
        "retries": 0 if fast_info else 3,
        "extractor_retries": 0 if fast_info else 2,
        "fragment_retries": 3,
        "format_sort": ["res", "fps", "hdr:12", "vcodec:h264", "br", "size"],
        "ffmpeg_location": FFMPEG_PATH,
        "http_headers": {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        },
    }
    if not allow_playlist:
        opts["playlist_items"] = "1"
        opts["playlistend"] = 1
    else:
        opts["extract_flat"] = "in_playlist"
        opts["playlistend"] = 30

    if shutil.which("node"):
        opts["js_runtimes"] = {"node": {}}
    if impersonate:
        opts["impersonate"] = ImpersonateTarget.from_str("chrome")

    settings = load_settings()
    if COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0:
        opts["cookiefile"] = str(COOKIES_FILE)
    elif settings.get("browser_cookies"):
        opts["cookiesfrombrowser"] = (settings["browser_cookies"],)

    if extra:
        opts.update(extra)
    return opts


def format_duration(seconds: float | int | None) -> str:
    if not seconds or seconds <= 0:
        return "Unknown"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def parse_timestamp_seconds(val: str | float | int | None) -> float | None:
    """Parse SS, MM:SS, or HH:MM:SS into seconds."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return max(0.0, float(val))
    raw = str(val).strip()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        return max(0.0, float(raw))
    parts = raw.split(":")
    if 2 <= len(parts) <= 3 and all(re.fullmatch(r"\d+(?:\.\d+)?", p.strip()) for p in parts):
        nums = [float(p.strip()) for p in parts]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    raise ValueError(f"Invalid timestamp '{raw}'. Use SS or MM:SS or HH:MM:SS.")


def format_bytes(size: float | int | None, approx: bool = False) -> str:
    if not size or size <= 0:
        return "Size unknown"
    units = ["B", "KB", "MB", "GB"]
    val = float(size)
    for unit in units:
        if val < 1024 or unit == units[-1]:
            prefix = "~" if approx else ""
            return f"{prefix}{val:.1f} {unit}" if unit != "B" else f"{prefix}{int(val)} B"
        val /= 1024
    return "Size unknown"


def quality_badge(height: int | None) -> str:
    if not height:
        return "VIDEO"
    if height >= 2160:
        return "4K UHD"
    if height >= 1440:
        return "2K QHD"
    if height >= 1080:
        return "Full HD"
    if height >= 720:
        return "HD"
    return "SD"


def infer_dimensions(fmt: dict[str, Any]) -> tuple[int, int]:
    """Extract (height, width) from format metadata, resolution string, or format_note."""
    height = int(fmt.get("height") or 0)
    width = int(fmt.get("width") or 0)

    if not height:
        res = str(fmt.get("resolution") or "")
        m_wh = re.search(r"(\d{3,4})\s*[xX×]\s*(\d{3,4})", res)
        if m_wh:
            width = width or int(m_wh.group(1))
            height = int(m_wh.group(2))

    if not height:
        note = f"{fmt.get('format_note') or ''} {fmt.get('format_id') or ''} {fmt.get('resolution') or ''}"
        m_p = re.search(r"\b(4320|2160|1440|1080|720|540|480|360|240|144)p?\b", note, re.IGNORECASE)
        if m_p:
            height = int(m_p.group(1))
        elif re.search(r"\b4k\b|\buhd\b", note, re.IGNORECASE):
            height = 2160
        elif re.search(r"\b2k\b|\bqhd\b", note, re.IGNORECASE):
            height = 1440

    return height, width


def estimate_size_bytes(fmt: dict[str, Any], duration: float) -> tuple[int | None, bool]:
    exact = fmt.get("filesize")
    if exact and not (int(exact) < 10_000 and duration > 5):
        return int(exact), False
    approx = fmt.get("filesize_approx")
    if approx and not (int(approx) < 10_000 and duration > 5):
        return int(approx), True
    tbr = fmt.get("tbr") or ((fmt.get("vbr") or 0) + (fmt.get("abr") or 0))
    if tbr and duration > 0:
        return int((float(tbr) * 1000 / 8) * duration), True
    return None, True


def _probe_http_content_length(url: str, headers: dict[str, str] | None = None) -> int | None:
    """Query Content-Length via HEAD, falling back to a 1-byte Range GET."""
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update({k: str(v) for k, v in headers.items() if k.lower() != "accept-encoding"})

    try:
        resp = cffi_requests.head(
            url,
            impersonate="chrome",
            headers=req_headers,
            timeout=2.2,
            allow_redirects=True,
        )
        cl = resp.headers.get("Content-Length") or resp.headers.get("content-length")
        if resp.status_code < 400 and cl and str(cl).isdigit() and int(cl) > 0:
            return int(cl)
    except Exception:
        pass

    try:
        range_headers = dict(req_headers)
        range_headers["Range"] = "bytes=0-0"
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            headers=range_headers,
            timeout=2.2,
            allow_redirects=True,
        )
        cr = resp.headers.get("Content-Range") or resp.headers.get("content-range") or ""
        m = re.search(r"/(\d+)\s*$", cr)
        if m:
            total = int(m.group(1))
            if total > 0:
                return total
        cl = resp.headers.get("Content-Length") or resp.headers.get("content-length")
        if resp.status_code == 200 and cl and str(cl).isdigit() and int(cl) > 1:
            return int(cl)
    except Exception:
        pass
    return None


def _probe_m3u8_size(url: str, duration: float, headers: dict[str, str] | None = None) -> int | None:
    """Estimate HLS size from BANDWIDTH tags or first media segment length."""
    if duration <= 0:
        return None
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update({k: str(v) for k, v in headers.items()})
    try:
        resp = cffi_requests.get(url, impersonate="chrome", headers=req_headers, timeout=2.2)
        if resp.status_code >= 400:
            return None
        text = resp.text[:24_000]

        bw_matches = [int(x) for x in re.findall(r"BANDWIDTH=(\d+)", text)]
        if bw_matches:
            return int((max(bw_matches) / 8.0) * duration)

        seg_match = re.search(r"#EXTINF:([\d.]+),[^\n]*\n([^\n#]+)", text)
        if seg_match:
            seg_dur = float(seg_match.group(1))
            seg_rel = seg_match.group(2).strip()
            if seg_dur > 0 and seg_rel:
                seg_url = urllib.parse.urljoin(str(resp.url), seg_rel)
                seg_bytes = _probe_http_content_length(seg_url, headers=headers)
                if seg_bytes:
                    return int((seg_bytes / seg_dur) * duration)
    except Exception:
        pass
    return None


def _heuristic_size_bytes(height: int, fps: int, duration: float) -> int | None:
    """Last-resort resolution bitrate estimate when CDN omits Content-Length and tbr."""
    if duration <= 0 or height <= 0:
        return None
    bitrate_kbps_map = [
        (2160, 14000),
        (1440, 8000),
        (1080, 4200),
        (720, 2200),
        (480, 1100),
        (360, 650),
        (240, 380),
        (144, 200),
    ]
    kbps = 500
    for min_h, br in bitrate_kbps_map:
        if height >= min_h:
            kbps = br
            break
    if fps >= 50:
        kbps = int(kbps * 1.35)
    return int((kbps * 1000 / 8.0) * duration)


def enrich_missing_sizes(
    entries: list[dict[str, Any]],
    raw_formats_by_id: dict[str, dict[str, Any]],
    duration: float,
    best_audio_size: int,
) -> None:
    """Probe exact/approx file sizes in parallel for formats missing size metadata."""
    targets = [e for e in entries if not e.get("filesize")]
    if not targets:
        return

    def _resolve_one(entry: dict[str, Any]) -> tuple[dict[str, Any], int | None, bool]:
        fmt = raw_formats_by_id.get(entry["id"]) or {}
        stream_url = fmt.get("url") or ""
        protocol = (fmt.get("protocol") or "").lower()
        headers = fmt.get("http_headers") if isinstance(fmt.get("http_headers"), dict) else None

        if stream_url.startswith(("http://", "https://")):
            if "m3u8" in protocol or ".m3u8" in stream_url.lower():
                sz = _probe_m3u8_size(stream_url, duration, headers=headers)
                if sz:
                    return entry, sz, True
            elif "mpd" not in protocol and ".mpd" not in stream_url.lower():
                sz = _probe_http_content_length(stream_url, headers=headers)
                if sz:
                    return entry, sz, False

        est = _heuristic_size_bytes(entry.get("height", 0), entry.get("fps", 0), duration)
        if est:
            return entry, est, True
        return entry, None, True

    pool = ThreadPoolExecutor(max_workers=min(6, len(targets)))
    futures = [pool.submit(_resolve_one, item) for item in targets]
    try:
        for fut in as_completed(futures, timeout=2.8):
            try:
                entry, sz, approx = fut.result()
                if sz:
                    total = sz + (best_audio_size if entry.get("needs_merge") and best_audio_size else 0)
                    entry["filesize"] = total
                    entry["filesize_str"] = format_bytes(total, approx=approx or entry.get("needs_merge", False))
            except Exception:
                pass
    except Exception:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    for entry in targets:
        if not entry.get("filesize"):
            est = _heuristic_size_bytes(entry.get("height", 0), entry.get("fps", 0), duration)
            if est:
                total = est + (best_audio_size if entry.get("needs_merge") and best_audio_size else 0)
                entry["filesize"] = total
                entry["filesize_str"] = format_bytes(total, approx=True)


def sanitize_filename(name: str, max_len: int = 120) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "video").strip(" .")
    return (cleaned[:max_len] or "video").strip(" .")


def extract_html_video_fallback(url: str) -> tuple[str, list[str]]:
    """Scan a webpage's HTML with Chrome impersonation for direct video/HLS URLs."""
    page_title = ""
    raw = ""
    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            timeout=8,
            allow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        content_type = resp.headers.get("Content-Type", "").lower()
        if any(
            media in content_type
            for media in ("video/", "application/vnd.apple.mpegurl", "application/x-mpegurl")
        ):
            return "", [str(resp.url)]
        if "text/html" in content_type or "xhtml" in content_type or not content_type:
            raw = resp.text[:750_000]
    except Exception:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
        )
        with urllib.request.urlopen(req, timeout=7) as resp:
            content_type = resp.headers.get("Content-Type", "").lower()
            if any(
                media in content_type
                for media in ("video/", "application/vnd.apple.mpegurl", "application/x-mpegurl")
            ):
                return "", [resp.geturl()]
            if "text/html" not in content_type and "xhtml" not in content_type:
                return "", []
            raw = resp.read(750_000).decode("utf-8", errors="ignore")

    title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.IGNORECASE | re.DOTALL)
    if title_match:
        page_title = html.unescape(re.sub(r"\s+", " ", title_match.group(1))).strip()

    candidates: list[str] = []
    patterns = [
        r'<meta[^>]+property=["\']og:video(?::secure_url|:url)?["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:video(?::secure_url|:url)?["\']',
        r'<video[^>]+src=["\']([^"\']+)["\']',
        r'<source[^>]+src=["\']([^"\']+)["\']',
        r'(https?:\\?/\\?/[^\s"\'<>\\]+\.(?:mp4|webm|m3u8)(?:\?[^\s"\'<>\\]*)?)',
    ]
    for pat in patterns:
        for match in re.findall(pat, raw, flags=re.IGNORECASE):
            cleaned = match.replace("\\/", "/")
            resolved = urllib.parse.urljoin(url, html.unescape(cleaned))
            if resolved.startswith(("http://", "https://")) and resolved not in candidates:
                candidates.append(resolved)
    candidates.sort(key=lambda u: (0 if ".m3u8" in u.lower() else 1))
    return page_title, candidates[:6]


def _page_has_xhamster_initials(url: str) -> bool:
    """Check whether an unknown domain serves XHamster's window.initials player payload."""
    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            timeout=7,
            allow_redirects=True,
            headers={"Accept-Language": "en-US,en;q=0.9"},
        )
        snippet = resp.text[:450_000]
        return "window.initials" in snippet and "videoModel" in snippet and "xplayerSettings" in snippet
    except Exception:
        return False


def _extract_subtitles_list(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect manual and auto subtitles sorted with common languages first."""
    priority_langs = ["en", "en-us", "en-gb", "hi", "es", "fr", "de", "pt", "ja", "ko", "ar", "ru"]
    subs: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()

    for is_auto, source_key in ((False, "subtitles"), (True, "automatic_captions")):
        tracks_map = info.get(source_key) or {}
        if not isinstance(tracks_map, dict):
            continue
        for lang, track_list in tracks_map.items():
            if not isinstance(track_list, list) or (lang, is_auto) in seen:
                continue
            # Prefer direct vtt/srt tracks (skip .m3u8 playlists when direct track exists)
            direct_tracks = [
                t for t in track_list
                if t.get("ext") in {"vtt", "srt"} and t.get("url") and ".m3u8" not in t["url"].lower()
            ]
            picked = direct_tracks[0] if direct_tracks else next(
                (t for t in track_list if t.get("ext") in {"vtt", "srt"} and t.get("url")),
                None,
            )
            if not picked:
                continue
            seen.add((lang, is_auto))
            subs.append(
                {
                    "lang": lang,
                    "name": picked.get("name") or lang.upper(),
                    "ext": picked.get("ext") or "vtt",
                    "url": picked["url"],
                    "is_auto": is_auto,
                }
            )

    def _sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
        lang_l = item["lang"].lower()
        prio = priority_langs.index(lang_l) if lang_l in priority_langs else len(priority_langs)
        return (1 if item["is_auto"] else 0, prio, lang_l)

    subs.sort(key=_sort_key)
    return subs[:24]


def build_playlist_catalog(info: dict[str, Any], source_url: str) -> dict[str, Any]:
    """Build structured playlist metadata from yt-dlp flat playlist extraction."""
    raw_entries = [e for e in (info.get("entries") or []) if e]
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_entries[:30], start=1):
        entry_url = entry.get("url") or entry.get("webpage_url") or ""
        if entry_url and not entry_url.startswith(("http://", "https://")) and entry.get("id"):
            if "youtube" in (info.get("extractor_key") or "").lower():
                entry_url = f"https://www.youtube.com/watch?v={entry['id']}"
        if not entry_url:
            continue
        thumbs = entry.get("thumbnails") or []
        thumb = entry.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")
        items.append(
            {
                "index": idx,
                "id": str(entry.get("id") or idx),
                "title": entry.get("title") or f"Video {idx}",
                "url": entry_url,
                "duration": float(entry.get("duration") or 0),
                "duration_str": format_duration(entry.get("duration")),
                "thumbnail": thumb or "",
                "uploader": entry.get("uploader") or entry.get("channel") or "",
            }
        )

    webpage_url = info.get("webpage_url") or source_url
    domain = urllib.parse.urlparse(webpage_url).netloc.replace("www.", "") if webpage_url else ""
    return {
        "type": "playlist",
        "title": info.get("title") or "Playlist",
        "uploader": info.get("uploader") or info.get("channel") or domain or "Playlist",
        "extractor": info.get("extractor_key") or info.get("extractor") or "Playlist",
        "domain": domain,
        "webpage_url": webpage_url,
        "source_url": source_url,
        "count": len(items),
        "entries": items,
    }


def build_format_catalog(info: dict[str, Any]) -> dict[str, Any]:
    """Transform raw yt-dlp metadata into grouped, deduplicated downloadable qualities."""
    duration = float(info.get("duration") or 0)
    raw_formats = info.get("formats") or []

    if not raw_formats and info.get("url"):
        raw_formats = [
            {
                "format_id": info.get("format_id") or "best",
                "url": info.get("url"),
                "ext": info.get("ext") or "mp4",
                "height": info.get("height"),
                "width": info.get("width"),
                "fps": info.get("fps"),
                "vcodec": info.get("vcodec") or "unknown",
                "acodec": info.get("acodec") or "unknown",
                "filesize": info.get("filesize"),
                "filesize_approx": info.get("filesize_approx"),
                "tbr": info.get("tbr"),
            }
        ]

    audio_only_streams: list[dict[str, Any]] = []
    video_candidates: list[dict[str, Any]] = []

    for fmt in raw_formats:
        ext = (fmt.get("ext") or "").lower()
        vcodec = fmt.get("vcodec")
        acodec = fmt.get("acodec")
        note = (fmt.get("format_note") or "").lower()
        resolution = (fmt.get("resolution") or "").lower()

        if ext in {"mhtml", "jpg", "jpeg", "png", "webp", "vtt", "srt", "ttml"}:
            continue
        if "storyboard" in note:
            continue
        if vcodec == "none" and acodec == "none":
            continue
        if (
            vcodec in (None, "none")
            and acodec in (None, "none")
            and not fmt.get("height")
            and ext not in {"mp4", "webm", "mkv", "mov", "m4v", "flv", "ogg", "m3u8"}
        ):
            continue

        if (vcodec in (None, "none") and acodec not in (None, "none")) or resolution == "audio only":
            audio_only_streams.append(fmt)
            continue

        video_candidates.append(fmt)

    best_audio_stream = max(
        audio_only_streams,
        key=lambda f: (1 if f.get("ext") == "m4a" else 0, float(f.get("abr") or f.get("tbr") or 0)),
        default=None,
    )
    best_audio_size = 0
    if best_audio_stream:
        sz, _ = estimate_size_bytes(best_audio_stream, duration)
        best_audio_size = sz or 0

    has_separate_audio = best_audio_stream is not None
    grouped_videos: dict[tuple[Any, ...], dict[str, Any]] = {}

    for fmt in video_candidates:
        fid = str(fmt.get("format_id") or "")
        if not fid:
            continue

        height, width = infer_dimensions(fmt)
        fps = fmt.get("fps")
        ext = (fmt.get("ext") or "mp4").lower()
        vcodec = fmt.get("vcodec") or ""
        acodec = fmt.get("acodec")
        protocol = (fmt.get("protocol") or "").lower()

        is_video_only = acodec == "none"
        if is_video_only and has_separate_audio:
            target_ext = "mp4" if ext in {"mp4", "m4v", "mov", "ts"} else ("webm" if ext == "webm" else "mp4")
            if target_ext == "mp4":
                format_spec = f"{fid}+bestaudio[ext=m4a]/bestaudio/{fid}"
            else:
                format_spec = f"{fid}+bestaudio/{fid}"
            needs_merge = True
        else:
            format_spec = fid
            needs_merge = False
            target_ext = ext if ext in {"mp4", "webm", "mkv", "mov"} else "mp4"

        sz, approx = estimate_size_bytes(fmt, duration)
        if sz and needs_merge and best_audio_size:
            sz += best_audio_size
            approx = True

        fps_num = int(round(fps)) if fps else 0
        fps_bucket = 60 if fps_num >= 50 else 30
        vcodec_lower = vcodec.lower()
        is_h264 = "avc" in vcodec_lower or "h264" in vcodec_lower
        is_vp9 = "vp9" in vcodec_lower or "vp09" in vcodec_lower
        is_mp4_friendly = (ext == "mp4") or is_h264
        is_direct_https = protocol in {"https", "http"}

        key = (
            height if height else f"id:{fid}",
            fps_bucket if height else 0,
            "mp4" if is_mp4_friendly else ext,
        )

        score = (
            1 if is_h264 else 0,
            1 if is_direct_https else 0,
            1 if not is_video_only else 0,
            1 if is_vp9 else 0,
            1 if is_mp4_friendly else 0,
            float(fmt.get("tbr") or 0),
            sz or 0,
        )

        res_label = f"{height}p" if height else (fmt.get("format_note") or fmt.get("resolution") or "Original")
        if height and fps_num >= 50:
            res_label = f"{height}p{fps_num}"

        stream_url = fmt.get("url") or ""
        is_direct_stream = (
            not needs_merge
            and stream_url.startswith(("http://", "https://"))
            and protocol in {"http", "https"}
            and ".m3u8" not in stream_url.lower()
            and ".mpd" not in stream_url.lower()
        )
        stream_token = ""
        if stream_url.startswith(("http://", "https://")):
            stream_token = uuid.uuid4().hex[:14]
            with STREAM_CACHE_LOCK:
                STREAM_CACHE[stream_token] = {
                    "url": stream_url,
                    "protocol": protocol,
                    "http_headers": fmt.get("http_headers") if isinstance(fmt.get("http_headers"), dict) else {},
                    "ext": target_ext,
                    "title": info.get("title") or "video",
                    "needs_merge": needs_merge,
                    "created_at": time.time(),
                }

        entry = {
            "id": fid,
            "format_spec": format_spec,
            "stream_token": stream_token,
            "instant_stream": is_direct_stream,
            "previewable": is_direct_stream and target_ext in {"mp4", "webm", "mov"},
            "label": res_label,
            "badge": quality_badge(height),
            "height": height,
            "width": width,
            "fps": fps_num,
            "ext": target_ext.upper(),
            "raw_ext": target_ext,
            "vcodec": vcodec if vcodec and vcodec != "none" else "auto",
            "has_audio": True if (not is_video_only or has_separate_audio or "m3u8" in protocol) else False,
            "needs_merge": needs_merge,
            "filesize": sz or 0,
            "filesize_str": format_bytes(sz, approx=approx),
            "tbr": round(float(fmt.get("tbr") or 0), 1),
            "_score": score,
        }

        existing = grouped_videos.get(key)
        if existing is None or entry["_score"] > existing["_score"]:
            grouped_videos[key] = entry

    video_list = sorted(
        grouped_videos.values(),
        key=lambda item: (item["height"], item["fps"], 1 if item["ext"] == "MP4" else 0, item["tbr"]),
        reverse=True,
    )
    for item in video_list:
        item.pop("_score", None)

    has_known_heights = any(item["height"] > 0 for item in video_list)
    filtered_videos: list[dict[str, Any]] = []
    per_height_counts: dict[int, int] = {}
    for item in video_list:
        h = item["height"]
        if h == 0 and has_known_heights:
            continue
        if h > 0:
            cnt = per_height_counts.get(h, 0)
            if cnt >= 2:
                continue
            per_height_counts[h] = cnt + 1
        filtered_videos.append(item)

    raw_formats_by_id = {str(f.get("format_id")): f for f in video_candidates if f.get("format_id")}
    enrich_missing_sizes(filtered_videos, raw_formats_by_id, duration, best_audio_size)

    top_video = filtered_videos[0] if filtered_videos else None
    preview_candidate = next((v for v in filtered_videos if v.get("previewable")), None)
    best_preset = {
        "id": "auto_best",
        "format_spec": top_video["format_spec"] if top_video else "bv*+ba[ext=m4a]/bv*+ba/b",
        "stream_token": top_video.get("stream_token", "") if top_video else "",
        "instant_stream": top_video.get("instant_stream", False) if top_video else False,
        "label": f"Best ({top_video['label']})" if top_video and top_video.get("height") else "Best Available",
        "badge": "AUTO BEST",
        "height": top_video["height"] if top_video else 0,
        "width": top_video["width"] if top_video else 0,
        "fps": top_video["fps"] if top_video else 0,
        "ext": top_video["ext"] if top_video else "MP4",
        "raw_ext": top_video["raw_ext"] if top_video else "mp4",
        "vcodec": top_video["vcodec"] if top_video else "best",
        "has_audio": True,
        "needs_merge": top_video["needs_merge"] if top_video else True,
        "filesize": top_video["filesize"] if top_video else 0,
        "filesize_str": top_video["filesize_str"] if top_video else "Auto",
        "tbr": top_video["tbr"] if top_video else 0,
    }

    audio_list: list[dict[str, Any]] = [
        {
            "id": "mp3_best",
            "format_spec": "ba/b",
            "label": "MP3 Audio (Convert)",
            "badge": "MP3",
            "ext": "MP3",
            "raw_ext": "mp3",
            "abr": 320,
            "filesize_str": format_bytes(best_audio_size, approx=True) if best_audio_size else "Converted",
            "convert_mp3": True,
        },
        {
            "id": "m4a_best",
            "format_spec": "ba[ext=m4a]/ba/b",
            "label": "M4A / AAC Audio (Original)",
            "badge": "M4A",
            "ext": "M4A",
            "raw_ext": "m4a",
            "abr": int(round(best_audio_stream.get("abr") or 128)) if best_audio_stream else 128,
            "filesize_str": format_bytes(best_audio_size, approx=True) if best_audio_size else "Original",
            "convert_mp3": False,
        },
    ]

    seen_audio_keys: set[tuple[str, int]] = set()
    for fmt in sorted(audio_only_streams, key=lambda f: float(f.get("abr") or f.get("tbr") or 0), reverse=True):
        ext = (fmt.get("ext") or "m4a").lower()
        abr = int(round(float(fmt.get("abr") or fmt.get("tbr") or 0)))
        if (ext, abr) in seen_audio_keys or len(audio_list) >= 5:
            continue
        seen_audio_keys.add((ext, abr))
        sz, approx = estimate_size_bytes(fmt, duration)
        audio_list.append(
            {
                "id": str(fmt.get("format_id")),
                "format_spec": str(fmt.get("format_id")),
                "label": f"{ext.upper()} Stream ({abr} kbps)" if abr else f"{ext.upper()} Audio",
                "badge": ext.upper(),
                "ext": ext.upper(),
                "raw_ext": ext,
                "abr": abr,
                "filesize_str": format_bytes(sz, approx=approx),
                "convert_mp3": False,
            }
        )

    webpage_url = info.get("webpage_url") or info.get("original_url") or ""
    domain = urllib.parse.urlparse(webpage_url).netloc.replace("www.", "") if webpage_url else ""

    return {
        "type": "video",
        "title": info.get("title") or "Untitled Video",
        "thumbnail": info.get("thumbnail") or "",
        "duration": duration,
        "duration_str": format_duration(duration),
        "uploader": info.get("uploader") or info.get("channel") or domain or "Web Video",
        "extractor": info.get("extractor_key") or info.get("extractor") or "Generic",
        "domain": domain,
        "webpage_url": webpage_url,
        "preview_token": preview_candidate.get("stream_token", "") if preview_candidate else "",
        "best_preset": best_preset,
        "video_formats": filtered_videos,
        "audio_formats": audio_list,
        "subtitles": _extract_subtitles_list(info),
    }


def is_youtube_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(d in host for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def extract_catalog_sync(url: str, *, include_playlist: bool = False) -> tuple[dict[str, Any], bool]:
    """Run yt-dlp info extraction with Chrome TLS impersonation, playlist, and HTML fallback."""
    started = time.time()
    prefer_impersonate = not is_youtube_url(url)
    allow_pl = include_playlist or is_playlist_url(url)

    def _run_ydl(target_url: str, impersonate: bool, allow_playlist_flag: bool = False) -> dict[str, Any]:
        opts = build_ydl_opts(
            {"skip_download": True},
            fast_info=True,
            impersonate=impersonate,
            allow_playlist=allow_playlist_flag,
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target_url, download=False)
            if not info:
                raise ValueError("No downloadable video found at this URL.")
            if allow_playlist_flag and info.get("entries") and len(list(info.get("entries") or [])) > 1:
                return build_playlist_catalog(info, target_url)
            if "entries" in info and info["entries"]:
                info = next((e for e in info["entries"] if e), None)
            if not info:
                raise ValueError("No downloadable video found at this URL.")
            catalog = build_format_catalog(info)
            catalog["source_url"] = target_url
            return catalog

    try:
        catalog = _run_ydl(url, impersonate=prefer_impersonate, allow_playlist_flag=allow_pl)
        if (
            catalog.get("type") == "video"
            and catalog.get("extractor") in {"Generic", "HTML5MediaEmbed"}
            and len(catalog.get("video_formats") or []) <= 1
            and (catalog.get("best_preset") or {}).get("height", 0) == 0
            and time.time() - started < 22
        ):
            host = urllib.parse.urlparse(url).netloc
            if _page_has_xhamster_initials(url):
                register_xhamster_domains(host)
                try:
                    return _run_ydl(url, impersonate=True), True
                except Exception:
                    pass
            try:
                _, candidates = extract_html_video_fallback(url)
                for candidate in candidates[:2]:
                    if ".m3u8" in candidate.lower() and time.time() - started < 28:
                        try:
                            hls_cat = _run_ydl(candidate, impersonate=True)
                            if len(hls_cat.get("video_formats") or []) > len(catalog.get("video_formats") or []):
                                hls_cat["title"] = catalog.get("title") or hls_cat["title"]
                                hls_cat["thumbnail"] = catalog.get("thumbnail") or hls_cat["thumbnail"]
                                return hls_cat, True
                        except Exception:
                            continue
            except Exception:
                pass
        return catalog, prefer_impersonate
    except Exception as primary_err:
        if time.time() - started < 22:
            try:
                alt_imp = not prefer_impersonate
                return _run_ydl(url, impersonate=alt_imp, allow_playlist_flag=allow_pl), alt_imp
            except Exception:
                pass

        if time.time() - started < 30:
            try:
                page_title, candidates = extract_html_video_fallback(url)
                for candidate in candidates[:2]:
                    if time.time() - started >= 38:
                        break
                    try:
                        return _run_ydl(candidate, impersonate=True), True
                    except Exception:
                        continue

                if candidates:
                    direct_url = candidates[0]
                    ext = "webm" if ".webm" in direct_url.lower() else "mp4"
                    synth_info = {
                        "title": page_title or "Web Video",
                        "webpage_url": url,
                        "url": direct_url,
                        "ext": ext,
                        "extractor": "DirectHTML",
                        "formats": [
                            {
                                "format_id": "direct",
                                "url": direct_url,
                                "ext": ext,
                                "vcodec": "unknown",
                                "acodec": "unknown",
                                "format_note": "Direct Stream",
                            }
                        ],
                    }
                    catalog = build_format_catalog(synth_info)
                    catalog["source_url"] = direct_url
                    return catalog, True
            except Exception:
                pass

        raise primary_err


def _maybe_save_to_custom_folder(filepath: Path) -> str:
    """Copy finished download into user's configured local folder if enabled."""
    settings = load_settings()
    if not settings.get("auto_save_folder") or not settings.get("save_folder"):
        return ""
    dest_dir = Path(settings["save_folder"])
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filepath.name
    if dest_path.exists():
        stem, suffix = filepath.stem, filepath.suffix
        dest_path = dest_dir / f"{stem}_{int(time.time())}{suffix}"
    shutil.copy2(filepath, dest_path)
    return str(dest_path)


def _apply_ffmpeg_transforms(
    input_file: Path,
    job_dir: Path,
    *,
    trim_start: float | None = None,
    trim_end: float | None = None,
    mute_audio: bool = False,
    export_gif: bool = False,
    needs_local_trim: bool = False,
) -> Path:
    """Apply post-download FFmpeg trim, mute, or GIF conversion cleanly."""
    current = input_file

    if needs_local_trim and (trim_start is not None or trim_end is not None):
        trimmed = job_dir / f"{input_file.stem}_trim{input_file.suffix}"
        cmd = [FFMPEG_PATH, "-y"]
        if trim_start is not None:
            cmd.extend(["-ss", str(trim_start)])
        if trim_end is not None:
            cmd.extend(["-to", str(trim_end)])
        is_audio_only = input_file.suffix.lower() in {".mp3", ".m4a", ".opus", ".ogg", ".wav"}
        if is_audio_only:
            cmd.extend(["-i", str(current), "-c:a", "copy", str(trimmed)])
        else:
            cmd.extend(["-i", str(current), "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(trimmed)])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not trimmed.exists() or trimmed.stat().st_size == 0:
            raise RuntimeError(f"Trim failed: {res.stderr[-300:]}")
        current = trimmed

    if export_gif:
        gif_file = job_dir / f"{input_file.stem}.gif"
        cmd = [
            FFMPEG_PATH,
            "-y",
            "-i",
            str(current),
            "-vf",
            "fps=14,scale=640:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop",
            "0",
            str(gif_file),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if res.returncode != 0 or not gif_file.exists():
            raise RuntimeError(f"GIF conversion failed: {res.stderr[-300:]}")
        return gif_file

    if mute_audio:
        muted = job_dir / f"{input_file.stem}_muted{current.suffix}"
        cmd = [FFMPEG_PATH, "-y", "-i", str(current), "-c:v", "copy", "-an", str(muted)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not muted.exists():
            raise RuntimeError(f"Audio removal failed: {res.stderr[-300:]}")
        return muted

    return current


def run_download_job(
    job_id: str,
    url: str,
    format_spec: str,
    mode: str,
    raw_ext: str,
    title: str,
    convert_mp3: bool,
    use_impersonate: bool = False,
    stream_token: str = "",
    trim_start: float | None = None,
    trim_end: float | None = None,
    mute_audio: bool = False,
    export_gif: bool = False,
    audio_bitrate: str = "320",
) -> None:
    """Background worker that runs yt-dlp + optional trim/mute/GIF transforms."""
    job_dir = DOWNLOAD_TMP_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    safe_title = sanitize_filename(title)

    direct_stream_meta = None
    if stream_token:
        with STREAM_CACHE_LOCK:
            direct_stream_meta = STREAM_CACHE.get(stream_token)

    with JOBS_LOCK:
        cancel_event: threading.Event = JOBS[job_id]["cancel_event"]

    def update_job(**fields: Any) -> None:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(fields)
                JOBS[job_id]["updated_at"] = time.time()

    def progress_hook(d: dict[str, Any]) -> None:
        if cancel_event.is_set():
            raise yt_dlp.utils.DownloadError("Cancelled by user")
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            frag_idx = d.get("fragment_index") or 0
            frag_cnt = d.get("fragment_count") or 0
            if total > 0:
                pct = round((downloaded / total) * 100, 1)
            elif frag_cnt > 0:
                pct = round((frag_idx / frag_cnt) * 100, 1)
            else:
                pct = 5.0
            speed = d.get("speed")
            eta = d.get("eta")
            stage_text = f"Downloading (part {frag_idx}/{frag_cnt})..." if frag_cnt > 0 else "Downloading..."
            update_job(
                status="downloading",
                stage=stage_text,
                percent=max(1.0, min(pct, 99.2)),
                downloaded_str=format_bytes(downloaded),
                total_str=format_bytes(total) if total else "Streaming",
                speed_str=f"{format_bytes(speed)}/s" if speed else "",
                eta_str=f"{int(eta)}s" if eta is not None else "",
            )
        elif status == "finished":
            update_job(
                status="processing",
                stage="Processing with FFmpeg...",
                percent=99.4,
                speed_str="",
                eta_str="",
            )

    def postprocessor_hook(d: dict[str, Any]) -> None:
        if d.get("status") == "started":
            update_job(
                status="processing",
                stage="Merging / finalizing with FFmpeg...",
                percent=99.6,
            )

    has_trim = trim_start is not None or trim_end is not None
    extra_opts: dict[str, Any] = {
        "outtmpl": str(job_dir / f"{safe_title}.%(ext)s"),
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
        "format": format_spec or "bv*+ba/b",
        "concurrent_fragment_downloads": 3,
    }

    if has_trim:
        s_val = trim_start if trim_start is not None else 0.0
        e_val = trim_end if trim_end is not None else float("inf")
        if e_val <= s_val:
            update_job(status="error", stage="Invalid trim range", error="End time must be greater than start time.")
            return

    if mode == "audio" and convert_mp3:
        br = audio_bitrate if audio_bitrate in {"128", "192", "320"} else "320"
        extra_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": br,
            }
        ]
    elif mode == "video":
        if "+" in (format_spec or ""):
            extra_opts["merge_output_format"] = raw_ext if raw_ext in {"mp4", "mkv", "webm"} else "mp4"
        if raw_ext == "mp4" and not export_gif:
            extra_opts["postprocessors"] = [
                {
                    "key": "FFmpegVideoRemuxer",
                    "preferedformat": "mp4",
                }
            ]

    try:
        update_job(status="downloading", stage="Starting download...", percent=3.0)

        used_direct = False
        if (
            direct_stream_meta
            and mode == "video"
            and not direct_stream_meta.get("needs_merge")
            and direct_stream_meta.get("url")
            and not has_trim
        ):
            try:
                direct_opts = dict(extra_opts)
                direct_opts["format"] = "best"
                if direct_stream_meta.get("http_headers"):
                    direct_opts["http_headers"] = direct_stream_meta["http_headers"]
                with yt_dlp.YoutubeDL(build_ydl_opts(direct_opts, impersonate=use_impersonate)) as ydl:
                    ydl.download([direct_stream_meta["url"]])
                used_direct = True
            except Exception as direct_exc:
                if cancel_event.is_set() or "Cancelled by user" in str(direct_exc):
                    raise
                used_direct = False

        if not used_direct:
            with yt_dlp.YoutubeDL(build_ydl_opts(extra_opts, impersonate=use_impersonate)) as ydl:
                ydl.download([url])

        if cancel_event.is_set():
            raise RuntimeError("Cancelled by user")

        files = [
            p
            for p in job_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not files:
            raise RuntimeError("Download finished but no output file was produced.")

        output_file = max(files, key=lambda p: p.stat().st_size)
        if has_trim or export_gif or mute_audio:
            update_job(
                status="processing",
                stage="Converting to GIF..." if export_gif else ("Trimming clip..." if has_trim else "Removing audio track..."),
                percent=99.7,
            )
            output_file = _apply_ffmpeg_transforms(
                output_file,
                job_dir,
                trim_start=trim_start,
                trim_end=trim_end,
                mute_audio=mute_audio,
                export_gif=export_gif,
                needs_local_trim=has_trim,
            )

        saved_local_path = _maybe_save_to_custom_folder(output_file)
        update_job(
            status="ready",
            stage="Saved to folder & ready!" if saved_local_path else "Ready to save!",
            percent=100.0,
            filepath=str(output_file),
            filename=output_file.name,
            filesize_str=format_bytes(output_file.stat().st_size),
            saved_path=saved_local_path,
        )
    except Exception as exc:
        if cancel_event.is_set() or "Cancelled by user" in str(exc):
            update_job(status="cancelled", stage="Cancelled", error="Download cancelled.")
        else:
            update_job(
                status="error",
                stage="Download failed",
                error=re.sub(r"\x1b\[[0-9;]*m", "", str(exc)),
            )


def run_playlist_zip_job(
    job_id: str,
    playlist_title: str,
    items: list[dict[str, Any]],
    quality_mode: str,
) -> None:
    """Download selected playlist videos and bundle them into a ZIP archive."""
    job_dir = DOWNLOAD_TMP_DIR / job_id
    items_dir = job_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    safe_pl_title = sanitize_filename(playlist_title, max_len=60)

    with JOBS_LOCK:
        cancel_event: threading.Event = JOBS[job_id]["cancel_event"]

    def update_job(**fields: Any) -> None:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id].update(fields)
                JOBS[job_id]["updated_at"] = time.time()

    total_items = len(items)
    downloaded_files: list[Path] = []
    try:
        for idx, item in enumerate(items, start=1):
            if cancel_event.is_set():
                raise RuntimeError("Cancelled by user")
            item_url = item.get("url") or ""
            item_title = sanitize_filename(item.get("title") or f"video_{idx}", max_len=80)
            update_job(
                status="downloading",
                stage=f"Playlist item {idx}/{total_items}: {item_title[:32]}...",
                percent=round(((idx - 1) / total_items) * 95.0, 1),
            )

            sub_dir = items_dir / f"{idx:02d}"
            sub_dir.mkdir(parents=True, exist_ok=True)
            extra_opts: dict[str, Any] = {
                "outtmpl": str(sub_dir / f"{idx:02d} - {item_title}.%(ext)s"),
                "concurrent_fragment_downloads": 3,
            }
            if quality_mode == "mp3":
                extra_opts["format"] = "ba/b"
                extra_opts["postprocessors"] = [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}
                ]
            elif quality_mode == "720p":
                extra_opts["format"] = "bv*[height<=720]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b"
                extra_opts["merge_output_format"] = "mp4"
            elif quality_mode == "480p":
                extra_opts["format"] = "bv*[height<=480]+ba[ext=m4a]/bv*[height<=480]+ba/b[height<=480]/b"
                extra_opts["merge_output_format"] = "mp4"
            else:
                extra_opts["format"] = "bv*+ba[ext=m4a]/bv*+ba/b"
                extra_opts["merge_output_format"] = "mp4"

            with yt_dlp.YoutubeDL(build_ydl_opts(extra_opts, impersonate=not is_youtube_url(item_url))) as ydl:
                ydl.download([item_url])

            found = [p for p in sub_dir.iterdir() if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
            if found:
                downloaded_files.append(max(found, key=lambda p: p.stat().st_size))

        if not downloaded_files:
            raise RuntimeError("None of the selected playlist videos could be downloaded.")

        update_job(status="processing", stage="Creating ZIP archive...", percent=97.0)
        zip_path = job_dir / f"{safe_pl_title}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for fpath in downloaded_files:
                zf.write(fpath, arcname=fpath.name)

        saved_local_path = _maybe_save_to_custom_folder(zip_path)
        update_job(
            status="ready",
            stage="ZIP archive ready!",
            percent=100.0,
            filepath=str(zip_path),
            filename=zip_path.name,
            filesize_str=format_bytes(zip_path.stat().st_size),
            saved_path=saved_local_path,
        )
    except Exception as exc:
        if cancel_event.is_set() or "Cancelled by user" in str(exc):
            update_job(status="cancelled", stage="Cancelled", error="Playlist download cancelled.")
        else:
            update_job(status="error", stage="Playlist failed", error=re.sub(r"\x1b\[[0-9;]*m", "", str(exc)))


def vtt_to_srt(vtt_text: str) -> str:
    """Convert WebVTT caption text into standard .srt format."""
    lines = vtt_text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    idx = 1
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if "-->" in line:
            ts = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d{3})", r"\1,\2", line)
            ts = re.sub(r"^(\d{2}:\d{2})\.(\d{3})", r"00:\1,\2", ts)
            ts = re.sub(r"-->\s*(\d{2}:\d{2})\.(\d{3})", r"--> 00:\1,\2", ts)
            ts = ts.split(" align:")[0].split(" position:")[0]
            cue_lines: list[str] = []
            i += 1
            while i < len(lines) and lines[i].strip():
                cleaned = re.sub(r"<[^>]+>", "", lines[i]).strip()
                if cleaned:
                    cue_lines.append(cleaned)
                i += 1
            if cue_lines:
                out.append(str(idx))
                out.append(ts)
                out.extend(cue_lines)
                out.append("")
                idx += 1
        i += 1
    return "\n".join(out)


@app.route("/")
def index() -> str:
    return render_template("index.html")


@app.route("/favicon.ico")
def favicon() -> tuple[str, int]:
    return "", 204


@app.route("/api/health")
def health() -> Response:
    return jsonify({"ok": True, "yt_dlp_version": yt_dlp.version.__version__})


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings() -> tuple[Response, int] | Response:
    if request.method == "GET":
        s = load_settings()
        s["has_cookies_file"] = COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0
        return jsonify(s)
    payload = request.get_json(silent=True) or {}
    saved = save_settings(payload)
    saved["has_cookies_file"] = COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0
    with INFO_CACHE_LOCK:
        INFO_CACHE.clear()
    return jsonify(saved)


@app.route("/api/cookies", methods=["GET", "POST", "DELETE"])
def api_cookies() -> tuple[Response, int] | Response:
    if request.method == "GET":
        return jsonify(
            {
                "has_cookies_file": COOKIES_FILE.exists() and COOKIES_FILE.stat().st_size > 0,
                "browser_cookies": load_settings().get("browser_cookies", ""),
            }
        )
    if request.method == "DELETE":
        if COOKIES_FILE.exists():
            COOKIES_FILE.unlink(missing_ok=True)
        with INFO_CACHE_LOCK:
            INFO_CACHE.clear()
        return jsonify({"ok": True, "has_cookies_file": False})

    cookies_text = ""
    if "file" in request.files:
        cookies_text = request.files["file"].read().decode("utf-8", errors="ignore")
    else:
        payload = request.get_json(silent=True) or {}
        cookies_text = str(payload.get("cookies_text") or "")

    cookies_text = cookies_text.strip()
    if not cookies_text:
        return jsonify({"error": "Cookies content is empty."}), 400

    COOKIES_DIR.mkdir(parents=True, exist_ok=True)
    COOKIES_FILE.write_text(cookies_text + "\n", encoding="utf-8")
    with INFO_CACHE_LOCK:
        INFO_CACHE.clear()
    return jsonify({"ok": True, "has_cookies_file": True})


@app.route("/api/info", methods=["POST"])
def api_info() -> tuple[Response, int] | Response:
    cleanup_expired_jobs()
    payload = request.get_json(silent=True) or {}
    try:
        url = normalize_url(payload.get("url", ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    include_playlist = bool(payload.get("include_playlist", False)) or is_playlist_url(url)
    cache_key = f"{'pl' if include_playlist else 'vid'}:{url}"

    now = time.time()
    with INFO_CACHE_LOCK:
        cached = INFO_CACHE.get(cache_key)
        if cached and now - cached[0] < INFO_CACHE_TTL_SECONDS:
            return jsonify(cached[1])

    done_event = threading.Event()
    result_box: dict[str, Any] = {}

    def worker() -> None:
        try:
            catalog, used_impersonate = extract_catalog_sync(url, include_playlist=include_playlist)
            catalog["used_impersonate"] = used_impersonate
            result_box["catalog"] = catalog
        except Exception as exc:
            result_box["error"] = exc
        finally:
            done_event.set()

    threading.Thread(target=worker, daemon=True).start()

    if not done_event.wait(timeout=INFO_HARD_TIMEOUT_SECONDS):
        domain = urllib.parse.urlparse(url).netloc or url
        print(f"[TIMEOUT] /api/info exceeded {INFO_HARD_TIMEOUT_SECONDS}s for {domain}", flush=True)
        return (
            jsonify(
                {
                    "error": (
                        f"Could not connect to {domain} within {INFO_HARD_TIMEOUT_SECONDS}s. "
                        "Either the site is very slow, or your ISP/network is blocking it."
                    )
                }
            ),
            504,
        )

    if "error" in result_box:
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(result_box["error"]))
        print(f"[ERROR] /api/info failed for {url}: {msg}", flush=True)
        return jsonify({"error": f"Could not extract video from this link: {msg}"}), 422

    catalog = result_box["catalog"]
    with INFO_CACHE_LOCK:
        INFO_CACHE[cache_key] = (time.time(), catalog)
    return jsonify(catalog)


@app.route("/api/thumb")
def api_thumb() -> Response | tuple[Response, int]:
    thumb_url = (request.args.get("url") or "").strip()
    download = request.args.get("download") == "1"
    title = sanitize_filename(request.args.get("title") or "thumbnail")
    if not thumb_url.startswith(("http://", "https://")):
        return jsonify({"error": "Invalid thumbnail URL"}), 400
    try:
        resp = cffi_requests.get(
            thumb_url,
            impersonate="chrome",
            headers={"User-Agent": USER_AGENT, "Referer": thumb_url},
            timeout=8,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        data = resp.content[:8 * 1024 * 1024]
        ctype = resp.headers.get("Content-Type", "image/jpeg")
        headers = {"Cache-Control": "public, max-age=3600"}
        if download:
            ext = "webp" if "webp" in ctype else ("png" if "png" in ctype else "jpg")
            headers["Content-Disposition"] = f'attachment; filename="{title}.{ext}"'
        return Response(data, mimetype=ctype, headers=headers)
    except Exception:
        return jsonify({"error": "Thumbnail unavailable"}), 404


def srt_to_vtt(srt_text: str) -> str:
    """Convert .srt subtitle text into WebVTT format."""
    body = srt_text.replace("\r\n", "\n")
    body = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", body)
    return "WEBVTT\n\n" + body.strip() + "\n"


def _fetch_subtitle_text(sub_url: str) -> str:
    """Fetch subtitle text, resolving HLS #EXTM3U timedtext playlists when encountered."""
    resp = cffi_requests.get(sub_url, impersonate="chrome", timeout=10)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}")
    text = resp.text
    if text.lstrip().startswith("#EXTM3U"):
        segs = [
            urllib.parse.urljoin(str(resp.url), ln.strip())
            for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        parts: list[str] = []
        for seg_url in segs[:25]:
            seg_resp = cffi_requests.get(seg_url, impersonate="chrome", timeout=8)
            if seg_resp.status_code < 400 and seg_resp.text.strip():
                parts.append(seg_resp.text)
        return "\n".join(parts)
    return text


@app.route("/api/subtitle")
def api_subtitle() -> Response | tuple[Response, int]:
    sub_url = (request.args.get("url") or "").strip()
    lang = sanitize_filename(request.args.get("lang") or "en", max_len=16)
    title = sanitize_filename(request.args.get("title") or "subtitles")
    target_fmt = "srt" if request.args.get("format") == "srt" else "vtt"

    if not sub_url.startswith(("http://", "https://")):
        return jsonify({"error": "Invalid subtitle URL"}), 400
    try:
        content = _fetch_subtitle_text(sub_url)
        if target_fmt == "srt" and "WEBVTT" in content[:120]:
            content = vtt_to_srt(content)
        elif target_fmt == "vtt" and not content.lstrip().startswith("WEBVTT"):
            content = srt_to_vtt(content)
        filename = f"{title}.{lang}.{target_fmt}"
        ascii_name = re.sub(r"[^\x20-\x7E]", "_", filename)
        return Response(
            content.encode("utf-8"),
            mimetype="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_name}"; '
                    f"filename*=UTF-8''{urllib.parse.quote(filename)}"
                )
            },
        )
    except Exception as exc:
        return jsonify({"error": f"Subtitle download failed: {exc}"}), 502


@app.route("/api/download/start", methods=["POST"])
def api_download_start() -> tuple[Response, int] | Response:
    cleanup_expired_jobs()
    payload = request.get_json(silent=True) or {}
    try:
        url = normalize_url(payload.get("url", ""))
        trim_start = parse_timestamp_seconds(payload.get("trim_start"))
        trim_end = parse_timestamp_seconds(payload.get("trim_end"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    format_spec = str(payload.get("format_spec") or "bv*+ba/b")
    mode = "audio" if payload.get("mode") == "audio" else "video"
    raw_ext = str(payload.get("raw_ext") or ("mp3" if mode == "audio" else "mp4")).lower()
    title = str(payload.get("title") or "video")
    convert_mp3 = bool(payload.get("convert_mp3", False))
    use_impersonate = bool(payload.get("used_impersonate", False))
    stream_token = str(payload.get("stream_token") or "")
    mute_audio = bool(payload.get("mute_audio", False))
    export_gif = bool(payload.get("export_gif", False))
    audio_bitrate = str(payload.get("audio_bitrate") or "320")

    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "title": title,
            "status": "queued",
            "stage": "Queued...",
            "percent": 0.0,
            "downloaded_str": "",
            "total_str": "",
            "speed_str": "",
            "eta_str": "",
            "filename": "",
            "filepath": "",
            "saved_path": "",
            "error": "",
            "updated_at": time.time(),
            "cancel_event": threading.Event(),
        }

    thread = threading.Thread(
        target=run_download_job,
        args=(
            job_id,
            url,
            format_spec,
            mode,
            raw_ext,
            title,
            convert_mp3,
            use_impersonate,
            stream_token,
            trim_start,
            trim_end,
            mute_audio,
            export_gif,
            audio_bitrate,
        ),
        daemon=True,
    )
    thread.start()
    return jsonify({"job_id": job_id})


@app.route("/api/playlist/zip", methods=["POST"])
def api_playlist_zip() -> tuple[Response, int] | Response:
    cleanup_expired_jobs()
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify({"error": "Select at least 1 playlist video."}), 400
    items = items[:15]
    playlist_title = str(payload.get("title") or "playlist")
    quality_mode = str(payload.get("quality") or "best")

    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "job_id": job_id,
            "title": f"{playlist_title} (ZIP)",
            "status": "queued",
            "stage": "Preparing playlist ZIP...",
            "percent": 0.0,
            "downloaded_str": "",
            "total_str": "",
            "speed_str": "",
            "eta_str": "",
            "filename": "",
            "filepath": "",
            "saved_path": "",
            "error": "",
            "updated_at": time.time(),
            "cancel_event": threading.Event(),
        }

    threading.Thread(
        target=run_playlist_zip_job,
        args=(job_id, playlist_title, items, quality_mode),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/download/cancel/<job_id>", methods=["POST"])
def api_download_cancel(job_id: str) -> tuple[Response, int] | Response:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        ev = job.get("cancel_event")
        if isinstance(ev, threading.Event):
            ev.set()
        if job.get("status") in {"queued", "downloading", "processing"}:
            job["status"] = "cancelled"
            job["stage"] = "Cancelling..."
    return jsonify({"ok": True})


@app.route("/api/download/status/<job_id>")
def api_download_status(job_id: str) -> tuple[Response, int] | Response:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job not found"}), 404
        safe_job = {k: v for k, v in job.items() if k not in {"filepath", "cancel_event"}}
    return jsonify(safe_job)


@app.route("/api/download/file/<job_id>")
def api_download_file(job_id: str) -> tuple[Response, int] | Response:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Download job expired or not found"}), 404
        filepath = job.get("filepath")
        filename = job.get("filename") or "video.mp4"

    if not filepath or not os.path.exists(filepath):
        return jsonify({"error": "File is not ready yet"}), 404

    return send_file(filepath, as_attachment=True, download_name=filename)


@app.route("/api/stream/<token>")
def api_stream(token: str) -> Response | tuple[Response, int]:
    """Immediately proxy-stream direct HTTP/MP4 files for download or inline browser preview."""
    with STREAM_CACHE_LOCK:
        meta = STREAM_CACHE.get(token)
    if not meta:
        return jsonify({"error": "Download link expired. Please scan the link again."}), 404

    inline = request.args.get("inline") == "1"
    stream_url = meta["url"]
    ext = meta.get("ext") or "mp4"
    safe_name = f"{sanitize_filename(meta.get('title') or 'video')}.{ext}"
    ascii_name = re.sub(r"[^\x20-\x7E]", "_", safe_name)

    req_headers = {"User-Agent": USER_AGENT}
    if meta.get("http_headers"):
        req_headers.update({k: str(v) for k, v in meta["http_headers"].items() if k.lower() != "accept-encoding"})
    if "Range" in request.headers:
        req_headers["Range"] = request.headers["Range"]

    try:
        upstream = cffi_requests.get(
            stream_url,
            impersonate="chrome",
            headers=req_headers,
            stream=True,
            timeout=20,
            allow_redirects=True,
        )
        if upstream.status_code >= 400:
            upstream.close()
            return jsonify({"error": f"Upstream returned HTTP {upstream.status_code}. Please re-scan the link."}), 502
    except Exception as exc:
        return jsonify({"error": f"Could not stream file: {exc}"}), 502

    out_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    if not inline:
        out_headers["Content-Disposition"] = (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{urllib.parse.quote(safe_name)}'
        )
    for hdr in ("Content-Length", "Content-Range", "Content-Type"):
        val = upstream.headers.get(hdr) or upstream.headers.get(hdr.lower())
        if val:
            out_headers[hdr] = val
    if "Content-Type" not in out_headers:
        out_headers["Content-Type"] = "video/mp4" if inline else "application/octet-stream"

    def generate():
        try:
            for chunk in upstream.iter_content():
                if chunk:
                    yield chunk
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    return Response(stream_with_context(generate()), status=upstream.status_code, headers=out_headers)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    app.run(host=host, port=port, debug=False, threaded=True)
