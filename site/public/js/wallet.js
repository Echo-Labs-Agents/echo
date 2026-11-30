// Minimal EIP-1193 wallet + ABI encoding for AgentRegistry.deploy. No libraries.
(function () {
  // selector from the forge build: deploy(string,address[],uint8)
  const DEPLOY_SELECTOR = "62d000ef";
  const ADDR = /^0x[0-9a-fA-F]{40}$/;

  const word = (n) => BigInt(n).toString(16).padStart(64, "0");
  const toHex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");

  function encodeDeploy(name, leaders, risk) {
    const nameBytes = new TextEncoder().encode(name);
    if (nameBytes.length < 1 || nameBytes.length > 32) throw new Error("Name must be 1–32 bytes");
    if (leaders.length < 1 || leaders.length > 3) throw new Error("Pick 1–3 leaders");
    leaders.forEach((a) => { if (!ADDR.test(a)) throw new Error("Bad leader address: " + a); });
    if (new Set(leaders.map((a) => a.toLowerCase())).size !== leaders.length) throw new Error("Duplicate leader");
    if (![0, 1, 2].includes(risk)) throw new Error("Bad risk profile");

    const namePadded = Math.ceil(nameBytes.length / 32) * 32;
    const offName = 3 * 32;
    const offLeaders = offName + 32 + namePadded;
    let data = DEPLOY_SELECTOR + word(offName) + word(offLeaders) + word(risk);
    data += word(nameBytes.length) + toHex(nameBytes).padEnd(namePadded * 2, "0");
    data += word(leaders.length) + leaders.map((a) => a.slice(2).toLowerCase().padStart(64, "0")).join("");
    return "0x" + data;
  }

  // setLeaders(uint256,address[]): only the agent's deployer can call it
  const SET_LEADERS_SELECTOR = "2e5ff8ea";
  function encodeSetLeaders(id, leaders) {
    if (leaders.length < 1 || leaders.length > 3) throw new Error("Pick 1–3 leaders");
    leaders.forEach((a) => { if (!ADDR.test(a)) throw new Error("Bad leader address: " + a); });
    if (new Set(leaders.map((a) => a.toLowerCase())).size !== leaders.length) throw new Error("Duplicate leader");
    return "0x" + SET_LEADERS_SELECTOR + word(id) + word(64) + word(leaders.length)
      + leaders.map((a) => a.slice(2).toLowerCase().padStart(64, "0")).join("");
  }

  const Wallet = (window.EchoWallet = {
    account: null,
    encodeDeploy,
    encodeSetLeaders,
    isAddress: (a) => ADDR.test(a),
    // Privy (email, socials or a wallet, via public/js/privy-login.js) when it's built and configured;
    // a browser wallet (window.ethereum) otherwise. Either way everything below talks to one EIP-1193 provider.
    privy: null,   // { address, embedded, provider, label } once signed in through Privy
    get provider() {
      return (this.privy && this.privy.provider) || window.ethereum || null;
    },
    get kind() {
      return this.privy ? (this.privy.embedded ? "privy-embedded" : "privy-wallet") : this.account ? "browser" : null;
    },
    async connect() {
      if (await loadPrivy()) {
        if (this.privy && this.account) return this.account;
        return privySignIn();
      }
      if (!window.ethereum) throw new Error("No wallet found. Install Rabby or MetaMask.");
      const accts = await window.ethereum.request({ method: "eth_requestAccounts" });
      this.account = accts[0];
      document.dispatchEvent(new CustomEvent("echo:wallet"));
      return this.account;
    },
    // Privy email / social users: open Privy's export window so they can move this wallet into
    // MetaMask or Rabby (to list an agent NFT on a marketplace, say). Only Privy ever shows the key.
    async exportKey() {
      if (!this.privy || !this.privy.embedded) throw new Error("Only wallets made at sign-in can be exported.");
      if (!window.EchoPrivy || !window.EchoPrivy.exportWallet) throw new Error("Refresh the page and try again.");
      await window.EchoPrivy.exportWallet(this.privy.address);
    },
    // signed in through Privy: the account button opens this menu (copy address, export, sign out)
    menu(btn) {
      let m = document.getElementById("walletMenu");
      if (m) { m.remove(); return; }
      const p = this.privy || {};
      const esc = (t) => String(t).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
      m = document.createElement("div");
      m.id = "walletMenu"; m.className = "walletmenu"; m.setAttribute("role", "menu");
      m.innerHTML = `<div class="wm-who">${esc(p.label || (p.embedded ? "Echo wallet" : "Wallet"))}<span>${esc(this.account || "")}</span></div>
        <button type="button" role="menuitem" data-wm="copy">Copy address</button>
        ${p.embedded ? `<button type="button" role="menuitem" data-wm="export">Export wallet<i>Use it in MetaMask or Rabby, e.g. to list your agent on an NFT marketplace. Keep the key private: anyone with it controls this wallet and its agents.</i></button>` : ""}
        <button type="button" role="menuitem" data-wm="out">Sign out</button>`;
      btn.after(m);
      m.addEventListener("click", async (e) => {
        const b = e.target.closest("button"); if (!b) return;
        if (b.dataset.wm === "copy") { try { await navigator.clipboard.writeText(this.account); b.textContent = "Copied"; } catch (_) {} return; }
        if (b.dataset.wm === "export") {
          m.remove();
          try { await this.exportKey(); } catch (err) { if (!/closed|cancel/i.test(String(err && err.message))) alert((err && err.message) || "Couldn't open the export window."); }
          return;
        }
        if (b.dataset.wm === "out") { m.remove(); await this.disconnect(); }
      });
      setTimeout(() => document.addEventListener("click", function off(ev) {
        if (!m.contains(ev.target) && ev.target !== btn) { m.remove(); document.removeEventListener("click", off); }
      }), 0);
    },
    async disconnect() {
      if (this.privy && window.EchoPrivy && window.EchoPrivy.logout) await window.EchoPrivy.logout();
      this.privy = null;
      this.account = null;
      document.dispatchEvent(new CustomEvent("echo:wallet"));
    },
    // HYPE on Elysium for an address (for the "fund your wallet" step after an email / social sign-in)
    async elysiumBalance(address) {
      const rpc = (window.ECHO_CONFIG && window.ECHO_CONFIG.elysiumRpc) || "https://rpc.elysium.kinetiq.xyz";
      const r = await fetch(rpc, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_getBalance", params: [address, "latest"] }) }).then((x) => x.json());
      return r && r.result ? BigInt(r.result) : 0n;
    },
    async ensureChain(chainId) {
      const want = "0x" + Number(chainId).toString(16);
      const cur = await this.provider.request({ method: "eth_chainId" });
      if (cur.toLowerCase() === want) return;
      try {
        await this.provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: want }] });
      } catch (e) {
        if (e && (e.code === 4902 || /unrecognized|not added|unknown chain/i.test(e.message || ""))) {
          throw new Error("Add the Elysium network (chain " + chainId + ") to your wallet first. Montra adds it in one click.");
        }
        throw e;
      }
    },
    async deploy({ registry, chainId, feeWei, name, leaders, risk }) {
      await this.ensureChain(chainId);
      const data = encodeDeploy(name, leaders, risk);
      return this.provider.request({
        method: "eth_sendTransaction",
        params: [{ from: this.account, to: registry, value: "0x" + BigInt(feeWei).toString(16), data }],
      });
    },
    async setLeaders({ registry, chainId, id, leaders }) {
      if (!this.account) await this.connect();
      await this.ensureChain(chainId);
      return this.provider.request({
        method: "eth_sendTransaction",
        params: [{ from: this.account, to: registry, data: encodeSetLeaders(id, leaders) }],
      });
    },
    // Send USDC from the connected wallet's own Hyperliquid balance to another Hyperliquid account
    // (Hyperliquid's user-signed usdSend: one EIP-712 signature, no gas, nothing on HyperEVM).
    async hlUsdSend({ destination, amount }) {
      if (!this.account) await this.connect();
      const chainHex = (await this.provider.request({ method: "eth_chainId" })).toLowerCase();
      const time = Date.now();
      const dest = destination.toLowerCase();
      const amt = String(amount);
      const typed = {
        domain: { name: "HyperliquidSignTransaction", version: "1", chainId: parseInt(chainHex, 16),
                  verifyingContract: "0x0000000000000000000000000000000000000000" },
        types: {
          EIP712Domain: [
            { name: "name", type: "string" }, { name: "version", type: "string" },
            { name: "chainId", type: "uint256" }, { name: "verifyingContract", type: "address" },
          ],
          "HyperliquidTransaction:UsdSend": [
            { name: "hyperliquidChain", type: "string" }, { name: "destination", type: "string" },
            { name: "amount", type: "string" }, { name: "time", type: "uint64" },
          ],
        },
        primaryType: "HyperliquidTransaction:UsdSend",
        message: { hyperliquidChain: "Mainnet", destination: dest, amount: amt, time },
      };
      const sig = await this.provider.request({ method: "eth_signTypedData_v4", params: [this.account, JSON.stringify(typed)] });
      let v = parseInt(sig.slice(130, 132), 16);
      if (v < 27) v += 27;
      const body = {
        action: { type: "usdSend", signatureChainId: chainHex, hyperliquidChain: "Mainnet", destination: dest, amount: amt, time },
        nonce: time,
        signature: { r: "0x" + sig.slice(2, 66), s: "0x" + sig.slice(66, 130), v },
      };
      const r = await fetch("https://api.hyperliquid.xyz/exchange", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.status !== "ok") throw new Error((j && (j.response || j.error)) || "Hyperliquid rejected the transfer");
      return j;
    },
    // ---------------------------------------------------------- HyperEVM USDC -> agent (Circle CoreDepositWallet)
    // depositFor(recipient, amount, 0) credits the recipient's Hyperliquid perps balance directly.
    hyperevm: {
      chainId: "0x3e7", usdc: "0xb88339CB7199b77E23DB6E890353E22632Ba630f",
      depositWallet: "0x6B9E773128f453f5c2C60935Ee2DE2CBc5390A24", rpc: "https://rpc.hyperliquid.xyz/evm",
    },
    async evmRead(method, params) {
      const r = await fetch(this.hyperevm.rpc, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) });
      const j = await r.json();
      if (j.error) throw new Error(j.error.message || "HyperEVM RPC error");
      return j.result;
    },
    async evmBalances(address) {
      const a = address.toLowerCase().replace(/^0x/, "").padStart(64, "0");
      const [usdc, hype] = await Promise.all([
        this.evmRead("eth_call", [{ to: this.hyperevm.usdc, data: "0x70a08231" + a }, "latest"]),
        this.evmRead("eth_getBalance", [address, "latest"]),
      ]);
      return { usdc: Number(BigInt(usdc)) / 1e6, hype: Number(BigInt(hype)) / 1e18 };
    },
    async ensureHyperEVM() {
      const cur = (await this.provider.request({ method: "eth_chainId" })).toLowerCase();
      if (cur === this.hyperevm.chainId) return;
      try {
        await this.provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: this.hyperevm.chainId }] });
      } catch (e) {
        if (e && (e.code === 4902 || /unrecognized|not added|unknown chain/i.test(e.message || ""))) {
          await this.provider.request({ method: "wallet_addEthereumChain", params: [{
            chainId: this.hyperevm.chainId, chainName: "HyperEVM",
            nativeCurrency: { name: "HYPE", symbol: "HYPE", decimals: 18 },
            rpcUrls: [this.hyperevm.rpc], blockExplorerUrls: ["https://hyperevmscan.io"] }] });
        } else throw e;
      }
    },
    async evmDeposit({ recipient, amount, onStep }) {
      if (!this.account) await this.connect();
      const H = this.hyperevm;
      const units = BigInt(Math.round(Number(amount) * 1e6));
      const pad = (hex) => hex.toLowerCase().replace(/^0x/, "").padStart(64, "0");
      const { usdc, hype } = await this.evmBalances(this.account);
      if (usdc < Number(amount)) throw new Error(`Your wallet has ${usdc.toFixed(2)} USDC on HyperEVM.`);
      if (hype < 0.0002) throw new Error("You need a little HYPE on HyperEVM for gas (about 0.001).");
      onStep && onStep("Switch your wallet to HyperEVM…");
      await this.ensureHyperEVM();
      const allowance = BigInt(await this.evmRead("eth_call", [{ to: H.usdc,
        data: "0xdd62ed3e" + pad(this.account) + pad(H.depositWallet) }, "latest"]));
      if (allowance < units) {
        onStep && onStep("Step 1 of 2: approve USDC in your wallet…");
        const h1 = await this.provider.request({ method: "eth_sendTransaction", params: [{
          from: this.account, to: H.usdc, data: "0x095ea7b3" + pad(H.depositWallet) + units.toString(16).padStart(64, "0") }] });
        const r1 = await this.waitReceipt(h1);
        if (!r1 || r1.status !== "0x1") throw new Error("The USDC approval didn't go through.");
      }
      onStep && onStep(allowance < units ? "Step 2 of 2: confirm the deposit…" : "Confirm the deposit in your wallet…");
      const h2 = await this.provider.request({ method: "eth_sendTransaction", params: [{
        from: this.account, to: H.depositWallet,
        data: "0xc23c545a" + pad(recipient) + units.toString(16).padStart(64, "0") + "0".repeat(64) }] });
      onStep && onStep("Depositing… waiting for HyperEVM");
      const r2 = await this.waitReceipt(h2);
      if (!r2 || r2.status !== "0x1") throw new Error("The deposit didn't go through. Your USDC wasn't moved.");
      return h2;
    },

    // Sign a plain-text message (personal_sign) with the connected wallet.
    async signText(text) {
      if (!this.account) await this.connect();
      const hex = "0x" + Array.from(new TextEncoder().encode(text)).map((b) => b.toString(16).padStart(2, "0")).join("");
      return this.provider.request({ method: "personal_sign", params: [hex, this.account] });
    },
    // USDC the wallet can send on Hyperliquid right now (perps withdrawable, plus spot USDC for unified accounts)
    async hlAvailable(address) {
      const post = (b) => fetch("https://api.hyperliquid.xyz/info", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) }).then((r) => r.json());
      const [perp, spot] = await Promise.all([
        post({ type: "clearinghouseState", user: address }),
        post({ type: "spotClearinghouseState", user: address }).catch(() => null),
      ]);
      let usd = Number(perp && perp.withdrawable) || 0;
      const u = spot && (spot.balances || []).find((b) => b.coin === "USDC");
      if (u) usd = Math.max(usd, usd + (Number(u.total) - Number(u.hold || 0)));
      return usd;
    },
    async waitReceipt(hash, timeoutMs = 90000) {
      const t0 = Date.now();
      while (Date.now() - t0 < timeoutMs) {
        const r = await this.provider.request({ method: "eth_getTransactionReceipt", params: [hash] });
        if (r) return r;
        await new Promise((res) => setTimeout(res, 1500));
      }
      return null;
    },
  });

  if (window.ethereum && window.ethereum.on) {
    window.ethereum.on("accountsChanged", (a) => {
      if (Wallet.privy) return;   // signed in through Privy: its own events decide the account
      Wallet.account = a[0] || null;
      document.dispatchEvent(new CustomEvent("echo:wallet"));
    });
  }

  // ------------------------------------------------------------ Privy
  const PRIVY_JS = "/js/privy-login.js";
  let privyLoad = null;
  function loadPrivy() {
    const cfg = window.ECHO_CONFIG || {};
    if (!cfg.privyAppId) return Promise.resolve(false);
    if (!privyLoad) {
      privyLoad = new Promise((resolve) => {
        const s = document.createElement("script");
        s.src = PRIVY_JS;
        s.async = true;
        // not built yet (or blocked): stay on browser wallets
        s.onerror = () => resolve(false);
        s.onload = () => {
          const ready = window.EchoPrivy && window.EchoPrivy.ready;
          if (!ready) return resolve(false);
          Promise.race([ready.then(() => true), new Promise((r) => setTimeout(() => r(false), 15000))]).then(resolve);
        };
        document.head.appendChild(s);
      });
    }
    return privyLoad;
  }
  function privySignIn() {
    return new Promise((resolve, reject) => {
      const done = (e) => {
        if (!e.detail || !e.detail.address) return;
        cleanup(); resolve(e.detail.address);
      };
      const fail = (e) => {
        cleanup();
        const why = String((e.detail && e.detail.error) || "");
        reject(new Error(/exited|cancel|closed/i.test(why) ? "Sign-in cancelled." : "Couldn't sign in: " + why));
      };
      const cleanup = () => { document.removeEventListener("echo:privy", done); document.removeEventListener("echo:privy-error", fail); };
      document.addEventListener("echo:privy", done);
      document.addEventListener("echo:privy-error", fail);
      window.EchoPrivy.login();
    });
  }
  document.addEventListener("echo:privy", (e) => {
    const d = e.detail;
    Wallet.privy = d && d.address ? d : null;
    Wallet.account = d && d.address ? d.address : null;
    document.dispatchEvent(new CustomEvent("echo:wallet"));
  });
  // a returning Privy user: bring their session back without a click
  try {
    if (Object.keys(localStorage).some((k) => k.startsWith("privy:"))) loadPrivy();
  } catch (_) {}
})();
