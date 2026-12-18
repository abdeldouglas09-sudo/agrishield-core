import { execFile } from "child_process";
import { promisify } from "util";
import { tmpdir } from "os";
import { join } from "path";
import { randomBytes } from "crypto";
import { rmSync, existsSync } from "fs";
import type { Camera } from "@workspace/db";
import { grabVisionFrame } from "./vision-engine";
import { openUrl, scrubText } from "./credentials";

const execFileAsync = promisify(execFile);

// ─── Helpers ──────────────────────────────────────────────────────────────────

/** fetch() refuses URLs with user info: send it as HTTP Basic auth instead. */
function withBasicAuth(url: string): { href: string; headers: Record<string, string> } {
  try {
    const u = new URL(url);
    if (!u.username && !u.password) return { href: url, headers: {} };
    const user = decodeURIComponent(u.username);
    const pass = decodeURIComponent(u.password);
    u.username = "";
    u.password = "";
    return { href: u.toString(), headers: { authorization: `Basic ${Buffer.from(`${user}:${pass}`).toString("base64")}` } };
  } catch {
    return { href: url, headers: {} };
  }
}

function tempPath(ext: string): string {
  return join(tmpdir(), `cam_${randomBytes(8).toString("hex")}.${ext}`);
}

/** Check whether ffmpeg is available on PATH. */
let _ffmpegAvailable: boolean | null = null;
async function ffmpegAvailable(): Promise<boolean> {
  if (_ffmpegAvailable !== null) return _ffmpegAvailable;
  try {
    await execFileAsync("ffmpeg", ["-version"]);
    _ffmpegAvailable = true;
  } catch {
    _ffmpegAvailable = false;
  }
  return _ffmpegAvailable;
}

/** Fetch a single JPEG frame from an HTTP image / MJPEG URL. */
async function fetchHttpFrame(url: string): Promise<Buffer> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const { href, headers } = withBasicAuth(url);
    const resp = await fetch(href, { signal: controller.signal, headers });
    if (!resp.ok) throw new Error(`HTTP ${resp.status} from ${href}`);
    const buf = Buffer.from(await resp.arrayBuffer());
    return buf;
  } finally {
    clearTimeout(timeout);
  }
}

/** Capture a single frame from an RTSP stream via ffmpeg. */
async function captureRtspFrame(rtspUrl: string): Promise<Buffer> {
  if (!(await ffmpegAvailable())) {
    throw new Error("ffmpeg is not installed — install it via Nix to use RTSP streams");
  }
  const outPath = tempPath("jpg");
  try {
    await execFileAsync("ffmpeg", [
      "-rtsp_transport", "tcp",
      "-i", rtspUrl,
      "-vframes", "1",
      "-f", "image2",
      "-y", outPath,
    ], { timeout: 10000 });

    const { readFileSync } = await import("fs");
    return readFileSync(outPath);
  } finally {
    if (existsSync(outPath)) rmSync(outPath, { force: true });
  }
}

/**
 * Extract one frame from an MJPEG stream by reading the HTTP response until
 * we find a complete JPEG (FF D8 ... FF D9).
 */
async function captureMjpegFrame(url: string): Promise<Buffer> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const { href, headers } = withBasicAuth(url);
    const resp = await fetch(href, { signal: controller.signal, headers });
    if (!resp.ok) throw new Error(`HTTP ${resp.status} from ${href}`);
    const reader = resp.body?.getReader();
    if (!reader) throw new Error("No response body");

    let buf = Buffer.alloc(0);
    const SOI = Buffer.from([0xff, 0xd8]);
    const EOI = Buffer.from([0xff, 0xd9]);

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf = Buffer.concat([buf, value]);
      // Look for start + end of JPEG
      const start = buf.indexOf(SOI);
      if (start === -1) { buf = buf.slice(-2); continue; }
      const end = buf.indexOf(EOI, start + 2);
      if (end !== -1) {
        reader.cancel();
        return buf.slice(start, end + 2);
      }
      // Cap buffer size to avoid memory bloat
      if (buf.length > 4 * 1024 * 1024) throw new Error("MJPEG frame too large");
    }
    throw new Error("Could not find JPEG frame in MJPEG stream");
  } finally {
    clearTimeout(timeout);
  }
}

/** Return a synthetic test image (1x1 black JPEG) for simulated cameras. */
function simulatedFrame(): Buffer {
  // Minimal valid JPEG (1×1 black pixel)
  const minJpeg = Buffer.from(
    "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909080a0c140d0c0b0b0c1912130f141d1a1f1e1d1a1c1c20242e2720222c231c1c2837292c30313434341f27393d38323c2e333432ffc0000b080001000101011100ffc4001f0000010501010101010100000000000000000102030405060708090a0bffda00080101000003f0007ffd9",
    "hex"
  );
  return minJpeg;
}

// ─── Public API ───────────────────────────────────────────────────────────────

export interface CaptureResult {
  imageBase64: string;
  mimeType: string;
  capturedAt: Date;
  source: string;
}

export async function captureFrame(stored: Camera): Promise<CaptureResult> {
  // Safety review item 10: the stored URL may be sealed; errors never carry credentials.
  try {
    return await captureOpened({ ...stored, streamUrl: openUrl(stored.streamUrl) });
  } catch (err) {
    throw new Error(scrubText(err instanceof Error ? err.message : String(err)));
  }
}

async function captureOpened(camera: Camera): Promise<CaptureResult> {
  let buf: Buffer;
  let mimeType = "image/jpeg";

  switch (camera.streamType) {
    case "rtsp":
      buf = await captureRtspFrame(camera.streamUrl);
      break;

    case "mjpeg":
      buf = await captureMjpegFrame(camera.streamUrl);
      break;

    case "http_snapshot":
      buf = await fetchHttpFrame(camera.streamUrl);
      // Detect PNG
      if (buf[0] === 0x89 && buf[1] === 0x50) mimeType = "image/png";
      break;

    case "video_file":
      buf = await grabVisionFrame(camera.id, camera.streamUrl);
      break;

    case "simulated":
    default:
      buf = simulatedFrame();
      break;
  }

  return {
    imageBase64: buf.toString("base64"),
    mimeType,
    capturedAt: new Date(),
    source: camera.streamType,
  };
}
