#!/usr/bin/env python3
"""Inkfall: a local manga / webtoon reader. Python 3.8+, standard library only.

    python inkfall.py [library_folder] [--port 8000]

Library layout (names are sorted naturally, so 2 comes before 10):

    library/
        Some Series/
            cover.jpg            optional; otherwise the first page is used
            Chapter 1/           a folder of images ...
                1.jpg
                2.jpg
            Chapter 2.cbz        ... or a .cbz / .zip archive

Reading progress is kept in the browser (localStorage), not on disk.
"""

import argparse
import json
import lzma
import os
import re
import shutil
import socket
import sys
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

IMAGE_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
    ".avif": "image/avif", ".bmp": "image/bmp",
    # .svg is left out on purpose: it can contain scripts.
}
ARCHIVE_EXTS = {".cbz", ".zip"}
MAX_ARCHIVED_PAGE = 256 * 1024 * 1024  # refuse absurd (zip bomb) members
ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError,
                  RuntimeError, NotImplementedError, ValueError, OSError)


class NotFound(Exception):
    """The series, chapter or page does not exist in the library."""


class Unreadable(Exception):
    """The chapter exists but cannot be opened."""


# ---------------------------------------------------------------- helpers

def ext_of(name):
    return os.path.splitext(name)[1].lower()


def natural_key(name):
    """'ch 2' < 'ch 10'. Digits compare by length, then text, so numbers of
    any size work without int()."""
    parts = re.split(r"([0-9]+)", name.casefold())
    for i in range(1, len(parts), 2):
        digits = parts[i].lstrip("0")
        parts[i] = (len(digits), digits)
    return parts


def file_key(path):
    """Natural key without the extension, so '10.cbz' sorts before '10.5.cbz'."""
    folders = path.split("/")
    folders[-1] = os.path.splitext(folders[-1])[0]
    return [natural_key(p) for p in folders], path


