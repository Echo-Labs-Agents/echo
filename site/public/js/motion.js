// Landing page motion: the intro scrub, word-by-word heading reveals, staggered blocks,
// echo-line dividers, scroll-scrubbed pieces (floor box, kinetic type, the mint CTA wipe),
// the hide-on-scroll header and the chapter index. Native scrolling is never hijacked:
// values are eased toward the scroll position each frame instead.
(function () {
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const root = document.documentElement;
  if (!reduce) root.classList.add("motion");
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const sstep = (a, b, v) => { const x = clamp((v - a) / (b - a), 0, 1); return x * x * (3 - 2 * x); };
  const expo = (x) => (x >= 1 ? 1 : 1 - Math.pow(2, -10 * x));

  // ---------------------------------------------------------------- split words
  function splitWords(el) {
    let i = 0;
    const walk = (node) => {
      [...node.childNodes].forEach((n) => {
        if (n.nodeType === 3) {
          const parts = n.textContent.split(/(\s+)/);
          const frag = document.createDocumentFragment();
          parts.forEach((w) => {
            if (!w) return;
            if (/^\s+$/.test(w)) { frag.appendChild(document.createTextNode(" ")); return; }
            const o = document.createElement("span"); o.className = "w";
            const inner = document.createElement("span"); inner.textContent = w;
            inner.style.setProperty("--i", i++);
            o.appendChild(inner); frag.appendChild(o);
          });
          n.replaceWith(frag);
        } else if (n.nodeType === 1 && n.tagName !== "BR") walk(n);
      });
    };
    walk(el);
    el.classList.add("split");
  }
  document.querySelectorAll("[data-words]").forEach(splitWords);
  document.querySelectorAll("[data-stagger]").forEach((box) => {
    [...box.querySelectorAll(box.dataset.stagger || ":scope > *")].forEach((c, i) => { c.classList.add("st"); c.style.setProperty("--i", i); });
  });

  // ---------------------------------------------------------------- reveal once on entry
  const revealEls = document.querySelectorAll("[data-words], [data-reveal], [data-stagger], section.block, .echoes");
  if (reduce || !("IntersectionObserver" in window)) revealEls.forEach((e) => e.classList.add("in"));
  else {
    const io = new IntersectionObserver((es) => es.forEach((e) => {
      if (!e.isIntersecting) return;
      e.target.classList.add("in");
      io.unobserve(e.target);
      if (e.target.id === "split") countUp(e.target);
    }), { rootMargin: "0px 0px -14% 0px", threshold: 0.01 });
    revealEls.forEach((e) => io.observe(e));
  }

  function countUp(sec) {
    sec.querySelectorAll(".splitnums .pct").forEach((el, k) => {
      const to = parseInt(el.textContent, 10);
      if (!to) return;
      const t0 = performance.now() + k * 120;
      const step = (now) => {
        const x = clamp((now - t0) / 1400, 0, 1);
        el.textContent = Math.round(to * expo(x)) + "%";
        if (x < 1) requestAnimationFrame(step);
      };
      el.textContent = "0%";
      requestAnimationFrame(step);
    });
  }

  // ---------------------------------------------------------------- text scramble
  const GLYPHS = "._-:=+*#@<>/\\";
  function scramble(el, text, ms = 700) {
    const from = el.textContent, len = Math.max(from.length, text.length), t0 = performance.now();
    clearTimeout(el._sc);
    const step = (now) => {
      const x = clamp((now - t0) / ms, 0, 1);
      let out = "";
      for (let i = 0; i < len; i++) {
        const done = i / len < x;
        if (done) out += text[i] || "";
        else out += Math.random() < 0.5 ? (from[i] || "") : GLYPHS[(Math.random() * GLYPHS.length) | 0];
      }
      el.textContent = out;
      if (x < 1) el._sc = requestAnimationFrame(step);
      else el.textContent = text;
    };
    el._sc = requestAnimationFrame(step);
  }

  // ---------------------------------------------------------------- intro choreography
  const intro = document.getElementById("intro");
  const whisper = document.getElementById("whisperTxt");
  const h1 = intro && intro.querySelector("h1");
  if (h1) splitWords(h1);
  let phase = -1;
  const PHASES = [
    [0, "waiting for a signal"],
    [0.05, "signal received"],
  ];
  function introState(p) {
    let ph = 0;
    PHASES.forEach((x, i) => { if (p >= x[0]) ph = i; });
    if (ph !== phase && whisper) { phase = ph; if (!reduce) scramble(whisper, PHASES[ph][1]); else whisper.textContent = PHASES[ph][1]; }
    intro.classList.toggle("s-dark", p < 0.04);
    intro.classList.toggle("s-title", p >= 0.16);
    intro.classList.toggle("s-copy", p >= 0.34);
    intro.classList.toggle("s-lit", p >= 0.6);
    intro.style.setProperty("--ip", p.toFixed(4));
    if (window.EchoRoom) EchoRoom.progress = p;
    // the site's background dots come up with the light
    const bg = document.getElementById("bgfx");
    if (bg) bg.style.opacity = (0.08 + 0.92 * sstep(0.08, 0.7, p)).toFixed(3);
  }
  if (intro && reduce) introState(1);

  const hint = document.getElementById("scrollHint");
  if (hint && intro) hint.addEventListener("click", () => {
    const top = intro.offsetTop + (intro.offsetHeight - innerHeight) * 0.62;
    window.scrollTo({ top, behavior: reduce ? "auto" : "smooth" });
  });

  // ---------------------------------------------------------------- header
  const header = document.querySelector("header.top");
  let lastY = scrollY;
  function headerState(y) {
    if (!header) return;
    const past = y > (intro ? intro.offsetTop + intro.offsetHeight - innerHeight * 0.6 : 120);
    header.classList.toggle("solid", past);
    if (Math.abs(y - lastY) > 6) {
      header.classList.toggle("away", y > lastY && y > 160 && !header.matches(":focus-within"));
      lastY = y;
    }
  }

  // ---------------------------------------------------------------- chapter index
  const chapters = [...document.querySelectorAll("[data-chapter]")];
  const idxNum = document.getElementById("idxNum"), idxName = document.getElementById("idxName"), idxBar = document.getElementById("idxBar");
  let curChapter = -1;
  function chapterState() {
    if (!idxName) return;
    const mid = innerHeight * 0.5;
    let c = 0;
    chapters.forEach((el, i) => { if (el.getBoundingClientRect().top < mid) c = i; });
    if (c !== curChapter) {
      curChapter = c;
      idxNum.textContent = String(c + 1).padStart(2, "0");
      if (reduce) idxName.textContent = chapters[c].dataset.chapter; else scramble(idxName, chapters[c].dataset.chapter, 450);
    }
    const max = document.documentElement.scrollHeight - innerHeight;
    idxBar.style.transform = `scaleX(${clamp(scrollY / (max || 1), 0, 1).toFixed(4)})`;
  }

  // ---------------------------------------------------------------- scrubbed elements
  const scrubs = [...document.querySelectorAll("[data-scrub]")];
  const cta = document.querySelector(".ctawipe");
  const rings = cta ? [...cta.querySelectorAll(".ring")] : [];

  let sy = scrollY;
  function frame() {
    const y = scrollY;
    sy += (y - sy) * (reduce ? 1 : 0.14);
    if (Math.abs(y - sy) < 0.3) sy = y;
    const vh = innerHeight;

    if (intro && !reduce) {
      const span = intro.offsetHeight - vh;
      introState(clamp((sy - intro.offsetTop) / (span || 1), 0, 1));
    }
    headerState(y);
    chapterState();

    for (const el of scrubs) {
      const r = el.getBoundingClientRect();
      const top = r.top + (y - sy);              // eased position
      if (top > vh * 1.4 || top + r.height < -vh * 0.4) continue;
      // 0 when the element's top enters the bottom of the screen, 1 when it reaches --end of the screen
      const end = parseFloat(el.dataset.end || "0.35");
      const p = reduce ? 1 : clamp((vh - top) / (vh * (1 - end)), 0, 1);
      el.style.setProperty("--p", p.toFixed(4));
      if (el.dataset.scrub === "travel") {
        // continuous: -1 .. 1 as it crosses the screen
        el.style.setProperty("--t", clamp((vh - top) / (vh + r.height), 0, 1).toFixed(4));
      }
    }

    if (cta) {
      const r = cta.getBoundingClientRect();
      const top = r.top + (y - sy);
      const p = reduce ? 1 : clamp((vh - top) / (vh * 0.75), 0, 1);
      const e = 1 - Math.pow(1 - p, 3);
      const maxR = Math.hypot(r.width, r.height) * 0.62;
      cta.style.setProperty("--r", (e * maxR).toFixed(1) + "px");
      rings.forEach((ring, i) => {
        const rr = e * maxR + 26 + i * 34;
        ring.style.width = ring.style.height = rr * 2 + "px";
        ring.style.opacity = (p > 0.02 && p < 0.98 ? (0.55 - i * 0.18) * (1 - p) : 0).toFixed(3);
      });
    }
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  // ---------------------------------------------------------------- light that follows the pointer on cells
  document.addEventListener("pointermove", (e) => {
    const cell = e.target.closest && e.target.closest(".cell, .x4live, .floorbox");
    if (!cell) return;
    const r = cell.getBoundingClientRect();
    cell.style.setProperty("--mx", (e.clientX - r.left) + "px");
    cell.style.setProperty("--my", (e.clientY - r.top) + "px");
  }, { passive: true });

  // ---------------------------------------------------------------- the glitch door: an ASCII box that runs itself
  // Edges march, a pixel snake runs the frame, and in bursts the label dissolves through an ASCII ramp
  // and reforms. Hover makes it restless. Redrawn at ~11fps so it moves in whole characters, not smoothly.
  document.querySelectorAll(".glitch").forEach((g) => {
    const pre = g.querySelector(".gx");
    if (!pre) return;
    const LABEL = "ENTER THE ECHO LABS";
    const RAMP = "@#%*+=-:.";
    const NOISE = "#%*+=:/\\<>[]{}";
    const PAD = 3, ARW = 4;
    const W = PAD + LABEL.length + 2 + ARW + 2;          // inner width
    const COLS = W + 2;
    // perimeter, clockwise from the top-left corner
    const per = [];
    for (let c = 0; c < COLS; c++) per.push([0, c]);
    per.push([1, COLS - 1]);
    for (let c = COLS - 1; c >= 0; c--) per.push([2, c]);
    per.push([1, 0]);
    const P = per.length;
    let f = 0, hover = false, burst = null, dead = new Set();
    const esc = (ch) => (ch === "<" ? "&lt;" : ch === ">" ? "&gt;" : ch === "&" ? "&amp;" : ch);

    function render() {
      f++;
      const now = performance.now();
      const grid = [[], [], []], cls = [[], [], []];
      const set = (r, c, ch, k) => { grid[r][c] = ch; cls[r][c] = k || ""; };
      // frame
      for (let c = 0; c < COLS; c++) { const corner = c === 0 || c === COLS - 1; set(0, c, corner ? "+" : "-", "e"); set(2, c, corner ? "+" : "-", "e"); }
      set(1, 0, "|", "e"); set(1, COLS - 1, "|", "e");
      // marching dashes
      const speed = hover ? 2 : 1;
      per.forEach(([r, c], i) => { if (((i - f * speed) % 5 + 5) % 5 === 0 && grid[r][c] === "-") set(r, c, "=", "e"); });
      // the snake: a bright pixel with a tail
      const head = (f * speed) % P;
      for (let k = 0; k < 5; k++) {
        const [r, c] = per[(head - k + P) % P];
        set(r, c, k === 0 ? "#" : k < 2 ? "*" : k < 4 ? "+" : ".", k === 0 ? "h" : "t");
      }
      if (hover) {
        const [r, c] = per[(head + Math.floor(P / 2)) % P];      // a second snake on hover
        set(r, c, "#", "h");
      }
      // inner row
      for (let c = 1; c <= W; c++) set(1, c, " ");
      const x0 = 1 + PAD;
      let wave = -99;
      if (burst) {
        const x = (now - burst.t0) / burst.dur;
        if (x >= 1) burst = null; else wave = x * (LABEL.length + RAMP.length + 2);
      }
      for (let j = 0; j < LABEL.length; j++) {
        let ch = LABEL[j], k = "";
        const d = wave - j;
        if (ch !== " " && d > 0 && d < RAMP.length) {
          // the wave front eats the letter (@ first), then it reforms through lighter marks
          const i = Math.floor(d);
          ch = RAMP[i]; k = i < 3 ? "r" : "w";
        } else if (ch !== " " && Math.random() < (hover ? 0.06 : 0.012)) {
          ch = NOISE[(Math.random() * NOISE.length) | 0]; k = "r";
        }
        set(1, x0 + j, ch, k);
      }
      // arrow walking right: >   ->  -->  --->
      const step = Math.floor(f / (hover ? 1 : 3)) % ARW;
      const ax = x0 + LABEL.length + 2;
      for (let i = 0; i < ARW; i++) set(1, ax + i, i < step ? "-" : i === step ? ">" : " ", i === step ? "h" : "t");
      // a few dead pixels flicker inside the box
      if (Math.random() < (hover ? 0.5 : 0.15)) dead.add((1 + Math.floor(Math.random() * W)));
      dead.forEach((c) => { if (grid[1][c] === " ") set(1, c, Math.random() < 0.5 ? "." : ":", "d"); if (Math.random() < 0.4) dead.delete(c); });

      pre.innerHTML = grid.map((row, r) => row.map((ch, c) => cls[r][c] ? `<span class="${cls[r][c]}">${esc(ch)}</span>` : esc(ch)).join("")).join("\n");
    }

    if (reduce) { f = 0; render(); return; }
    let timer = 0, onScreen = false;
    const tick = () => { render(); if (hover && !burst) burst = { t0: performance.now(), dur: 650 }; };
    const run = () => { clearInterval(timer); if (onScreen && !document.hidden) timer = setInterval(tick, 90); };
    new IntersectionObserver((es) => { onScreen = es[0].isIntersecting; run(); }).observe(g);
    document.addEventListener("visibilitychange", run);
    setInterval(() => { if (onScreen && !burst && Math.random() < 0.75) burst = { t0: performance.now(), dur: 900 }; }, 2600);
    g.addEventListener("pointerenter", () => { hover = true; burst = { t0: performance.now(), dur: 550 }; });
    g.addEventListener("pointerleave", () => (hover = false));
    g.addEventListener("focus", () => { burst = { t0: performance.now(), dur: 550 }; });
    render();
  });

  // ---------------------------------------------------------------- locked blocks: real text hidden under shifting ASCII
  // Every letter shows as a noise glyph that keeps shifting; a decode window sweeps through now and then
  // and shows a few real letters before they sink back. Hover widens the window. Spaces stay, so word shapes show.
  const DITHER = ".:-=+*#%@/\\";
  const noise = () => DITHER[(Math.random() * DITHER.length) | 0];
  const locks = [...document.querySelectorAll(".lock")].map((el) => {
    const mk = (txt) => [...txt].map((ch) => ({ ch, g: ch === " " ? " " : noise() }));
    return { el, title: mk(el.dataset.title || ""), desc: mk(el.dataset.desc || ""), tEl: el.querySelector(".lk-title"), dEl: el.querySelector(".lk-desc"),
      num: el.querySelector(".lk-top b"), icon: el.querySelector(".lk-icon"), sweep: null, hover: false, f: 0 };
  });
  const escH = (c) => (c === "<" ? "&lt;" : c === ">" ? "&gt;" : c === "&" ? "&amp;" : c);
  function paint(L, cells, el, now, offset, total) {
    let html = "";
    cells.forEach((c, i) => {
      if (c.ch === " ") { html += " "; return; }
      if (!reduce && Math.random() < (L.hover ? 0.2 : 0.07)) c.g = noise();
      let cls = "", out = c.g;
      if (L.sweep) {
        const pos = ((now - L.sweep.t0) / L.sweep.dur) * (total + 16) - 8;
        const d = Math.abs(offset + i - pos), win = L.hover ? 7 : 3;
        if (d < win * 0.5) { out = c.ch; cls = "v"; }
        else if (d < win) { out = Math.random() < 0.5 ? c.ch : c.g; cls = "v2"; }
      }
      html += cls ? `<span class="${cls}">${escH(out)}</span>` : escH(out);
    });
    el.innerHTML = html;
  }
  function lockFrame() {
    const now = performance.now();
    locks.forEach((L) => {
      L.f++;
      if (L.sweep && now - L.sweep.t0 > L.sweep.dur) L.sweep = null;
      const total = L.title.length + L.desc.length;
      paint(L, L.title, L.tEl, now, 0, total);
      paint(L, L.desc, L.dEl, now, L.title.length, total);
      // the number and the lock icon flicker too
      if (L.num && !reduce) L.num.textContent = Math.random() < 0.08 ? "0" + noise() : L.num.dataset.n;
      if (L.icon && !reduce) L.icon.textContent = " .-.\n | |\n[" + (Math.random() < 0.15 ? noise() + noise() + noise() : "###") + "]";
    });
  }
  // an unlocked block decodes out of the noise once, the first time it scrolls into view
  document.querySelectorAll("[data-decode] [data-text]").forEach((el) => {
    if (reduce) return;
    const text = el.dataset.text;
    el.textContent = [...text].map((ch) => (ch === " " ? " " : noise())).join("");
    const io = new IntersectionObserver((es) => {
      if (!es.some((e) => e.isIntersecting)) return;
      io.disconnect();
      const t0 = performance.now(), dur = 900 + text.length * 8;
      const step = () => {
        const p = Math.min(1, (performance.now() - t0) / dur);
        el.textContent = [...text].map((ch, i) => (ch === " " || i / text.length < p ? ch : noise())).join("");
        if (p < 1) requestAnimationFrame(step);
      };
      setTimeout(step, 250);
    }, { threshold: 0.6 });
    io.observe(el);
  });

  if (locks.length) {
    lockFrame();
    if (!reduce) {
      let lockTimer = 0, lockVis = false;
      const runLocks = () => { clearInterval(lockTimer); if (lockVis && !document.hidden) lockTimer = setInterval(lockFrame, 110); };
      new IntersectionObserver((es) => { lockVis = es.some((e) => e.isIntersecting); runLocks(); }).observe(document.querySelector(".lockgrid"));
      document.addEventListener("visibilitychange", runLocks);
      let k = 0;
      setInterval(() => {
        if (!lockVis) return;
        const L = locks[k++ % locks.length];
        if (!L.sweep) L.sweep = { t0: performance.now(), dur: 2600 };
      }, 1700);
      locks.forEach((L) => {
        L.el.addEventListener("pointerenter", () => { L.hover = true; L.sweep = { t0: performance.now(), dur: 2000 }; });
        L.el.addEventListener("pointerleave", () => (L.hover = false));
      });
    }
  }
})();
