// One self-contained script for the static site: site/public/js/privy-login.js
// wallet.js loads it on demand (first "Connect wallet", or on page load for a returning Privy user).
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  define: { "process.env.NODE_ENV": JSON.stringify("production"), global: "globalThis" },
  build: {
    outDir: "../public/js",
    emptyOutDir: false,
    lib: { entry: "src/main.jsx", name: "EchoPrivyBundle", formats: ["iife"], fileName: () => "privy-login.js" },
    rollupOptions: {
      output: {
        inlineDynamicImports: true,
        // a bare "process" global before the bundle runs, for deps that read it at load time
        banner: 'var process = globalThis.process || (globalThis.process = { env: { NODE_ENV: "production" }, browser: true, version: "", versions: {}, nextTick: function (f) { var a = [].slice.call(arguments, 1); Promise.resolve().then(function () { f.apply(null, a); }); } });',
      },
    },
    target: "es2020",
    sourcemap: false,
  },
});