def image_size(stream):
    """(width, height) from an image header, or None. Only uses .read()."""
    head = stream.read(32)
    size = None
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        size = (int.from_bytes(head[16:20], "big"),
                int.from_bytes(head[20:24], "big"))
    elif head[:6] in (b"GIF87a", b"GIF89a"):
        size = (int.from_bytes(head[6:8], "little"),
                int.from_bytes(head[8:10], "little"))
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        kind = head[12:16]
        if kind == b"VP8X":
            size = (int.from_bytes(head[24:27], "little") + 1,
                    int.from_bytes(head[27:30], "little") + 1)
        elif kind == b"VP8L":
            bits = int.from_bytes(head[21:25], "little")
            size = ((bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1)
        elif kind == b"VP8 ":
            size = (int.from_bytes(head[26:28], "little") & 0x3FFF,
                    int.from_bytes(head[28:30], "little") & 0x3FFF)
    elif head[:2] == b"\xff\xd8":
        size = jpeg_size(head[2:], stream)
    return size if size and size[0] > 0 and size[1] > 0 else None


def jpeg_size(buffered, stream):
    data, pos = bytearray(buffered), 0

    def take(count):
        nonlocal pos
        missing = pos + count - len(data)
        if missing > 0:
            data.extend(stream.read(missing))
        chunk = bytes(data[pos:pos + count])
        pos += count
        if len(chunk) < count:
            raise EOFError
        return chunk

    try:
        while pos < 4 * 1024 * 1024:
            if take(1) != b"\xff":
                return None
            marker = take(1)[0]
            while marker == 0xFF:
                marker = take(1)[0]
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                continue
            if marker in (0xD9, 0xDA):
                return None
            length = int.from_bytes(take(2), "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                frame = take(5)
                return (int.from_bytes(frame[3:5], "big"),
                        int.from_bytes(frame[1:3], "big"))
            take(max(length - 2, 0))
    except EOFError:
        pass
    return None


# ---------------------------------------------------------------- library

class Library:
    """Read-only view of the library folder.

    Names coming from a request are never joined into a path directly. They
    must equal a name found by listing the parent folder, and the result must
    still resolve to somewhere inside the library.
    """

    def __init__(self, root):
        self.root = os.path.realpath(root)

    def _inside(self, path):
        root = os.path.normcase(self.root)
        real = os.path.normcase(os.path.realpath(path))
        try:
            return os.path.commonpath([root, real]) == root
        except ValueError:  # different drives
            return False

    def _entries(self, folder):
        """Visible entries of a folder, without links that leave the library."""
        found = []
        with os.scandir(folder) as scan:
            for entry in scan:
                if entry.name.startswith(".") or entry.name == "__MACOSX":
                    continue
                try:
                    entry.name.encode("utf-8")
                    info = entry.stat(follow_symlinks=False)
                    # 0x400 = reparse point: Windows junctions and symlinks
                    link = (entry.is_symlink()
                            or getattr(info, "st_file_attributes", 0) & 0x400)
                    if link and not self._inside(entry.path):
                        continue
                except (OSError, UnicodeEncodeError):
                    continue
                found.append(entry)
        return found

    def _find(self, folder, name):
        for entry in self._entries(folder):
            if entry.name == name and self._inside(entry.path):
                return entry
        raise NotFound

    def _images(self, folder):
        files = [e for e in self._entries(folder)
                 if ext_of(e.name) in IMAGE_TYPES and e.is_file()]
        return sorted(files, key=lambda e: file_key(e.name))

    def _chapters(self, folder):
        found = []
        for entry in self._entries(folder):
            try:
                if entry.is_dir():
                    if any(ext_of(e.name) in IMAGE_TYPES
                           for e in self._entries(entry.path)):
                        found.append((natural_key(entry.name), entry.name,
                                      entry.name))
                elif ext_of(entry.name) in ARCHIVE_EXTS:
                    title = os.path.splitext(entry.name)[0]
                    found.append((natural_key(title), entry.name, title))
            except OSError:
                continue
        found.sort()
        return [{"id": name, "title": title} for _, name, title in found]

    def _series_folder(self, series):
        entry = self._find(self.root, series)
        if not entry.is_dir():
            raise NotFound
        return entry.path

    def _chapter(self, series, chapter):
        """(path, is_archive) of a chapter."""
        entry = self._find(self._series_folder(series), chapter)
        if entry.is_dir():
            return entry.path, False
        if ext_of(entry.name) in ARCHIVE_EXTS:
            return entry.path, True
        raise NotFound

    @staticmethod
    def _members(archive):
        members = [i for i in archive.infolist()
                   if not i.is_dir() and ext_of(i.filename) in IMAGE_TYPES
                   and not any(p.startswith(".") or p == "__MACOSX"
                               for p in i.filename.split("/"))]
        if any(i.flag_bits & 1 for i in members):
            raise Unreadable("This archive is password protected.")
        return sorted(members, key=lambda i: file_key(i.filename))

    def series_list(self):
        result = []
        for entry in self._entries(self.root):
            try:
                chapters = self._chapters(entry.path) if entry.is_dir() else []
            except OSError:
                continue
            if chapters:
                result.append({"name": entry.name,
                               "chapters": [c["id"] for c in chapters]})
        return sorted(result, key=lambda s: (natural_key(s["name"]), s["name"]))

    def series(self, name):
        return {"name": name, "chapters": self._chapters(self._series_folder(name))}

    def pages(self, series, chapter):
        """[[width, height] or None, ...] for each page, in reading order."""
        path, is_archive = self._chapter(series, chapter)
        sizes = []
        if not is_archive:
            for entry in self._images(path):
                try:
                    with open(entry.path, "rb") as stream:
                        sizes.append(image_size(stream))
                except OSError:
                    sizes.append(None)
            return sizes
        try:
            with zipfile.ZipFile(path) as archive:
                for member in self._members(archive):
                    try:
                        with archive.open(member) as stream:
                            sizes.append(image_size(stream))
                    except ARCHIVE_ERRORS:
                        sizes.append(None)
        except ARCHIVE_ERRORS:
            raise Unreadable("This archive is damaged or not a real zip file.")
        return sizes

    def page(self, series, chapter, index):
        """(content type, etag, opener) for one page. opener() returns a file
        path, or the bytes of an archived image."""
        path, is_archive = self._chapter(series, chapter)
        if not is_archive:
            images = self._images(path)
            if not 0 <= index < len(images):
                raise NotFound
            return self._file(images[index])
        info = os.stat(path)

        try:
            with zipfile.ZipFile(path) as archive:
                members = self._members(archive)
        except ARCHIVE_ERRORS:
            raise Unreadable("This archive is damaged or not a real zip file.")
        if not 0 <= index < len(members):
            raise NotFound
        member = members[index]

        def read():
            if member.file_size > MAX_ARCHIVED_PAGE:
                raise Unreadable("This page is too large.")
            try:
                with zipfile.ZipFile(path) as archive:
                    return archive.read(member)
            except ARCHIVE_ERRORS:
                raise Unreadable("This page is damaged.")

        etag = '"%x-%x-%d"' % (info.st_mtime_ns, info.st_size, index)
        return IMAGE_TYPES[ext_of(member.filename)], etag, read

    def _file(self, entry):
        if not self._inside(entry.path):
            raise NotFound
        info = os.stat(entry.path)
        etag = '"%x-%x"' % (info.st_mtime_ns, info.st_size)
        return IMAGE_TYPES[ext_of(entry.name)], etag, lambda: entry.path

    def cover(self, series):
        folder = self._series_folder(series)
        for entry in self._images(folder):
            if os.path.splitext(entry.name)[0].lower() in ("cover", "folder"):
                return self._file(entry)
        for chapter in self._chapters(folder):
            try:
                return self.page(series, chapter["id"], 0)
            except (NotFound, Unreadable, OSError):
                continue  # empty or damaged chapter: try the next one
        raise NotFound


# ---------------------------------------------------------------- server

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy":
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'",
}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR would let two programs share the same port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, port, library):
        self.library = library
        super().__init__(("127.0.0.1", port), Handler)
        port = self.server_address[1]
        self.allowed_hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
        if port == 80:
            self.allowed_hosts |= {"127.0.0.1", "localhost"}

    def server_bind(self):
        # Skips HTTPServer.server_bind, whose reverse DNS lookup can be slow.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   socket.SO_EXCLUSIVEADDRUSE, 1)
        elif self.allow_reuse_address:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):
        # A browser dropping a connection mid-image is normal.
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Inkfall"
    sys_version = ""
    timeout = 60

    def do_GET(self):
        # No endpoint takes a body; never let one be read as another request.
        if self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding"):
            self.close_connection = True

        # Host check: stops DNS rebinding, where a website points its own
        # domain at 127.0.0.1 to read from this server.
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in self.server.allowed_hosts:
            return self.send_problem(403, "Forbidden host")

        path, _, query = self.path.partition("?")
        try:
            args = {k: v[0] for k, v in
                    parse_qs(query, keep_blank_values=True, errors="strict").items()}
            self.route(path, args)
        except (NotFound, FileNotFoundError, NotADirectoryError):
            self.send_problem(404, "Not found")
        except Unreadable as error:
            self.send_problem(422, str(error))
        except (KeyError, ValueError):
            self.send_problem(400, "Bad request")
        except PermissionError:
            self.send_problem(403, "The system denied access to this file.")

    do_HEAD = do_GET

    def route(self, path, args):
        library = self.server.library
        if path in ASSETS:
            content_type, text = ASSETS[path]
            self.send_body(200, content_type, text.encode("utf-8"))
        elif path == "/api/library":
            self.send_json(200, library.series_list())
        elif path == "/api/series":
            self.send_json(200, library.series(args["s"]))
        elif path == "/api/pages":
            self.send_json(200, library.pages(args["s"], args["c"]))
        elif path == "/page":
            self.send_image(*library.page(args["s"], args["c"], int(args["p"])))
        elif path == "/cover":
            self.send_image(*library.cover(args["s"]))
        else:
            raise NotFound

    def start(self, status, headers):
        self.send_response(status)
        for name, value in {**SECURITY_HEADERS, **headers}.items():
            self.send_header(name, value)
        self.end_headers()

    def send_body(self, status, content_type, body, headers=None):
        self.start(status, {"Content-Type": content_type,
                            "Content-Length": str(len(body)),
                            "Cache-Control": "no-store", **(headers or {})})
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, value):
        self.send_body(status, "application/json", json.dumps(value).encode())

    def send_problem(self, status, message):
        self.send_json(status, {"error": message})

    def send_image(self, content_type, etag, opener):
        caching = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if self.headers.get("If-None-Match") == etag:
            return self.start(304, caching)
        source = opener()
        if isinstance(source, bytes):
            return self.send_body(200, content_type, source, caching)
        with open(source, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            self.start(200, {"Content-Type": content_type,
                             "Content-Length": str(size), **caching})
            if self.command != "HEAD":
                shutil.copyfileobj(stream, self.wfile, 256 * 1024)

    def log_request(self, code="-", size="-"):
        pass  # keep the terminal quiet; real errors are still printed


# ---------------------------------------------------------------- interface

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#0f0c16">
<title>Inkfall</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%239a6bff'/%3E%3Cpath d='M8 8h7v16H8zM17 8h7v7h-7zM17 17h7v7h-7z' fill='%230f0c16'/%3E%3C/svg%3E">
<link rel="stylesheet" href="/app.css">
</head>
<body>
<header id="bar"></header>
<main id="main"></main>
<noscript>This reader needs JavaScript.</noscript>
<script src="/app.js"></script>
</body>
</html>
"""

CSS = r"""
:root {
  --ink: #0f0c16; --panel: #1a1624; --raised: #241e33; --line: #332b47;
  --text: #efeaf9; --muted: #a79dbd; --accent: #9a6bff; --glow: #c3a8ff;
  --display: "Bahnschrift", "Avenir Next Condensed", "DIN Condensed", "Roboto Condensed", "Arial Narrow", sans-serif;
  --body: "Segoe UI Variable Text", "Segoe UI", "Avenir Next", "Noto Sans", system-ui, sans-serif;
  --gutter: clamp(14px, 4vw, 48px);
}
* { box-sizing: border-box; }
html { background: var(--ink); -webkit-text-size-adjust: 100%; }
body { margin: 0; min-height: 100vh; color: var(--text); font: 16px/1.5 var(--body); }
a { color: inherit; text-decoration: none; }
button, select, input { font: inherit; color: inherit; }
button, select { cursor: pointer; }
h1, h2 { font-family: var(--display); font-stretch: condensed; line-height: 1.05; margin: 0; overflow-wrap: anywhere; }
:focus-visible { outline: 2px solid var(--glow); outline-offset: 2px; }
[hidden] { display: none !important; }

/* header */
#bar {
  position: sticky; top: 0; z-index: 10; display: flex; align-items: center; gap: 10px;
  min-height: 60px; padding: 8px var(--gutter);
  background: rgba(15, 12, 22, .94); border-bottom: 1px solid var(--line);
  transition: transform .25s ease;
}
.bar-hidden #bar:not(:has(:focus-visible)) { transform: translateY(-101%); }
.brand { font: 700 22px var(--display); font-stretch: condensed; }
.brand::before {
  content: ""; display: inline-block; width: 14px; height: 18px; margin-right: 10px;
  vertical-align: -2px; border-radius: 4px; background: var(--accent);
}
.crumb { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }

