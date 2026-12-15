import { fileURLToPath } from "node:url";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import manifest from "./package.json" with { type: "json" };
import { localServicePlugin } from "./src/monitor/server/vite-plugin.ts";

const { monitor } = manifest;
const allowedHosts: true | string[] | undefined =
  monitor.allowedHosts === true ? true : undefined;

export default defineConfig({
  root: fileURLToPath(new URL("./src/monitor", import.meta.url)),
  base: "./",
  plugins: [react(), localServicePlugin()],
  server: {
    host: monitor.host,
    port: monitor.port,
    strictPort: true,
    allowedHosts,
  },
  preview: {
    host: monitor.host,
    port: monitor.previewPort,
    strictPort: true,
    allowedHosts,
  },
});
