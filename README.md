# Google Photos → Synology DSM Migrator

An unattended background service for **Synology DSM 7** (native `.spk` Package Center app or Docker) that continuously migrates photos and videos from **Google Photos** into **Synology Photos**, repairs timestamps & GPS, deduplicates against your existing NAS library, syncs native virtual albums, and runs offline multilingual OCR so documents and receipts are searchable in Synology Photos.

---

## Why This Architecture?

In March 2025, Google removed the `photoslibrary.readonly` scope from the Google Photos Library API, blocking third-party apps from reading a full Google Photos library in the background.

This service uses Google's official unattended export path — **Google Takeout Scheduled Incremental Exports** delivered automatically to **Google Drive** (or dropped into a watched NAS folder via Synology Cloud Sync) — paired with a polite, resumable background worker running directly on your Synology NAS:

```text
Google Photos ──(Scheduled Incremental Takeout)──► Google Drive / Local NAS Inbox
                                                          │
                       ┌──────────────────────────────────▼──────────────────────────────────┐
                       │         Google Photos → Synology DSM Migrator (DSM 7 SPK)           │
                       │  1. Indexes existing NAS library (skips @eaDir & #recycle)          │
                       │  2. Downloads & safely extracts Takeout archives (disk-guard safe)  │
                       │  3. 3-tier deduplication + automatic higher-quality upgrades        │
                       │  4. Repairs EXIF/XMP/QuickTime dates & GPS via ExifTool             │
                       │  5. Syncs native Synology Photos virtual albums (non-blocking)      │
                       │  6. Offline multilingual OCR (EN / Cyrillic / ZH) & mobile tags     │
                       │  7. Reviewable Dry-Run Deduplication Plan to reclaim NAS space      │
                       └──────────────────────────────────┬──────────────────────────────────┘
                                                          ▼
                                 Synology Photos (Timeline, Albums, Search & Tags)
```

---

## Your End-to-End Migration Journey

Follow the **Setup & Readiness Checklist** at the top of the dashboard — it tracks each step below in real time and automatically collapses once your core pipeline is ready.

### Step 1: Install on Synology DSM 7 (Recommended — Native `.spk`, Zero Docker)