.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  min-width: 44px; min-height: 44px; padding: 0 14px; flex: none;
  background: var(--raised); border: 1px solid var(--line); border-radius: 12px; font-weight: 600;
}
.btn:hover:not(:disabled) { border-color: var(--accent); }
.btn:disabled { opacity: .35; cursor: default; }
.btn.main { background: var(--accent); border-color: var(--accent); color: #150a2e; padding: 0 22px; min-height: 50px; max-width: 100%; flex: 0 1 auto; }
.btn.main:hover { background: var(--glow); }

/* library */
.wrap { max-width: 1400px; margin: 0 auto; padding: 32px var(--gutter) 72px; }
.tone { position: relative; }
.tone::before { /* screentone dots, as printed in manga */
  content: ""; position: absolute; inset: 0 0 auto 0; height: 300px; z-index: -1; pointer-events: none;
  background: radial-gradient(circle, var(--accent) 1.6px, transparent 2px) 0 0 / 11px 11px;
  -webkit-mask-image: linear-gradient(205deg, rgba(0,0,0,.5), transparent 55%);
  mask-image: linear-gradient(205deg, rgba(0,0,0,.5), transparent 55%);
}
.shelf { display: flex; flex-wrap: wrap; align-items: end; justify-content: space-between; gap: 18px; margin-bottom: 28px; }
.shelf h1 { font-size: clamp(38px, 7vw, 64px); }
.sub { color: var(--muted); margin: 6px 0 0; }
.search {
  width: min(100%, 360px); min-height: 48px; padding: 0 18px; border-radius: 14px;
  background: var(--panel); border: 1px solid var(--line);
}
.search::placeholder { color: var(--muted); }
.grid { display: grid; gap: 18px; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); }
.card {
  display: flex; flex-direction: column; overflow: hidden; border-radius: 18px;
  background: var(--panel); border: 1px solid var(--line);
  transition: transform .18s ease, border-color .18s ease;
}
.card:hover { transform: translateY(-4px); border-color: var(--accent); }
.cover { position: relative; aspect-ratio: 2 / 3; background: var(--raised); overflow: hidden; }
.cover img { width: 100%; height: 100%; object-fit: cover; object-position: top; display: block; }
.cover .letter { position: absolute; inset: 0; display: grid; place-items: center; font: 700 72px var(--display); color: var(--accent); }
.info { padding: 12px 14px 14px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.info strong { line-height: 1.25; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.info span { color: var(--muted); font-size: 14px; margin-top: auto; }
.meter { height: 4px; border-radius: 4px; background: var(--line); overflow: hidden; }
.meter i { display: block; height: 100%; width: 0; background: var(--accent); }
.note { padding: 40px 24px; text-align: center; color: var(--muted); background: var(--panel); border: 1px solid var(--line); border-radius: 18px; }
.note h2 { color: var(--text); font-size: 26px; margin-bottom: 8px; }
.note p { margin: 0 0 16px; overflow-wrap: anywhere; }

/* series */
.series { display: grid; grid-template-columns: 240px minmax(0, 1fr); gap: 36px; max-width: 1080px; }
.series .cover { border-radius: 18px; border: 1px solid var(--line); align-self: start; }
.series h1 { font-size: clamp(32px, 5vw, 52px); }
.series .meter { max-width: 320px; margin: 14px 0 20px; }
.chapters { list-style: none; margin: 28px 0 0; padding: 0; display: grid; gap: 8px; }
.chapters li { display: flex; background: var(--panel); border: 1px solid var(--line); border-radius: 14px; overflow: hidden; }
.chapters li:hover { border-color: var(--accent); }
.chapters a { flex: 1; min-width: 0; display: flex; justify-content: space-between; gap: 12px; padding: 13px 16px; }
.chapters a span:first-child { overflow-wrap: anywhere; }
.chapters small { color: var(--glow); font-size: 14px; white-space: nowrap; }
.chapters .read a { color: var(--muted); }
.chapters button { width: 54px; flex: none; display: grid; place-items: center; border: 0; background: none; }
.chapters button i { width: 24px; height: 24px; border-radius: 8px; border: 2px solid #6b6085; display: grid; place-items: center; font: 700 14px/1 var(--body); color: transparent; }
.chapters button:hover i { border-color: var(--glow); }
.chapters .read button i { background: var(--accent); border-color: var(--accent); color: #150a2e; }
.chapters a:focus-visible, .chapters button:focus-visible { outline-offset: -3px; border-radius: 14px; }

/* reader */
.bar-read .crumb { flex: 0 1 240px; margin-right: auto; }
.pick { flex: 0 1 300px; min-width: 0; min-height: 44px; padding: 0 10px; background: var(--raised); border: 1px solid var(--line); border-radius: 12px; text-overflow: ellipsis; }
.pick option { background: var(--panel); }
.width { display: flex; align-items: center; gap: 10px; color: var(--muted); font-size: 14px; }
.width input { width: 140px; height: 32px; accent-color: var(--accent); }
.width output { width: 52px; font-variant-numeric: tabular-nums; }
#progress { position: fixed; z-index: 11; left: 0; right: 0; bottom: 0; height: 4px; background: rgba(51, 43, 71, .8); }
#progress i { display: block; height: 100%; background: var(--accent); transform-origin: left; transform: scaleX(0); }
#count {
  position: fixed; z-index: 11; right: 14px; bottom: 16px; padding: 5px 12px; border-radius: 10px;
  background: rgba(15, 12, 22, .88); border: 1px solid var(--line); font-size: 14px; font-variant-numeric: tabular-nums;
  transition: opacity .25s; pointer-events: none;
}
.bar-hidden #count { opacity: 0; }
.pages { width: min(100%, var(--page-width, 800px)); margin: 0 auto; }
.page { background: var(--panel); }
.page img { display: block; width: 100%; height: auto; }
.page.broken { min-height: 260px; display: grid; place-items: center; color: var(--muted); border: 1px solid var(--line); border-radius: 14px; }
.end { max-width: 560px; margin: 0 auto; padding: 56px 16px 96px; text-align: center; }
.end h2 { font-size: 30px; margin-bottom: 20px; }
.end div { display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; }
.end .btn { min-height: 50px; }

@media (max-width: 860px) {
  .bar-read { flex-wrap: wrap; gap: 8px; }
  .bar-read .crumb { display: none; }
  .bar-read .pick { flex: 1 1 0; }
  .bar-read .btn { padding: 0 10px; }
  .width { flex: 1 0 100%; }
  .width input { flex: 1; }
}
@media (max-width: 680px) {
  .wrap { padding-top: 22px; }
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  .search { width: 100%; }
  .series { grid-template-columns: 1fr; gap: 20px; }
  .series .cover { width: 150px; }
}
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
"""

JS = r"""
'use strict';
const bar = document.getElementById('bar');
const main = document.getElementById('main');

/* ---------- small helpers ---------- */
function h(tag, props, ...kids) {           // text always goes in as text, never as HTML
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k in el) el[k] = v; else el.setAttribute(k, v);
  }
  el.append(...kids.filter(k => k != null));
  return el;
}
const enc = encodeURIComponent;
const seriesUrl = s => '#/series/' + enc(s);
const readUrl = (s, c) => '#/read/' + enc(s) + '/' + enc(c);
const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n));
const fold = s => s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();

