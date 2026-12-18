import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { getListDroneCommandsQueryKey, useSendDroneCommand } from "@workspace/api-client-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useToast } from "@/hooks/use-toast";
import { reauthenticate, useOperator } from "@/lib/auth";

const PHRASE = "FORCE DISARM";

/** Emergency motor stop (safety review item 1). Only shown to an operator with
 * the emergency grant. Needs the password again, a reason and the phrase; the
 * api-server and the flight engine check all of it again. Motors stop even in
 * the air: the drone falls. */
export function EmergencyStop() {
  const { operator } = useOperator();
  const [reason, setReason] = useState("");
  const [phrase, setPhrase] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const send = useSendDroneCommand();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  if (!operator?.emergency) return null;

  const ready = reason.trim() && phrase === PHRASE && password;
  const fire = async () => {
    setBusy(true);
    try {
      const err = await reauthenticate(password);
      setPassword("");
      if (err) {
        toast({ title: "Not sent", description: err, variant: "destructive" });
        return;
      }
      send.mutate(
        { data: { command: "force_disarm", parameters: JSON.stringify({ reason: reason.trim(), confirm: phrase }) } },
        {
          onSuccess: () => toast({ title: "FORCE DISARM accepted", description: "Motors stopped." }),
          onError: (e: unknown) => {
            const detail = (e as { data?: { error?: string } })?.data?.error ?? (e instanceof Error ? e.message : "error");
            toast({ title: "FORCE DISARM failed", description: `${detail} Use the RC transmitter.`, variant: "destructive" });
          },
          onSettled: () => queryClient.invalidateQueries({ queryKey: getListDroneCommandsQueryKey() }),
        },
      );
      setPhrase("");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className="bg-card/40 border-destructive/50">
      <CardHeader>
        <CardTitle className="text-sm uppercase text-destructive">Emergency motor stop</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <p className="text-xs text-muted-foreground">
          Stops the motors immediately, even in the air: the drone will fall. Use only to prevent injury.
          Prefer RTL, LAND or the RC transmitter.
        </p>
        <Input placeholder="reason (required)" value={reason} onChange={(e) => setReason(e.target.value)} />
        <Input placeholder={`type ${PHRASE}`} value={phrase} onChange={(e) => setPhrase(e.target.value)} />
        <Input placeholder="your password" type="password" autoComplete="current-password" value={password}
          onChange={(e) => setPassword(e.target.value)} />
        <Button variant="destructive" className="w-full" disabled={!ready || busy || send.isPending} onClick={() => void fire()}>
          FORCE DISARM
        </Button>
      </CardContent>
    </Card>
  );
}
