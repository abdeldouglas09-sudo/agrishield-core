import OpenAI from "openai";

const apiKey = process.env.AI_INTEGRATIONS_OPENAI_API_KEY || process.env.OPENAI_API_KEY;
const baseURL = process.env.AI_INTEGRATIONS_OPENAI_BASE_URL;

// Created on first use, not at import: Replit injects the AI integration key,
// but on a laptop / WSL the API server (drone link, AI Command, telemetry)
// must still start without one. Only the OpenAI-backed features (image hog
// check, detections analysis) fail, with this message, when no key is set.
let client: OpenAI | undefined;

function getClient(): OpenAI {
  if (!client) {
    if (!apiKey) {
      throw new Error(
        "OPENAI_API_KEY must be set. Please add your OpenAI API key to the secrets.",
      );
    }
    client = new OpenAI({
      apiKey,
      ...(baseURL ? { baseURL } : {}),
    });
  }
  return client;
}

export const openai: OpenAI = new Proxy({} as OpenAI, {
  get(_target, prop) {
    const c = getClient();
    const value = Reflect.get(c, prop, c);
    return typeof value === "function" ? value.bind(c) : value;
  },
});
