import { useListDetections } from "@workspace/api-client-react";
import { Card, CardContent } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Skeleton } from "@/components/ui/skeleton";
import { Badge } from "@/components/ui/badge";
import { format } from "date-fns";

export default function History() {
  const { data: detections, isLoading } = useListDetections({ limit: 50 });

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Detection History</h2>
      </div>

      <Card className="bg-card/40 border-border">
        <CardContent className="p-0">
          <Table>
            <TableHeader className="bg-muted/20">
              <TableRow className="border-border/50 hover:bg-transparent">
                <TableHead className="font-mono uppercase text-xs">Timestamp</TableHead>
                <TableHead className="font-mono uppercase text-xs">Session ID</TableHead>
                <TableHead className="font-mono uppercase text-xs">Hogs</TableHead>
                <TableHead className="font-mono uppercase text-xs">Confidence</TableHead>
                <TableHead className="font-mono uppercase text-xs">Telemetry (Lat/Lng)</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {isLoading ? (
                Array.from({ length: 5 }).map((_, i) => (
                  <TableRow key={i} className="border-border/50">
                    <TableCell><Skeleton className="h-4 w-32" /></TableCell>
                    <TableCell><Skeleton className="h-4 w-16" /></TableCell>
                    <TableCell><Skeleton className="h-6 w-12" /></TableCell>
                    <TableCell><Skeleton className="h-6 w-16" /></TableCell>
                    <TableCell><Skeleton className="h-4 w-40" /></TableCell>
                  </TableRow>
                ))
              ) : detections?.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={5} className="h-32 text-center text-muted-foreground font-mono border-border/50">
                    No historical records found.
                  </TableCell>
                </TableRow>
              ) : (
                detections?.map((det) => (
                  <TableRow key={det.id} className="border-border/50 hover:bg-muted/10 font-mono text-sm">
                    <TableCell className="text-muted-foreground">
                      {format(new Date(det.createdAt), "yyyy-MM-dd HH:mm:ss")}
                    </TableCell>
                    <TableCell>
                      {det.sessionId ? `#${det.sessionId}` : <span className="text-muted-foreground/50">N/A</span>}
                    </TableCell>
                    <TableCell>
                      {det.hogCount > 0 ? (
                        <Badge variant="secondary" className="bg-secondary/20 text-secondary border-secondary/50 rounded-none">
                          {det.hogCount}
                        </Badge>
                      ) : (
                        <span className="text-muted-foreground">0</span>
                      )}
                    </TableCell>
                    <TableCell>
                      <span className={det.confidence > 0.8 ? "text-primary" : "text-foreground"}>
                        {(det.confidence * 100).toFixed(1)}%
                      </span>
                    </TableCell>
                    <TableCell className="text-muted-foreground text-xs">
                      {det.droneLatitude ? `${det.droneLatitude.toFixed(6)}, ${det.droneLongitude?.toFixed(6)}` : "No GPS data"}
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
