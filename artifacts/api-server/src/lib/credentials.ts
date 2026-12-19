// Safety review item 10: camera credentials.
//
//   * Responses: a camera's stream URL is only ever returned redacted
//     (rtsp://admin:***@host/...), with hasCredentials telling the dashboard
//     that a password is stored.
//   * Storage: a URL that carries user info is sealed with AES-256-GCM before
//     it is written to the database ("enc:v1:<iv>.<tag>.<ciphertext>", base64url),
//     with a key derived from SESSION_SECRET. Only the server opens it, to
//     grab a frame or to hand the stream to the engine over the shared-token
//     internal route.
//   * Logs and error messages: scrubText / scrubLog remove user info from
//     every URL in a string, and the logger runs scrubLog on every record.
//
// Without SESSION_SECRET (development only; production refuses to start
// without it) URLs are stored as given, and still never returned or logged.
import { createCipheriv, createDecipheriv, createHmac, randomBytes } from "crypto";

const PREFIX = "enc:v1:";
const KEY_CONTEXT = "agrishield-camera-credentials-v1";
const URL_RE = /[A-Za-z][A-Za-z0-9+.-]*:\/\/[^\s'"<>]+/g;

function key(): Buffer | null {
  const secret = process.env["SESSION_SECRET"];
  return secret ? createHmac("sha256", secret).update(KEY_CONTEXT).digest() : null;
}

function splitAuthority(url: string): { scheme: string; userinfo: string | null; host: string; tail: string } | null {
  const i = url.indexOf("://");
  if (i < 0) return null;
  const scheme = url.slice(0, i);
  const rest = url.slice(i + 3);
  let end = rest.length;
  for (const ch of ["/", "?", "#"]) {
    const j = rest.indexOf(ch);
    if (j !== -1) end = Math.min(end, j);
  }
  const authority = rest.slice(0, end);
  const at = authority.lastIndexOf("@");   // user info ends at the LAST "@" (RFC 3986)
  return {
    scheme,
    userinfo: at < 0 ? null : authority.slice(0, at),
    host: at < 0 ? authority : authority.slice(at + 1),
    tail: rest.slice(end),
  };
}

function redactOne(url: string): string {
  const p = splitAuthority(url);
  if (!p || p.userinfo === null) return url;
  const user = p.userinfo.includes(":") ? p.userinfo.split(":", 1)[0] : "";
  return `${p.scheme}://${user ? `${user}:` : ""}***@${p.host}${p.tail}`;
}

/** The URL with any user info hidden, and whether it had any. */
export function redactUrl(url: string): { redacted: string; hasCredentials: boolean } {
  const plain = isSealed(url) ? safeOpen(url) : url;
  if (plain === null) return { redacted: "(sealed URL, cannot be opened with this SESSION_SECRET)", hasCredentials: true };
  const p = splitAuthority(plain);
  return { redacted: redactOne(plain), hasCredentials: Boolean(p && p.userinfo !== null) };
}

export function isSealed(value: string): boolean {
  return value.startsWith(PREFIX);
}

/** Seal a URL that carries credentials; other URLs are stored as given. */
export function sealUrl(url: string): string {
  if (isSealed(url)) return url;
  const p = splitAuthority(url);
  const k = key();
  if (!p || p.userinfo === null || !k) return url;
  const iv = randomBytes(12);
  const c = createCipheriv("aes-256-gcm", k, iv);
  const body = Buffer.concat([c.update(url, "utf8"), c.final()]);
  return `${PREFIX}${iv.toString("base64url")}.${c.getAuthTag().toString("base64url")}.${body.toString("base64url")}`;
}

/** The real URL (for the server and the engine only). Throws on a tampered or foreign value. */
export function openUrl(value: string): string {
  if (!isSealed(value)) return value;
  const k = key();
  if (!k) throw new Error("camera URL is sealed but SESSION_SECRET is not set");
  const [ivB, tagB, bodyB] = value.slice(PREFIX.length).split(".");
  if (!ivB || !tagB || bodyB === undefined) throw new Error("malformed sealed camera URL");
  const d = createDecipheriv("aes-256-gcm", k, Buffer.from(ivB, "base64url"));
  d.setAuthTag(Buffer.from(tagB, "base64url"));
  return Buffer.concat([d.update(Buffer.from(bodyB, "base64url")), d.final()]).toString("utf8");
}

function safeOpen(value: string): string | null {
  try { return openUrl(value); } catch { return null; }
}

/** Remove user info from every URL inside a message. */
export function scrubText(text: string): string {
  return text.replace(URL_RE, (u) => redactOne(u));
}

/** Deep copy of a log record with every string scrubbed. */
export function scrubLog<T>(value: T, depth = 0): T {
  if (depth > 6) return value;
  if (typeof value === "string") return scrubText(value) as unknown as T;
  if (value instanceof Error) {
    return { type: value.name, message: scrubText(value.message), stack: value.stack ? scrubText(value.stack) : undefined } as unknown as T;
  }
  if (Array.isArray(value)) return value.map((v) => scrubLog(v, depth + 1)) as unknown as T;
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) out[k] = scrubLog(v, depth + 1);
    return out as T;
  }
  return value;
}
