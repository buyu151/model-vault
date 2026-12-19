# Deploy the NAS app: quick reference

The full, step-by-step instructions are in [`docs/SETUP-GUIDE.md`](../docs/SETUP-GUIDE.md) (Part 1 for the NAS). This page is the short version for people who know Docker.

| What | Where |
|---|---|
| Folder | Any Git checkout of this repo, e.g. `~/model-vault`. The Compose project is in `nas/` |
| Compose file | `nas/compose.nas.yaml` |
| Settings and secrets | `nas/.env` (copy of `.env.example`, mode 600, never committed) |
| Models | `MODELS_DIR` from `.env` → `/models` in the container (read-write) |
| App data | `nas/data` → `/data` (queue, PC list, servers, settings, session key) |
| Port | `${BIND_ADDRESS:-0.0.0.0}:${APP_PORT:-3104}` → 8080 |
| User | `APP_UID:APP_GID` from `.env` (your NAS user, see `id`) |
| Health | `GET /healthz` answers `ok` (no sign-in needed); its `X-App-Version` header names the version running |

```bash
git clone https://github.com/buyu151/model-vault.git ~/model-vault
cd ~/model-vault/nas
mkdir -p data && sudo chown "$(id -u):$(id -g)" data && chmod 750 data
sudo cp .env.example .env && sudo chmod 600 .env && sudo nano .env   # MODELS_DIR, APP_UID/GID, APP_PASSWORD, SMB_PASSWORD, TZ
sudo docker compose -f compose.nas.yaml up -d --build
sleep 30; curl -s http://localhost:3104/healthz; echo
```

The container is hardened: read-only root filesystem, all capabilities dropped, `no-new-privileges`, runs as your user. It needs outbound HTTPS (Hugging Face, GitHub and the app vendors for the Installers page) and SMB (TCP 445) to your PCs on the LAN. It signs in over SMB only to private LAN addresses, or only to `SMB_ALLOWED_HOSTS` when that is set.

**Safety scan and ClamAV:** `compose.nas.yaml` also starts a `clamav` container (`clamav/clamav:1.5_base`), reachable only by the app (`CLAMAV_ADDRESS=clamav:3310`), not on the LAN. Its signatures live in `nas/clamav-db` (next to the project, ignored by Git) and freshclam updates them once a day. It needs about 1.5 GB of RAM and is capped at 3 GB (`mem_limit`), its peak for a minute when new signatures load. The models folder is mounted into it read-only at `/models` and the app sets `CLAMAV_MODELS_PATH=/models`, so ClamAV reads each file itself instead of being sent a stream it would first save as a temporary copy (it still unpacks archives into temporary files). Without that mount the app streams files, as before. On its first start it downloads about 300 MB of signatures, so the Library's Safety tab shows ClamAV as not reachable for a few minutes. To run without it, delete the `clamav:` service and the `CLAMAV_ADDRESS` line; the model checks still run.

**Keeping ClamAV up to date:** the signatures update themselves once a day; the Safety tab's ClamAV box shows their number and date, and warns when they are more than 3 days old. If you run [Watchtower](https://containrrr.dev/watchtower/), it may update the ClamAV container (label `com.centurylinklabs.watchtower.enable: "true"`; the app container is labelled `"false"`). The `1.5_base` tag only moves to 1.5.x patch releases. Without Watchtower, update it by hand in `nas/`: `sudo docker compose -f compose.nas.yaml pull clamav && sudo docker compose -f compose.nas.yaml up -d clamav`.

**VirusTotal (optional):** with `VIRUSTOTAL_API_KEY` in `.env` (or a key saved on the Safety tab, kept in `nas/data/secrets/virustotal_key`), the app looks up each quarantined file's SHA-256 at `www.virustotal.com` (HTTPS out; only the hash is sent). Results live in `nas/data/quarantine.db`, with the SHA-256s of files disposed of through **Safely dispose**.

**Limits:** ClamAV stops after an hour on one file (`MaxScanTime`) and reports the limit it hit (`AlertExceedsMax`), so the app shows **Partly scanned** instead of Clean. Non-model files over 64 MB (`CLAMAV_QUICK_MB` in the app's environment) wait for the deep scan that runs after each main pass.

**Docker images for the Offline kit:** `compose.nas.yaml` also starts `docker-proxy` (`tecnativa/docker-socket-proxy`). It has the Docker socket read-only and lets through only GET requests to `/images` (`IMAGES=1`, `POST=0`), so the app can list images and export them (`docker save`) but can't start, stop, pull or delete anything. Not on the LAN; the app reaches it at `DOCKER_API=http://docker-proxy:2375`. To do without it, delete the `docker-proxy:` service and the `DOCKER_API` line; the Docker images tab then says it isn't set up.

**Updating:** see Part 5 of the setup guide (back up `nas/data`, `git pull`, `docker compose up -d --build`).

**HTTPS:** see "Optional extras" in the setup guide.

**When the NAS is busy:** the safety scan, the checksum checks and the Repos checks pause by themselves while the whole NAS is struggling, and carry on when it calms down. They read Linux's pressure figures (`/proc/pressure/io` and `/proc/pressure/memory`, the same for every container): when every task has been waiting on the disks over 25% of the last 10 seconds (`NAS_BUSY_IO_PCT`), or on memory over 10% (`NAS_BUSY_MEM_PCT`), they wait until it has been under half that for a minute. Those figures count the app's own reading too, so the first time it looks busy the app stops reading for 25 seconds and looks again: if it has calmed down by then, the load was the app's own, and it carries on without looking again for 5 minutes. To see the figure yourself: `cat /proc/pressure/io` (the `full avg10` value). `NAS_BUSY_CHECK=0` in `.env` turns this off. Downloads you start are never held back.