async function api(path) {
  let res;
  try { res = await fetch(path); }
  catch { throw new Error('The reader is not running. Start inkfall.py again.'); }
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || 'Something went wrong.');
  return data;
}

/* ---------- progress, one localStorage entry per series ----------
   { read: {chapterId: 1}, pos: {chapterId: {p, f, n, done}}, last: chapterId }
   p = page index, f = how far down that page (0..1), n = number of pages.
   Page + fraction stays correct when the page width or window changes. */
const store = {
  get(series) {
    let v = null;
    try { v = JSON.parse(localStorage.getItem('manga:' + series)); } catch {}
    return Object.assign({ read: {}, pos: {}, last: null }, v);
  },
  edit(series, change) {                    // re-reads first, so two tabs do not undo each other
    const v = this.get(series);
    change(v);
    try { localStorage.setItem('manga:' + series, JSON.stringify(v)); } catch {}
    return v;
  },
  width() { try { return Number(localStorage.getItem('manga-width')) || 800; } catch { return 800; } },
  setWidth(px) { try { localStorage.setItem('manga-width', px); } catch {} },
};

function continueTarget(chapters, st) {
  const at = chapters.findIndex(c => c.id === st.last);
  if (at >= 0) {
    const pos = st.pos[st.last];
    if (!(pos && pos.done)) return { chapter: chapters[at], label: 'Continue', page: pos ? pos.p + 1 : 1 };
    const later = chapters.slice(at + 1).find(c => !st.read[c.id]);
    if (later) return { chapter: later, label: 'Continue' };
  }
  const unread = chapters.find(c => !st.read[c.id]);
  if (unread) return { chapter: unread, label: at >= 0 || Object.keys(st.read).length ? 'Continue' : 'Start reading' };
  return { chapter: chapters[0], label: 'Read again' };
}

