import { createHmac, randomBytes, scryptSync, timingSafeEqual } from "crypto";
import { readFileSync, existsSync } from "fs";
import type { NextFunction, Request, Response } from "express";
import { isProduction, siteId } from "./runtime-env";
import type { ActorRole, CommandActor } from "./command-envelope";
import { logger } from "./logger";

// Operator authentication for the dashboard (safety review item 1).
//
// Accounts come from AGRISHIELD_OPERATORS (JSON) or AGRISHIELD_OPERATORS_FILE
// (default ./operators.json if it exists), written with
//   pnpm --filter @workspace/api-server run operator add <name> --role admin [--emergency]
// Each entry: { username, passwordHash, role: viewer|operator|admin, emergency?, siteId? }.
// Passwords are scrypt hashes; nothing in the file can log anyone in by itself.
//
// Sessions are signed cookies (HttpOnly, SameSite=Strict, 12 h) keyed from
// SESSION_SECRET, so no session table is needed. Removing an account or
// changing its role takes effect on the next request.

export type OperatorRole = Exclude<ActorRole, "system">;

export interface Operator {
  username: string;
  role: OperatorRole;
  emergency: boolean;
  siteId: string;
  /** When the password was last typed (ms epoch). */
  authTimeMs: number;
}

interface StoredOperator {
  username: string;
  passwordHash: string;
  role: OperatorRole;
  emergency?: boolean;
  siteId?: string;
}

declare global {
  // eslint-disable-next-line @typescript-eslint/no-namespace
  namespace Express {
    interface Request {
      operator?: Operator;
    }
  }
}

export const SESSION_COOKIE = "agrishield_session";
export const CSRF_HEADER = "x-requested-with";
export const CSRF_VALUE = "agrishield";
const SESSION_CONTEXT = "agrishield-operator-session-v1";
const SESSION_TTL_MS = 12 * 3600_000;
const ROLE_RANK: Record<OperatorRole, number> = { viewer: 0, operator: 1, admin: 2 };
const ROLES = new Set<string>(["viewer", "operator", "admin"]);

// ── Passwords ────────────────────────────────────────────────────────────────

const SCRYPT = { N: 16384, r: 8, p: 1, keylen: 32 };

export function hashPassword(password: string): string {
  const salt = randomBytes(16);
  const hash = scryptSync(password, salt, SCRYPT.keylen, { N: SCRYPT.N, r: SCRYPT.r, p: SCRYPT.p });
  return `scrypt$${SCRYPT.N}$${SCRYPT.r}$${SCRYPT.p}$${salt.toString("base64")}$${hash.toString("base64")}`;
}

export function verifyPassword(password: string, stored: string): boolean {
  const parts = stored.split("$");
  if (parts.length !== 6 || parts[0] !== "scrypt") return false;
  const [N, r, p] = parts.slice(1, 4).map(Number);
  const salt = Buffer.from(parts[4], "base64");
  const want = Buffer.from(parts[5], "base64");
  if (!N || !r || !p || want.length < 16) return false;
  const got = scryptSync(password, salt, want.length, { N, r, p, maxmem: 256 * N * r });
  return timingSafeEqual(got, want);
}

// A hash that never matches, so unknown users take as long as known ones.
const DUMMY_HASH = hashPassword(randomBytes(12).toString("hex"));

// ── Operator store ───────────────────────────────────────────────────────────

let _cache: { key: string; ops: Map<string, StoredOperator>; problems: string[] } | null = null;

export function resetAuthCache(): void {
  _cache = null;
  _failures.clear();
}

function operatorsSource(): { key: string; text: string | null; where: string } {
  const inline = process.env["AGRISHIELD_OPERATORS"];
  if (inline && inline.trim()) return { key: `env:${inline}`, text: inline, where: "AGRISHIELD_OPERATORS" };
  const file = process.env["AGRISHIELD_OPERATORS_FILE"] ?? "operators.json";
  if (!existsSync(file)) return { key: `file:${file}:missing`, text: null, where: file };
  const text = readFileSync(file, "utf8");
  return { key: `file:${file}:${text}`, text, where: file };
}

