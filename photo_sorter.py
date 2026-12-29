#!/usr/bin/env python3
"""
Photo Sorter — a tiny local web app for sorting photos into folders.

This is the version for any browser. Chrome and Edge can also open index.html on
its own, with no Python (see README.md).

Run it, open the browser tab it launches, point it at a source folder and a
"destinations" parent folder, then click through your photos and click a folder
button to move each one. Includes Undo.

No pip installs required: uses only the Python standard library.
"""

import json
import io
import os
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# Optional: HEIC/HEIF (iPhone / Sony) support. Browsers can't show HEIC, so if
# this library is available we convert those photos to JPEG on the fly. If it's
# not installed, those files still list and sort — they just show a "no preview"
# note. Install with:  pip install pillow-heif
try:
    import pillow_heif
    from PIL import Image
    pillow_heif.register_heif_opener()
    HEIF_OK = True
except Exception:
    HEIF_OK = False

# Optional: camera RAW support (Sony .arw, Canon, Nikon, etc.). We pull the
# full-size JPEG preview embedded in the RAW file (fast) and serve that.
# Install with:  pip install rawpy
try:
    import rawpy
    RAW_OK = True
except Exception:
    RAW_OK = False

# Native folder-picker dialogs (Windows/macOS/Linux) via the standard library.
# Lets the "Choose folder" buttons open a real file-navigation dialog instead of
# making the user type a path. If unavailable, the UI falls back to typing.
try:
    import tkinter
    import tkinter.filedialog
    TK_OK = True
except Exception:
    TK_OK = False

# Only one native dialog at a time.
_DIALOG_LOCK = threading.Lock()

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "photo_sorter_config.json")
INDEX_PATH = os.path.join(HERE, "index.html")

# Image extensions browsers can render directly.
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".svg"}

# HEIC/HEIF (iPhone / Sony) photos: browsers can't show these, so we convert
# them to JPEG on the fly when the optional pillow-heif library is available.
HEIC_EXTS = {".heic", ".heif", ".hif"}

# Camera RAW photos (Sony .arw and many others). Converted via rawpy when available.
RAW_EXTS = {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".rw2", ".orf",
            ".sr2", ".srf", ".pef", ".raw", ".3fr", ".erf", ".kdc", ".mrw"}

# Photo formats that need converting to JPEG before a browser can show them.
CONVERT_EXTS = HEIC_EXTS | RAW_EXTS

# Video extensions we sort. Not all preview in the browser (e.g. .mkv/.avi), but
# they still appear so they can be sorted; the viewer shows a note if it can't play one.
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".webm", ".ogv", ".mkv", ".avi"}

# Everything the app treats as sortable media (HEIC/RAW count as photos).
MEDIA_EXTS = IMAGE_EXTS | CONVERT_EXTS | VIDEO_EXTS

# Content types for serving media.
CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".avif": "image/avif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".ogv": "video/ogg",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
}

# In-memory stack of moves so Undo can put files back: list of (dest_path, src_path).
UNDO_STACK = []
UNDO_LOCK = threading.Lock()


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"source": "", "destParent": ""}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def ext_of(name):
    return os.path.splitext(name)[1].lower()


def is_image(name):
    """A photo (including HEIC/RAW that we convert on the fly)."""
    return ext_of(name) in IMAGE_EXTS or ext_of(name) in CONVERT_EXTS


def is_video(name):
    return ext_of(name) in VIDEO_EXTS


def is_media(name):
    return ext_of(name) in MEDIA_EXTS


def needs_convert(name):
    return ext_of(name) in CONVERT_EXTS


def can_convert(name):
    """True if we have the library needed to turn this photo into a JPEG."""
    e = ext_of(name)
    if e in HEIC_EXTS:
        return HEIF_OK
    if e in RAW_EXTS:
        return RAW_OK
    return False


def is_viewable(name):
    """True if the browser can show this file (natively, or after our conversion)."""
    e = ext_of(name)
    if e in IMAGE_EXTS or e in VIDEO_EXTS:
        return True
    return can_convert(name)


def list_images(folder):
    """Return a sorted list of image filenames directly inside `folder`."""
    try:
        entries = os.listdir(folder)
    except OSError:
        return []
    names = [n for n in entries if is_image(n) and os.path.isfile(os.path.join(folder, n))]
    names.sort(key=str.lower)
    return names


