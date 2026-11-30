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

  // ---------------------------------------------------------------- the glitch door: letters scramble in bursts and on hover
  document.querySelectorAll(".glitch").forEach((g) => {
    const span = g.querySelector("span"), text = g.dataset.text;
    if (!span || reduce) return;
    const burst = (ms) => scramble(span, text, ms);
    g.addEventListener("pointerenter", () => burst(520));
    g.addEventListener("focus", () => burst(520));
    setInterval(() => { if (!document.hidden && Math.random() < 0.6) burst(380); }, 4000);
  });
})();
