import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Built once and served by pa-hub-api (provider) or pas-gateway (payer); the side is
// discovered at runtime from /healthz, so the same bundle ships to both accounts.
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://localhost:8080", "/healthz": "http://localhost:8080" } },
});
