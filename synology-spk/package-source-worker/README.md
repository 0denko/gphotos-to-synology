# Synology DSM 7 Package Source — Cloudflare Worker

Synology DSM Package Center sends an HTTP **POST** request (`arch`, `major`, `minor`, `build`, `language`, `package_update_channel`) to every configured Package Source URL. Static GitHub Pages rejects `POST` with `405` (and serves `index.html` at the root), causing DSM to show **"Invalid location"**.

This zero-dependency Cloudflare Worker sits in front of `https://0denko.github.io/gphotos-synology-repo/`:
- Accepts both DSM `POST` (form-urlencoded or JSON) and `GET` (query parameters).
- Fetches `packages-x86_64.json` and `packages-arm64.json` from GitHub Pages (edge-cached for 5 minutes).
- Filters by the requesting NAS's `arch` and DSM version (`>= 7.0-40000`), returning a valid DSM JSON feed (`{"packages": [...]}`) with **only** the matching architecture's SPK.
- Redirects browser `GET` visits to `https://0denko.github.io/gphotos-synology-repo/`.

## Local Tests

```bash
node --test synology-spk/package-source-worker/test/worker.test.mjs
```

## Deploy to Cloudflare Workers (Free Tier)

1. From `synology-spk/package-source-worker/`:
   ```bash
   npx wrangler login
   npx wrangler deploy
   ```
   Cloudflare prints your live URL, e.g.:
   `https://gphotos-synology-repo.<your-subdomain>.workers.dev`
2. Verify it responds to a real DSM 7.3 POST query:
   ```bash
   curl -sS -X POST \
     -d "language=enu&arch=broadwellnk&major=7&minor=3&build=72806&package_update_channel=stable" \
     https://gphotos-synology-repo.<your-subdomain>.workers.dev/
   ```
3. In **DSM Package Center → Settings → Package Sources → Add**:
   - **Name:** `GPhotos Migrator`
   - **Location:** `https://gphotos-synology-repo.<your-subdomain>.workers.dev`
   - Click **OK**. Package Center will now offer one-click **Install** and **Update** automatically whenever a new release updates `0denko/gphotos-synology-repo`.

## DSM Package Center Feed Caching Note

The Worker returns `Cache-Control: no-store` and refreshes upstream GitHub Pages catalogs every 30 seconds. However, **Synology DSM Package Center maintains its own internal community-feed cache** and may continue showing the previous version for several hours even after clicking Refresh or running `synopkg chkupgradepkg`.

To force immediate update discovery in Package Center, open **Package Center → Settings → Package Sources**, **Delete** the `GPhotos Migrator` source, click **OK**, and **Add** the same Worker URL again.

