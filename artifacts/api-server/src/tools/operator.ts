// Manage dashboard operator accounts (safety review item 1).
//
//   pnpm --filter @workspace/api-server run operator add abdel --role admin --emergency
//   pnpm --filter @workspace/api-server run operator list
//   pnpm --filter @workspace/api-server run operator remove guest
//
// Writes AGRISHIELD_OPERATORS_FILE (default ./operators.json, relative to the
// api-server folder). The password is asked for on the terminal, or taken from
// AGRISHIELD_NEW_PASSWORD for scripted setups. Only scrypt hashes are stored.
import { existsSync, readFileSync, writeFileSync } from "fs";
import { createInterface } from "readline";
import { hashPassword } from "../lib/auth";

type Entry = { username: string; passwordHash: string; role: string; emergency?: boolean; siteId?: string };

const file = process.env["AGRISHIELD_OPERATORS_FILE"] ?? "operators.json";
const [cmd, name, ...rest] = process.argv.slice(2);

function load(): Entry[] {
  return existsSync(file) ? (JSON.parse(readFileSync(file, "utf8")) as Entry[]) : [];
}

function save(list: Entry[]): void {
  writeFileSync(file, JSON.stringify(list, null, 2) + "\n", { mode: 0o600 });
}

function flag(n: string): string | undefined {
  const i = rest.indexOf(n);
  return i >= 0 ? rest[i + 1] : undefined;
}

async function askPassword(): Promise<string> {
  const env = process.env["AGRISHIELD_NEW_PASSWORD"];
  if (env) return env;
  const rl = createInterface({ input: process.stdin, output: process.stdout });
  const pw = await new Promise<string>((r) => rl.question("password (12+ characters): ", r));
  rl.close();
  return pw;
}

async function main(): Promise<number> {
  if (cmd === "list") {
    for (const e of load()) console.log(`${e.username}\t${e.role}${e.emergency ? "\temergency" : ""}${e.siteId ? `\tsite ${e.siteId}` : ""}`);
    return 0;
  }
  if (cmd === "remove" && name) {
    const list = load();
    const next = list.filter((e) => e.username !== name);
    if (next.length === list.length) { console.error(`no operator ${name}`); return 1; }
    save(next);
    console.log(`removed ${name} (their sessions stop working on the next request)`);
    return 0;
  }
  if (cmd === "add" && name) {
    const role = flag("--role") ?? "operator";
    if (!["viewer", "operator", "admin"].includes(role)) { console.error("--role viewer|operator|admin"); return 1; }
    const pw = await askPassword();
    if (pw.length < 12) { console.error("password must be at least 12 characters"); return 1; }
    const entry: Entry = { username: name, passwordHash: hashPassword(pw), role };
    if (rest.includes("--emergency")) entry.emergency = true;
    const site = flag("--site");
    if (site) entry.siteId = site;
    save([...load().filter((e) => e.username !== name), entry]);
    console.log(`saved ${name} (${role}${entry.emergency ? ", emergency" : ""}) to ${file}`);
    return 0;
  }
  console.error("usage: operator add <name> --role viewer|operator|admin [--emergency] [--site <id>] | list | remove <name>");
  return 1;
}

main().then((code) => process.exit(code));
