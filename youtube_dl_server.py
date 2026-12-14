"""Local YouTube highest-quality audio downloader web server.

Migrated and adapted from manbearwiz/youtube-dl-server (MIT License).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import static_ffmpeg
from starlette.applications import Starlette
from starlette.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.routing import Route
from starlette.status import HTTP_303_SEE_OTHER
from starlette.templating import Jinja2Templates
from yt_dlp import YoutubeDL, version

logging.basicConfig(
    level=os.environ.get("YDL_LOG_LEVEL", "INFO"),
    stream=sys.stdout,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("youtube-dl-server")

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SUPPORTED_FORMATS = {"best_native", "mp3", "m4a", "flac"}
SUPPORTED_COOKIES_BROWSERS = {"chrome", "edge", "firefox", "brave", "opera"}
IGNORED_EXTENSIONS = {".part", ".ytdl", ".temp", ".tmp", ".webp", ".jpg", ".jpeg", ".png"}
MAX_TASKS_KEPT = 50
DEDUP_WINDOW_SECONDS = 5.0

YOUTUBE_URL_RE = re.compile(
    r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\b|shorts/|playlist\b|live/|embed/)|youtu\.be/)",
    re.IGNORECASE,
)

TASKS: dict[str, dict[str, Any]] = {}
TASKS_LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=3)


def ensure_runtime_tools() -> dict[str, bool]:
    """Ensure .venv Scripts (deno) and static-ffmpeg binaries are on PATH."""
    scripts_dir = str(Path(sys.executable).resolve().parent)
    current_path = os.environ.get("PATH", "")
    path_parts = current_path.split(os.pathsep) if current_path else []
    if scripts_dir not in path_parts:
        os.environ["PATH"] = scripts_dir + (os.pathsep + current_path if current_path else "")

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        try:
            static_ffmpeg.add_paths()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize static_ffmpeg: %s", exc)

    return {
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "deno": bool(shutil.which("deno")),
    }


def is_http_url(url: str) -> bool:
    """Return True if url is a valid http/https URL with a host."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def is_youtube_url(url: str) -> bool:
    """Return True if url matches common YouTube video/music/shorts/playlist URLs."""
    return bool(YOUTUBE_URL_RE.match(url.strip()))


def normalize_format(fmt: str | None) -> str:
    """Normalize requested format to one of SUPPORTED_FORMATS (default best_native)."""
    if not fmt:
        return "best_native"
    cleaned = fmt.strip().lower()
    if cleaned in {"bestaudio", "best"}:
        return "best_native"
    return cleaned if cleaned in SUPPORTED_FORMATS else "best_native"


def build_ydl_opts(
    fmt: str,
    download_dir: Path,
    proxy: str = "",
    cookies_browser: str = "",
    allow_playlist: bool = False,
    progress_hook: Any = None,
    postprocessor_hook: Any = None,
) -> dict[str, Any]:
    """Construct yt-dlp options for highest-quality audio extraction."""
    normalized_fmt = normalize_format(fmt)

    if normalized_fmt == "mp3":
        postprocessors = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        write_thumbnail = True
    elif normalized_fmt == "m4a":
        postprocessors = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "0"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        write_thumbnail = True
    elif normalized_fmt == "flac":
        postprocessors = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "flac"},
            {"key": "EmbedThumbnail"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        write_thumbnail = True
    else:
        # Native best audio stream without lossy re-encoding (typically Opus or M4A)
        postprocessors = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "best"},
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
        write_thumbnail = False

    opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": str(download_dir / "%(title).120s [%(id)s].%(ext)s"),
        "windowsfilenames": True,
        "noplaylist": not allow_playlist,
        "retries": 3,
        "fragment_retries": 3,
        "quiet": True,
        "no_warnings": True,
        "writethumbnail": write_thumbnail,
        "postprocessors": postprocessors,
    }

    cleaned_proxy = proxy.strip()
    if cleaned_proxy:
        opts["proxy"] = cleaned_proxy

    cleaned_browser = cookies_browser.strip().lower()
    if cleaned_browser in SUPPORTED_COOKIES_BROWSERS:
        opts["cookiesfrombrowser"] = (cleaned_browser,)

    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]
    if postprocessor_hook is not None:
        opts["postprocessor_hooks"] = [postprocessor_hook]

    return opts


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num_bytes} B"


