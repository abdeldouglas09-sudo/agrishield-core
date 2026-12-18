// Security posture (safety review item 1). Same rules as the Python engine's
// agrishield/runtime_env.py:
//   AGRISHIELD_ENV=production   (default) fail closed: no SESSION_SECRET or no
//                               operator accounts = the server refuses to start.
//   AGRISHIELD_ENV=development  local bench: with no operator accounts a built-in
//                               "dev" admin is used and a warning is logged.
// Anything other than "development"/"dev" counts as production.

export function isProduction(): boolean {
  const v = (process.env["AGRISHIELD_ENV"] ?? "").trim().toLowerCase();
  return !(v === "development" || v === "dev");
}

export function siteId(): string {
  return (process.env["AGRISHIELD_SITE_ID"] ?? "").trim() || "default";
}
