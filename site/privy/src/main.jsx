// Privy sign-in for echolabs.app. The site has no framework, so this small React island only runs Privy and
// hands the resulting wallet to the site's own wallet code (public/js/wallet.js) as a standard EIP-1193
// provider. Everything else (deploys, signed controls, x402 policies) keeps working unchanged.
//
// Talks to wallet.js through window.EchoPrivy and two DOM events:
//   "echo:privy"       detail {address, embedded, provider} when a wallet is ready, or null after sign-out
//   "echo:privy-error" detail {error} when sign-in fails or is cancelled
import "./polyfills.js";
import React, { useEffect } from "react";
import { createRoot } from "react-dom/client";
import { PrivyProvider, usePrivy, useWallets, useLogin, useExportWallet } from "@privy-io/react-auth";
import { defineChain } from "viem";

const cfg = window.ECHO_CONFIG || {};

const elysium = defineChain({
  id: 99901,
  name: "Elysium",
  nativeCurrency: { name: "HYPE", symbol: "HYPE", decimals: 18 },
  rpcUrls: { default: { http: [cfg.elysiumRpc || "https://rpc.elysium.kinetiq.xyz"] } },
  blockExplorers: { default: { name: "Elysium explorer", url: "https://elysium.kinetiq.xyz/explorer" } },
});
// HyperEVM: own-funds agents can be funded from a HyperEVM wallet
const hyperevm = defineChain({
  id: 999,
  name: "HyperEVM",
  nativeCurrency: { name: "HYPE", symbol: "HYPE", decimals: 18 },
  rpcUrls: { default: { http: ["https://rpc.hyperliquid.xyz/evm"] } },
  blockExplorers: { default: { name: "HyperEVMScan", url: "https://hyperevmscan.io" } },
});

const bridge = (window.EchoPrivy = window.EchoPrivy || {});
let markReady;
bridge.ready = new Promise((r) => (markReady = r));
const emit = (name, detail) => document.dispatchEvent(new CustomEvent(name, { detail }));

function Bridge() {
  const { ready, authenticated, logout, user } = usePrivy();
  const { wallets, ready: walletsReady } = useWallets();
  const { exportWallet } = useExportWallet();
  const { login } = useLogin({
    onError: (error) => emit("echo:privy-error", { error: String(error || "cancelled") }),
  });

  useEffect(() => {
    if (!ready) return;
    bridge.login = () => login();
    bridge.logout = async () => { await logout(); emit("echo:privy", null); };
    // Privy's own modal shows the embedded wallet's key on Privy's domain: the site never sees it
    bridge.exportWallet = (address) => exportWallet(address ? { address } : undefined);
    bridge.authenticated = authenticated;
    markReady();
  }, [ready, authenticated, login, logout, exportWallet]);

  useEffect(() => {
    let live = true;
    (async () => {
      if (!ready) return;
      if (!authenticated) { emit("echo:privy", null); return; }
      if (!walletsReady || !wallets.length) return;
      // a wallet the user signed in with (MetaMask, Rabby...) first; otherwise the embedded one Privy made
      const w = wallets.find((x) => x.walletClientType !== "privy") || wallets.find((x) => x.walletClientType === "privy");
      if (!w) return;
      const provider = await w.getEthereumProvider();
      if (!live) return;
      emit("echo:privy", {
        address: w.address,
        embedded: w.walletClientType === "privy",
        provider,
        label: (user && (user.email && user.email.address)) || (user && user.twitter && "@" + user.twitter.username) || "",
      });
    })();
    return () => { live = false; };
  }, [ready, authenticated, walletsReady, wallets, user]);

  return null;
}

const host = document.createElement("div");
host.id = "echo-privy";
document.body.appendChild(host);

createRoot(host).render(
  <PrivyProvider
    appId={cfg.privyAppId}
    config={{
      // login methods come from the Privy dashboard (all enabled there show up here)
      appearance: { theme: "dark", accentColor: "#8ff0d4", landingHeader: "Sign in to Echo Labs", showWalletLoginFirst: false },
      defaultChain: elysium,
      supportedChains: [elysium, hyperevm],
      // email / social users get a wallet made for them; people signing in with their own wallet don't
      embeddedWallets: {
        createOnLogin: "users-without-wallets",
        ethereum: { createOnLogin: "users-without-wallets" },
      },
    }}
  >
    <Bridge />
  </PrivyProvider>
);
