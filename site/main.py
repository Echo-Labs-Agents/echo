"""Echo Labs site: static files + /config.js built from env. Railpack runs main.py.

Env:
  KEEPER_URL        e.g. https://echo-keeper-production.up.railway.app
  REGISTRY_ADDRESS  AgentRegistry on Elysium
  ELYSIUM_CHAIN_ID  99901
  EXPLORER_URL      https://elysium.kinetiq.xyz
  TOKEN_ADDRESS     $ECHO contract once launched (optional)
"""

import json
import os
import re
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public")

CONFIG = {
    "keeperUrl": os.environ.get("KEEPER_URL", "").rstrip("/"),
    "registry": os.environ.get("REGISTRY_ADDRESS", ""),
    "chainId": int(os.environ.get("ELYSIUM_CHAIN_ID", "99901")),
    "explorer": os.environ.get("EXPLORER_URL", "https://elysium.kinetiq.xyz").rstrip("/"),
    "tokenAddress": os.environ.get("TOKEN_ADDRESS", ""),
    # Privy sign-in (email, socials, wallets): public app id, safe to ship to the browser; "" turns it off
    "privyAppId": os.environ.get("PRIVY_APP_ID", "cmx35aap203400hkzetewsigu"),
    # Kinetiq's public Elysium RPC, for the browser only (balances, Privy's embedded wallets)
    "elysiumRpc": os.environ.get("ELYSIUM_PUBLIC_RPC", "https://rpc.elysium.kinetiq.xyz"),
}
CONFIG_JS = ("window.ECHO_CONFIG = " + json.dumps(CONFIG) + ";\n").encode()

ROUTES = {"/app": "/app.html", "/app/": "/app.html", "/docs": "/docs.html", "/docs/": "/docs.html",
          "/burn": "/burn.html", "/burn/": "/burn.html", "/blog": "/blog.html", "/blog/": "/blog.html",
          "/deploy": "/deploy.html", "/deploy/": "/deploy.html", "/agents": "/agents.html", "/agents/": "/agents.html",
          "/traders": "/traders.html", "/traders/": "/traders.html", "/labs": "/labs.html", "/labs/": "/labs.html"}
BLOG_POST = re.compile(r"^/blog/([a-z0-9-]{1,80})/?$")  # /blog/x402-agent-economy -> blog/x402-agent-economy.html
AGENT_PAGE = re.compile(r"^/agent/\d{1,9}(/payments)?/?$")  # /agent/4, /agent/4/payments -> agent.html


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/config.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(CONFIG_JS)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(CONFIG_JS)
            return
        if path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if path == "/mcp":
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/backrooms", "/backrooms/", "/backrooms.html"):
            # the Backrooms now live as a tab in the Trading labs; keep old links (and ?agent=) working
            q = self.path[len(self.path.split("?")[0]):]
            self.send_response(301)
            self.send_header("Location", "/labs" + q + "#backrooms")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ROUTES:
            self.path = ROUTES[path]
        elif AGENT_PAGE.match(path):
            self.path = "/agent.html"
        elif BLOG_POST.match(path) and os.path.isfile(os.path.join(ROOT, "blog", BLOG_POST.match(path).group(1) + ".html")):
            self.path = "/blog/" + BLOG_POST.match(path).group(1) + ".html"
        return super().do_GET()

    # echolabs.app/mcp: Echo's read-only MCP server (Claude, ChatGPT, Cursor...), passed through to the keeper
    def do_POST(self):  # noqa: N802
        if self.path.split("?")[0] != "/mcp" or not CONFIG["keeperUrl"]:
            self.send_error(404)
            return
        import urllib.error
        import urllib.request
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            self.send_error(413)
            return
        body = self.rfile.read(n)
        req = urllib.request.Request(CONFIG["keeperUrl"] + "/mcp", data=body, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                code, ctype, out = r.status, r.headers.get("Content-Type") or "application/json", r.read()
        except urllib.error.HTTPError as e:
            code, ctype, out = e.code, e.headers.get("Content-Type") or "application/json", e.read()
        except Exception:  # noqa: BLE001
            code, ctype, out = 502, "application/json", b'{"jsonrpc":"2.0","id":null,"error":{"code":-32603,"message":"Echo is unreachable right now"}}'
        self.send_response(code)
        if out:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if out:
            self.wfile.write(out)

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, Mcp-Protocol-Version, Authorization")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def end_headers(self):
        p = self.path.split("?")[0]
        if p.startswith("/css/") or p.startswith("/js/"):
            self.send_header("Cache-Control", "public, max-age=300")
        elif p not in ("/config.js", "/health"):
            # pages: always check for a new version, so a deploy shows up on the next visit
            self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        super().end_headers()

    def log_message(self, fmt, *args):
        pass


def main():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), partial(Handler, directory=ROOT))
    server.daemon_threads = True
    print(f"echo site on :{port} (keeper {CONFIG['keeperUrl'] or 'not set'})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
