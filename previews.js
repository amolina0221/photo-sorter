/*
 * Turns HEIC/HEIF and camera RAW files into JPEGs the browser can show.
 * Used only by the browser version (the Python version converts on the server).
 *
 * Runs as a Web Worker. When the page is opened straight from disk (file://),
 * browsers refuse to start workers, so the same file is loaded as a normal
 * script instead and browser-mode.js calls makePreview() directly.
 */
"use strict";

const HEIF_PREVIEW_MAX = 2560; // longest side, in pixels
const LIBHEIF_URL = "vendor/libheif/libheif-bundle.js";
const IN_WORKER = typeof importScripts === "function";

/** Returns a JPEG Blob, or null if this file has nothing we can show. */
async function makePreview(file, kind) {
  const bytes = new Uint8Array(await file.arrayBuffer());
  return kind === "raw" ? rawPreview(bytes) : heifPreview(bytes);
}

// ---- HEIC / HEIF -----------------------------------------------------------

let libheifReady = null;
/** Loads the decoder once and returns it. */
function loadLibheif() {
  if (!libheifReady) {
    const script = IN_WORKER
      ? Promise.resolve().then(() => importScripts(LIBHEIF_URL))
      : new Promise((resolve, reject) => {
          const s = document.createElement("script");
          s.src = LIBHEIF_URL;
          s.onload = resolve;
          s.onerror = () => reject(new Error("Could not load the HEIC decoder"));
          document.head.appendChild(s);
        });
    libheifReady = script.then(() => libheif()); // the script defines libheif()
  }
  return libheifReady;
}

async function heifPreview(bytes) {
  const heif = await loadLibheif();
  const decoder = new heif.HeifDecoder();
  let images = [], decoded = null;
  try {
    images = decoder.decode(bytes);
    const image = images.find((i) => i.is_primary()) || images[0];
    if (!image) return null;
    // Ask for RGBA directly: much faster than the library's own display().
    decoded = heif.heif_js_decode_image2(image.handle,
      heif.heif_colorspace.heif_colorspace_RGB,
      heif.heif_chroma.heif_chroma_interleaved_RGBA);
    if (!decoded || decoded.code) { decoded = null; return null; }

    const { width, height, stride, data } = decoded.channels[0];
    const pixels = new Uint8ClampedArray(width * height * 4);
    if (stride === width * 4) {
      pixels.set(data.subarray(0, pixels.length));
    } else {
      for (let y = 0; y < height; y++) {
        pixels.set(data.subarray(y * stride, y * stride + width * 4), y * width * 4);
      }
    }
    const scale = Math.min(1, HEIF_PREVIEW_MAX / Math.max(width, height));
    const bitmap = await createImageBitmap(new ImageData(pixels, width, height), {
      resizeWidth: Math.max(1, Math.round(width * scale)),
      resizeHeight: Math.max(1, Math.round(height * scale)),
      resizeQuality: "medium",
    });
    return bitmapToJpeg(bitmap, 1);
  } finally {
    // This memory belongs to WebAssembly, so it is never garbage collected.
    if (decoded) heif.heif_image_release(decoded.image);
    images.forEach((i) => i.free());
    if (decoder.decoder) heif.heif_context_free(decoder.decoder);
  }
}

// ---- Camera RAW ------------------------------------------------------------
// Cameras store finished JPEGs inside each RAW file. Instead of understanding
// every maker's format, find the embedded JPEGs and use the largest.

async function rawPreview(bytes) {
  const jpeg = largestJpeg(bytes);
  if (!jpeg) return null;
  const blob = new Blob([bytes.subarray(jpeg.start, jpeg.end)], { type: "image/jpeg" });
  // The browser rotates by the JPEG's own tag. Many cameras only record the
  // rotation in the RAW header, so apply that one when the JPEG has none.
  if (jpeg.orientation) return blob;
  const orientation = containerOrientation(bytes);
  if (![3, 6, 8].includes(orientation)) return blob;
  return bitmapToJpeg(await createImageBitmap(blob), orientation);
}

function largestJpeg(b) {
  let best = null;
  let p = 0;
  while ((p = b.indexOf(0xff, p)) >= 0 && p < b.length - 3) {
    const found = b[p + 1] === 0xd8 && b[p + 2] === 0xff ? readJpeg(b, p) : null;
    if (found) {
      if (!best || found.width * found.height > best.width * best.height) best = found;
      p = found.end;
    } else {
      p++;
    }
  }
  return best;
}

