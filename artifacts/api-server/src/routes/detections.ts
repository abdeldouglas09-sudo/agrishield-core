import { Router } from "express";
import { db } from "@workspace/db";
import { detectionsTable, sessionsTable } from "@workspace/db";
import { eq, desc, sql, gte } from "drizzle-orm";
import {
  CreateDetectionBody,
  ListDetectionsQueryParams,
  GetDetectionParams,
} from "@workspace/api-zod";
import { openai } from "@workspace/integrations-openai-ai-server";

const router = Router();

router.get("/", async (req, res) => {
  const query = ListDetectionsQueryParams.parse(req.query);
  const limit = query.limit ?? 50;

  let rows;
  if (query.sessionId) {
    rows = await db
      .select()
      .from(detectionsTable)
      .where(eq(detectionsTable.sessionId, query.sessionId))
      .orderBy(desc(detectionsTable.createdAt))
      .limit(limit);
  } else {
    rows = await db
      .select()
      .from(detectionsTable)
      .orderBy(desc(detectionsTable.createdAt))
      .limit(limit);
  }

  res.json(rows);
});

router.post("/", async (req, res) => {
  const body = CreateDetectionBody.parse(req.body);

  let hogsDetected = false;
  let hogCount = 0;
  let confidence = 0;
  let boundingBoxes: Array<{ x: number; y: number; width: number; height: number; label: string }> = [];
  let aiAnalysis = "";
  let targetOffsetX: number | null = null;
  let targetOffsetY: number | null = null;

  try {
    const messages: Parameters<typeof openai.chat.completions.create>[0]["messages"] = [
      {
        role: "user",
        content: [
          {
            type: "text",
            text: `You are an AI system for drone-based wild hog (feral pig) detection. Analyze this aerial/camera image.

Return a JSON object ONLY (no markdown) with:
{
  "hogsDetected": boolean,
  "hogCount": number,
  "confidence": number (0-1),
  "boundingBoxes": [{"x": 0-1 normalized, "y": 0-1 normalized, "width": 0-1, "height": 0-1, "label": "wild hog"}],
  "analysis": "brief description of what you see",
  "primaryTargetOffsetX": number (-1 to 1, center offset of main hog target, 0 if none),
  "primaryTargetOffsetY": number (-1 to 1, center offset of main hog target, 0 if none)
}

Be accurate. Wild hogs are typically large dark/brown animals with visible tusks when seen up close, often in groups.`,
          },
          {
            type: "image_url",
            image_url: {
              url: `data:image/jpeg;base64,${body.imageBase64}`,
              detail: "high",
            },
          },
        ],
      },
    ];

    const response = await openai.chat.completions.create({
      model: "gpt-5.4",
      max_completion_tokens: 1024,
      messages,
    });

    const content = response.choices[0]?.message?.content ?? "{}";
    const parsed = JSON.parse(content);
    hogsDetected = parsed.hogsDetected ?? false;
    hogCount = parsed.hogCount ?? 0;
    confidence = parsed.confidence ?? 0;
    boundingBoxes = parsed.boundingBoxes ?? [];
    aiAnalysis = parsed.analysis ?? "";
    targetOffsetX = parsed.primaryTargetOffsetX ?? null;
    targetOffsetY = parsed.primaryTargetOffsetY ?? null;
  } catch (err) {
    aiAnalysis = "Analysis failed: " + (err instanceof Error ? err.message : String(err));
  }

  const [detection] = await db
    .insert(detectionsTable)
    .values({
      sessionId: body.sessionId ?? null,
      imageBase64: body.imageBase64,
      imageUrl: body.imageUrl ?? null,
      hogsDetected,
      hogCount,
      confidence,
      boundingBoxes: JSON.stringify(boundingBoxes),
      aiAnalysis,
      droneLatitude: body.droneLatitude ?? null,
      droneLongitude: body.droneLongitude ?? null,
      droneAltitude: body.droneAltitude ?? null,
      targetOffsetX,
      targetOffsetY,
    })
    .returning();

  if (body.sessionId) {
    await db
      .update(sessionsTable)
      .set({
        totalDetections: sql`${sessionsTable.totalDetections} + 1`,
        totalHogs: sql`${sessionsTable.totalHogs} + ${hogCount}`,
      })
      .where(eq(sessionsTable.id, body.sessionId));
  }

  res.status(201).json(detection);
});

router.get("/stats", async (_req, res) => {
  const [totalRow] = await db
    .select({ count: sql<number>`count(*)` })
    .from(detectionsTable);

  const [hogRow] = await db
    .select({ total: sql<number>`coalesce(sum(${detectionsTable.hogCount}), 0)` })
    .from(detectionsTable)
    .where(eq(detectionsTable.hogsDetected, true));

  const [hogDetections] = await db
    .select({ count: sql<number>`count(*)` })
    .from(detectionsTable)
    .where(eq(detectionsTable.hogsDetected, true));

  const oneHourAgo = new Date(Date.now() - 60 * 60 * 1000);
  const [recentRow] = await db
    .select({ count: sql<number>`count(*)` })
    .from(detectionsTable)
    .where(gte(detectionsTable.createdAt, oneHourAgo));

  const [activeSessions] = await db
    .select({ count: sql<number>`count(*)` })
    .from(sessionsTable)
    .where(eq(sessionsTable.status, "active"));

  const total = Number(totalRow.count);
  const hogsTotal = Number(hogRow.total);
  const hogDetTotal = Number(hogDetections.count);
  const detectionRate = total > 0 ? hogDetTotal / total : 0;

  res.json({
    totalDetections: total,
    totalHogsDetected: hogsTotal,
    detectionRate,
    recentDetections: Number(recentRow.count),
    activeSessions: Number(activeSessions.count),
  });
});

router.get("/:id", async (req, res) => {
  const { id } = GetDetectionParams.parse(req.params);
  const [detection] = await db
    .select()
    .from(detectionsTable)
    .where(eq(detectionsTable.id, id));

  if (!detection) {
    return res.status(404).json({ error: "Detection not found" });
  }
  res.json(detection);
});

export default router;
