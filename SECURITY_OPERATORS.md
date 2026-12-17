# Operator login and command security (safety review item 1)

Date: 2026-12-17. Applies to the api-server, the dashboard and the Python flight engine.

## ملخص بالعربي

- الداشبورد صار بدها تسجيل دخول. كل مستخدم إله دور: `viewer` (بيشوف بس)، `operator` (بيبعت أوامر الطيران
  والإرسال)، `admin` (كمان بيعدّل الكاميرات). صلاحية الطوارئ (`--emergency`) هي الوحيدة اللي بتسمح بـ FORCE DISARM.
- كل أمر بيروح للمحرك موقّع باسم المشغّل، وصالح لـ 10 ثواني بس، وما بينقبل مرتين.
- في وضع الإنتاج (الافتراضي) إذا ما في `SESSION_SECRET` أو ما في حسابات مشغّلين، السيرفر والمحرك ما بيشتغلوا.
- للتجربة على اللابتوب مع المحاكي: `AGRISHIELD_ENV=development`.

## Modes

| `AGRISHIELD_ENV` | api-server | Python engine |
| --- | --- | --- |
| unset / `production` (default) | refuses to start without `SESSION_SECRET` and at least one operator account | refuses to start without `SESSION_SECRET`; every API call 503 if it is missing |
| `development` | with no accounts, every request is the built-in `dev` admin (a warning is logged) | with no secret and no `web.password` the API is open but listens only on 127.0.0.1 |

Anything other than `development`/`dev` counts as production, so a typo cannot open the API.

## Setting up (production, or any real flight)

```bash
# Same long random value for both processes (api-server and vision-engine/.env)
export SESSION_SECRET=$(openssl rand -hex 32)

# Operator accounts: written to artifacts/api-server/operators.json (git-ignored, scrypt hashes only)
cd artifacts/api-server
pnpm run operator add abdel --role admin --emergency   # the farm owner: holds the emergency grant
pnpm run operator add hand1 --role operator
pnpm run operator list

# New audit columns on drone_commands (operator, role, site_id, command_id, expires_at, outcome)
pnpm --filter @workspace/db run push
```

Other settings: `AGRISHIELD_OPERATORS_FILE` (another path), `AGRISHIELD_OPERATORS` (the same JSON inline, e.g. a
Replit secret), `AGRISHIELD_SITE_ID` (same value on both processes; default `default`),
`AGRISHIELD_DASHBOARD_ORIGINS` (only if the dashboard is served from another origin; CORS is closed otherwise).

## What is enforced

- **Dashboard / api-server:** every route except `/api/healthz`, `/api/auth/*` and the token-protected
  `/api/internal/vision/*` needs a session cookie (HttpOnly, SameSite=Strict, 12 h). Reads need `viewer`,
  changes need `operator`, camera configuration needs `admin`. Every change needs the header
  `X-Requested-With: agrishield` (the dashboard adds it). The WebSocket `/api/ws` needs the cookie.
  Five wrong passwords lock the account for 5 minutes.
- **api-server → engine:** every command carries a signed envelope (`command-envelope.ts` /
  `command_auth.py`): operator, role, site, issued/expiry (10 s), single-use id, method, path and body hash.
  The engine refuses unsigned, tampered, expired, replayed, wrong-site and pre-restart envelopes.
  Autonomous dispatch from the vision pipeline uses the `system` role, which may only dispatch / verify / herd.
- **Emergency motor stop (`force_disarm`):** only an account with the emergency grant, the typed phrase
  `FORCE DISARM`, a reason, and a password typed in the last 5 minutes (`POST /api/auth/reauth`; the dashboard's
  emergency card asks for it). Checked in the api-server and again in the engine. The engine's local Basic-auth
  admin (`web.password`) can fly the drone but never force-disarm it.
- **Audit:** `drone_commands` rows record operator, role, site, command id, expiry and outcome; the engine logs
  the same command id in `data/logs/decision.jsonl` and its event store.

## Not covered yet (honest limits)

- One site per installation. `site_id` is enforced on commands and sessions, but detections, cameras and
  dispatch rows do not have a site column yet (needed only for a multi-farm SaaS deployment).
- No browser end-to-end test of the login page yet (planned with PR 2, item 10); the dashboard builds and
  typechecks, the API rules are covered by `src/routes/auth.test.ts`.
- Accounts live in a file, not the database; there is no self-service password change.