/** Walks a JPEG's segments from `start`. Null if it isn't a displayable JPEG. */
function readJpeg(b, start) {
  const n = b.length;
  let p = start + 2, width = 0, height = 0, orientation = 0;
  const result = (end) => (width && height ? { start, end, width, height, orientation } : null);

  while (p + 4 <= n) {
    if (b[p] !== 0xff) return null;
    const marker = b[p + 1];
    if (marker === 0xff) { p++; continue; }              // padding
    if (marker === 0xd9) return result(p + 2);           // end of image
    if (marker < 0xc0 || marker === 0xd8) return null;
    if (marker >= 0xd0 && marker <= 0xd7) { p += 2; continue; }

    const length = (b[p + 2] << 8) | b[p + 3];
    if (length < 2) return null;
    const isFrame = marker >= 0xc0 && marker <= 0xcf &&
      marker !== 0xc4 && marker !== 0xc8 && marker !== 0xcc;
    if (isFrame) {
      // Above C2 is lossless JPEG: that's the sensor data itself, not a preview.
      if (marker > 0xc2) return null;
      height = (b[p + 5] << 8) | b[p + 6];
      width = (b[p + 7] << 8) | b[p + 8];
    }
    const isExif = marker === 0xe1 && b[p + 4] === 0x45 && b[p + 5] === 0x78; // "Ex"
    if (isExif) orientation = tiffOrientation(b, p + 10);
    p += 2 + length;

    if (marker === 0xda) {                               // compressed data: skip to next marker
      for (;;) {
        p = b.indexOf(0xff, p);
        if (p < 0 || p + 1 >= n) return result(n);
        const next = b[p + 1];
        if (next === 0 || (next >= 0xd0 && next <= 0xd7)) p += 2;
        else break;
      }
    }
  }
  return null;
}

/** EXIF orientation (1-8) from a TIFF header at `at`, or 0 if there isn't one. */
function tiffOrientation(b, at) {
  const little = b[at] === 0x49 && b[at + 1] === 0x49;
  const big = b[at] === 0x4d && b[at + 1] === 0x4d;
  if (!little && !big) return 0;
  const view = new DataView(b.buffer, b.byteOffset, b.byteLength);
  try {
    const ifd = at + view.getUint32(at + 4, little);
    const count = view.getUint16(ifd, little);
    for (let i = 0; i < count; i++) {
      const entry = ifd + 2 + i * 12;
      if (view.getUint16(entry, little) === 0x0112) return view.getUint16(entry + 8, little);
    }
  } catch (e) { /* offset outside the file: treat as "no tag" */ }
  return 0;
}

function containerOrientation(b) {
  // Most RAW formats are TIFF files. Canon CR3 isn't, but keeps a TIFF header
  // in a box named "CMT1" near the start.
  const direct = tiffOrientation(b, 0);
  if (direct) return direct;
  const limit = Math.min(b.length - 8, 65536);
  for (let i = 0; i < limit; i++) {
    if (b[i] === 0x43 && b[i + 1] === 0x4d && b[i + 2] === 0x54 && b[i + 3] === 0x31) {
      return tiffOrientation(b, i + 4);
    }
  }
  return 0;
}

function bitmapToJpeg(bitmap, orientation) {
  const { width: w, height: h } = bitmap;
  const sideways = orientation === 6 || orientation === 8;
  const canvas = new OffscreenCanvas(sideways ? h : w, sideways ? w : h);
  const ctx = canvas.getContext("2d");
  if (orientation === 6) ctx.transform(0, 1, -1, 0, h, 0);        // 90 degrees clockwise
  else if (orientation === 8) ctx.transform(0, -1, 1, 0, 0, w);   // 90 degrees anticlockwise
  else if (orientation === 3) ctx.transform(-1, 0, 0, -1, w, h);  // upside down
  ctx.drawImage(bitmap, 0, 0);
  bitmap.close();
  return canvas.convertToBlob({ type: "image/jpeg", quality: 0.9 });
}

if (IN_WORKER) {
  self.onmessage = async ({ data: { file, kind } }) => {
    let blob = null;
    try { blob = await makePreview(file, kind); } catch (e) { console.warn("Preview failed:", file.name, e); }
    self.postMessage({ blob });
  };
}
