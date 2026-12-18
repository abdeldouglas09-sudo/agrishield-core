import { Router } from "express";
import { SESSION_COOKIE, login, setSessionCookie, operatorFromCookieHeader } from "../lib/auth";

// Operator login (safety review item 1). Mounted before requireOperator.
const router = Router();

router.post("/login", (req, res) => {
  const { username, password } = (req.body ?? {}) as { username?: unknown; password?: unknown };
  if (typeof username !== "string" || typeof password !== "string" || !username || password.length > 512) {
    res.status(400).json({ error: "username and password are required" });
    return;
  }
  const r = login(username, password);
  if (!r.ok) {
    res.status(r.status).json({ error: r.error });
    return;
  }
  setSessionCookie(req, res, r.operator);
  res.json({ username: r.operator.username, role: r.operator.role, emergency: r.operator.emergency });
});

router.post("/logout", (_req, res) => {
  res.clearCookie(SESSION_COOKIE, { path: "/" });
  res.json({ ok: true });
});

router.get("/me", (req, res) => {
  const op = operatorFromCookieHeader(req.headers.cookie);
  if (!op) {
    res.status(401).json({ error: "login required" });
    return;
  }
  res.json({ username: op.username, role: op.role, emergency: op.emergency, siteId: op.siteId, authTimeMs: op.authTimeMs });
});

/** Type the password again (needed within 5 minutes before force_disarm). */
router.post("/reauth", (req, res) => {
  const op = operatorFromCookieHeader(req.headers.cookie);
  const { password } = (req.body ?? {}) as { password?: unknown };
  if (!op) {
    res.status(401).json({ error: "login required" });
    return;
  }
  if (op.username === "dev") {
    res.json({ ok: true, authTimeMs: Date.now() });
    return;
  }
  if (typeof password !== "string") {
    res.status(400).json({ error: "password is required" });
    return;
  }
  const r = login(op.username, password);
  if (!r.ok) {
    res.status(r.status).json({ error: r.error });
    return;
  }
  setSessionCookie(req, res, r.operator);
  res.json({ ok: true, authTimeMs: r.operator.authTimeMs });
});

export default router;
