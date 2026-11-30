// The echo map: a tilted, slowly turning 3D ASCII ripple. Leader pillar (@) in the middle,
// agents ride the rings as [n]; an agent that just traded flips to <n> with a dotted line home.
(function () {
  const W = 72, H = 32, CX = 36, CY = 17;
  const RAMP = ".,-~:=+*#%@";
  const POS = [[6, 0.6], [10, 2.4], [14, 4.0], [8, 5.2], [12, 1.4], [16, 3.1], [4, 3.6]];

  // pitch: how far the camera looks down on the disc (radians). The hero map used 0.65; the dark room
  // lowers it as the map settles onto the floor so it matches the room's low camera.
  function build(t, agents, fresh, pitch, pillar) {
    const tilt = pitch == null ? 0.65 : pitch, PH = pillar == null ? 7.5 : pillar;
    const grid = () => Array.from({ length: H }, () => Array(W).fill(" "));
    const base = grid(), top = grid();
    const zb = Array.from({ length: H }, () => Array(W).fill(1e9));
    const rot = t * 0.018, cp = Math.cos(tilt), sp = Math.sin(tilt), F = 60, A = 1.7, ph = t * 0.2;
    const ht = (r) => A * Math.sin(r * 0.9 - ph) * Math.exp(-r / 20);
    const proj = (x, y, z) => {
      const d = z * cp - y * sp, k = F / (F + d);
      return [Math.round(CX + x * k * 1.5), Math.round(CY - (y * cp + z * sp) * k), d];
    };
    const plot = (x, y, z, lvl) => {
      const [c, r, d] = proj(x, y, z);
      if (c < 0 || c >= W || r < 0 || r >= H || d >= zb[r][c]) return;
      zb[r][c] = d;
      base[r][c] = RAMP[Math.max(0, Math.min(10, lvl))];
    };
    const put = (c, r, s) => {
      for (let j = 0; j < s.length; j++) {
        const cc = c + j;
        if (cc >= 0 && cc < W && r >= 0 && r < H) { top[r][cc] = s[j]; base[r][cc] = " "; }
      }
    };
    for (let s = 0; s < 16; s++) {
      const th = (s / 16) * Math.PI * 2 + rot;
      for (let R = 1; R <= 16; R += 0.5) plot(R * Math.cos(th), ht(R), R * Math.sin(th), 0);
    }
    for (let ri = 1; ri <= 8; ri++) {
      const R = ri * 2, n = Math.round(R * 14), h = ht(R);
      for (let j = 0; j < n; j++) {
        const th = (j / n) * Math.PI * 2 + rot, z = R * Math.sin(th);
        plot(R * Math.cos(th), h, z, Math.round((h / A + 1) * 3) + (z < 0 ? 4 : 1));
      }
    }
    const lt = proj(0, PH, 0);
    for (let y = 0; y < PH; y += 0.5) { const [c, r] = proj(0, y, 0); put(c, r, "|"); }
    put(lt[0], lt[1], t % 8 < 4 ? "@" : "O");
    put(lt[0] - 3, lt[1] - 2, "LEADER");
    agents.slice(0, POS.length).forEach((a, i) => {
      const [R, th0] = POS[i];
      const th = th0 + rot;
      const x = R * Math.cos(th), z = R * Math.sin(th), y = ht(R) + 0.8;
      const [c, r] = proj(x, y, z);
      if (fresh(a)) {
        for (let s = 1; s < 24; s++) {
          const f = s / 24, [lc, lr] = proj(x * f, PH + (y - PH) * f, z * f);
          if (lr >= 0 && lr < H && lc >= 0 && lc < W && top[lr][lc] === " ") put(lc, lr, ".");
        }
      }
      const label = String(a.id);
      put(c - 1, r, fresh(a) ? "<" + label + ">" : "[" + label + "]");
    });
    return { base: base.map((r) => r.join("")).join("\n"), top: top.map((r) => r.join("")).join("\n") };
  }

  window.EchoMap = {
    build,
    mount(baseEl, topEl, getAgents) {
      document.addEventListener("echo:tick", () => {
        const agents = getAgents();
        const out = build(Echo.tick, agents, (a) => Date.now() - (Echo.lastFillAt[a.id] || 0) < 1600);
        baseEl.textContent = out.base;
        topEl.textContent = out.top;
      });
    },
  };
})();