/* ---------- shared pieces ---------- */
function cover(name) {
  const box = h('div', { className: 'cover' });
  const img = h('img', { alt: '', loading: 'lazy', decoding: 'async' });
  img.onerror = () => img.replaceWith(h('div', { className: 'letter' }, [...name][0].toUpperCase()));
  img.src = '/cover?s=' + enc(name);
  box.append(img);
  return box;
}
function meter(done, total) {
  const fill = h('i');
  fill.style.width = (total ? done / total * 100 : 0) + '%';
  return h('div', { className: 'meter' }, fill);
}
function note(title, text, link) {
  return h('div', { className: 'note' }, h('h2', null, title), h('p', null, text), link);
}
const brand = () => h('a', { className: 'brand', href: '#/' }, 'Inkfall');
const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');

/* ---------- header hides while scrolling down ---------- */
let lastY = 0;
const showBar = on => document.body.classList.toggle('bar-hidden', !on);
function jump(y) { window.scrollTo(0, y); lastY = window.scrollY; }   // scrolling by code keeps the header as it is
addEventListener('scroll', () => {
  const y = Math.max(0, window.scrollY);
  if (y < 60) { showBar(true); lastY = y; }
  else if (Math.abs(y - lastY) > 8) { showBar(y < lastY); lastY = y; }
  if (reader) reader.onScroll();
}, { passive: true });

