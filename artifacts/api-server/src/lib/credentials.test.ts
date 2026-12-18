// Safety review item 10: camera credentials never leave the server in a
// response or a log line, and are not stored in plain text.
// Before: GET /api/cameras returned rtsp://user:password@... as stored, error
// messages carried the full URL ("HTTP 401 from http://user:pw@cam/..."), and
// the engine's redact() regex leaked the tail of a password containing "@".
import { test } from "node:test";
import assert from "node:assert/strict";

process.env["SESSION_SECRET"] = "test-secret";

const creds = await import("./credentials");

test("redactUrl hides user info, including passwords that contain @ and :", () => {
  const r = creds.redactUrl("rtsp://admin:p@ss:w0rd@10.0.0.5:554/stream1");
  assert.equal(r.hasCredentials, true);
  assert.ok(!r.redacted.includes("p@ss") && !r.redacted.includes("w0rd") && !r.redacted.includes("ss:"), r.redacted);
  assert.match(r.redacted, /10\.0\.0\.5:554\/stream1$/);
  assert.deepEqual(creds.redactUrl("sample://sounder-field"), { redacted: "sample://sounder-field", hasCredentials: false });
  assert.deepEqual(creds.redactUrl("http://cam.local/snap.jpg"), { redacted: "http://cam.local/snap.jpg", hasCredentials: false });
});

test("sealed URLs are not plain text and round-trip; tampering is detected", () => {
  const url = "rtsp://admin:farm-secret-9@10.0.0.5/stream1";
  const sealed = creds.sealUrl(url);
  assert.ok(!sealed.includes("farm-secret-9") && sealed.startsWith("enc:v1:"));
  assert.equal(creds.openUrl(sealed), url);
  assert.equal(creds.openUrl("rtsp://10.0.0.5/plain"), "rtsp://10.0.0.5/plain");   // legacy rows still work
  const bad = sealed.slice(0, -4) + (sealed.endsWith("AAAA") ? "BBBB" : "AAAA");
  assert.throws(() => creds.openUrl(bad));
  assert.equal(creds.sealUrl("sample://x"), "sample://x");                      // nothing secret to seal
});

test("scrubText and scrubLog remove credentials from any message", () => {
  assert.ok(!creds.scrubText("HTTP 401 from http://u:top-secret@cam/x.jpg").includes("top-secret"));
  const out = JSON.stringify(creds.scrubLog({ err: { message: "ffmpeg rtsp://a:hunter2@1.2.3.4/s failed" }, n: 1 }));
  assert.ok(!out.includes("hunter2"), out);
});