1. **Download the `.spk` for your NAS CPU** from [GitHub Releases](https://github.com/0denko/gphotos-to-synology/releases/latest):
   - **`gphotos-migrator-dsm7-x86_64.spk`** — Intel / AMD Synology models (`+`, `xs`, `fs`, `DS920+`, `DS923+`, `DS224+`, `DS1522+`, `DS1821+`, `DS3622xs+`, etc.).
   - **`gphotos-migrator-dsm7-arm64.spk`** — ARM64 Synology models (`DS223`, `DS223j`, `DS423`, `DS124`, etc.).
2. **Install via Package Center**:
   - Open **Package Center** → **Manual Install** → pick the `.spk` → **Next** → **Agree** → **Done**.
   - *(Optional for one-click updates)* Deploy the dynamic Cloudflare Worker package source in [`synology-spk/package-source-worker/`](synology-spk/package-source-worker/README.md) and add its URL under **Package Center → Settings → Package Sources**.
3. Open **Google Photos Migrator** from the DSM Main Menu.

<details>
<summary>Alternative: Deploy with Docker / Container Manager</summary>

1. Copy `.env.example` to `.env`, set `PUID`, `PGID`, `TZ`, and mount your Synology Photos directory in `docker-compose.yml`:
   - **Personal Space**: `/volume1/homes/<dsm_user>/Photos:/data/photos`
   - **Shared Space**: `/volume1/photo:/data/photos`
2. Start the container:
   ```bash
   docker compose up -d
   ```
3. Open the dashboard at `http://<YOUR_NAS_IP>:8765`.

</details>

---

### Step 2: Grant Folder Permissions (One-Time)

The native DSM 7 package runs as the dedicated unprivileged system user `gphotos-migrator`:

- **Personal Space (`/volume1/homes/<user>/Photos`):** Open **Control Panel → Shared Folder → `homes` → Edit → Permissions → System internal user** and grant **Read/Write** to **`gphotos-migrator`** (and ensure your home `Photos` folder inherits that ACL).
- **Shared Space (`/volume1/photo`):** Repeat on the **`photo`** shared folder (if Shared Space is not enabled on your NAS, a missing `/volume1/photo` is skipped cleanly with no error).

The dashboard's **Setup & Readiness Checklist** turns **Folder Permissions → Ready** immediately once write access is verified.

---

### Step 3: Schedule Google Takeout & Connect Your Source

#### 3A. Create a Scheduled Incremental Google Takeout Export
1. Open [takeout.google.com](https://takeout.google.com) → **Deselect all** → select **only Google Photos**.
2. Click **Next step**:
   - **Destination**: **Add to Drive** (creates a `Takeout` folder in Google Drive).
   - **Frequency**: **Export every 2 months for 1 year** (first export is a full baseline; subsequent exports are incremental).
   - **File type & size**: `.zip` and `10 GB` or `50 GB` (smaller than half your free disk space).
3. Click **Create export**.

#### 3B. Connect Google Drive (Option 1 — Recommended) or Use Local Inbox (Option 2)

- **Option 1 — Built-in Google Drive OAuth2:**
  1. In [Google Cloud Console](https://console.cloud.google.com/), enable the **Google Drive API**, configure the **OAuth consent screen** (External → add yourself under **Test users**; no verification needed for personal use), and create a **Web application** OAuth 2.0 Client ID.
  2. In the dashboard's **Settings & Connections → Google Drive**, click **Copy URI** and add it as an Authorized Redirect URI in Google Cloud Console.
     > **Important:** Google blocks OAuth callbacks to private LAN IPs (`192.168.x.x`). Open DSM via your **Synology QuickConnect** URL or a **DDNS domain** when authorizing Google Drive.
  3. Paste Client ID & Client Secret, save, and click **Connect Google Drive**.
  4. *(Optional)* Set **After Verified Import** to **Move Archive to Drive Trash** to reclaim Google One storage once archives are safely imported.
- **Option 2 — Zero-OAuth Local Inbox (via Synology Cloud Sync):**
  - Sync your Google Drive `/Takeout` folder (download-only) to the app's local inbox directory. Archives are detected automatically after syncing completes.

---

### Step 4: Automatic Library Indexing, Import, EXIF Repair & Deduplication

Click **Scan & Sync Now** (or let the background schedule run):

- **Pre-existing NAS indexing:** Indexes your existing Synology Photos library first (with CPU-polite parallel workers) so pre-existing NAS photos are never duplicated.
- **Battle-tested Takeout sidecar matching:** Handles `.json`, `.supplemental-metadata.json` (including truncated variants), numbered duplicates, `-edited` copies, Live Photo companions, and filename-date / `1970-01-02` fallback for truly dateless exports so old photos never pollute "Recent".
- **3-tier deduplication & quality upgrades:**
  1. **Exact File Match (SHA-256)**
  2. **Decoded Pixel Match** (identical photo with different EXIF headers)
  3. **Visual Perceptual Match (`dHash + vHash`)** guarded by aspect-ratio and capture-time proximity
  - When a visual duplicate has higher resolution or clarity, the higher-quality copy is kept and the replaced copy is safely quarantined in the **Quality Upgrades** tab for side-by-side review, one-click **Restore**, or **Purge**.
- **EXIF, GPS & Timestamp Repair:** Restores original capture dates, GPS coordinates, descriptions, and people/album tags via ExifTool and syncs filesystem `mtime`.

---

### Step 5: Native Virtual Albums (Optional DSM 7 Photos API)

Direct folder import is always active. To also recreate your Google Photos albums as **native virtual albums** in Synology Photos without duplicating files:

1. Open **Settings & Connections → Synology DSM 7 Photos API**.
2. Check **Enable Synology Photos virtual album sync**, enter your DSM URL (e.g. `https://127.0.0.1:5001`), credentials, and Space (**Personal** or **Shared**), then click **Test Synology Connection** and **Save**.
3. Use the **Pipeline Stage Queue** on the Overview tab to monitor live progress, rolling rate, and ETA across all stages, switch stage priority (`Balanced`, `Prioritize OCR First`, `Prioritize Albums First`), or pause/resume Album Sync independently.

---

### Step 6: Offline Text Recognition (OCR) & Mobile Search Tags

Make receipts, documents, and screenshots searchable by keyword in Synology Photos web and mobile apps — **100% offline on your NAS** (bundled RapidOCR + ONNX Runtime):

1. Open **Settings & Connections → Offline Text Recognition (OCR) & Mobile Tags**.
2. Enable **background text recognition** and pick your languages (**English**, **Cyrillic — Ukrainian / Russian**, **Chinese**).
3. Newest photos are scanned first so recent documents become searchable within minutes:
   - Appends `[OCR]` text cleanly to the photo's description (preserving any existing human caption).
   - Auto-attaches clean mobile category tags (`has-text`, `receipt`, `document`, `screenshot`).
   - Writes to photo metadata (EXIF/XMP) **and** updates Synology Photos via `SYNO.Foto[Team].Browse.Item` (`method=set` + `add_tag`) for instant searchability, automatically falling back to API-only on read-only folders.

---

### Step 7: Deduplicated End State & Space Reclaim (Dry-Run Plan)

If you imported historical archives or have repeated album folder copies on your NAS:

1. Open the **Quality Upgrades** tab → **Library Deduplication & Space Reclaim (Dry-Run Plan)**.
2. Click **Analyze & Build Dry-Run Plan** — **nothing is moved or deleted during analysis**.
3. Review the reclaimable space, album folder unions, and cross-album hardlinks (keeping the same photo visible in every album folder while storing its bytes only once).
4. Check the acknowledgment box (pinned to the exact `plan_hash`) and click **Execute Approved Plan** (you can click **Stop Deduplication** at any time, and inspect every hash-verified action in the **Deduplication Audit Log**).

---

### Step 8: Steady-State Unattended Operation

- **Backlog reslicing:** While OCR or album sync items are pending, the worker automatically yields briefly (~3 seconds) between bounded slices without waiting for the hourly Takeout poll interval or re-scanning your entire NAS library.
- **Notifications:** Configure **ntfy**, **Discord**, **Slack**, generic webhook, or **SMTP** in **Settings → Alerts & Notifications**.
- **Annual Takeout Renewal Reminder:** Alerts you automatically when Google Takeout's 1-year export schedule needs renewal.
- **One-Tap Phone Access:** Generate a revocable **Personal Mobile Access Link** in **Settings → Mobile Access** to add the full-screen dashboard to your phone's home screen while keeping strict DSM session auth as the default.

---

## Troubleshooting

- **Google OAuth error (`device_id and device_name are required for private IP`):** Open DSM using your **Synology QuickConnect** URL or a **DDNS domain** rather than a `192.168.x.x` LAN IP, copy the updated Redirect URI from Settings, and authorize from there.
- **DSM Package Center still shows the previous version after a release:** DSM caches community package feeds internally for several hours. To force immediate discovery, open **Package Center → Settings → Package Sources**, delete the source, click **OK**, and add the Worker URL again (or use **Manual Install** with the `.spk` from GitHub Releases).
- **Permission banner on Personal Space (`/volume1/homes/<user>/Photos`):** Grant Read/Write to `gphotos-migrator` (under *System internal user*) on the `homes` share and ensure the user's `Photos` folder inherits that ACL.
- **Stale dashboard warning:** If the NAS is briefly unreachable or restarting, a **Connection stale — retrying automatically…** banner appears with a **Retry Now** button and clears automatically once the NAS responds.

---

## Local Development & Running Tests

```bash
uv sync --extra dev
uv run ruff check src tests scripts
node --check src/gphotos_synology/web/static/app.js
uv run pytest -q
```
