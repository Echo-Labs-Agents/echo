// Animated background for every page: a "digital wave". A grid of ASCII dots with slow
// interfering waves rolling across it, so bright crests of characters sweep the screen.
// Real agent fills from the live feed send a ripple through it ("every trade has an echo").
// Sits behind all content, ~24fps, pauses when the tab is hidden, static for reduced motion.
(function () {
  const BASE = 0.05;        // resting dot brightness
  const CREST = 0.3;        // brightest crest: visible, still behind the content
  const CHARS = [".", "·", ":", "+", "*", "#"];
  const ACCENT = [143, 240, 212], ROSE = [232, 163, 160];
  const RIPPLE_SPEED = 90, RIPPLE_BAND = 34;

  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const cv = document.createElement("canvas");
  cv.id = "bgfx";
  cv.setAttribute("aria-hidden", "true");
  document.body.prepend(cv);
  document.body.classList.add("has-bgfx");
  const ctx = cv.getContext("2d");
  let W = 0, H = 0, dpr = 1, STEP = 22, pts = [];
  const ripples = [];

  function resize() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = window.innerWidth; H = window.innerHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    cv.style.width = W + "px"; cv.style.height = H + "px";
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    // keep the number of characters bounded so big screens stay smooth
    STEP = Math.max(20, Math.round(Math.sqrt((W * H) / 3600)));
    pts = [];
    for (let y = STEP / 2; y < H; y += STEP) for (let x = STEP / 2; x < W; x += STEP) pts.push(x, y);
    draw(performance.now());
  }

  function spawn(x, y, rose) {
    if (ripples.length > 6) ripples.shift();
    ripples.push({ x: x ?? Math.random() * W, y: y ?? Math.random() * H, t0: performance.now(), rose: !!rose, life: 6000 });
  }

  function wave(x, y, t) {
    // three slow waves at different angles and speeds; their crests interfere into moving bands
    const a = Math.sin(x * 0.0085 + y * 0.0032 - t * 0.55);
    const b = Math.sin(x * 0.0031 - y * 0.0094 + t * 0.38);
    const c = Math.sin((x + y) * 0.0052 - t * 0.85 + Math.sin(t * 0.2) * 1.5);
    const v = (0.5 * a + 0.3 * b + 0.2 * c + 1) / 2;   // 0..1
    return v * v * v;                                   // sharpen: mostly dim, bright crests
  }

  function draw(now) {
    const t = now / 1000;
    ctx.clearRect(0, 0, W, H);
    ctx.font = `${Math.round(STEP * 0.55)}px 'IBM Plex Mono', ui-monospace, monospace`;
    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    const live = ripples.filter((r) => now - r.t0 < r.life);
    ripples.length = 0; ripples.push(...live);
    for (let i = 0; i < pts.length; i += 2) {
      const x = pts[i], y = pts[i + 1];
      let k = wave(x, y, t);
      let col = ACCENT, ripple = 0;
      for (const r of live) {
        const age = (now - r.t0) / 1000;
        const d = Math.abs(Math.hypot(x - r.x, (y - r.y) * 1.15) - age * RIPPLE_SPEED);
        if (d < RIPPLE_BAND) {
          const rk = (1 - d / RIPPLE_BAND) * (1 - (now - r.t0) / r.life);
          if (rk > ripple) { ripple = rk; if (r.rose) col = ROSE; }
        }
      }
      k = Math.min(1, k + ripple * 0.9);
      const alpha = BASE + (CREST - BASE) * k;
      if (alpha < 0.03) continue;
      ctx.fillStyle = `rgba(${col[0]},${col[1]},${col[2]},${alpha.toFixed(3)})`;
      ctx.fillText(CHARS[Math.min(CHARS.length - 1, Math.floor(k * CHARS.length))], x, y);
    }
  }

  let last = 0, timer = 0, running = false;
  function loop(now) {
    if (!running) return;
    if (now - last >= 42) { last = now; draw(now); }   // ~24fps
    requestAnimationFrame(loop);
  }
  function start() {
    if (reduce || running) return;
    running = true; requestAnimationFrame(loop);
    clearInterval(timer);
    timer = setInterval(() => { if (Math.random() < 0.5) spawn(); }, 6000);
  }
  function stop() { running = false; clearInterval(timer); }

  window.addEventListener("resize", () => { clearTimeout(resize._t); resize._t = setTimeout(resize, 150); });
  document.addEventListener("visibilitychange", () => (document.hidden ? stop() : start()));
  resize();
  if (!reduce) {
    start();
    if (window.Echo && Echo.onFeed) {
      Echo.onFeed((ev, live) => { if (live && ev.type === "fill") spawn(undefined, undefined, ev.side === "SHORT"); });
    }
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(resize);
})();
