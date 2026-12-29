/*
 * The browser version's file handling. It offers the same operations as the
 * Python server, but does them in the page with the File System Access API, so
 * photos never leave the computer. Chrome and Edge on a computer support this.
 */
"use strict";

function createBrowserBackend() {
  const IMAGE = /\.(jpe?g|png|gif|webp|bmp|avif|svg)$/i;
  const HEIF = /\.(heic|heif|hif)$/i;
  const RAW = /\.(arw|cr2|cr3|nef|dng|raf|rw2|orf|sr2|srf|pef|raw|3fr|erf|kdc|mrw)$/i;
  const VIDEO = /\.(mp4|m4v|mov|webm|ogv|mkv|avi)$/i;
  const isPhoto = (n) => IMAGE.test(n) || HEIF.test(n) || RAW.test(n);
  const isMedia = (n) => isPhoto(n) || VIDEO.test(n);
  const byName = (a, b) => {
    const x = a.toLowerCase(), y = b.toLowerCase();
    return x < y ? -1 : x > y ? 1 : 0;
  };

  const dirs = { from: null, to: null };
  let files = new Map();   // name -> file handle, for everything left to sort
  let folders = [];        // { name, handle, count, cover, preview, thumb }
  let undoStack = [];      // { folder, movedName, originalName }

  // ---- Remembering folders between visits ----------------------------------
  function store(mode, work) {
    return new Promise((resolve, reject) => {
      const open = indexedDB.open("photo-sorter", 1);
      open.onupgradeneeded = () => open.result.createObjectStore("folders");
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const tx = open.result.transaction("folders", mode);
        const req = work(tx.objectStore("folders"));
        tx.oncomplete = () => { open.result.close(); resolve(req.result); };
        tx.onerror = () => { open.result.close(); reject(tx.error); };
      };
    });
  }
  const remember = (which, handle) =>
    store("readwrite", (s) => s.put(handle, which)).catch(() => {});

  /** Loads last visit's folders. True if they can be used without asking. */
  async function restore() {
    try {
      dirs.from = (await store("readonly", (s) => s.get("from"))) || null;
      dirs.to = (await store("readonly", (s) => s.get("to"))) || null;
    } catch (e) { return false; }
    return Boolean(dirs.from && dirs.to) && hasAccess();
  }

  async function hasAccess() {
    for (const dir of [dirs.from, dirs.to]) {
      if ((await dir.queryPermission({ mode: "readwrite" })) !== "granted") return false;
    }
    return true;
  }

  /** Asks for access to the remembered folders again. Needs a click. */
  async function reconnect() {
    for (const dir of [dirs.from, dirs.to]) {
      if ((await dir.requestPermission({ mode: "readwrite" })) !== "granted") return false;
    }
    return true;
  }

  /** Opens the folder picker for "from" or "to". False if cancelled. */
  async function choose(which) {
    const options = { id: `photo-sorter-${which}`, mode: "readwrite" };
    if (which === "to" && dirs.from) options.startIn = dirs.from;
    let handle;
    try {
      handle = await window.showDirectoryPicker(options);
    } catch (e) {
      if (e.name === "AbortError") return false;
      throw e;
    }
    dirs[which] = handle;
    undoStack = [];
    forgetPreviews();
    await remember(which, handle);
    return true;
  }

  // ---- Reading folders -------------------------------------------------------
  async function scanSource() {
    const found = [];
    for await (const entry of dirs.from.values()) {
      if (entry.kind === "file" && isMedia(entry.name)) found.push(entry);
    }
    found.sort((a, b) => byName(a.name, b.name));
    files = new Map(found.map((h) => [h.name, h]));
  }

  async function scanFolder(folder) {
    let count = 0, native = null, convertible = null;
    for await (const entry of folder.handle.values()) {
      if (entry.kind !== "file" || !isMedia(entry.name)) continue;
      count++;
      if (!native && IMAGE.test(entry.name)) native = entry;
      else if (!convertible && isPhoto(entry.name)) convertible = entry;
    }
    folder.count = count;
    setCover(folder, native || convertible);
  }

  async function scanFolders() {
    folders.forEach((f) => setCover(f, null));
    const found = [];
    for await (const entry of dirs.to.values()) {
      if (entry.kind !== "directory") continue;
      if (await entry.isSameEntry(dirs.from)) continue; // can't sort a folder into itself
      found.push({ name: entry.name, handle: entry, count: 0, cover: null, thumb: null });
    }
    found.sort((a, b) => byName(a.name, b.name));
    await Promise.all(found.map(scanFolder));
    folders = found;
  }

  const folderList = () => folders.map((f) => ({ name: f.name, count: f.count, cover: Boolean(f.cover) }));

  async function state() {
    await Promise.all([scanSource(), scanFolders()]);
    return {
      source: dirs.from.name,
      destParent: dirs.to.name,
      photos: [...files.keys()],
      folders: folderList(),
      canUndo: undoStack.length > 0,
    };
  }

  // ---- Moving files ----------------------------------------------------------
  async function exists(dir, name) {
    try {
      await dir.getFileHandle(name);
      return true;
    } catch (e) {
      if (e.name === "NotFoundError") return false;
      if (e.name === "TypeMismatchError") return true; // a folder has that name
      throw e;
    }
  }

  /** `name`, or "name (1)" and so on, so nothing is ever overwritten. */
  async function freeName(dir, name) {
    const dot = name.lastIndexOf(".");
    const base = name.slice(0, dot), ext = name.slice(dot);
    let candidate = name;
    for (let i = 1; await exists(dir, candidate); i++) candidate = `${base} (${i})${ext}`;
    return candidate;
  }

  /**
   * Moves a file and returns its new handle. Current browsers can move it
   * directly, which is instant. Otherwise copy it, check the copy, and only then
   * delete the original. If anything fails, the original stays where it was.
   * Either way, on Windows the browser marks the file as downloaded, which
   * changes its modified date. A page can't turn that off.
   */
  async function relocate(from, to, name, wantedName, onProgress) {
    const source = await from.getFileHandle(name);
    const target = await freeName(to, wantedName);
    if (source.move) {
      try {
        await source.move(to, target);
        return await to.getFileHandle(target);
      } catch (e) { /* not supported here, for example between drives: copy instead */ }
    }
    const file = await source.getFile();
    const copy = await to.getFileHandle(target, { create: true });
    try {
      let done = 0;
      const progress = new TransformStream({
        transform(chunk, controller) {
          done += chunk.byteLength;
          if (onProgress) onProgress(done / file.size);
          controller.enqueue(chunk);
        },
      });
      await file.stream().pipeThrough(progress).pipeTo(await copy.createWritable());
      if ((await copy.getFile()).size !== file.size) throw new Error("The copy was incomplete.");
    } catch (e) {
      await to.removeEntry(target).catch(() => {});
      throw e;
    }
    try {
      await from.removeEntry(name);
    } catch (e) {
      // Drop the copy, but only once we know the original really is still there.
      if (await exists(from, name).catch(() => false)) await to.removeEntry(target).catch(() => {});
      throw e;
    }
    return copy;
  }

  function explain(e) {
    switch (e.name) {
      case "NotFoundError": return "That file or folder isn't there any more. Reload the page to refresh the list.";
      case "NotAllowedError": return "The browser no longer has permission for these folders. Reload the page to allow it again.";
      case "QuotaExceededError": return "There isn't enough free disk space. The file was not moved.";
      case "NoModificationAllowedError":
      case "InvalidStateError": return "Another program is using that file. Close it and try again.";
      default: return `${e.message || e.name} The file was not moved.`;
    }
  }

  async function move(name, folderName, onProgress) {
    const folder = folders.find((f) => f.name === folderName);
    if (!folder || !files.has(name)) return { ok: false, error: "That file or folder isn't in the list any more." };
    try {
      const moved = await relocate(dirs.from, folder.handle, name, name, onProgress);
      undoStack.push({ folder, movedName: moved.name, originalName: name });
      files.delete(name);
      folder.count++;
      if (isPhoto(name)) setCover(folder, moved, previews.get(name));
      previews.delete(name);
      return { ok: true, folders: folderList() };
    } catch (e) {
      return { ok: false, error: explain(e) };
    }
  }

  async function undo(onProgress) {
    const last = undoStack[undoStack.length - 1];
    if (!last) return { ok: false, error: "Nothing to undo." };
    try {
      const back = await relocate(last.folder.handle, dirs.from, last.movedName, last.originalName, onProgress);
      undoStack.pop();
      await Promise.all([scanSource(), scanFolder(last.folder)]);
      return {
        ok: true, restored: back.name, canUndo: undoStack.length > 0,
        photos: [...files.keys()], folders: folderList(),
      };
    } catch (e) {
      if (e.name === "NotFoundError") undoStack.pop(); // it was moved or deleted elsewhere
      return { ok: false, error: explain(e), canUndo: undoStack.length > 0 };
    }
  }

  async function newFolder(name) {
    if (!name || /[\\/:*?"<>|]/.test(name) || name === "." || name === "..") {
      return { ok: false, error: 'Folder names can\'t contain \\ / : * ? " < > |' };
    }
    try {
      const handle = await dirs.to.getDirectoryHandle(name, { create: true });
      if (await handle.isSameEntry(dirs.from)) {
        return { ok: false, error: "That's the folder you're sorting from. Choose another name." };
      }
      if (!folders.some((f) => f.name.toLowerCase() === name.toLowerCase())) {
        const folder = { name: handle.name, handle, count: 0, cover: null, thumb: null };
        await scanFolder(folder);
        folders.push(folder);
        folders.sort((a, b) => byName(a.name, b.name));
      }
      return { ok: true, folders: folderList() };
    } catch (e) {
      return { ok: false, error: e.name === "TypeError" ? "That folder name isn't allowed." : explain(e) };
    }
  }

  // ---- Previews --------------------------------------------------------------
  const PREVIEWS_KEPT = 12;
  const previews = new Map(); // name -> Promise<Blob|null>, oldest first
  const queue = [];           // conversions waiting for a free worker
  const workers = [];
  let onMainThread = null;    // set when workers aren't allowed (file:// pages)

  function startWorkers() {
    if (workers.length || onMainThread) return;
    try {
      for (let i = 0; i < 2; i++) {
        const worker = new Worker("previews.js");
        const slot = { worker, job: null };
        const finish = (blob) => {
          const job = slot.job;
          slot.job = null;
          if (job) job.resolve(blob);
          runQueue();
        };
        worker.onmessage = ({ data }) => finish(data.blob);
        worker.onerror = () => finish(null);
        workers.push(slot);
      }
    } catch (e) {
      onMainThread = new Promise((resolve, reject) => {
        const s = document.createElement("script");
        s.src = "previews.js";
        s.onload = resolve;
        s.onerror = reject;
        document.head.appendChild(s);
      });
    }
  }

  function runQueue() {
    for (const slot of workers) {
      if (slot.job || !queue.length) continue;
      slot.job = queue.shift();
      slot.worker.postMessage({ file: slot.job.file, kind: slot.job.kind });
    }
  }

  function convert(file, urgent) {
    startWorkers();
    const kind = RAW.test(file.name) ? "raw" : "heif";
    if (onMainThread) return onMainThread.then(() => makePreview(file, kind)).catch(() => null);
    return new Promise((resolve) => {
      queue[urgent ? "unshift" : "push"]({ file, kind, resolve });
      runQueue();
    });
  }

  function previewOf(name, urgent) {
    let preview = previews.get(name);
    if (preview) {
      // Already waiting in the queue but now on screen: do it next.
      const at = urgent ? queue.findIndex((job) => job.file.name === name) : -1;
      if (at > 0) queue.unshift(...queue.splice(at, 1));
      previews.delete(name);
    } else {
      preview = files.get(name).getFile().then((file) => convert(file, urgent)).catch(() => null);
    }
    previews.set(name, preview); // most recently used goes last
    for (const old of previews.keys()) {
      if (previews.size <= PREVIEWS_KEPT) break;
      previews.delete(old);
    }
    return preview;
  }

  function forgetPreviews() {
    previews.clear();
    queue.splice(0).forEach((job) => job.resolve(null));
  }

  /** A blob: URL for this file, or null if it can't be previewed. The page revokes it. */
  async function mediaUrl(name) {
    const convertible = HEIF.test(name) || RAW.test(name);
    try {
      const blob = convertible ? await previewOf(name, true) : await files.get(name).getFile();
      return blob && URL.createObjectURL(blob);
    } catch (e) {
      return null; // the file disappeared
    }
  }

  /** Converts upcoming photos early so they appear at once. */
  function prefetch(names) {
    startWorkers();
    if (onMainThread) return; // converting here would freeze the page
    for (const name of names) {
      if ((HEIF.test(name) || RAW.test(name)) && !previews.has(name)) previewOf(name, false);
    }
  }

  function setCover(folder, handle, preview) {
    folder.cover = handle;
    folder.preview = preview || null;
    folder.thumb = null;
  }

  /** A blob: URL of a small image for a folder button, or null. The page revokes it. */
  async function coverUrl(folderName) {
    const folder = folders.find((f) => f.name === folderName);
    if (!folder || !folder.cover) return null;
    if (!folder.thumb) folder.thumb = makeThumb(folder).catch(() => null);
    const blob = await folder.thumb;
    return blob && URL.createObjectURL(blob);
  }

  async function makeThumb({ cover, preview }) {
    let blob = await (preview || null);
    if (!blob) {
      const file = await cover.getFile();
      blob = IMAGE.test(cover.name) ? file : await convert(file, false);
    }
    if (!blob) return null;
    if (/\.svg$/i.test(cover.name)) return blob;
    const bitmap = await createImageBitmap(blob, { resizeWidth: 160, resizeQuality: "medium" });
    const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
    canvas.getContext("2d").drawImage(bitmap, 0, 0);
    bitmap.close();
    return canvas.convertToBlob({ type: "image/jpeg", quality: 0.85 });
  }

  return {
    supported: "showDirectoryPicker" in window,
    canOpenFolders: false, // a web page can't open File Explorer
    folderNames: () => ({ from: dirs.from && dirs.from.name, to: dirs.to && dirs.to.name }),
    restore, reconnect, choose, state, move, undo, newFolder,
    mediaUrl, prefetch, coverUrl,
  };
}
