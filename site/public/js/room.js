// The dark room: the landing intro. Agents stand in the dark on a dotted floor around a
// single point of light (the leader). Idle, the room barely breathes: eyes blink, a faint
// pulse leaves the light now and then. As you scroll, one big echo sweeps across the floor,
// lights every agent it passes and fills the room, and the page comes up with it.
// Real fills from the live feed make that agent flash and send its own small ring out.
// window.EchoRoom.progress (0..1) is driven by js/motion.js from the scroll position.
(function () {
  const cv = document.getElementById("room");
  if (!cv) return;
  const ctx = cv.getContext("2d");
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const FACES = (window.Echo && Echo.FACES) || [{ top: " .-. ", eyes: ["(o o)", "(- -)", "(O O)"], mouth: [" |=| ", " |o| "] }];
  const MINT = [143, 240, 212], TEXT = [236, 231, 218], DARK = [70, 76, 71];
  const LZ = 14;                 // depth of the light (leader) on the floor
  // agents on the floor: [x, z]. z is depth from the camera.
  const SLOTS = [[-4.6, 11.2], [4.4, 10.6], [-1.9, 17.8], [2.4, 18.6], [-7.6, 15.4], [7.8, 16.2], [1.3, 26.5], [-5.4, 21.5], [5.9, 22.4]];
  const mob = () => W < 640;

  let W = 0, H = 0, dpr = 1, fy = 1, fx = 1;
  let agents = [];                // { id, label, x, z, face, lit, hot, blinkAt, appear, look }
  const rings = [];               // { x, z, t0, speed, life, power }
  const specks = [];
  let mouse = null, t0 = performance.now(), lastPulse = 0, running = false, visible = true, last = 0;

  const R = { progress: reduce ? 1 : 0, sp: reduce ? 1 : 0 };
  window.EchoRoom = R;

  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const sstep = (a, b, v) => { const x = clamp((v - a) / (b - a), 0, 1); return x * x * (3 - 2 * x); };
  const mix = (a, b, k) => [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k];
  const rgba = (c, a) => `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${a.toFixed(3)})`;

  function seat(list) {
    const n = mob() ? 7 : SLOTS.length;
    const ids = list.map((a) => a.id).slice(0, n);
    const prev = new Map(agents.map((a) => [a.slot, a]));
    agents = SLOTS.slice(0, n).map((s, i) => {
      const old = prev.get(i);
      const id = ids[i] != null ? ids[i] : null;
      return {
        slot: i, id, label: id != null ? "#" + id : "",
        x: s[0] * (mob() ? 0.78 : 1), z: s[1],
        face: FACES[(id != null ? id : i + 1) % FACES.length],
        lit: old ? old.lit : 0, hot: old ? old.hot : 0,
        blinkAt: old ? old.blinkAt : performance.now() + 1500 + Math.random() * 5000,
        appear: old ? old.appear : 0.5 + i * 0.22,
        look: 0,
      };
    });
  }
  seat([]);
  R.setAgents = (list) => {
    seat((list || []).filter((a) => a && a.id != null));
    if (reduce) { agents.forEach((a) => (a.lit = 1)); draw(performance.now()); }
  };

  for (let i = 0; i < 46; i++) specks.push({ x: (Math.random() - 0.5) * 9, y: Math.random() * 4, z: LZ + (Math.random() - 0.5) * 8, v: 0.05 + Math.random() * 0.12, ph: Math.random() * 6.28 });

  function resize() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = cv.clientWidth; H = cv.clientHeight;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    fy = H * 0.95;
    fx = Math.min(fy, W * (mob() ? 0.62 : 0.6));
    seat(agents.filter((a) => a.id != null).map((a) => ({ id: a.id })));
  }

  // camera: as you scroll, the horizon drops (the camera tilts up) to make room for the copy
  function cam(p) {
    const k = sstep(0.18, 0.75, p);
    const hz = H * ((mob() ? 0.5 : 0.47) + k * (mob() ? 0.2 : 0.25));
    const ch = 2.5 + k * 0.2;
    const sway = Math.sin((performance.now() - t0) / 9000) * 0.35;
    return { hz, ch, sway };
  }
  const proj = (c, x, y, z) => [W / 2 + (x + c.sway) * fx / z, c.hz + (c.ch - y) * fy / z];

  // light at a point on the floor
  function light(x, z, now, p) {
    const lit = sstep(0.05, 0.6, p);
    const d = Math.hypot(x, (z - LZ) * 1.15);
    const pulse = 0.5 + 0.5 * Math.sin((now - t0) / 900);
    let v = 0.035 + 0.13 * lit;                                   // ambient
    v += Math.exp(-d / (1.1 + 5 * lit)) * (0.55 + 0.25 * pulse);  // the light itself
    // the scroll echo: a bright band sweeping out, the room lit behind it
    const Rs = sstep(0.03, 0.62, p) * 46;
    if (Rs > 0.3) {
      const band = Math.max(0, 1 - Math.abs(d - Rs) / 2.2);
      v += band * 0.75 * (1 - sstep(0.55, 0.9, p) * 0.7);
      if (d < Rs) v += 0.09 * Math.exp(-(Rs - d) / 14);
    }
    for (const r of rings) {
      const age = (now - r.t0) / 1000, rr = age * r.speed;
      const dd = Math.hypot(x - r.x, (z - r.z) * 1.15);
      const band = Math.max(0, 1 - Math.abs(dd - rr) / 1.4);
      if (band) v += band * r.power * (1 - age * 1000 / r.life);
    }
    return v;
  }

  function ring(x, z, power, speed, life) {
    if (rings.length > 8) rings.shift();
    rings.push({ x, z, t0: performance.now(), power, speed, life });
  }

  // floor dots are drawn in buckets of equal brightness: one fillStyle per bucket
  const BUCKETS = 14;
  const bucket = Array.from({ length: BUCKETS }, () => []);

  function draw(now) {
    const p = R.sp;
    const c = cam(p);
    const age = (now - t0) / 1000;
    const fadeIn = reduce ? 1 : sstep(0.1, 1.6, age);
    ctx.clearRect(0, 0, W, H);

    // retire old rings
    for (let i = rings.length - 1; i >= 0; i--) if (now - rings[i].t0 > rings[i].life) rings.splice(i, 1);
    // idle pulse from the light, quiet in the dark, a little stronger once lit
    if (!reduce && now - lastPulse > 5200 - 2200 * sstep(0.2, 0.8, p)) {
      lastPulse = now;
      ring(0, LZ, 0.16 + 0.2 * sstep(0.1, 0.7, p), 5.5, 7000);
    }

    // ---- floor
    for (const b of bucket) b.length = 0;
    const step = mob() ? 0.95 : 0.8;
    for (let z = 4.5; z < 52; z += step * (0.6 + z / 40)) {
      const span = 4 + z * (W / fx) * 0.55;
      for (let x = -span; x <= span; x += step) {
        const [sx, sy] = proj(c, x, 0, z);
        if (sx < -4 || sx > W + 4 || sy > H + 4) continue;
        let v = light(x, z, now, p);
        v *= 1 - sstep(24, 52, z) * 0.8;          // fog
        v *= 0.45 + 0.55 * sstep(4.5, 9, z);      // the nearest rows stay quiet
        v *= fadeIn;
        if (v < 0.03) continue;
        const k = Math.min(BUCKETS - 1, Math.floor(Math.min(1, v) * BUCKETS));
        bucket[k].push(sx, sy, Math.min(2.2, Math.max(1, 2.4 * 10 / z)));
      }
    }
    for (let k = 0; k < BUCKETS; k++) {
      const b = bucket[k];
      if (!b.length) continue;
      const a = (k + 0.5) / BUCKETS;
      ctx.fillStyle = rgba(mix(DARK, MINT, Math.min(1, a * 1.4)), Math.min(0.85, a * 0.95));
      for (let i = 0; i < b.length; i += 3) { const s = b[i + 2]; ctx.fillRect(b[i] - s / 2, b[i + 1] - s / 2, s, s); }
    }

    // ---- the light (leader) and its beam
    const [lx, ly] = proj(c, 0, 0, LZ);
    const pulse = 0.5 + 0.5 * Math.sin((now - t0) / 900);
    const lit = sstep(0.05, 0.6, p);
    const glowR = (60 + 160 * lit + 14 * pulse) * (W < 640 ? 0.7 : 1);
    let g = ctx.createRadialGradient(lx, ly, 0, lx, ly, glowR);
    g.addColorStop(0, rgba(MINT, (0.26 + 0.12 * pulse) * fadeIn));
    g.addColorStop(0.35, rgba(MINT, 0.06 * fadeIn));
    g.addColorStop(1, rgba(MINT, 0));
    ctx.fillStyle = g;
    ctx.fillRect(lx - glowR, ly - glowR, glowR * 2, glowR * 2);
    const beamH = (40 + 220 * lit) * fadeIn;
    g = ctx.createLinearGradient(lx, ly, lx, ly - beamH);
    g.addColorStop(0, rgba(MINT, 0.55 * fadeIn));
    g.addColorStop(1, rgba(MINT, 0));
    ctx.fillStyle = g;
    ctx.fillRect(lx - 0.75, ly - beamH, 1.5, beamH);
    ctx.fillStyle = rgba([255, 255, 255], (0.7 + 0.3 * pulse) * fadeIn);
    ctx.beginPath(); ctx.arc(lx, ly, 2.2 + pulse, 0, 6.29); ctx.fill();

    // dust in the light
    for (const s of specks) {
      s.y += s.v * 0.016; if (s.y > 4.2) s.y = 0;
      const sx0 = s.x + Math.sin(age * 0.4 + s.ph) * 0.3;
      if (s.z < 5) continue;
      const [sx, sy] = proj(c, sx0, s.y, s.z);
      const a = Math.max(0, 0.35 - Math.hypot(sx0, s.z - LZ) / 14) * (0.4 + lit) * fadeIn * (0.5 + 0.5 * Math.sin(age * 1.3 + s.ph));
      if (a < 0.02) continue;
      ctx.fillStyle = rgba(MINT, a);
      ctx.fillRect(sx, sy, 1.4, 1.4);
    }

    // ---- agents, far to near
    const Rs = sstep(0.03, 0.62, p) * 46;
    const sorted = agents.slice().sort((a, b) => b.z - a.z);
    const S = mob() ? 13.5 : clamp(W / 82, 11, 18);
    const lh = 1.12;
    ctx.textAlign = "center"; ctx.textBaseline = "alphabetic";
    for (const a of sorted) {
      const d = Math.hypot(a.x, (a.z - LZ) * 1.15);
      // the scroll echo lights an agent for good once it passes; idle rings only brush it
      const target = d < Rs ? 1 : 0;
      a.lit += (target - a.lit) * (target ? 0.08 : 0.05);
      let brush = 0;
      for (const r of rings) {
        const rr = ((now - r.t0) / 1000) * r.speed;
        const dd = Math.hypot(a.x - r.x, (a.z - r.z) * 1.15);
        const band = Math.max(0, 1 - Math.abs(dd - rr) / 1.6) * r.power * (1 - (now - r.t0) / r.life);
        if (band > brush) brush = band;
      }
      if (brush > 0.1 && a.hot < 0.4) a.hot = Math.max(a.hot, brush * 1.6);
      a.hot = Math.max(0, a.hot - 0.012);
      if (mouse) {
        const [mx0, my0] = proj(c, a.x, 0.9, a.z);
        const md = Math.hypot(mouse.x - mx0, mouse.y - my0);
        if (md < 120) a.hot = Math.max(a.hot, 0.5 * (1 - md / 120));
        a.look += ((mouse.x > mx0 + 10 ? 1 : mouse.x < mx0 - 10 ? -1 : 0) * Math.min(1, 180 / (md + 1)) - a.look) * 0.08;
      } else a.look *= 0.95;

      const appear = reduce ? 1 : sstep(a.appear, a.appear + 0.9, age);
      const eyesOn = reduce ? 1 : sstep(a.appear - 0.25, a.appear + 0.2, age);
      const b = clamp(0.14 + 0.86 * a.lit + brush * 0.9 + a.hot * 0.4, 0, 1);
      const px = S * 14 / a.z;
      const [sx, sy] = proj(c, a.x, 0, a.z);
      ctx.font = `${px.toFixed(1)}px 'IBM Plex Mono', ui-monospace, monospace`;
      const blinking = now > a.blinkAt && now < a.blinkAt + 140;
      if (now > a.blinkAt + 140) a.blinkAt = now + 2500 + Math.random() * 6000;
      const hot = a.hot > 0.35;
      const eyes = a.face.eyes[hot ? 2 : blinking ? 1 : 0];
      const mouth = a.face.mouth[hot && (now / 200 | 0) % 2 ? 1 : 0];
      const ox = a.look * px * 0.25;
      const y3 = sy - px * 0.15, y2 = y3 - px * lh, y1 = y2 - px * lh;

      // soft glow behind lit agents + a pool of light on the floor
      if (b > 0.3) {
        const gr = px * 3.2;
        const gg = ctx.createRadialGradient(sx, y2, 0, sx, y2, gr);
        gg.addColorStop(0, rgba(MINT, 0.10 * b * appear));
        gg.addColorStop(1, rgba(MINT, 0));
        ctx.fillStyle = gg; ctx.fillRect(sx - gr, y2 - gr, gr * 2, gr * 2);
        ctx.fillStyle = rgba(MINT, 0.07 * b * appear);
        ctx.beginPath(); ctx.ellipse(sx, sy + px * 0.1, px * 1.9, px * 0.32, 0, 0, 6.29); ctx.fill();
      }
      const body = mix(DARK, TEXT, b);
      const eyeCol = mix([110, 120, 114], MINT, Math.min(1, b * 1.2));
      ctx.shadowColor = rgba(MINT, 0.6 * b);
      ctx.shadowBlur = 10 * b;
      ctx.fillStyle = rgba(body, (0.35 + 0.65 * b) * appear);
      ctx.fillText(a.face.top, sx, y1);
      ctx.fillText(mouth, sx, y3);
      ctx.fillStyle = rgba(eyeCol, (0.5 + 0.5 * b) * Math.max(eyesOn, appear));
      ctx.fillText(eyes, sx + ox, y2);
      ctx.shadowBlur = 0;
      if (a.label && a.lit > 0.2) {
        ctx.font = `${Math.max(9, px * 0.55).toFixed(1)}px 'IBM Plex Mono', ui-monospace, monospace`;
        ctx.fillStyle = rgba([163, 167, 159], 0.55 * a.lit * appear);
        ctx.fillText(a.label, sx, sy + px * 0.95);
      }
    }

    // flashlight: the cursor carries a little light of its own
    if (mouse && !reduce) {
      const mg = ctx.createRadialGradient(mouse.x, mouse.y, 0, mouse.x, mouse.y, 160);
      mg.addColorStop(0, rgba(MINT, 0.05));
      mg.addColorStop(1, rgba(MINT, 0));
      ctx.fillStyle = mg; ctx.fillRect(mouse.x - 160, mouse.y - 160, 320, 320);
    }
  }

  function loop(now) {
    if (!running) return;
    R.sp += (R.progress - R.sp) * 0.1;
    if (now - last >= 33) { last = now; draw(now); }
    requestAnimationFrame(loop);
  }
  function start() { if (running || reduce || !visible || document.hidden) return; running = true; requestAnimationFrame(loop); }
  function stop() { running = false; }

  // a real fill: that agent lights up and echoes
  if (window.Echo && Echo.onFeed && !reduce) {
    Echo.onFeed((ev, live) => {
      if (!live || ev.type !== "fill") return;
      const a = agents.find((x) => x.id === ev.agentId);
      if (!a) return;
      a.hot = 1.4;
      ring(a.x, a.z, 0.45, 7, 4500);
    });
  }

  const stage = cv.parentElement;
  stage.addEventListener("pointermove", (e) => { if (e.pointerType === "mouse") { const r = cv.getBoundingClientRect(); mouse = { x: e.clientX - r.left, y: e.clientY - r.top }; } });
  stage.addEventListener("pointerleave", () => (mouse = null));
  stage.addEventListener("click", (e) => {
    if (e.target.closest("a,button")) return;
    // click the floor: send your own echo from the light
    ring(0, LZ, 0.5, 9, 5000);
  });

  new IntersectionObserver((es) => { visible = es[0].isIntersecting; visible ? start() : stop(); }).observe(stage);
  document.addEventListener("visibilitychange", () => (document.hidden ? stop() : start()));
  window.addEventListener("resize", () => { clearTimeout(resize._t); resize._t = setTimeout(() => { resize(); draw(performance.now()); }, 120); });
  resize();
  if (reduce) { R.sp = 1; agents.forEach((a) => (a.lit = 1)); draw(performance.now()); }
  else start();
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { resize(); if (reduce) draw(performance.now()); });
  R.redraw = () => draw(performance.now());
})();