function loadOperators(): { ops: Map<string, StoredOperator>; problems: string[] } {
  const src = operatorsSource();
  if (_cache && _cache.key === src.key) return _cache;
  const ops = new Map<string, StoredOperator>();
  const problems: string[] = [];
  if (src.text != null) {
    try {
      const raw = JSON.parse(src.text) as unknown;
      const list = Array.isArray(raw) ? raw : (raw as { operators?: unknown[] }).operators ?? [];
      for (const e of list as StoredOperator[]) {
        if (!e || typeof e.username !== "string" || !/^[A-Za-z0-9_.@-]{2,64}$/.test(e.username)) {
          problems.push(`${src.where}: an entry has no valid username`);
        } else if (typeof e.passwordHash !== "string" || !e.passwordHash.startsWith("scrypt$")) {
          problems.push(`${src.where}: ${e.username} has no scrypt passwordHash`);
        } else if (!ROLES.has(e.role)) {
          problems.push(`${src.where}: ${e.username} has role "${String(e.role)}" (viewer, operator or admin)`);
        } else {
          ops.set(e.username, e);
        }
      }
    } catch (err) {
      problems.push(`${src.where} is not valid JSON (${err instanceof Error ? err.message : String(err)})`);
    }
  }
  _cache = { key: src.key, ops, problems };
  return _cache;
}

function devOpen(): boolean {
  return !isProduction() && loadOperators().ops.size === 0;
}

const DEV_OPERATOR: Operator = {
  username: "dev", role: "admin", emergency: true, siteId: siteId(), authTimeMs: Date.now(),
};

/** Reasons the server must not start. Empty = fine. */
export function securityProblems(): string[] {
  const out = [...loadOperators().problems];
  if (!isProduction()) return out;
  if (!process.env["SESSION_SECRET"]) {
    out.push("SESSION_SECRET is not set: production fails closed (or set AGRISHIELD_ENV=development for a local bench)");
  }
  if (loadOperators().ops.size === 0) {
    out.push("no operator accounts: add one with `pnpm --filter @workspace/api-server run operator add <name> --role admin`");
  }
  return out;
}

// ── Sessions ─────────────────────────────────────────────────────────────────

let _devKey: Buffer | null = null;

function sessionKey(): Buffer {
  const secret = process.env["SESSION_SECRET"];
  if (secret) return createHmac("sha256", secret).update(SESSION_CONTEXT).digest();
  if (isProduction()) throw new Error("SESSION_SECRET is not configured");
  _devKey ??= randomBytes(32);
  return _devKey;
}

export function issueSession(op: Operator, nowMs = Date.now()): string {
  const body = Buffer.from(JSON.stringify({ u: op.username, s: op.siteId, at: op.authTimeMs, iat: nowMs, exp: nowMs + SESSION_TTL_MS }))
    .toString("base64url");
  return `${body}.${createHmac("sha256", sessionKey()).update(body).digest("hex")}`;
}

export function readSession(token: string, nowMs = Date.now()): Operator | null {
  const dot = token.indexOf(".");
  if (dot <= 0) return null;
  const body = token.slice(0, dot);
  let want: Buffer;
  try {
    want = createHmac("sha256", sessionKey()).update(body).digest();
  } catch {
    return null;
  }
  const got = Buffer.from(token.slice(dot + 1), "hex");
  if (got.length !== want.length || !timingSafeEqual(got, want)) return null;
  let p: { u?: unknown; s?: unknown; at?: unknown; exp?: unknown };
  try {
    p = JSON.parse(Buffer.from(body, "base64url").toString("utf8"));
  } catch {
    return null;
  }
  if (typeof p.u !== "string" || typeof p.exp !== "number" || p.exp < nowMs) return null;
  const stored = loadOperators().ops.get(p.u);
  if (!stored) return null;                                  // account removed
  const site = stored.siteId ?? siteId();
  if (p.s !== site || site !== siteId()) return null;        // another farm's session
  return {
    username: stored.username, role: stored.role, emergency: stored.emergency === true, siteId: site,
    authTimeMs: typeof p.at === "number" ? p.at : 0,
  };
}

function cookieValue(header: string | undefined, name: string): string | null {
  if (!header) return null;
  for (const part of header.split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === name) return decodeURIComponent(part.slice(i + 1).trim());
  }
  return null;
}