def list_media(folder):
    """Return a sorted list of image AND video filenames directly inside `folder`."""
    try:
        entries = os.listdir(folder)
    except OSError:
        return []
    names = [n for n in entries if is_media(n) and os.path.isfile(os.path.join(folder, n))]
    names.sort(key=str.lower)
    return names


# --- On-the-fly JPEG conversion for HEIC/RAW, with a small LRU cache ----------
_CONVERT_CACHE = {}          # key -> jpeg bytes
_CONVERT_ORDER = []          # keys, oldest first
_CONVERT_LOCK = threading.Lock()
_CONVERT_MAX = 30            # cap cached conversions (~2-3 MB each for full size)


def _cache_get(key):
    with _CONVERT_LOCK:
        return _CONVERT_CACHE.get(key)


def _cache_put(key, data):
    with _CONVERT_LOCK:
        if key not in _CONVERT_CACHE:
            _CONVERT_ORDER.append(key)
        _CONVERT_CACHE[key] = data
        while len(_CONVERT_ORDER) > _CONVERT_MAX:
            old = _CONVERT_ORDER.pop(0)
            _CONVERT_CACHE.pop(old, None)


def convert_to_jpeg(path, max_dim=None):
    """Return JPEG bytes for a HEIC/RAW photo, or None if it can't be converted.

    `max_dim` (used for small folder thumbnails) caps the longest side. Results
    are cached by file path + modification time so repeat views are instant.
    """
    ext = ext_of(path)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (os.path.realpath(path), int(st.st_mtime), st.st_size, max_dim)
    cached = _cache_get(key)
    if cached is not None:
        return cached

    data = None
    try:
        if ext in HEIC_EXTS and HEIF_OK:
            with Image.open(path) as im:
                im = im.convert("RGB")
                if max_dim:
                    im.thumbnail((max_dim, max_dim))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=88)
                data = buf.getvalue()
        elif ext in RAW_EXTS and RAW_OK:
            data = _raw_to_jpeg(path, max_dim)
    except Exception:
        data = None

    if data is not None:
        _cache_put(key, data)
    return data


def _raw_to_jpeg(path, max_dim):
    """Convert a camera RAW file to JPEG, preferring its embedded preview (fast)."""
    with rawpy.imread(path) as raw:
        try:
            thumb = raw.extract_thumb()
        except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
            thumb = None
        if thumb is not None and thumb.format == rawpy.ThumbFormat.JPEG:
            if not max_dim:
                return thumb.data  # embedded full-size JPEG — serve as-is
            with Image.open(io.BytesIO(thumb.data)) as im:
                im = im.convert("RGB")
                im.thumbnail((max_dim, max_dim))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=88)
                return buf.getvalue()
        if thumb is not None:  # bitmap thumbnail
            im = Image.fromarray(thumb.data)
        else:                  # no embedded preview: develop the RAW (slower)
            rgb = raw.postprocess(use_camera_wb=True, half_size=True)
            im = Image.fromarray(rgb)
    im = im.convert("RGB")
    if max_dim:
        im.thumbnail((max_dim, max_dim))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def list_subfolders(parent):
    """Return a sorted list of immediate subfolder names inside `parent`."""
    try:
        entries = os.listdir(parent)
    except OSError:
        return []
    subs = [n for n in entries if os.path.isdir(os.path.join(parent, n))]
    subs.sort(key=str.lower)
    return subs


def folder_cover(folder_path):
    """Filename of a showable photo in `folder_path` (most recent), or None.

    Only photos we can actually display are eligible (native images, plus HEIC/RAW
    when the converters are available), so buttons never show a broken thumbnail.
    """
    try:
        entries = os.listdir(folder_path)
    except OSError:
        return None
    imgs = [n for n in entries
            if is_image(n) and is_viewable(n) and os.path.isfile(os.path.join(folder_path, n))]
    if not imgs:
        return None
    imgs.sort(key=lambda n: os.path.getmtime(os.path.join(folder_path, n)), reverse=True)
    return imgs[0]


def folders_payload(dest_parent, source):
    """List of {name, count, cover} for each subfolder, for the UI to render.

    The source folder is left out, because a folder can't be sorted into itself.

    `count` is all media (photos + videos); `cover` says whether an image
    thumbnail is available (a folder with only videos has count > 0, cover False).
    """
    result = []
    for name in list_subfolders(dest_parent):
        path = os.path.join(dest_parent, name)
        if source and os.path.realpath(path) == os.path.realpath(source):
            continue
        result.append({
            "name": name,
            "count": len(list_media(path)),
            "cover": folder_cover(path) is not None,
        })
    return result


