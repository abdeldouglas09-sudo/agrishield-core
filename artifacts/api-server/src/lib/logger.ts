import pino from "pino";
import { scrubLog } from "./credentials";

const isProduction = process.env.NODE_ENV === "production";

export const logger = pino({
  level: process.env.LOG_LEVEL ?? "info",
  redact: [
    "req.headers.authorization",
    "req.headers.cookie",
    "res.headers['set-cookie']",
    "*.password",
    "*.passwordHash",
    "*.streamUrl",
  ],
  // Safety review item 10: no credentials in any log line. Every argument
  // (objects, errors, the message) is scrubbed of URL user info first.
  hooks: {
    logMethod(args, method) {
      method.apply(this, args.map((a) => scrubLog(a)) as Parameters<typeof method>);
    },
  },
  ...(isProduction
    ? {}
    : {
        transport: {
          target: "pino-pretty",
          options: { colorize: true },
        },
      }),
});
