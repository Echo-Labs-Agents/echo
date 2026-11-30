# Privy sign-in bundle

Builds `../public/js/privy-login.js`, the Privy sign-in (email, socials, wallets) for echolabs.app.
The site works without it (browser wallets only); once the file exists, "Connect wallet" opens Privy.

```
cd site/privy
npm install
npm run build
```

Then deploy the site as usual. Privy app ID comes from `PRIVY_APP_ID` (site config), login methods from the
Privy dashboard. Allowed domains in the dashboard must include echolabs.app (and localhost for testing).
