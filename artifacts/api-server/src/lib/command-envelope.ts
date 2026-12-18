import { createHash, createHmac, randomUUID } from "crypto";
import { siteId } from "./runtime-env";

// Signed operator command envelope for the Python flight engine (safety review
// item 1). Same scheme as artifacts/vision-engine/agrishield/command_auth.py;
// a fixed test vector in both test suites keeps them in step.
//
//   x-agrishield-envelope   base64url(JSON {v, id, site, op, role, emg, at, iat, exp, m, p, bh})
//   x-agrishield-signature  hex HMAC-SHA256(key, envelope text),
//                           key = HMAC-SHA256(SESSION_SECRET, "agrishield-command-envelope-v1")

export const ENVELOPE_HEADER = "x-agrishield-envelope";
export const SIGNATURE_HEADER = "x-agrishield-signature";
const KEY_CONTEXT = "agrishield-command-envelope-v1";
export const DEFAULT_TTL_MS = 10_000;

export type ActorRole = "viewer" | "operator" | "admin" | "system";

export interface CommandActor {
  operator: string;
  role: ActorRole;
  emergency: boolean;
  /** When the operator last typed their password (ms epoch); needed for force_disarm. */
  authTimeMs?: number;
}

/** Autonomous dispatch from the vision pipeline: may only dispatch / verify. */
export const SYSTEM_ACTOR: CommandActor = { operator: "system:vision", role: "system", emergency: false };

export function signatureFor(secret: string, envelopeB64: string): string {
  const key = createHmac("sha256", secret).update(KEY_CONTEXT).digest();
  return createHmac("sha256", key).update(envelopeB64).digest("hex");
}

export interface SignedEnvelope {
  headers: Record<string, string>;
  commandId: string;
  issuedAt: number;
  expiresAt: number;
}

export function signEnvelope(opts: {
  method: string;
  path: string;
  body: string;
  actor: CommandActor;
  nowMs?: number;
  ttlMs?: number;
  commandId?: string;
}): SignedEnvelope {
  const secret = process.env["SESSION_SECRET"];
  if (!secret) throw new Error("SESSION_SECRET is not configured: cannot sign a flight command");
  const iat = opts.nowMs ?? Date.now();
  const exp = iat + (opts.ttlMs ?? DEFAULT_TTL_MS);
  const id = opts.commandId ?? randomUUID();
  const payload: Record<string, unknown> = {
    v: 1,
    id,
    site: siteId(),
    op: opts.actor.operator,
    role: opts.actor.role,
    emg: opts.actor.emergency === true,
    iat,
    exp,
    m: opts.method.toUpperCase(),
    p: opts.path.split("?")[0],
    bh: createHash("sha256").update(opts.body).digest("hex"),
  };
  if (opts.actor.authTimeMs != null) payload["at"] = opts.actor.authTimeMs;
  const env = Buffer.from(JSON.stringify(payload), "utf8").toString("base64url");
  return { headers: { [ENVELOPE_HEADER]: env, [SIGNATURE_HEADER]: signatureFor(secret, env) }, commandId: id, issuedAt: iat, expiresAt: exp };
}
