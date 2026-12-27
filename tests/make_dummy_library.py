"""Create a small library of numbered, coloured pages for trying the reader.

    python tests/make_dummy_library.py demo
    python inkfall.py demo/library
"""

import colorsys
import os
import struct
import sys
import zipfile
import zlib

# 3x5 pixel digits, row by row
DIGITS = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111",
    "3": "111001111001111", "4": "101101111001001", "5": "111100111001111",
    "6": "111100111101111", "7": "111001001001001", "8": "111101111101111",
    "9": "111101111001111",
}


def colour(i):
    return [int(255 * c) for c in colorsys.hsv_to_rgb((i * 0.13) % 1, 0.55, 0.55)]


def png(width, height, rgb, number):
    """A plain page with a big number on it, as PNG bytes."""
    background = bytes(rgb) * width
    rows = [background] * height
    scale, text = width // 16, str(number)
    top = min(height // 3, 300)
    left = (width - len(text) * 4 * scale) // 2
    for r in range(5):
        row = bytearray(background)
        for i, digit in enumerate(text):
            for k in range(3):
                if DIGITS[digit][r * 3 + k] == "1":
                    start = (left + (i * 4 + k) * scale) * 3
                    row[start:start + 3 * scale] = b"\xff\xff\xff" * scale
        for y in range(top + r * scale, min(height, top + (r + 1) * scale)):
            rows[y] = bytes(row)

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    raw = b"".join(b"\0" + row for row in rows)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def build(root):
    """Fill the new folder `root`. Returns the library path inside it."""
    library = os.path.join(root, "library")
    os.makedirs(library)  # fails if it exists, so nothing is overwritten

    def folder(series, chapter, pages, width=800, height=1200, shift=0):
        path = os.path.join(library, series, chapter)
        os.makedirs(path)
        for i in range(1, pages + 1):
            write(os.path.join(path, "%d.png" % i),
                  png(width, height + (i % 3) * 150, colour(i + shift), i))

    def archive(series, chapter, pages, shift=0, inside=""):
        os.makedirs(os.path.join(library, series), exist_ok=True)
        with zipfile.ZipFile(os.path.join(library, series, chapter), "w") as z:
            for i in range(1, pages + 1):
                z.writestr("%sp%d.png" % (inside, i),
                           png(800, 1200, colour(i + shift), i))
            z.writestr("__MACOSX/p1.png", b"x")   # must be ignored
            z.writestr("../../evil.txt", b"x")    # must be ignored

    folder("Tower Webtoon", "Chapter 1", 12, height=2000)
    folder("Tower Webtoon", "Chapter 2", 11, shift=3)
    archive("Tower Webtoon", "Chapter 3.cbz", 12, shift=2, inside="in/")
    folder("Tower Webtoon", "Chapter 10", 3, shift=5)
    archive("Tower Webtoon", "Chapter 10.5.zip", 2)
    archive("\u00d8demark & \u00c9t\u00e9 #1%", "Vol 1 + \u00fc&=#%.cbz", 3, shift=4)
    folder("Series 2", "1", 1, height=400)
    folder("Series 10", "1", 4, shift=6)

    # Damaged content
    folder("Broken", "2", 2)
    broken = os.path.join(library, "Broken")
    write(os.path.join(broken, "2", "2.png"), b"garbage")
    write(os.path.join(broken, "1.cbz"), b"not a zip")
    with zipfile.ZipFile(os.path.join(broken, "3.cbz"), "w") as z:
        z.writestr("readme.txt", "no images here")
    os.makedirs(os.path.join(library, "Empty"))
    return library


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        print("Created", build(sys.argv[1]))
    except FileExistsError as error:
        sys.exit("Already exists, nothing changed: %s" % error.filename)
