import { openai } from "@workspace/integrations-openai-ai-server";

export interface BoundingBox {
  x: number; y: number; width: number; height: number; label: string;
}

export interface HogDetectionResult {
  hogsDetected: boolean;
  hogCount: number;
  confidence: number;
  boundingBoxes: BoundingBox[];
  analysis: string;
  primaryTargetOffsetX: number | null;
  primaryTargetOffsetY: number | null;
}

const SYSTEM_PROMPT = `You are an AI system for detecting wild hogs (feral pigs) in camera and drone imagery.
Analyze the image and return ONLY a JSON object (no markdown fences) with:
{
  "hogsDetected": boolean,
  "hogCount": number,
  "confidence": number (0-1),
  "boundingBoxes": [{"x": 0-1 normalized, "y": 0-1 normalized, "width": 0-1, "height": 0-1, "label": "wild hog"}],
  "analysis": "brief description of what you see",
  "primaryTargetOffsetX": number (-1 to 1, center offset of main target, 0 if none),
  "primaryTargetOffsetY": number (-1 to 1, center offset of main target, 0 if none)
}
Wild hogs are large dark/brown animals with stocky bodies, sometimes with visible tusks, often in groups.
For ground cameras look for hogs near fence lines, water sources, crop fields, and brush edges.`;

/**
 * Run OpenAI vision analysis on a data-URL image (data:image/jpeg;base64,...).
 * Returns structured detection data.
 */
export async function analyzeImageForHogs(imageDataUrl: string): Promise<HogDetectionResult> {
  const response = await openai.chat.completions.create({
    model: "gpt-4o",
    max_completion_tokens: 1024,
    messages: [
      {
        role: "user",
        content: [
          { type: "text", text: SYSTEM_PROMPT },
          { type: "image_url", image_url: { url: imageDataUrl, detail: "high" } },
        ],
      },
    ],
  });

  const content = response.choices[0]?.message?.content ?? "{}";
  let parsed: any = {};
  try { parsed = JSON.parse(content); } catch { parsed = {}; }

  return {
    hogsDetected: parsed.hogsDetected ?? false,
    hogCount: parsed.hogCount ?? 0,
    confidence: parsed.confidence ?? 0,
    boundingBoxes: parsed.boundingBoxes ?? [],
    analysis: parsed.analysis ?? "Analysis unavailable",
    primaryTargetOffsetX: parsed.primaryTargetOffsetX ?? null,
    primaryTargetOffsetY: parsed.primaryTargetOffsetY ?? null,
  };
}