/* ---------- library ---------- */
let homeScroll = 0, homeQuery = '';
async function showLibrary(alive) {
  const all = await api('/api/library');
  if (!alive()) return;
  document.title = 'Inkfall';
  bar.className = '';
  bar.replaceChildren(brand());

  const grid = h('div', { className: 'grid' });
  const status = h('p', { className: 'sub', role: 'status' });
  const none = note('No match', 'No series has that name. Try a shorter search.');
  const cards = all.map(s => {
    const st = store.get(s.name);
    const read = s.chapters.filter(c => st.read[c]).length;
    const el = h('a', { className: 'card', href: seriesUrl(s.name) }, cover(s.name),
      h('div', { className: 'info' }, h('strong', { title: s.name }, s.name),
        h('span', null, read + ' / ' + s.chapters.length + ' read'), meter(read, s.chapters.length)));
    return { el, key: fold(s.name) };
  });
  grid.append(...cards.map(c => c.el));

  const search = h('input', { className: 'search', type: 'search', placeholder: 'Search series', value: homeQuery });
  search.setAttribute('aria-label', 'Search series');
  const filter = () => {
    homeQuery = search.value;
    const q = fold(homeQuery.trim());
    let shown = 0;
    for (const c of cards) { const hit = c.key.includes(q); c.el.hidden = !hit; shown += hit; }
    status.textContent = q ? shown + ' of ' + all.length + ' series' : all.length + ' series';
    none.hidden = shown > 0 || !all.length;
  };
  search.oninput = filter;
  filter();

  main.className = 'tone';
  main.replaceChildren(h('div', { className: 'wrap' },
    h('div', { className: 'shelf' }, h('div', null, h('h1', null, 'Library'), status), all.length ? search : null),
    all.length ? grid : note('No series found', 'Give each series its own folder inside the library, with chapters as image folders or .cbz/.zip files. Then reload this page.'),
    none));
  jump(homeScroll);
}

/* ---------- series ---------- */
async function showSeries(alive, name) {
  const { chapters } = await api('/api/series?s=' + enc(name));
  if (!alive()) return;
  document.title = name;
  bar.className = '';
  bar.replaceChildren(h('a', { className: 'btn', href: '#/' }, '\u2190 Library'), h('span', { className: 'crumb' }, name));
  main.className = 'tone';
  if (!chapters.length) {
    main.replaceChildren(h('div', { className: 'wrap' }, note('No chapters', 'This folder has no image folders or .cbz/.zip files.')));
    return jump(0);
  }

  const summary = h('div');
  const rows = new Map();
  const list = h('ul', { className: 'chapters' }, ...chapters.map(c => {
    const place = h('small');
    const mark = h('button', { type: 'button' }, h('i', null, '\u2713'));
    mark.onclick = () => {
      refresh(store.edit(name, v => {
        if (v.read[c.id]) { delete v.read[c.id]; delete v.pos[c.id]; }
        else { v.read[c.id] = 1; v.pos[c.id] = { p: 0, f: 0, n: 0, done: true }; }
      }));
    };
    const row = h('li', null, h('a', { href: readUrl(name, c.id) }, h('span', null, c.title), place), mark);
    rows.set(c.id, { row, place, mark });
    return row;
  }));

  function refresh(st) {
    const read = chapters.filter(c => st.read[c.id]).length;
    const go = continueTarget(chapters, st);
    summary.replaceChildren(
      h('p', { className: 'sub' }, read + ' of ' + plural(chapters.length, 'chapter') + ' read'),
      meter(read, chapters.length),
      h('a', { className: 'btn main', href: readUrl(name, go.chapter.id) },
        h('span', { className: 'crumb' }, go.label + ': ' + go.chapter.title + (go.page > 1 ? ', page ' + go.page : ''))));
    for (const c of chapters) {
      const { row, place, mark } = rows.get(c.id), pos = st.pos[c.id], isRead = !!st.read[c.id];
      row.classList.toggle('read', isRead);
      mark.title = isRead ? 'Mark as unread' : 'Mark as read';
      mark.setAttribute('aria-label', mark.title + ': ' + c.title);
      place.textContent = pos && !pos.done && pos.n && (pos.p || pos.f) ? 'Page ' + (pos.p + 1) + ' / ' + pos.n : '';
    }
  }
  refresh(store.get(name));
  main.replaceChildren(h('div', { className: 'wrap series' }, cover(name),
    h('div', null, h('h1', null, name), summary, list)));
  jump(0);
}

