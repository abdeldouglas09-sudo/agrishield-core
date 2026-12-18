import { createContext, useCallback, useContext, useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

// Operator login for the dashboard (safety review item 1).
// The api-server sets an HttpOnly session cookie; this file only asks who is
// logged in, shows the login form when nobody is, and adds the CSRF header
// that every state-changing /api request needs.

export interface CurrentOperator {
  username: string;
  role: "viewer" | "operator" | "admin";
  emergency: boolean;
  authTimeMs: number;
}

const API = `${import.meta.env.BASE_URL}api`;
export const LOGGED_OUT_EVENT = "agrishield:logged-out";

let installed = false;

/** Every non-GET request to our own /api gets X-Requested-With; a 401 shows the login form. */
export function installApiFetch(): void {
  if (installed) return;
  installed = true;
  const original = window.fetch.bind(window);
  window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const sameOrigin = new URL(url, window.location.href).origin === window.location.origin;
    const isApi = sameOrigin && new URL(url, window.location.href).pathname.includes("/api/");
    const method = (init?.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
    let nextInit = init;
    if (isApi && method !== "GET" && method !== "HEAD") {
      const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
      headers.set("x-requested-with", "agrishield");
      nextInit = { ...init, headers };
    }
    const resp = await original(input, nextInit);
    if (isApi && resp.status === 401 && !url.includes("/api/auth/")) window.dispatchEvent(new Event(LOGGED_OUT_EVENT));
    return resp;
  };
}

const Ctx = createContext<{ operator: CurrentOperator | null; logout: () => Promise<void>; refresh: () => Promise<void> }>({
  operator: null,
  logout: async () => {},
  refresh: async () => {},
});

export function useOperator() {
  return useContext(Ctx);
}

export function AuthGate({ children }: { children: ReactNode }) {
  const [operator, setOperator] = useState<CurrentOperator | null>(null);
  const [checked, setChecked] = useState(false);

  const refresh = useCallback(async () => {
    try {
      const r = await fetch(`${API}/auth/me`);
      setOperator(r.ok ? ((await r.json()) as CurrentOperator) : null);
    } catch {
      setOperator(null);
    } finally {
      setChecked(true);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const onLoggedOut = () => setOperator(null);
    window.addEventListener(LOGGED_OUT_EVENT, onLoggedOut);
    return () => window.removeEventListener(LOGGED_OUT_EVENT, onLoggedOut);
  }, [refresh]);

  const logout = useCallback(async () => {
    await fetch(`${API}/auth/logout`, { method: "POST" });
    setOperator(null);
  }, []);

  if (!checked) return null;
  if (!operator) return <LoginForm onDone={refresh} />;
  return <Ctx.Provider value={{ operator, logout, refresh }}>{children}</Ctx.Provider>;
}

function LoginForm({ onDone }: { onDone: () => Promise<void> }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await fetch(`${API}/auth/login`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      if (!r.ok) {
        setError(((await r.json().catch(() => ({}))) as { error?: string }).error ?? `login failed (${r.status})`);
        return;
      }
      setPassword("");
      await onDone();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="min-h-[100dvh] flex items-center justify-center bg-background text-foreground dark">
      <form onSubmit={submit} className="w-full max-w-sm space-y-4 border border-border bg-card p-6 rounded-sm">
        <h1 className="font-bold text-sm tracking-wider uppercase">AgriShield operator login</h1>
        <Input placeholder="user name" autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} />
        <Input placeholder="password" type="password" autoComplete="current-password" value={password}
          onChange={(e) => setPassword(e.target.value)} />
        {error && <div className="text-sm text-destructive">{error}</div>}
        <Button type="submit" className="w-full" disabled={busy || !username || !password}>Log in</Button>
      </form>
    </div>
  );
}

/** Type the password again (force_disarm needs a login from the last 5 minutes). */
export async function reauthenticate(password: string): Promise<string | null> {
  const r = await fetch(`${API}/auth/reauth`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ password }),
  });
  if (r.ok) return null;
  return ((await r.json().catch(() => ({}))) as { error?: string }).error ?? `re-login failed (${r.status})`;
}