def within(root, path):
    """True if `path` is inside `root` (both absolute, normalized)."""
    try:
        root_r = os.path.normcase(os.path.realpath(root))
        path_r = os.path.normcase(os.path.realpath(path))
        # commonpath also handles drive roots such as an SD card at E:\.
        return os.path.commonpath([root_r, path_r]) == root_r
    except (OSError, ValueError):  # ValueError: different drives
        return False


def unique_destination(dest_dir, filename):
    """Return a path in dest_dir that won't overwrite an existing file."""
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(dest_dir, filename)
    i = 1
    while os.path.exists(candidate):
        candidate = os.path.join(dest_dir, f"{base} ({i}){ext}")
        i += 1
    return candidate


def pick_directory(title, initialdir=None):
    """Open a native folder-picker dialog and return the chosen path ("" if cancelled).

    The dialog runs in its own process because macOS only allows windows on a
    program's main thread, and requests are handled on other threads.
    """
    if not TK_OK:
        return ""
    with _DIALOG_LOCK:
        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--pick-folder",
             title, initialdir or os.path.expanduser("~")],
            stdout=subprocess.PIPE, encoding="utf-8")
    path = result.stdout.strip("\r\n")
    return os.path.normpath(path) if path else ""


def run_folder_dialog(title, initialdir):
    """Show the dialog and print the chosen path. Runs in pick_directory's process."""
    root = tkinter.Tk()
    root.withdraw()
    # Make sure the dialog comes to the front, above the browser window.
    root.attributes("-topmost", True)
    root.update()
    path = tkinter.filedialog.askdirectory(
        title=title, initialdir=initialdir, mustexist=True, parent=root)
    root.destroy()
    sys.stdout.reconfigure(encoding="utf-8")
    print(path or "")


