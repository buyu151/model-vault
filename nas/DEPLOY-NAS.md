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
| Health | `GET /healthz` answers `ok` (no sign-in needed) |

```bash
git clone https://github.com/buyu151/model-vault.git ~/model-vault
cd ~/model-vault/nas
mkdir -p data && sudo chown "$(id -u):$(id -g)" data && chmod 750 data
sudo cp .env.example .env && sudo chmod 600 .env && sudo nano .env   # MODELS_DIR, APP_UID/GID, APP_PASSWORD, SMB_PASSWORD, TZ
sudo docker compose -f compose.nas.yaml up -d --build
sleep 30; curl -s http://localhost:3104/healthz; echo
```

The container is hardened: read-only root filesystem, all capabilities dropped, `no-new-privileges`, runs as your user. It needs outbound HTTPS (Hugging Face, GitHub and the app vendors for the Installers page) and SMB (TCP 445) to your PCs on the LAN. It signs in over SMB only to private LAN addresses, or only to `SMB_ALLOWED_HOSTS` when that is set.

**Safety scan and ClamAV:** `compose.nas.yaml` also starts a `clamav` container (`clamav/clamav:1.5_base`), reachable only by the app (`CLAMAV_ADDRESS=clamav:3310`), not on the LAN. Its signatures live in `nas/clamav-db` (next to the project, ignored by Git) and freshclam updates them once a day. It needs about 1.5 GB of RAM and is capped at 3 GB (`mem_limit`), its peak for a minute when new signatures load. On its first start it downloads about 300 MB of signatures, so the Library's Safety tab shows ClamAV as not reachable for a few minutes. To run without it, delete the `clamav:` service and the `CLAMAV_ADDRESS` line; the model checks still run.

**Updating:** see Part 5 of the setup guide (back up `nas/data`, `git pull`, `docker compose up -d --build`).

**HTTPS:** see "Optional extras" in the setup guide.
