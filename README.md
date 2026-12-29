# Photo Sorter

Click through a folder of photos and videos and send each one to the right
folder with a single click or key press.

**[Open Photo Sorter](https://amolina0221.github.io/photo-sorter/)** in Chrome or
Edge on a computer. There is nothing to install, and your photos are never
uploaded: the page moves the files on your own disk.

![A photo of mountains at sunset fills the window. Below it are buttons for the folders Beach, Mountains, Night, Sunsets and To print.](docs/screenshot.jpg)

- Previews iPhone HEIC photos and camera RAW files, which browsers normally can't show
- Plays videos right in the window
- Undo as many moves as you like while the page is open
- Never overwrites: a second `beach.jpg` becomes `beach (1).jpg`

## Use it in your browser

Works in Chrome, Edge and other Chromium browsers on Windows, macOS and Linux.
It doesn't work on phones, or in Firefox or Safari ([use Python](#any-browser-with-python) there).

1. Open **[amolina0221.github.io/photo-sorter](https://amolina0221.github.io/photo-sorter/)**.
2. Click **Choose photos to sort** and pick the folder your photos are in.
3. Click **Choose where they go** and pick the folder that holds your
   destination folders. Each folder inside it becomes a button.
4. For each photo, click a folder button or press its number.

The browser asks for permission to edit each folder. Photo Sorter needs it to
move files, and can only reach the two folders you pick.

Files are **moved**, not copied. Try it on a few copies first if you'd like to see
how it behaves.

**On Windows, the browser version changes each moved file's "modified" date to
today** and marks the file as coming from the internet, because the browser treats
it like a download. The photo itself is unchanged, including the date it was taken.
To keep modified dates, use the [Python version](#any-browser-with-python).

### Keyboard shortcuts

| Key       | Action                      |
|-----------|-----------------------------|
| `1` – `9` | Send to that folder         |
| `←` / `→` | Previous / next             |
| `S`       | Skip without moving         |
| `U`       | Undo the last move          |

## Download it

Click **Code**, then **Download ZIP** at the top of this page, and unzip it.

### Chrome or Edge, without Python

Double-click `index.html`. It works offline and behaves like the web page, except
that HEIC photos take longer to appear.

### Any browser, with Python

This version works in every browser, including Firefox and Safari. It keeps each
file's modified date, and adds a button that opens a folder in File Explorer or
Finder. You need
[Python 3.10 or newer](https://www.python.org/downloads/).

**Windows:** double-click `Start Photo Sorter.bat`. The first run installs the
preview libraries.

**macOS and Linux:** in a terminal, from the unzipped folder:

```
python3 -m pip install -r requirements.txt
python3 photo_sorter.py
```

Your browser opens by itself. Keep the terminal window open while you sort, and
close it to stop. The app only accepts connections from your own computer.

The two libraries in `requirements.txt` are only for HEIC and RAW previews.
Without them, those files still sort, but show no picture.

## Supported files

| Type   | Formats |
|--------|---------|
| Photos | JPG, PNG, GIF, WebP, BMP, AVIF, SVG |
| HEIC   | HEIC, HEIF, HIF |
| RAW    | ARW, CR2, CR3, NEF, DNG, RAF, RW2, ORF and others |
| Videos | MP4, M4V, MOV, WebM, OGV. MKV and AVI can be sorted but usually won't play |

RAW previews use the JPEG that the camera stores inside each file. They have been
tested with Sony ARW and Canon CR2. If another format shows no preview, it still
sorts normally, and an [issue](https://github.com/amolina0221/photo-sorter/issues)
saying which camera it came from would help.

## Troubleshooting

**The browser says it can't open the folder.** Browsers block some locations, such
as system folders and the top level of Downloads or Documents. Pick a folder
inside them, or use the Python version.

**It says there are no photos.** Only files directly inside the folder are shown,
not those in its subfolders.

**It asks for permission again.** Browsers do this when you come back later. Click
**Continue sorting** and allow both folders.

**A big video takes a while to move.** The browser is copying it, which happens
when it can't move a file directly, such as between two drives. The original is
deleted only after the copy is complete.

## How it works

There is no build step. Edit a file and reload the page.

| File | What it does |
|------|--------------|
| `index.html` | The page: layout, keyboard shortcuts, viewer |
| `browser-mode.js` | Reads and moves files from the page, using the [File System Access API](https://developer.mozilla.org/docs/Web/API/File_System_API) |
| `previews.js` | Turns HEIC and RAW files into JPEGs in the background |
| `photo_sorter.py` | The Python version's local server, which does the same jobs |
| `vendor/libheif/` | The HEIC decoder |

## License

[MIT](LICENSE). The HEIC decoder in `vendor/libheif` is a separate project,
[libheif](https://github.com/strukturag/libheif), under the
[LGPL-3.0](vendor/libheif/LICENSE).