/** The logged-in operator for a raw Cookie header (also used for the WebSocket upgrade). */
export function operatorFromCookieHeader(header: string | undefined): Operator | null {
  const token = cookieValue(header, SESSION_COOKIE);
  if (token) {
    const op = readSession(token);
    if (op) return op;
  }
  return devOpen() ? { ...DEV_OPERATOR, authTimeMs: Date.now() } : null;
}

export function actorFor(op: Operator): CommandActor {
  return { operator: op.username, role: op.role, emergency: op.emergency, authTimeMs: op.authTimeMs };
}

// ── Login ────────────────────────────────────────────────────────────────────

const _failures = new Map<string, { count: number; first: number; lockedUntil: number }>();
const MAX_FAILURES = 5;
const FAILURE_WINDOW_MS = 15 * 60_000;
const LOCK_MS = 5 * 60_000;

export type LoginResult = { ok: true; operator: Operator } | { ok: false; status: number; error: string };

export function login(username: string, password: string, nowMs = Date.now()): LoginResult {
  const f = _failures.get(username);
  if (f && f.lockedUntil > nowMs) {
    return { ok: false, status: 429, error: "too many failed logins: try again in a few minutes" };
  }
  const stored = loadOperators().ops.get(username);
  const good = verifyPassword(password, stored?.passwordHash ?? DUMMY_HASH) && stored != null;
  if (!good || !stored) {
    const rec = f && nowMs - f.first < FAILURE_WINDOW_MS ? f : { count: 0, first: nowMs, lockedUntil: 0 };
    rec.count++;
    if (rec.count >= MAX_FAILURES) rec.lockedUntil = nowMs + LOCK_MS;
    _failures.set(username, rec);
    logger.warn({ username, failures: rec.count }, "Operator login failed");
    return { ok: false, status: 401, error: "wrong user name or password" };
  }
  _failures.delete(username);
  const site = stored.siteId ?? siteId();
  if (site !== siteId()) return { ok: false, status: 403, error: "this account belongs to another site" };
  logger.info({ username, role: stored.role }, "Operator logged in");
  return {
    ok: true,
    operator: { username: stored.username, role: stored.role, emergency: stored.emergency === true, siteId: site, authTimeMs: nowMs },
  };
}

export function setSessionCookie(req: Request, res: Response, op: Operator): void {
  const secure = req.secure || req.header("x-forwarded-proto") === "https";
  res.cookie(SESSION_COOKIE, issueSession(op), {
    httpOnly: true, sameSite: "strict", secure, path: "/", maxAge: SESSION_TTL_MS,
  });
}

// ── Middleware ───────────────────────────────────────────────────────────────

export function requireOperator(req: Request, res: Response, next: NextFunction): void {
  const op = operatorFromCookieHeader(req.headers.cookie);
  if (!op) {
    res.status(401).json({ error: "login required" });
    return;
  }
  req.operator = op;
  next();
}

/** State-changing requests must carry X-Requested-With: agrishield (a browser
 * on another site cannot add it without a CORS preflight, which is refused). */
export function requireCsrf(req: Request, res: Response, next: NextFunction): void {
  if (req.method === "GET" || req.method === "HEAD" || req.method === "OPTIONS") {
    next();
    return;
  }
  if (req.header(CSRF_HEADER) !== CSRF_VALUE) {
    res.status(403).json({ error: `missing ${CSRF_HEADER} header` });
    return;
  }
  next();
}

export function hasRole(op: Operator | undefined, min: OperatorRole): boolean {
  return op != null && ROLE_RANK[op.role] >= ROLE_RANK[min];
}

export function requireRole(min: OperatorRole) {
  return (req: Request, res: Response, next: NextFunction): void => {
    if (!hasRole(req.operator, min)) {
      logger.warn({ user: req.operator?.username, role: req.operator?.role, need: min, path: req.path }, "Access refused");
      res.status(403).json({ error: `needs the ${min} role` });
      return;
    }
    next();
  };
}

export const EMERGENCY_REAUTH_MS = 5 * 60_000;
export const FORCE_DISARM_PHRASE = "FORCE DISARM";
