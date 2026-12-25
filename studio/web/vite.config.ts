import { resolve } from "node:path";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vite";

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      "@agent-eda/shared": resolve(__dirname, "../packages/shared/src/index.mjs"),
    },
  },
  server: {
    host: "127.0.0.1",
    port: 5178,
    proxy: {
      "/api": "http://127.0.0.1:18432",
    },
  },
  build: {
    outDir: resolve(__dirname, "../../src/agent_eda_flow/data/studio_dist"),
    emptyOutDir: true,
    sourcemap: false,
    target: "es2020",
  },
});
