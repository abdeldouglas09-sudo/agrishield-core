import express, { type Express } from "express";
import cors from "cors";
import pinoHttp from "pino-http";
import router from "./routes";
import { logger } from "./lib/logger";

const app: Express = express();

app.use(
  pinoHttp({
    logger,
    serializers: {
      req(req) {
        return {
          id: req.id,
          method: req.method,
          url: req.url?.split("?")[0],
        };
      },
      res(res) {
        return {
          statusCode: res.statusCode,
        };
      },
    },
  }),
);
// Safety review item 1: no cross-origin access unless an origin is listed in
// AGRISHIELD_DASHBOARD_ORIGINS (comma separated). The dashboard itself is
// served from the same origin (Vite proxy / reverse proxy) and needs none.
const allowedOrigins = (process.env["AGRISHIELD_DASHBOARD_ORIGINS"] ?? "")
  .split(",").map((s) => s.trim()).filter(Boolean);
app.use(cors({ origin: allowedOrigins.length ? allowedOrigins : false, credentials: true }));
app.use(express.json({ limit: "50mb" }));
app.use(express.urlencoded({ extended: true, limit: "50mb" }));

app.use("/api", router);

export default app;