def _format_speed(speed: float | None) -> str:
    if not speed or speed <= 0:
        return ""
    if speed >= 1024 * 1024:
        return f"{speed / (1024 * 1024):.2f} MB/s"
    if speed >= 1024:
        return f"{speed / 1024:.1f} KB/s"
    return f"{int(speed)} B/s"


def _format_eta(eta: int | float | None) -> str:
    if eta is None or eta < 0:
        return ""
    seconds = int(eta)
    mins, secs = divmod(seconds, 60)
    if mins >= 60:
        hours, mins = divmod(mins, 60)
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def _friendly_error(exc: Exception) -> str:
    msg = str(exc)
    lower = msg.lower()
    if "sign in to confirm" in lower or "bot" in lower or "cookies" in lower:
        return f"{msg}（提示：YouTube 触发风控验证，请在“高级设置”中选择本机 Chrome/Edge Cookies 后重试）"
    if "timed out" in lower or "unable to download" in lower or "proxy" in lower or "connection" in lower:
        return f"{msg}（提示：网络请求失败，请检查代理或“高级设置”中的代理地址配置）"
    return msg


def _prune_tasks_locked() -> None:
    if len(TASKS) <= MAX_TASKS_KEPT:
        return
    ordered = sorted(TASKS.items(), key=lambda item: item[1]["created_at"])
    excess = len(TASKS) - MAX_TASKS_KEPT
    for task_id, task_data in ordered:
        if excess <= 0:
            break
        if task_data["status"] in {"finished", "error"}:
            TASKS.pop(task_id, None)
            excess -= 1


def _update_task(task_id: str, **fields: Any) -> None:
    with TASKS_LOCK:
        task = TASKS.get(task_id)
        if task is not None:
            task.update(fields)


def _extract_final_filepath(info: Any) -> str | None:
    if not isinstance(info, dict):
        return None
    requested = info.get("requested_downloads")
    if isinstance(requested, list) and requested:
        filepath = requested[0].get("filepath")
        if filepath:
            return str(filepath)
    entries = info.get("entries")
    if isinstance(entries, list):
        for entry in reversed(entries):
            found = _extract_final_filepath(entry)
            if found:
                return found
    return None


def _run_download_task(
    task_id: str,
    url: str,
    fmt: str,
    proxy: str,
    cookies_browser: str,
    allow_playlist: bool,
) -> None:
    ensure_runtime_tools()
    _update_task(task_id, status="downloading", percent=0.0)

    def progress_hook(data: dict[str, Any]) -> None:
        status = data.get("status")
        info_dict = data.get("info_dict") or {}
        title = info_dict.get("title")
        updates: dict[str, Any] = {}
        if title:
            updates["title"] = title

        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            percent = (downloaded / total * 100.0) if total > 0 else 0.0
            updates.update(
                {
                    "status": "downloading",
                    "percent": round(min(percent, 100.0), 1),
                    "speed": _format_speed(data.get("speed")),
                    "eta": _format_eta(data.get("eta")),
                }
            )
        elif status == "finished":
            updates.update(
                {
                    "status": "processing",
                    "percent": 100.0,
                    "speed": "",
                    "eta": "",
                }
            )
            if data.get("filename"):
                updates["filename"] = Path(str(data["filename"])).name

        if updates:
            _update_task(task_id, **updates)

    def postprocessor_hook(data: dict[str, Any]) -> None:
        status = data.get("status")
        info_dict = data.get("info_dict") or {}
        updates: dict[str, Any] = {}
        if info_dict.get("title"):
            updates["title"] = info_dict["title"]
        if status == "started":
            updates["status"] = "processing"
        elif status == "finished":
            filepath = info_dict.get("filepath")
            if filepath:
                updates["filename"] = Path(str(filepath)).name
        if updates:
            _update_task(task_id, **updates)

    opts = build_ydl_opts(
        fmt=fmt,
        download_dir=DOWNLOAD_DIR,
        proxy=proxy,
        cookies_browser=cookies_browser,
        allow_playlist=allow_playlist,
        progress_hook=progress_hook,
        postprocessor_hook=postprocessor_hook,
    )

    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        final_updates: dict[str, Any] = {
            "status": "finished",
            "percent": 100.0,
            "speed": "",
            "eta": "",
            "finished_at": time.time(),
        }
        if isinstance(info, dict) and info.get("title"):
            final_updates["title"] = info["title"]
        final_path = _extract_final_filepath(info)
        if final_path:
            final_updates["filename"] = Path(final_path).name
        _update_task(task_id, **final_updates)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Download task %s failed for %s", task_id, url)
        _update_task(
            task_id,
            status="error",
            speed="",
            eta="",
            error=_friendly_error(exc),
            finished_at=time.time(),
        )


