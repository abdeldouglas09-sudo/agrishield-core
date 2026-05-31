import { useListSessions, useCreateSession, useUpdateSession, getListSessionsQueryKey } from "@workspace/api-client-react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { useQueryClient } from "@tanstack/react-query";
import { format } from "date-fns";
import { Play, Square } from "lucide-react";
import { useToast } from "@/hooks/use-toast";

export default function Sessions() {
  const { data: sessions, isLoading } = useListSessions();
  const createSession = useCreateSession();
  const updateSession = useUpdateSession();
  const queryClient = useQueryClient();
  const { toast } = useToast();

  const handleStartSession = () => {
    createSession.mutate(
      { data: { name: `OP-${format(new Date(), "yyyyMMdd-HHmm")}` } },
      {
        onSuccess: () => {
          queryClient.invalidateQueries({ queryKey: getListSessionsQueryKey() });
          toast({ title: "Session Started", description: "Tracking operations initiated." });
        }
      }
    );
  };

  const handleEndSession = (id: number) => {
    updateSession.mutate(
      { id, data: { status: "ended" } },
      {
        onSuccess: () => {
          queryClient.invalidateQueries({ queryKey: getListSessionsQueryKey() });
          toast({ title: "Session Ended", description: "Tracking operations concluded." });
        }
      }
    );
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Tracking Sessions</h2>
        <Button onClick={handleStartSession} disabled={createSession.isPending} className="font-mono rounded-none">
          <Play className="w-4 h-4 mr-2" />
          INITIALIZE OPERATION
        </Button>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        {isLoading ? (
          Array.from({ length: 3 }).map((_, i) => <Skeleton key={i} className="h-40 w-full" />)
        ) : sessions?.length === 0 ? (
          <div className="col-span-full text-center p-12 border border-dashed border-border/50 text-muted-foreground font-mono">
            No tracking sessions logged. Initialize a new operation.
          </div>
        ) : (
          sessions?.map(session => (
            <Card key={session.id} className={`bg-card/40 border-border rounded-none ${session.status === 'active' ? 'border-primary/50' : ''}`}>
              <CardHeader className="p-4 border-b border-border/50 flex flex-row items-center justify-between space-y-0">
                <CardTitle className="text-sm font-mono tracking-wider">{session.name}</CardTitle>
                <Badge variant={session.status === 'active' ? 'default' : 'outline'} className="rounded-none uppercase font-mono text-[10px]">
                  {session.status}
                </Badge>
              </CardHeader>
              <CardContent className="p-4 space-y-4">
                <div className="grid grid-cols-2 gap-2 text-xs font-mono">
                  <div className="text-muted-foreground">Started</div>
                  <div className="text-right">{format(new Date(session.startedAt), "MM/dd HH:mm")}</div>
                  <div className="text-muted-foreground">Ended</div>
                  <div className="text-right">{session.endedAt ? format(new Date(session.endedAt), "MM/dd HH:mm") : "---"}</div>
                  <div className="text-muted-foreground">Total Scans</div>
                  <div className="text-right text-primary">{session.totalDetections}</div>
                  <div className="text-muted-foreground">Targets Found</div>
                  <div className="text-right text-secondary">{session.totalHogs}</div>
                </div>
                {session.status === 'active' && (
                  <Button 
                    variant="destructive" 
                    className="w-full rounded-none font-mono" 
                    size="sm"
                    onClick={() => handleEndSession(session.id)}
                    disabled={updateSession.isPending}
                  >
                    <Square className="w-4 h-4 mr-2" />
                    TERMINATE
                  </Button>
                )}
              </CardContent>
            </Card>
          ))
        )}
      </div>
    </div>
  );
}
