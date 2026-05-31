import { useState, useRef, useEffect } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Upload, Camera, AlertCircle, CheckCircle2 } from "lucide-react";
import { useQueryClient } from "@tanstack/react-query";
import { getListDetectionsQueryKey, getGetDetectionStatsQueryKey } from "@workspace/api-client-react";
import { useToast } from "@/hooks/use-toast";

interface BoundingBox {
  x: number;
  y: number;
  width: number;
  height: number;
  label: string;
}

export default function Detect() {
  const [image, setImage] = useState<string | null>(null);
  const [isAnalyzing, setIsAnalyzing] = useState(false);
  const [result, setResult] = useState<any | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const { toast } = useToast();
  const queryClient = useQueryClient();

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    const reader = new FileReader();
    reader.onload = (event) => {
      setImage(event.target?.result as string);
      setResult(null);
    };
    reader.readAsDataURL(file);
  };

  const analyzeImage = async () => {
    if (!image) return;
    setIsAnalyzing(true);
    
    try {
      const response = await fetch("/api/detections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ imageBase64: image, sessionId: null })
      });
      
      if (!response.ok) throw new Error("Analysis failed");
      
      const data = await response.json();
      setResult(data);
      queryClient.invalidateQueries({ queryKey: getListDetectionsQueryKey() });
      queryClient.invalidateQueries({ queryKey: getGetDetectionStatsQueryKey() });
      
      toast({
        title: "Analysis Complete",
        description: `Detected ${data.hogCount} hogs with ${(data.confidence * 100).toFixed(1)}% confidence.`,
      });
    } catch (error) {
      toast({
        title: "Analysis Failed",
        description: "Could not process image.",
        variant: "destructive"
      });
    } finally {
      setIsAnalyzing(false);
    }
  };

  // Draw bounding boxes when result or image changes
  useEffect(() => {
    if (!result || !image || !canvasRef.current) return;
    
    const canvas = canvasRef.current;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    
    const img = new Image();
    img.onload = () => {
      canvas.width = img.width;
      canvas.height = img.height;
      ctx.drawImage(img, 0, 0);
      
      if (result.boundingBoxes) {
        try {
          const boxes: BoundingBox[] = JSON.parse(result.boundingBoxes);
          boxes.forEach(box => {
            const x = box.x * img.width;
            const y = box.y * img.height;
            const w = box.width * img.width;
            const h = box.height * img.height;
            
            // Draw box
            ctx.strokeStyle = "rgba(202, 138, 4, 1)"; // secondary color roughly
            ctx.lineWidth = Math.max(3, img.width / 200);
            ctx.strokeRect(x, y, w, h);
            
            // Draw label
            ctx.fillStyle = "rgba(202, 138, 4, 1)";
            const fontSize = Math.max(16, img.width / 40);
            ctx.font = `bold ${fontSize}px monospace`;
            ctx.fillText("HOG", x, y - 5);
          });
        } catch (e) {
          console.error("Failed to parse bounding boxes");
        }
      }
    };
    img.src = image;
  }, [result, image]);

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <h2 className="text-xl font-bold tracking-tight uppercase border-b-2 border-primary pb-1 inline-block">Detection Lab</h2>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        <div className="lg:col-span-2">
          <Card className="bg-card/40 border-border h-full">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest flex items-center gap-2">
                <Camera className="w-4 h-4 text-primary" />
                Image Analysis
              </CardTitle>
            </CardHeader>
            <CardContent className="p-4 flex flex-col items-center justify-center min-h-[400px]">
              {!image ? (
                <div 
                  className="w-full h-64 border-2 border-dashed border-border hover:border-primary/50 bg-black/20 flex flex-col items-center justify-center cursor-pointer transition-colors"
                  onClick={() => fileInputRef.current?.click()}
                >
                  <Upload className="w-12 h-12 text-muted-foreground mb-4" />
                  <p className="text-muted-foreground font-mono text-sm uppercase">Click to Upload Tactical Imagery</p>
                  <input type="file" ref={fileInputRef} className="hidden" accept="image/*" onChange={handleFileChange} />
                </div>
              ) : (
                <div className="w-full relative bg-black/50 border border-border p-2">
                  {result ? (
                    <canvas ref={canvasRef} className="w-full h-auto object-contain max-h-[600px]" />
                  ) : (
                    <img src={image} alt="Preview" className="w-full h-auto object-contain max-h-[600px]" />
                  )}
                  
                  <div className="absolute top-4 right-4 flex gap-2">
                    <Button variant="secondary" size="sm" onClick={() => { setImage(null); setResult(null); }}>
                      Clear
                    </Button>
                    {!result && (
                      <Button onClick={analyzeImage} disabled={isAnalyzing}>
                        {isAnalyzing ? "Processing..." : "Run Analysis"}
                      </Button>
                    )}
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </div>

        <div>
          <Card className="bg-card/40 border-border h-full">
            <CardHeader className="p-4 border-b border-border/50 bg-muted/20">
              <CardTitle className="text-sm uppercase tracking-widest">Analysis Results</CardTitle>
            </CardHeader>
            <CardContent className="p-4">
              {!result ? (
                <div className="flex flex-col items-center justify-center py-12 text-muted-foreground text-center space-y-4">
                  <AlertCircle className="w-8 h-8 opacity-50" />
                  <p className="font-mono text-sm">Awaiting image processing.</p>
                </div>
              ) : (
                <div className="space-y-6">
                  <div className="flex items-center gap-3">
                    <CheckCircle2 className="w-8 h-8 text-primary" />
                    <div>
                      <h3 className="font-bold text-lg text-primary uppercase">Scan Complete</h3>
                      <p className="text-xs text-muted-foreground font-mono">ID: #{result.id}</p>
                    </div>
                  </div>
                  
                  <div className="grid grid-cols-2 gap-4">
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Targets Detected</div>
                      <div className="text-2xl font-bold text-secondary font-mono">{result.hogCount}</div>
                    </div>
                    <div className="bg-black/40 p-3 border border-border/50">
                      <div className="text-[10px] text-muted-foreground uppercase mb-1">Confidence</div>
                      <div className="text-2xl font-bold font-mono text-primary">{(result.confidence * 100).toFixed(1)}%</div>
                    </div>
                  </div>

                  <div className="bg-black/40 p-4 border border-border/50">
                    <div className="text-[10px] text-muted-foreground uppercase mb-2">AI Assessment Log</div>
                    <p className="text-sm font-mono text-foreground/80 leading-relaxed">
                      {result.aiAnalysis}
                    </p>
                  </div>
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