def enqueue_download(
    url: str,
    fmt: str | None = None,
    proxy: str = "",
    cookies_browser: str = "",
    allow_playlist: bool = False,
) -> tuple[str, bool]:
    """Queue a download task with 5-second deduplication for identical requests."""
    cleaned_url = url.strip()
    normalized_fmt = normalize_format(fmt)
    now = time.time()

    with TASKS_LOCK:
        for existing_id, existing in TASKS.items():
            same_key = (
                existing["url"] == cleaned_url
                and existing["format"] == normalized_fmt
                and existing["allow_playlist"] == bool(allow_playlist)
            )
            recent_or_active = (
                existing["status"] in {"queued", "downloading", "processing"}
                or (now - existing["created_at"]) < DEDUP_WINDOW_SECONDS
            )
            if same_key and recent_or_active:
                return existing_id, True

        task_id = uuid.uuid4().hex[:12]
        TASKS[task_id] = {
            "task_id": task_id,
            "url": cleaned_url,
            "format": normalized_fmt,
            "allow_playlist": bool(allow_playlist),
            "title": cleaned_url,
            "status": "queued",
            "percent": 0.0,
            "speed": "",
            "eta": "",
            "filename": None,
            "error": None,
            "created_at": now,
            "finished_at": None,
        }
        _prune_tasks_locked()

    EXECUTOR.submit(
        _run_download_task,
        task_id,
        cleaned_url,
        normalized_fmt,
        proxy,
        cookies_browser,
        bool(allow_playlist),
    )
    return task_id, False


