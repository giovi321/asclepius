import { defineConfig, mergeConfig, type Plugin } from "vite";
import baseConfig from "./vite.config";

/**
 * Share-only build for the public share container (``ASCLEPIUS_MODE=share``).
 *
 * Entry is ``share.html`` -> ``src/share-main.tsx`` -> ``ShareApp``, which
 * reaches only the doctor pages, so the admin app's pages, routes and API
 * calls are not in the output. The HTML is renamed to ``index.html`` so the
 * backend serves this directory exactly like the full build.
 */
const renameShareHtml: Plugin = {
  name: "asclepius-share-index-html",
  enforce: "post",
  generateBundle(_options, bundle) {
    const html = bundle["share.html"];
    if (html) html.fileName = "index.html";
  },
};

export default mergeConfig(
  baseConfig,
  defineConfig({
    plugins: [renameShareHtml],
    build: {
      outDir: "dist-share",
      emptyOutDir: true,
      rollupOptions: { input: "share.html" },
    },
  }),
);
