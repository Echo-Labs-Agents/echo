// Pixel-art censor for things that aren't ready to show (the trading labs).
// A scene is drawn into a tiny canvas, snapped to the site's palette with an ordered dither, and the browser
// scales it up with hard pixel edges. It shimmers a little so it reads as "live, but classified".
(function () {
  const PAL = [
    [11, 12, 11], [19, 21, 19], [19, 36, 32], [38, 42, 39], [58, 63, 59],
    [93, 98, 92], [143, 240, 212], [96, 170, 150], [163, 167, 159], [232, 163, 160],
  ];
  const BAYER = [0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5];
  const still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function nearest(r, g, b) {
    let best = 0, bd = 1e9;
    for (let i = 0; i < PAL.length; i++) {
      const p = PAL[i], d = (p[0] - r) ** 2 * 0.3 + (p[1] - g) ** 2 * 0.59 + (p[2] - b) ** 2 * 0.11;
      if (d < bd) { bd = d; best = i; }
    }
    return PAL[best];
  }

  // a seeded random, so a scene keeps its shape between frames
  function rng(seed) {
    let s = seed >>> 0 || 1;
    return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 4294967296);
  }

  // ------------------------------------------------------------ scenes (drawn at full size, then pixelated)
  const SCENES = {
    // a whole trading screen: chart, order book, a face, a strategy list
    lab(ctx, w, h, t, seed) {
      const r = rng(seed);
      ctx.fillStyle = "#0f110f"; ctx.fillRect(0, 0, w, h);
      ctx.strokeStyle = "#262a27"; ctx.lineWidth = 2;
      for (let x = 0; x < w; x += 48) { ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke(); }
      for (let y = 0; y < h; y += 48) { ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(w, y); ctx.stroke(); }
      // candles
      const cw = Math.max(10, w / 46), base = h * 0.62;
      let v = 0;
      for (let i = 0; i < w / cw; i++) {
        const k = i + Math.floor(t * 2);
        const rr = rng(seed + k * 97);
        const d = (rr() - 0.42) * h * 0.08; v += d;
        const y = base - v * 0.6 - Math.sin((k) / 7) * h * 0.08 - i * h * 0.004;
        const hgt = Math.abs(d) + 10;
        ctx.fillStyle = d >= 0 ? "#8ff0d4" : "#e8a3a0";
        ctx.fillRect(i * cw + 2, y - hgt / 2, cw - 4, hgt);
      }
      // equity curve
      ctx.strokeStyle = "#8ff0d4"; ctx.lineWidth = 6; ctx.beginPath();
      for (let x = 0; x <= w; x += 12) {
        const y = h * 0.78 - (x / w) * h * 0.42 - Math.sin(x / 50 + t * 1.5) * 18;
        x ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      }
      ctx.stroke();
      // side panel: book + list
      const px = w * 0.7;
      ctx.fillStyle = "#131513"; ctx.fillRect(px, 0, w - px, h);
      for (let i = 0; i < 14; i++) {
        const bw = (w - px) * (0.25 + 0.7 * r());
        ctx.fillStyle = i < 7 ? "#5b2f2e" : "#1f4a3f";
        ctx.fillRect(w - bw, 20 + i * 24, bw, 16);
      }
      for (let i = 0; i < 6; i++) {
        ctx.fillStyle = i === Math.floor(t * 1.2) % 6 ? "#8ff0d4" : "#a3a79f";
        ctx.fillRect(px + 18, h * 0.62 + i * 26, (w - px) * (0.3 + 0.5 * r()), 12);
      }
      // a big face in the middle
      ctx.fillStyle = "#ece7da";
      ctx.font = `700 ${Math.round(h * 0.16)}px IBM Plex Mono, monospace`;
      ctx.textAlign = "center";
      const eyes = (t * 1.3) % 4 < 0.15 ? "(- -)" : "(o o)";
      ctx.fillText(" .-. ", w * 0.36, h * 0.3);
      ctx.fillText(eyes, w * 0.36, h * 0.46);
      ctx.fillText(" |=| ", w * 0.36, h * 0.62);
    },
    // just "text": a few lines of words, for redacted sentences
    text(ctx, w, h, t, seed) {
      const r = rng(seed);
      ctx.fillStyle = "#0b0c0b"; ctx.fillRect(0, 0, w, h);
      const lines = Math.max(1, Math.round(h / 22));
      for (let l = 0; l < lines; l++) {
        let x = 0;
        const y = 6 + l * (h / lines);
        while (x < w) {
          const ww = 18 + r() * 70;
          ctx.fillStyle = r() < 0.18 ? "#8ff0d4" : "#a3a79f";
          ctx.fillRect(x, y, Math.min(ww, w - x), h / lines - 10);
          x += ww + 10;
        }
      }
      const sweep = (t * 120) % (w + 200) - 100;
      ctx.fillStyle = "rgba(143,240,212,.35)"; ctx.fillRect(sweep, 0, 40, h);
    },
    // a small chart, for the labs cards
    spark(ctx, w, h, t, seed) {
      ctx.fillStyle = "#0f110f"; ctx.fillRect(0, 0, w, h);
      ctx.strokeStyle = seed % 3 === 0 ? "#e8a3a0" : "#8ff0d4"; ctx.lineWidth = 6; ctx.beginPath();
      for (let x = 0; x <= w; x += 8) {
        const y = h * 0.55 - Math.sin(x / 18 + t * 2 + seed) * h * 0.22 - (x / w) * h * 0.2 * (seed % 2 ? 1 : -1);
        x ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      }
      ctx.stroke();
    },
  };

  // ------------------------------------------------------------ mount
  function mount(canvas, opts) {
    opts = opts || {};
    const block = opts.block || 10;
    const scene = SCENES[opts.scene] || SCENES.lab;
    const seed = opts.seed || 7;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    const full = document.createElement("canvas");
    const fctx = full.getContext("2d");
    let w = 0, h = 0, sw = 0, sh = 0, t = 0, visible = true, timer = 0;

    function size() {
      const r = canvas.getBoundingClientRect();
      w = Math.max(40, Math.round(r.width)); h = Math.max(20, Math.round(r.height));
      sw = Math.max(4, Math.ceil(w / block)); sh = Math.max(2, Math.ceil(h / block));
      canvas.width = sw; canvas.height = sh;
      full.width = w; full.height = h;
    }

    function frame() {
      scene(fctx, w, h, t, seed);
      ctx.imageSmoothingEnabled = true;
      ctx.drawImage(full, 0, 0, sw, sh);
      const img = ctx.getImageData(0, 0, sw, sh), d = img.data;
      const noise = rng(seed + Math.floor(t * 8));
      for (let y = 0; y < sh; y++) {
        for (let x = 0; x < sw; x++) {
          const i = (y * sw + x) * 4;
          const th = (BAYER[(y & 3) * 4 + (x & 3)] / 16 - 0.5) * 34;
          let k = 0;
          if (!still && noise() < 0.025) k = (noise() - 0.5) * 120; // shimmer
          const p = nearest(d[i] + th + k, d[i + 1] + th + k, d[i + 2] + th + k);
          d[i] = p[0]; d[i + 1] = p[1]; d[i + 2] = p[2]; d[i + 3] = 255;
        }
      }
      // now and then a row slips sideways, like a bad signal
      if (!still && noise() < 0.35) {
        const row = Math.floor(noise() * sh), shift = Math.round((noise() - 0.5) * 6);
        const copy = d.slice(row * sw * 4, (row + 1) * sw * 4);
        for (let x = 0; x < sw; x++) {
          const sx = Math.min(sw - 1, Math.max(0, x - shift));
          for (let c = 0; c < 4; c++) d[(row * sw + x) * 4 + c] = copy[sx * 4 + c];
        }
      }
      ctx.putImageData(img, 0, 0);
    }

    function loop() {
      clearTimeout(timer);
      if (!visible || document.hidden) return;
      t += 1 / 8;
      frame();
      if (!still) timer = setTimeout(loop, 125);
    }

    size();
    frame();
    if ("IntersectionObserver" in window) {
      new IntersectionObserver((es) => { visible = es[0].isIntersecting; if (visible) loop(); }).observe(canvas);
    } else loop();
    document.addEventListener("visibilitychange", () => { if (!document.hidden) loop(); });
    let rt = 0;
    window.addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { size(); frame(); }, 150); });
    return { redraw: frame };
  }

  window.EchoCensor = {
    mount,
    // every <canvas data-censor="scene" data-block="10" data-seed="3"> on the page
    mountAll(root) {
      (root || document).querySelectorAll("canvas[data-censor]").forEach((c) =>
        mount(c, { scene: c.dataset.censor, block: Number(c.dataset.block) || 10, seed: Number(c.dataset.seed) || 7 }));
    },
  };
})();
EchoCensor.mountAll();