def _resolve_download_file(filename: str) -> Path | None:
    """Resolve a safe file path inside DOWNLOAD_DIR, rejecting traversal attempts."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    base = DOWNLOAD_DIR.resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        return None
    return candidate


async def index_page(request):
    tools_status = ensure_runtime_tools()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "ytdlp_version": version.__version__,
            "tools_status": tools_status,
            "download_dir": str(DOWNLOAD_DIR),
        },
    )


async def healthz(request):
    if not DOWNLOAD_DIR.is_dir() or not os.access(DOWNLOAD_DIR, os.W_OK):
        return JSONResponse(
            {"status": "unhealthy", "error": f"output directory not writable: {DOWNLOAD_DIR}"},
            status_code=503,
        )
    return JSONResponse({"status": "ok", "tools": ensure_runtime_tools()})


async def api_download(request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON body"}, status_code=400)

    if not isinstance(payload, dict):
        return JSONResponse({"error": "Request body must be a JSON object"}, status_code=400)

    url = str(payload.get("url") or "").strip()
    if not is_http_url(url):
        return JSONResponse({"error": "请输入有效的 http/https 链接"}, status_code=400)

    fmt = normalize_format(payload.get("format"))
    proxy = str(payload.get("proxy") or "").strip()
    cookies_browser = str(payload.get("cookies_browser") or "").strip()
    allow_playlist = bool(payload.get("allow_playlist", False))

    task_id, deduplicated = enqueue_download(
        url=url,
        fmt=fmt,
        proxy=proxy,
        cookies_browser=cookies_browser,
        allow_playlist=allow_playlist,
    )
    logger.info("Enqueued %s (format=%s, dedup=%s)", url, fmt, deduplicated)
    return JSONResponse(
        {"task_id": task_id, "status": "queued", "format": fmt, "deduplicated": deduplicated},
        status_code=202,
    )


async def q_put(request):
    """Upstream-compatible form submission endpoint (/youtube-dl/q)."""
    form = await request.form()
    url = str(form.get("url") or "").strip()
    ui = form.get("ui")
    fmt = normalize_format(form.get("format"))

    if not url or not is_http_url(url):
        return JSONResponse({"success": False, "error": "Missing or invalid 'url' in form data"}, status_code=400)

    task_id, deduplicated = enqueue_download(url=url, fmt=fmt)
    if not ui:
        return JSONResponse({"success": True, "task_id": task_id, "url": url, "format": fmt, "deduplicated": deduplicated})
    return RedirectResponse(url="/youtube-dl?added=" + quote(url), status_code=HTTP_303_SEE_OTHER)


async def api_tasks(request):
    with TASKS_LOCK:
        items = sorted(TASKS.values(), key=lambda item: item["created_at"], reverse=True)
        snapshot = [dict(item) for item in items]
    return JSONResponse({"tasks": snapshot})


async def api_files(request):
    files = []
    if DOWNLOAD_DIR.exists():
        for entry in DOWNLOAD_DIR.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix.lower() in IGNORED_EXTENSIONS:
                continue
            stat = entry.stat()
            files.append(
                {
                    "name": entry.name,
                    "size": stat.st_size,
                    "size_human": _format_size(stat.st_size),
                    "ext": entry.suffix.lstrip(".").upper() or "AUDIO",
                    "mtime": stat.st_mtime,
                    "download_url": f"/files/{quote(entry.name)}",
                }
            )
    files.sort(key=lambda item: item["mtime"], reverse=True)
    return JSONResponse({"files": files, "download_dir": str(DOWNLOAD_DIR)})


async def download_file(request):
    filename = request.path_params.get("filename", "")
    resolved = _resolve_download_file(filename)
    if resolved is None:
        return JSONResponse({"error": "Invalid filename"}, status_code=400)
    if not resolved.is_file():
        return JSONResponse({"error": "File not found"}, status_code=404)
    return FileResponse(path=resolved, filename=resolved.name, content_disposition_type="attachment")


async def delete_file(request):
    filename = request.path_params.get("filename", "")
    resolved = _resolve_download_file(filename)
    if resolved is None:
        return JSONResponse({"error": "Invalid filename"}, status_code=400)
    if not resolved.is_file():
        return JSONResponse({"error": "File not found"}, status_code=404)
    resolved.unlink()
    return JSONResponse({"deleted": resolved.name})


async def open_downloads(request):
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(str(DOWNLOAD_DIR))  # noqa: S606
        return JSONResponse({"ok": True, "path": str(DOWNLOAD_DIR)})
    return JSONResponse({"ok": False, "error": "Unsupported OS", "path": str(DOWNLOAD_DIR)}, status_code=501)


routes = [
    Route("/", endpoint=index_page, methods=["GET"]),
    Route("/youtube-dl", endpoint=index_page, methods=["GET"]),
    Route("/healthz", endpoint=healthz, methods=["GET"]),
    Route("/api/download", endpoint=api_download, methods=["POST"]),
    Route("/youtube-dl/q", endpoint=q_put, methods=["POST"]),
    Route("/api/tasks", endpoint=api_tasks, methods=["GET"]),
    Route("/api/files", endpoint=api_files, methods=["GET"]),
    Route("/files/{filename:path}", endpoint=download_file, methods=["GET"]),
    Route("/api/files/{filename:path}", endpoint=delete_file, methods=["DELETE"]),
    Route("/api/open-downloads", endpoint=open_downloads, methods=["POST"]),
]


@asynccontextmanager
async def lifespan(app):
    ensure_runtime_tools()
    yield


app = Starlette(debug=False, routes=routes, lifespan=lifespan)
