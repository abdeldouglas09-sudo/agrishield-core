// Safety review item 10 (and item 4 on the engine): what a drone command
// actually did. The engine answering 200 only means it took the command
// ("acknowledged"); the row becomes "confirmed" when telemetry shows the
// requested mode (or the drone disarmed), "timed_out" when it never does.
// "rejected" = the engine or autopilot refused it, "failed" = no answer.

export type CommandOutcome = "requested" | "acknowledged" | "confirmed" | "rejected" | "timed_out" | "failed";

const MODES: Record<string, string[]> = {
  rtl: ["RTL", "SMART_RTL", "LAND"],
  return_home: ["RTL", "SMART_RTL", "LAND"],
  land: ["LAND"],
  hold: ["BRAKE", "LOITER", "POSHOLD"],
  hover: ["BRAKE", "LOITER", "POSHOLD"],
  abort: ["RTL", "SMART_RTL", "LAND", "BRAKE", "LOITER"],
};

/** Telemetry modes that confirm a command; null when it has no mode to check. */
export function confirmModes(command: string): Set<string> | null {
  const m = MODES[command];
  return m ? new Set(m) : null;
}

type Tel = { mode?: string | null; armed?: boolean | null } | null | undefined;

export async function watchOutcome(
  command: string,
  telemetry: () => Tel,
  { timeoutMs = 10_000, pollMs = 250 }: { timeoutMs?: number; pollMs?: number } = {},
): Promise<"confirmed" | "timed_out"> {
  const disarm = command === "disarm" || command === "force_disarm";
  const modes = confirmModes(command);
  const end = Date.now() + timeoutMs;
  for (;;) {
    const t = telemetry();
    if (t) {
      if (disarm && t.armed === false) return "confirmed";
      if (modes && t.mode && modes.has(t.mode)) return "confirmed";
    }
    if (Date.now() >= end) return "timed_out";
    await new Promise((r) => setTimeout(r, pollMs));
  }
}