class Handler(BaseHTTPRequestHandler):
    # Silence the default noisy logging.
    def log_message(self, *args):
        pass

    # ---- helpers -------------------------------------------------------
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            return {}

    def from_our_page(self):
        """True unless another website is trying to reach the app.

        Any page open in the browser can send requests to 127.0.0.1, so without
        this check a malicious site could move files around.
        """
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host", "") not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{h}" for h in hosts}:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        is_api = urlparse(self.path).path.startswith("/api/")
        return not (is_api and site in ("cross-site", "same-site"))

    # ---- routing -------------------------------------------------------
    def do_GET(self):
        if not self.from_our_page():
            return self.send_error(403)
        parsed = urlparse(self.path)
        route = parsed.path

        if route == "/" or route == "/index.html":
            return self.serve_index()
        if route == "/api/state":
            return self.api_state()
        if route == "/api/image":
            return self.api_image(parse_qs(parsed.query))
        if route == "/api/folder-image":
            return self.api_folder_image(parse_qs(parsed.query))
        self.send_error(404)

    def do_POST(self):
        if not self.from_our_page():
            return self.send_error(403)
        route = urlparse(self.path).path
        if route == "/api/pick-folders":
            return self.api_pick_folders()
        if route == "/api/set-folders":
            return self.api_set_folders()
        if route == "/api/move":
            return self.api_move()
        if route == "/api/undo":
            return self.api_undo()
        if route == "/api/new-folder":
            return self.api_new_folder()
        if route == "/api/open-folder":
            return self.api_open_folder()
        self.send_error(404)

    # ---- pages ---------------------------------------------------------
    def serve_index(self):
        try:
            with open(INDEX_PATH, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(500, "index.html not found next to photo_sorter.py")
            return
        # Tell the page to use this server instead of the browser's own file access.
        body = body.replace(b'name="photo-sorter-backend" content="browser"',
                            b'name="photo-sorter-backend" content="python"')
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- API -----------------------------------------------------------
    def api_state(self):
        cfg = load_config()
        source = cfg.get("source", "")
        dest_parent = cfg.get("destParent", "")
        state = {
            "source": source,
            "destParent": dest_parent,
            "sourceValid": bool(source) and os.path.isdir(source),
            "destParentValid": bool(dest_parent) and os.path.isdir(dest_parent),
            "photos": list_media(source) if source and os.path.isdir(source) else [],
            "folders": folders_payload(dest_parent, source) if dest_parent and os.path.isdir(dest_parent) else [],
            "canUndo": len(UNDO_STACK) > 0,
            "converters": {"heic": HEIF_OK, "raw": RAW_OK},
            "canPick": TK_OK,
        }
        self.send_json(state)

    def serve_media_file(self, path):
        """Stream an image or video, honoring HTTP Range requests.

        Range support lets the browser seek within videos and avoids loading a
        large file fully into memory. Data is streamed in 64 KB chunks.
        """
        ext = os.path.splitext(path)[1].lower()
        ctype = CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            size = os.path.getsize(path)
        except OSError:
            return self.send_error(404)

        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            try:
                spec = rng.split("=", 1)[1].split(",")[0].strip()
                s, _, e = spec.partition("-")
                if s == "":
                    # Suffix form: bytes=-N means the last N bytes.
                    start, end = max(0, size - int(e)), size - 1
                else:
                    start = int(s)
                    end = int(e) if e else size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            except ValueError:
                start, end, status = 0, size - 1, 200

        length = end - start + 1
        try:
            f = open(path, "rb")
        except OSError:
            return self.send_error(404)
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break  # Browser cancelled (e.g. seeked or moved on).
                remaining -= len(chunk)
        finally:
            f.close()

    def serve_bytes(self, data, ctype):
        """Send an in-memory blob (e.g. a converted JPEG)."""
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_photo(self, path, max_dim=None):
        """Serve a photo/video: convert HEIC/RAW to JPEG, otherwise stream as-is."""
        if needs_convert(path):
            data = convert_to_jpeg(path, max_dim=max_dim)
            if data is None:
                return self.send_error(415)  # can't convert -> UI shows a note
            return self.serve_bytes(data, "image/jpeg")
        self.serve_media_file(path)

    def api_image(self, query):
        cfg = load_config()
        source = cfg.get("source", "")
        name = (query.get("name") or [""])[0]
        if not source or not name:
            return self.send_error(404)
        path = os.path.join(source, name)
        if not within(source, path) or not os.path.isfile(path):
            return self.send_error(404)
        self.serve_photo(path)

    def api_folder_image(self, query):
        """Serve a representative thumbnail for a destination subfolder."""
        cfg = load_config()
        dest_parent = cfg.get("destParent", "")
        folder = (query.get("folder") or [""])[0]
        if not dest_parent or not folder:
            return self.send_error(404)
        folder_dir = os.path.join(dest_parent, folder)
        if not within(dest_parent, folder_dir) or not os.path.isdir(folder_dir):
            return self.send_error(404)
        cover = folder_cover(folder_dir)
        if not cover:
            return self.send_error(404)
        # Downscale thumbnails to keep folder buttons light and fast.
        self.serve_photo(os.path.join(folder_dir, cover), max_dim=400)

    def api_pick_folders(self):
        """Open native dialogs to choose the FROM folder, then the TO folder."""
        if not TK_OK:
            return self.send_json({"ok": False, "error": "Folder dialogs unavailable."}, status=400)

        cfg = load_config()
        # Start each dialog near the last-used location for convenience.
        start = cfg.get("source") or cfg.get("destParent") or None

        source = pick_directory("Choose the FROM folder - the photos/videos to sort", start)
        if not source:
            return self.send_json({"ok": False, "cancelled": True, "stage": "source"})

        dest_parent = pick_directory(
            "Choose the TO folder - its subfolders are where photos go", source)
        if not dest_parent:
            return self.send_json({"ok": False, "cancelled": True, "stage": "dest"})

        save_config({"source": source, "destParent": dest_parent})
        with UNDO_LOCK:
            UNDO_STACK.clear()
        self.api_state()

    def api_set_folders(self):
        data = self.read_body()
        source = os.path.normpath(data.get("source", "").strip()) if data.get("source", "").strip() else ""
        dest_parent = os.path.normpath(data.get("destParent", "").strip()) if data.get("destParent", "").strip() else ""

        errors = {}
        if not source or not os.path.isdir(source):
            errors["source"] = "Not a valid folder."
        if not dest_parent or not os.path.isdir(dest_parent):
            errors["destParent"] = "Not a valid folder."
        if errors:
            return self.send_json({"ok": False, "errors": errors}, status=400)

        save_config({"source": source, "destParent": dest_parent})
        # New session: clear undo history (paths may no longer apply).
        with UNDO_LOCK:
            UNDO_STACK.clear()
        self.api_state()

    def api_move(self):
        data = self.read_body()
        cfg = load_config()
        source = cfg.get("source", "")
        dest_parent = cfg.get("destParent", "")
        name = data.get("name", "")
        folder = data.get("folder", "")

        src_path = os.path.join(source, name)
        dest_dir = os.path.join(dest_parent, folder)

        if not within(source, src_path) or not os.path.isfile(src_path):
            return self.send_json({"ok": False, "error": "Photo not found."}, status=400)
        if not within(dest_parent, dest_dir) or not os.path.isdir(dest_dir):
            return self.send_json({"ok": False, "error": "Destination folder not found."}, status=400)

        dest_path = unique_destination(dest_dir, name)
        try:
            shutil.move(src_path, dest_path)
        except (OSError, shutil.Error) as e:
            return self.send_json({"ok": False, "error": str(e)}, status=500)

        with UNDO_LOCK:
            UNDO_STACK.append((dest_path, src_path))
        self.send_json({"ok": True, "movedTo": folder, "canUndo": True,
                        "folders": folders_payload(dest_parent, source)})

    def api_undo(self):
        with UNDO_LOCK:
            if not UNDO_STACK:
                return self.send_json({"ok": False, "error": "Nothing to undo."}, status=400)
            dest_path, src_path = UNDO_STACK.pop()
        if not os.path.isfile(dest_path):
            return self.send_json({"ok": False, "error": "The moved file is no longer where it was put."}, status=400)
        # Restore under its original name (avoid clobbering if something reappeared).
        restore_path = src_path
        if os.path.exists(restore_path):
            restore_path = unique_destination(os.path.dirname(src_path), os.path.basename(src_path))
        try:
            shutil.move(dest_path, restore_path)
        except (OSError, shutil.Error) as e:
            with UNDO_LOCK:
                UNDO_STACK.append((dest_path, src_path))
            return self.send_json({"ok": False, "error": str(e)}, status=500)
        self.send_json({"ok": True, "restored": os.path.basename(restore_path), "canUndo": len(UNDO_STACK) > 0})

    def api_new_folder(self):
        data = self.read_body()
        cfg = load_config()
        dest_parent = cfg.get("destParent", "")
        name = (data.get("name", "") or "").strip()

        if not dest_parent or not os.path.isdir(dest_parent):
            return self.send_json({"ok": False, "error": "Destination parent not set."}, status=400)
        # Reject path separators and other unsafe characters in a new folder name.
        if not name or any(c in name for c in '\\/:*?"<>|') or name in (".", ".."):
            return self.send_json({"ok": False, "error": "Invalid folder name."}, status=400)

        new_dir = os.path.join(dest_parent, name)
        if not within(dest_parent, new_dir):
            return self.send_json({"ok": False, "error": "Invalid folder name."}, status=400)
        try:
            os.makedirs(new_dir, exist_ok=True)
        except OSError as e:
            return self.send_json({"ok": False, "error": str(e)}, status=500)
        self.send_json({"ok": True, "folders": folders_payload(dest_parent, cfg.get("source", ""))})

    def api_open_folder(self):
        """Open a destination subfolder (or the source folder) in the OS file browser."""
        data = self.read_body()
        cfg = load_config()
        which = data.get("which", "dest")
        if which == "source":
            target = cfg.get("source", "")
        else:
            dest_parent = cfg.get("destParent", "")
            folder = (data.get("name", "") or "").strip()
            target = os.path.join(dest_parent, folder) if dest_parent and folder else dest_parent
            if dest_parent and not within(dest_parent, target):
                return self.send_json({"ok": False, "error": "Invalid folder."}, status=400)
        if not target or not os.path.isdir(target):
            return self.send_json({"ok": False, "error": "Folder not found."}, status=400)
        try:
            if sys.platform == "win32":
                os.startfile(target)  # noqa: S606 - local, validated path
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except OSError as e:
            return self.send_json({"ok": False, "error": str(e)}, status=500)
        self.send_json({"ok": True})


def find_free_port(preferred=8756):
    """Try the preferred port, otherwise let the OS choose a free one."""
    for port in (preferred, 0):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            chosen = s.getsockname()[1]
            s.close()
            return chosen
        except OSError:
            s.close()
    return preferred


def main():
    port = find_free_port()
    url = f"http://127.0.0.1:{port}/"
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("=" * 52)
    print("  Photo Sorter is running.")
    print(f"  Open this in your browser:  {url}")
    print("  Close this window (or press Ctrl+C) to stop.")
    print("=" * 52)
    # Open the browser shortly after the server starts listening.
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Photo Sorter. Bye!")
        server.shutdown()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--pick-folder":
        run_folder_dialog(sys.argv[2], sys.argv[3])
    else:
        main()