/* ---------- reader ---------- */
let reader = null;
async function showReader(alive, series, id) {
  const { chapters } = await api('/api/series?s=' + enc(series));
  if (!alive()) return;
  const at = chapters.findIndex(c => c.id === id);
  if (at < 0) throw new Error('This chapter is no longer in the library.');
  const prev = chapters[at - 1], next = chapters[at + 1];
  const open = c => { if (c) location.replace(readUrl(series, c.id)); };  // Back returns to the chapter list

  const st = store.get(series);
  const pick = h('select', { className: 'pick' }, ...chapters.map(c =>
    h('option', { value: c.id, selected: c.id === id }, (st.read[c.id] ? '\u2713 ' : '') + c.title)));
  pick.setAttribute('aria-label', 'Chapter');
  pick.onchange = () => open(chapters[pick.selectedIndex]);
  const arrow = (c, sign, label) => {
    const b = h('button', { className: 'btn', type: 'button', disabled: !c, title: label }, sign);
    b.setAttribute('aria-label', label);
    b.onclick = () => open(c);
    return b;
  };
  const slider = h('input', { type: 'range' });
  const output = h('output');
  bar.className = 'bar-read';
  bar.replaceChildren(
    h('a', { className: 'btn', href: seriesUrl(series), title: 'All chapters', 'aria-label': 'All chapters' }, '\u2190'),
    h('span', { className: 'crumb' }, series),
    arrow(prev, '\u2039', 'Previous chapter'), pick, arrow(next, '\u203a', 'Next chapter'),
    h('label', { className: 'width' }, 'Width', slider, output));
  document.title = chapters[at].title + ' \u00b7 ' + series;
  main.className = '';
  main.replaceChildren();
  jump(0);
  showBar(true);
  reader = { prev: () => open(prev), next: () => open(next), onScroll() {}, onResize() {}, close() {} };

  const query = '?s=' + enc(series) + '&c=' + enc(id);
  let sizes, problem = '';
  try { sizes = await api('/api/pages' + query); }
  catch (e) { sizes = []; problem = e.message; }
  if (!alive()) return;

  const finish = h('div', { className: 'end' },
    h('h2', null, next ? 'End of ' + chapters[at].title : 'You are up to date'),
    h('div', null, next ? h('a', { className: 'btn main', href: readUrl(series, next.id), onclick(e) { e.preventDefault(); open(next); } },
      h('span', { className: 'crumb' }, 'Next: ' + next.title)) : null,
      h('a', { className: 'btn', href: seriesUrl(series) }, 'All chapters')));
  if (!sizes.length) {
    main.replaceChildren(h('div', { className: 'wrap' },
      note('This chapter cannot be shown', problem || 'There are no images in it.')), finish);
    finish.firstChild.hidden = true;
    bar.querySelector('.width').hidden = true;
    return;
  }

  /* pages: known sizes reserve the space, so nothing moves while loading */
  let settling = true;
  const boxes = sizes.map((size, i) => {
    const [w, t] = size || [800, 1200];
    const img = h('img', { alt: 'Page ' + (i + 1), loading: 'lazy', decoding: 'async', width: w, height: t });
    const box = h('div', { className: 'page' }, img);
    if (!size) img.onload = () => { if (settling) restore(pos); };
    img.onerror = () => {
      box.className = 'page broken';
      box.replaceChildren('Page ' + (i + 1) + ' could not be loaded');
    };
    img.src = '/page' + query + '&p=' + i;
    return box;
  });
  const pages = h('div', { className: 'pages' }, ...boxes);
  pages.onclick = () => showBar(document.body.classList.contains('bar-hidden'));
  const fill = h('i');
  const progress = h('div', { id: 'progress', role: 'progressbar', 'aria-label': 'Chapter progress', 'aria-valuemin': 0, 'aria-valuemax': 100 }, fill);
  const count = h('div', { id: 'count' });
  main.replaceChildren(pages, finish, progress, count);

  /* position */
  const saved = st.pos[id];
  let pos = saved && !saved.done
    ? { p: clamp(saved.p, 0, sizes.length - 1), f: saved.f, n: sizes.length, done: false }
    : { p: 0, f: 0, n: sizes.length, done: false };
  let timer = 0;

  function restore(to) {
    if (!to.p && !to.f) return jump(0);
    const r = boxes[to.p].getBoundingClientRect();
    jump(window.scrollY + r.top + to.f * r.height);
  }
  function measure() {
    const all = pages.getBoundingClientRect(), view = innerHeight;
    let p = 0, r = boxes[0].getBoundingClientRect();
    while (p < boxes.length - 1 && r.bottom <= 1) r = boxes[++p].getBoundingClientRect();
    const ended = all.bottom <= view + 40;
    pos = { p, f: r.height ? clamp(-r.top / r.height, 0, 1) : 0, n: sizes.length, done: pos.done || ended };
    if (window.scrollY < 1) pos.f = 0;

    const part = ended ? 1 : clamp(-all.top / Math.max(1, all.height - view), 0, 1);
    fill.style.transform = 'scaleX(' + part + ')';
    progress.setAttribute('aria-valuenow', Math.round(part * 100));
    let mid = p;
    while (mid < boxes.length - 1 && boxes[mid].getBoundingClientRect().bottom < view / 2) mid++;
    count.textContent = (ended ? sizes.length : mid + 1) + ' / ' + sizes.length;
  }
  function save() {
    clearTimeout(timer); timer = 0;
    store.edit(series, v => {
      v.last = id;
      v.pos[id] = pos;
      if (pos.done) v.read[id] = 1;
    });
  }

  /* width */
  function applyWidth() {
    slider.min = 240; slider.max = Math.max(260, Math.min(1600, document.documentElement.clientWidth)); slider.step = 1;
    const px = Math.min(store.width(), slider.max);
    slider.value = px;
    output.textContent = px + ' px';
    pages.style.setProperty('--page-width', px + 'px');
  }
  slider.oninput = () => {
    const keep = pos;
    store.setWidth(slider.value);
    applyWidth();
    restore(keep);
    measure();
  };
  slider.onpointerup = () => slider.blur();       // gives the arrow keys back to the reader

  let viewWidth = innerWidth, frame = 0;
  reader.onScroll = () => {
    if (!frame) frame = requestAnimationFrame(() => {
      frame = 0;
      if (!alive()) return;
      measure();
      if (!timer) timer = setTimeout(save, 250);
    });
  };
  reader.onResize = () => {
    if (innerWidth === viewWidth) return;         // phone address bar sliding away
    viewWidth = innerWidth;
    const keep = pos;
    applyWidth(); restore(keep); measure();
  };
  reader.settle = () => { settling = false; };
  reader.close = () => { cancelAnimationFrame(frame); save(); };

  applyWidth();
  restore(pos);
  measure();
  save();
}

