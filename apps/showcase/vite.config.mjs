import { readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";
import { load } from "./scripts/select.mjs";
export default defineConfig(({ mode }) => {
  const internal = mode === "internal";
  const { files, content } = load(internal);
  return {
    publicDir: false,
    base: "./",
    define: { __CONTENT__: JSON.stringify(content) },
    plugins: [
      react(),
      {
        name: "allowlisted-media",
        generateBundle() {
          files.forEach((f) => this.emitFile(f));
          this.emitFile({type:"asset",fileName:"ARTWORK.txt",source:readFileSync("ARTWORK.txt")});
          this.emitFile({
            type: "asset",
            fileName: "NOTICE.txt",
            source: readFileSync("NOTICE.txt"),
          });
        },
        configureServer(server) {
          server.middlewares.use((req, res, next) => {
            const f = files.find((f) => req.url === "/" + f.fileName);
            if (!f) return next();
            res.setHeader(
              "Content-Type",
              f.fileName.endsWith(".svg") ? "image/svg+xml" : "image/jpeg",
            );
            res.end(f.source);
          });
        },
      },
    ],
    build: {
      outDir: internal ? "dist-internal" : "dist-public",
      sourcemap: false,
    },
  };
});
