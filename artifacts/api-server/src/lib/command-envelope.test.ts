// Item 1 of the safety review: the api-server signs every flight command for the
// Python engine with the operator, site, expiry and a single-use id.
// The engine side is tested in artifacts/vision-engine/tests/test_command_auth.py.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash, createHmac } from "crypto";
import {
  ENVELOPE_HEADER,
  SIGNATURE_HEADER,
  SYSTEM_ACTOR,
  signEnvelope,
  signatureFor,
} from "./command-envelope";

process.env["SESSION_SECRET"] = "test-secret";

test("cross-language vector matches the Python engine", () => {
  // Same constant is asserted in tests/test_command_auth.py::test_cross_language_vector.
  assert.equal(
    signatureFor("vector-secret", "eyJ2IjoxfQ"),
    "3ab37196f8ccea656456a5a36fb5ab47c4eee554206e237bc53113749e609299",
  );
});

test("envelope carries operator, site, expiry, body hash and a fresh id", () => {
  const body = JSON.stringify({ command: "rtl" });
  const a = signEnvelope({
    method: "POST", path: "/api/drone/command", body,
    actor: { operator: "abdel", role: "operator", emergency: false, authTimeMs: 5 },
    nowMs: 1_000,
  });
  const b = signEnvelope({ method: "POST", path: "/api/drone/command", body, actor: SYSTEM_ACTOR, nowMs: 1_000 });
  const envB64 = a.headers[ENVELOPE_HEADER];
  const key = createHmac("sha256", "test-secret").update("agrishield-command-envelope-v1").digest();
  assert.equal(a.headers[SIGNATURE_HEADER], createHmac("sha256", key).update(envB64).digest("hex"));
  const p = JSON.parse(Buffer.from(envB64, "base64url").toString("utf8"));
  assert.equal(p.v, 1);
  assert.equal(p.op, "abdel");
  assert.equal(p.role, "operator");
  assert.equal(p.site, "default");
  assert.equal(p.m, "POST");
  assert.equal(p.p, "/api/drone/command");
  assert.equal(p.iat, 1_000);
  assert.equal(p.exp, 11_000);
  assert.equal(p.at, 5);
  assert.equal(p.bh, createHash("sha256").update(body).digest("hex"));
  assert.notEqual(a.commandId, b.commandId);
  const pb = JSON.parse(Buffer.from(b.headers[ENVELOPE_HEADER], "base64url").toString("utf8"));
  assert.equal(pb.role, "system");
  assert.equal(pb.emg, false);
});

test("no secret: signing refuses instead of sending an unsigned command", () => {
  const saved = process.env["SESSION_SECRET"];
  delete process.env["SESSION_SECRET"];
  try {
    assert.throws(() => signEnvelope({ method: "POST", path: "/x", body: "", actor: SYSTEM_ACTOR }));
  } finally {
    process.env["SESSION_SECRET"] = saved;
  }
});
