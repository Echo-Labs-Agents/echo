// Recommended x402 services for trading agents, shown in an agent's payment settings.
// Each entry only pre-fills a URL: pressing Check asks the service itself for its live price and the
// address it gets paid to, and nothing is approved until the deployer approves it and signs the policy.
// Prices here are indicative (as listed by the provider); the Check result is what the agent will pay.
// "{keeper}" is replaced with this site's keeper URL. Approval is per origin: one approval covers every
// endpoint of that service. Agents pay with GET requests, so list GET endpoints only.
window.ECHO_X402_CATALOG = [
  {
    name: "Echo Labs data", cat: "Signals", rail: "Hyperliquid", price: "$0.01",
    url: "{keeper}/x402/signals",
    what: "Fills from Echo's top-scored leaders, plus full leader reports. $ECHO holders pay less, and all of it goes to the buy & burn.",
  },
  {
    name: "CoinGecko", cat: "Market data", rail: "Base", price: "from $0.005",
    url: "https://pro-api.coingecko.com/api/v3/x402/simple/price?ids=bitcoin,ethereum,hyperliquid&vs_currencies=usd&include_24hr_change=true",
    what: "Prices, market caps and 24h volume for any listed coin, plus on-chain token prices, pool search and trending pools.",
  },
  {
    name: "CoinMarketCap", cat: "Market data", rail: "Base", price: "$0.01",
    url: "https://pro-api.coinmarketcap.com/x402/v1/dex/search?q=hype",
    what: "CoinMarketCap market and DEX data, pay per request.",
  },
  {
    name: "TideTrade", cat: "Signals", rail: "Base", price: "from $0.002",
    url: "https://tidetrade.app/api/v1/states",
    what: "Daily trend state (Supertrend 10,3) for 140 crypto assets, a feed of trend flips, and market breadth.",
  },
  {
    name: "You.com", cat: "News & search", rail: "Base", price: "from $0.005",
    url: "https://api.you.com/v1/search?query=hyperliquid",
    what: "Real-time web and news search: ranked results with titles, links and snippets.",
  },
  {
    name: "Nodetrail", cat: "Risk", rail: "Base", price: "from $0.01",
    url: "https://nodetrail.io/api/x402/v1/scan/token?chain=base&address=0x4200000000000000000000000000000000000006",
    what: "Token and wallet security scans across 62 chains, with a low / elevated / high risk signal.",
  },
];
