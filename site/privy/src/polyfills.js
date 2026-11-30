// Node globals some of Privy's dependencies expect. Imported first so they exist before anything else runs.
import { Buffer } from "buffer";

const g = globalThis;
g.global = g.global || g;
g.Buffer = g.Buffer || Buffer;
g.process = g.process || { env: {}, browser: true, version: "", versions: {}, argv: [], cwd: () => "/",
  nextTick: (fn, ...args) => Promise.resolve().then(() => fn(...args)) };
g.process.env = g.process.env || {};
g.process.env.NODE_ENV = g.process.env.NODE_ENV || "production";
