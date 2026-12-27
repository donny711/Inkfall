# Inkfall

**Your manga, one file, zero dependencies.**

Inkfall is a local manga and webtoon reader in a single Python file. It has no
dependencies: point it at a folder and read in your browser.
## Screenshots 
<img width="2544" height="1268" alt="image" src="https://github.com/user-attachments/assets/696b362c-31f2-41ec-9b89-494b47142336" />
<img width="2555" height="1271" alt="image" src="https://github.com/user-attachments/assets/c1071558-9ccb-44cd-b25f-604871610421" />
<img width="2544" height="1269" alt="image" src="https://github.com/user-attachments/assets/df4cacad-de8c-4b02-9884-91563dff4f7b" />
<img width="2546" height="1266" alt="image" src="https://github.com/user-attachments/assets/563bd2e8-6994-4da6-afa1-024bae18524b" />



## Features

- Cover grid with search and read counts
- Chapter list with read marks and a Continue button
- Vertical scrolling reader with a chapter dropdown, previous/next buttons,
  adjustable page width and a progress bar
- Remembers your place in every chapter
- Reads image folders and `.cbz` / `.zip` archives without unpacking them
- Natural sorting: chapter 2 comes before chapter 10
- Dark theme that also fits narrow windows

## Getting started

You need Python 3.8 or newer. There is nothing to install.

```
python inkfall.py [library_folder] [--port 8000]
```

For example:

```
python inkfall.py "D:\Manga"
```

Then open <http://127.0.0.1:8000/>. Press Ctrl+C in the terminal to stop.
Without a folder, the current one is used.

## Library layout

Each subfolder is a series. Each chapter is a folder of images or an archive.

```
Manga/
├── Some Series/
│   ├── cover.jpg          optional
│   ├── Chapter 1/
│   │   ├── 1.jpg
│   │   └── 2.jpg
│   └── Chapter 2.cbz
└── Another Series/
    └── Volume 1.zip
```

- **Images:** JPG, PNG, GIF, WebP, AVIF and BMP.
- **Covers:** `cover.*` or `folder.*` in the series folder, otherwise the first
  page of the first readable chapter.
- **Not supported:** `.cbr` / `.rar` files and password-protected archives.

Your library is only read, never changed.

## Controls

| Input | Action |
| --- | --- |
| Left / Right arrow | Previous / next chapter |
| Up / Down arrow, wheel, touch | Scroll |
| Click or tap a page | Show or hide the header |
| Width slider | Change the page width |

A chapter is marked as read when you reach its end. You can also change the
mark by hand in the chapter list.

## Where progress is saved

Progress is kept in your browser's local storage, not on disk. It belongs to
one browser and one address, so changing the port or switching between
`localhost` and `127.0.0.1` starts with empty progress. Clearing the browser's
site data deletes it.

## Security

- Listens only on `127.0.0.1`, so other devices cannot connect.
- Checks the `Host` header, which blocks DNS rebinding attacks from websites.
- Prevents path traversal: requested names must match a real entry in the
  library, and links that lead outside it are ignored.
- Sends a strict Content Security Policy. SVG files are not served because they
  can contain scripts.

There is no login. Do not expose it to a network through a proxy or tunnel.

## Development

Run the tests:

```
python tests/test_inkfall.py
```

Try the reader with generated pages:

```
python tests/make_dummy_library.py demo
python inkfall.py demo/library
```

## Author :
https://github.com/donny711