for (const type of ['wheel', 'touchstart', 'pointerdown', 'keydown']) {
  addEventListener(type, () => { if (reader && reader.settle) reader.settle(); }, { passive: true });
}
addEventListener('resize', () => { if (reader) reader.onResize(); });
addEventListener('pagehide', () => { if (reader) reader.close(); });
document.addEventListener('visibilitychange', () => { if (document.hidden && reader) reader.close(); });
addEventListener('keydown', e => {
  if (!reader || e.repeat || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
  if (e.target.closest && e.target.closest('select, input')) return;
  if (e.key === 'ArrowLeft') { e.preventDefault(); reader.prev(); }
  if (e.key === 'ArrowRight') { e.preventDefault(); reader.next(); }
});

/* ---------- routing ---------- */
let visit = 0, where = '';
async function route() {
  const mine = ++visit;
  const alive = () => mine === visit;
  if (reader) { reader.close(); reader = null; }
  if (where === 'library') homeScroll = lastY;
  let parts = [];
  try { parts = location.hash.replace(/^#\/?/, '').split('/').map(decodeURIComponent); } catch {}
  where = parts[0] === 'series' || parts[0] === 'read' ? parts[0] : 'library';
  try {
    if (where === 'read') await showReader(alive, parts[1] || '', parts[2] || '');
    else if (where === 'series') await showSeries(alive, parts[1] || '');
    else await showLibrary(alive);
    if (alive()) showBar(true);
  } catch (e) {
    if (!alive()) return;
    document.title = 'Inkfall';
    bar.className = '';
    bar.replaceChildren(brand());
    main.className = '';
    main.replaceChildren(h('div', { className: 'wrap' },
      note('Could not open this page', e.message, h('a', { className: 'btn', href: '#/' }, 'Go to library'))));
    showBar(true);
  }
}
history.scrollRestoration = 'manual';
addEventListener('hashchange', route);
route();
"""

ASSETS = {
    "/": ("text/html; charset=utf-8", HTML),
    "/app.css": ("text/css; charset=utf-8", CSS),
    "/app.js": ("text/javascript; charset=utf-8", JS),
}


# ---------------------------------------------------------------- start

def port_number(text):
    port = int(text)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(description="Inkfall: a local manga / webtoon reader")
    parser.add_argument("library_folder", nargs="?", default=".",
                        help="folder with one subfolder per series "
                             "(default: the current folder)")
    parser.add_argument("--port", type=port_number, default=8000)
    options = parser.parse_args()

    if not os.path.isdir(options.library_folder):
        parser.error("not a folder: %s" % options.library_folder)
    library = Library(options.library_folder)
    try:
        server = Server(options.port, library)
    except OSError as error:
        parser.exit(1, "Cannot use port %d (%s). Try another one with --port.\n"
                    % (options.port, error.strerror or error))

    print("Library: %s" % library.root)
    print("Open     http://127.0.0.1:%d/   (Ctrl+C to stop)"
          % server.server_address[1], flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
