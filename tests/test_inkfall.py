"""Server tests, standard library only:  python tests/test_inkfall.py"""

import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(os.path.dirname(HERE), "inkfall.py")
sys.path[:0] = [HERE, os.path.dirname(HERE)]

import make_dummy_library as dummy  # noqa: E402
import inkfall  # noqa: E402

TOWER = "Tower%20Webtoon"


def link_folder(link, target):
    """Make a junction (Windows) or symlink. Returns True if it worked."""
    if os.name == "nt":
        return subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                              capture_output=True).returncode == 0
    os.symlink(target, link)
    return True


class InkfallTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp()
        cls.library = dummy.build(cls.root)
        cls.secret = os.path.join(cls.root, "secret")
        os.makedirs(os.path.join(cls.secret, "ch"))
        dummy.write(os.path.join(cls.secret, "ch", "1.png"),
                    dummy.png(100, 100, (9, 9, 9), 1))
        dummy.write(os.path.join(cls.root, "secret.txt"), b"TOPSECRET")
        cls.linked = (
            link_folder(os.path.join(cls.library, "Leak"), cls.secret)
            and link_folder(os.path.join(cls.library, "Series 2", "leak"),
                            os.path.join(cls.secret, "ch")))
        cls.server = inkfall.Server(0, inkfall.Library(cls.library))
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.root, ignore_errors=True)

    def get(self, path, host=None, method="GET", headers=None):
        """(status, body, headers). host='' sends no Host header."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.putrequest(method, path, skip_host=True)
        if host != "":
            connection.putheader("Host", host or "127.0.0.1:%d" % self.port)
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, body, response.headers

    def json(self, path):
        return json.loads(self.get(path)[1])

    def status(self, path, **options):
        return self.get(path, **options)[0]

    # library

    def test_natural_order(self):
        names = [s["name"] for s in self.json("/api/library")]
        self.assertLess(names.index("Series 2"), names.index("Series 10"))
        self.assertNotIn("Empty", names)
        chapters = self.json("/api/series?s=" + TOWER)["chapters"]
        self.assertEqual([c["title"] for c in chapters],
                         ["Chapter 1", "Chapter 2", "Chapter 3",
                          "Chapter 10", "Chapter 10.5"])
        files = ["10.png", "2.png", "1.png", "10.5.png", "9" * 6000 + ".png"]
        self.assertEqual(sorted(files, key=inkfall.file_key)[:4],
                         ["1.png", "2.png", "10.png", "10.5.png"])

    def test_pages(self):
        self.assertEqual(self.json("/api/pages?s=%s&c=Chapter%%203.cbz" % TOWER),
                         [[800, 1200]] * 12)
        self.assertEqual(self.json("/api/pages?s=%s&c=Chapter%%201" % TOWER)[0],
                         [800, 2150])
        with open(os.path.join(self.library, "Tower Webtoon", "Chapter 1",
                               "10.png"), "rb") as f:
            from_folder = f.read()
        from_archive = dummy.png(800, 1200, dummy.colour(12), 10)
        for chapter, expected in (("Chapter 1", from_folder),
                                  ("Chapter 3.cbz", from_archive)):
            url = "/page?s=%s&c=%s&p=9" % (TOWER, quote(chapter))
            status, body, headers = self.get(url)
            self.assertEqual((status, headers["Content-Type"]), (200, "image/png"))
            self.assertEqual(body, expected)
            cached = self.get(url, headers={"If-None-Match": headers["ETag"]})
            self.assertEqual(cached[:2], (304, b""))
        for page, code in (("99", 404), ("-1", 404), ("x", 400), ("", 400)):
            url = "/page?s=%s&c=Chapter%%201&p=%s" % (TOWER, page)
            self.assertEqual(self.status(url), code)

    def test_special_characters(self):
        series = next(s for s in self.json("/api/library") if "demark" in s["name"])
        query = "s=%s&c=%s" % (quote(series["name"]), quote(series["chapters"][0]))
        self.assertEqual(len(self.json("/api/pages?" + query)), 3)
        self.assertEqual(self.status("/page?p=0&" + query), 200)

    def test_damaged_chapters(self):
        self.assertEqual(self.status("/api/pages?s=Broken&c=1.cbz"), 422)
        self.assertEqual(self.status("/page?s=Broken&c=1.cbz&p=0"), 422)
        self.assertEqual(self.json("/api/pages?s=Broken&c=2"), [[800, 1350], None])
        self.assertEqual(self.json("/api/pages?s=Broken&c=3.cbz"), [])
        self.assertEqual(self.status("/cover?s=Broken"), 200)

    def test_password_protected_archive(self):
        path = os.path.join(self.library, "Broken", "4.cbz")
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("1.png", b"x")
        with open(path, "rb") as f:
            data = bytearray(f.read())
        data[6] |= 1  # set the "encrypted" flag in both headers
        data[data.index(b"PK\1\2") + 8] |= 1
        dummy.write(path, data)
        status, body, _ = self.get("/api/pages?s=Broken&c=4.cbz")
        self.assertEqual(status, 422)
        self.assertIn(b"password", body)

    def test_image_sizes(self):
        def size(data):
            return inkfall.image_size(io.BytesIO(data))

        def le(number, count):
            return number.to_bytes(count, "little")

        riff = b"RIFF\0\0\0\0WEBP"
        jpeg = (b"\xff\xd8\xff\xe1" + (40002).to_bytes(2, "big") + b"\0" * 40000
                + b"\xff\xc2\0\x11\x08" + (1500).to_bytes(2, "big")
                + (700).to_bytes(2, "big") + b"\0" * 20)
        self.assertEqual(size(jpeg), (700, 1500))
        self.assertEqual(size(b"GIF89a" + le(800, 2) + le(16, 2)), (800, 16))
        self.assertEqual(size(riff + b"VP8X\x0a\0\0\0\0\0\0\0"
                              + le(799, 3) + le(8999, 3)), (800, 9000))
        self.assertEqual(size(riff + b"VP8 \0\0\0\0abc\x9d\x01\x2a"
                              + le(640, 2) + le(480, 2)), (640, 480))
        self.assertEqual(size(riff + b"VP8L\0\0\0\0\x2f"
                              + le(639 | 479 << 14, 4)), (640, 480))
        for junk in (b"", b"\xff\xd8", b"\xff\xd8\xff", b"junk"):
            self.assertIsNone(size(junk))

    # security

    def test_host_header(self):
        port = self.port
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.status("/", host="localhost:%d" % port), 200)
        for host in ("", "evil.com", "evil.com:%d" % port, "127.0.0.1",
                     "127.0.0.1:1", "127.0.0.1:%d.evil.com" % port,
                     "user@127.0.0.1:%d" % port):
            for path in ("/", "/api/library", "/cover?s=Broken"):
                self.assertEqual(self.status(path, host=host), 403, host)
        with socket.create_connection(("127.0.0.1", port)) as s:
            s.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                      b"Host: evil\r\n\r\n" % port)
            self.assertIn(b" 403 ", s.recv(99))

    def test_path_traversal(self):
        names = ["..", ".", "", "../secret", "..\\secret",
                 "Series 2/../../secret", self.secret, "\\\\?\\" + self.secret,
                 "/etc", "C:\\Windows", "%2e%2e", "Series 2\0", "Series 2.",
                 "Series 2 ", "series 2", "Series 2::$DATA", "CON"]
        for name in names:
            q = quote(name, safe="")
            for url in ("/api/series?s=" + q, "/cover?s=" + q,
                        "/api/pages?c=ch&s=" + q, "/page?c=ch&p=0&s=" + q,
                        "/api/pages?s=Series%202&c=" + q,
                        "/page?s=Series%202&p=0&c=" + q):
                self.assertEqual(self.status(url), 404, url)
        for url in ("/../secret.txt", "/..%2fsecret.txt", "/%2e%2e/secret.txt",
                    "//etc/passwd", "/inkfall.py", "/library"):
            status, body, _ = self.get(url)
            self.assertEqual(status, 404, url)
            self.assertNotIn(b"TOPSECRET", body)

    def test_links_leaving_the_library(self):
        if not self.linked:
            self.skipTest("cannot create links here")
        self.assertNotIn("Leak", [s["name"] for s in self.json("/api/library")])
        self.assertEqual(self.status("/page?s=Leak&c=ch&p=0"), 404)
        self.assertEqual(self.status("/page?s=Series%202&c=leak&p=0"), 404)
        self.assertEqual(len(self.json("/api/series?s=Series%202")["chapters"]), 1)

    def test_requests(self):
        self.assertEqual(self.status("/", method="POST"), 501)
        status, body, headers = self.get("/page?s=Broken&c=2&p=0", method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.status("/api/series"), 400)
        self.assertEqual(self.status("/api/series?s=%ff"), 400)

    # command line

    def test_command_line_errors(self):
        def run(*args):
            return subprocess.run([sys.executable, APP, *args],
                                  capture_output=True, text=True, timeout=30)

        busy = run(self.library, "--port", str(self.port))
        self.assertEqual(busy.returncode, 1)
        self.assertIn("Cannot use port", busy.stderr)
        self.assertEqual(run("no-such-folder").returncode, 2)
        self.assertEqual(run(self.library, "--port", "99999").returncode, 2)


if __name__ == "__main__":
    unittest.main()
