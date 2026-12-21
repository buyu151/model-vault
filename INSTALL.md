# Install AI Models NAS Sync

Two ways to run it. Pick one:

| | **A. On a NAS (Docker)** | **B. On a PC or laptop (no NAS)** |
|---|---|---|
| Best for | Several PCs and a NAS or Linux server that is always on | One computer, or anyone without a NAS |
| The archive lives on | A shared folder on the NAS | The computer's own disk, or a USB / external drive |
| You need | Docker with Compose v2, and SSH to the NAS | Python 3.10 or newer |
| Time | About 20 minutes | About 5 minutes |

You don't need Git or a GitHub account for either. Both start from a download of this repository.

After installing, the [user guide](docs/USER-GUIDE.md) shows every page with screenshots. Brand-specific notes and less common setups are in the [full setup guide](docs/SETUP-GUIDE.md).

---

## A. On a NAS with Docker

Works on Synology (Container Manager), UGREEN (UGOS), QNAP (Container Station), TrueNAS SCALE, Unraid or any Linux server with Docker.

### 1. Prepare the NAS (in its web interface)

1. **Turn on SSH.** Synology: Control Panel → Terminal & SNMP. UGREEN: Control Panel → Terminal. QNAP: Control Panel → Network & File Services → Telnet / SSH. TrueNAS: System → Services → SSH.
2. **Make a shared folder** for the archive, for example `Local_AI_models`, and give your user read and write access. Note its full path: `/volume1/Local_AI_models` on Synology and UGREEN, `/share/Local_AI_models` on QNAP, `/mnt/<pool>/Local_AI_models` on TrueNAS, `/mnt/user/Local_AI_models` on Unraid.

### 2. Download the app onto the NAS

Connect with `ssh <your-nas-user>@<nas-ip>`, then run:

```bash
mkdir -p ~/model-vault && cd ~/model-vault
curl -fL https://github.com/buyu151/model-vault/archive/refs/heads/main.tar.gz | tar xz --strip-components=1
id
```

`id` prints something like `uid=1026(you) gid=100(users)`. Keep those two numbers for the next step.

<details>
<summary>The NAS has no internet, or <code>curl</code> is missing?</summary>

On your PC, download the `.tar.gz` link above in your browser. It saves as `model-vault-main.tar.gz`. Copy it to the NAS:

- Easiest: drag it in your file explorer into any NAS shared folder you own (not the archive folder), then over SSH move it with `mv`.
- Or with `scp`. On **UGREEN UGOS** add `-O`, and copy to a folder you can write to, such as your home folder (`scp -O model-vault-main.tar.gz you@<nas-ip>:~/`). Without `-O`, UGOS refuses the copy.

Then unpack it on the NAS: `mkdir -p ~/model-vault && tar xzf ~/model-vault-main.tar.gz --strip-components=1 -C ~/model-vault`.
</details>

### 3. Fill in the settings

```bash
cd ~/model-vault/nas
mkdir -p data
cp .env.example .env && chmod 600 .env
nano .env
```

The settings file is called `.env` and the example `.env.example`. **Both names start with a dot, so `ls` and most file explorers hide them.** Use `ls -a` to see them.

Fill in at least these, then save with **Ctrl+O, Enter, Ctrl+X**:

| Setting | Example | What it is |
|---|---|---|
| `MODELS_DIR` | `/volume1/Local_AI_models` | The shared folder from step 1 |
| `APP_UID` / `APP_GID` | `1026` / `100` | The two numbers from `id` |
| `APP_PASSWORD` | | A password you make up for the web page |
| `SMB_PASSWORD` | | Another password you make up. The NAS uses it to read your PCs' model folders |
| `TZ` | `Europe/Berlin` | Your time zone |

Don't use `$` in any value: Docker Compose cuts the value short there. `HF_TOKEN` (Hugging Face) and `GITHUB_TOKEN` are optional.

### 4. Start it

```bash
cd ~/model-vault/nas
sudo sh prepare-dirs.sh      # folders the containers write to (data/gguf, LM_Studio/models/nas-converted), owned by APP_UID:APP_GID
sudo docker compose -f compose.nas.yaml up -d --build
sleep 30; curl -s http://localhost:3104/healthz; echo
```

It prints `ok` when the app is up (if you changed `APP_PORT`, use that port instead of 3104, here and below). The first start builds the app, which takes a few minutes.

The same command also starts **ClamAV** (container `ai-models-nas-sync-clamav`) for the Library's **Safety** scan. It needs about 1.5 GB of RAM, capped at 3 GB (its peak for a minute when it loads new signatures once a day), and on its first start it downloads about 300 MB of signatures into `nas/clamav-db`, so the Safety tab shows ClamAV as not reachable for a few minutes. On a NAS with little RAM (4 GB or less), delete the `clamav:` service and the `CLAMAV_ADDRESS` line from `compose.nas.yaml` before starting: the model checks still run without it.

It also starts **gguf-worker** (container `ai-models-nas-sync-gguf`), llama.cpp's converter for the **Make GGUF** page. The first start downloads it (about 1 GB). It has no network access, reads the models folder read-only (it writes only into its work folder `LM_Studio/models/nas-converted/.gguf-work`; the app copies finished files into place) and sits idle until you convert something. On a NAS with little RAM or CPU, set `GGUF_MEM_LIMIT` (about half your RAM; with 8 GB or less the default 8g is no cap at all, so set it, e.g. `3g`) and `GGUF_CPUS` in `.env`, or keep it stopped with `sudo docker compose -f compose.nas.yaml stop gguf-worker` after each update (don't delete it from `compose.nas.yaml`: the next update brings the file back, and with `git` a changed file stops `git pull --ff-only`). Everything else works without it.

Now open **http://&lt;nas-ip&gt;:3104** on any PC on your network and sign in with `APP_PASSWORD`. Keep it on your home network: don't forward this port on your router.

> **Only one copy per NAS.** The compose file always names the containers `ai-models-nas-sync`, `ai-models-nas-sync-clamav` and `ai-models-nas-sync-gguf`. If you run `docker compose` in a second copy of this folder (an older download, a test copy), Docker replaces the running app (and its ClamAV) with that copy. Always start, stop and update from the same folder. Don't run two copies on one NAS.

### 5. Add your PCs

Open the **PCs** page, press **Add a PC → Get a setup command**, and paste the command into PowerShell on each Windows PC, or press **Download PC helper (.zip)** and double-click **Set up this PC (automatic).cmd** on the PC (no command line). Details: [user guide, Part 6](docs/USER-GUIDE.md#part-6-back-up-your-pcs).

### Update later

```bash
cd ~/model-vault
sudo cp -a nas/data "../model-vault-data-backup-$(date +%Y%m%d-%H%M%S)"
curl -fL https://github.com/buyu151/model-vault/archive/refs/heads/main.tar.gz | tar xz --strip-components=1
cd nas && sudo sh prepare-dirs.sh && sudo docker compose -f compose.nas.yaml up -d --build
sudo docker compose -f compose.nas.yaml restart gguf-worker      # it runs the app's own gguf_worker.py: reload it
sleep 30; curl -s http://localhost:3104/healthz; echo
```

Your settings (`nas/.env`) and the app's data (`nas/data`) are not in the download, so they stay. Files that a new version removed stay behind in the folder; they do no harm. Your models are never touched. If you installed with `git clone`, use `git pull --ff-only` instead of the `curl` line.

---

## B. On a PC or laptop (no NAS)

Runs on Windows 10/11, macOS and Linux. No Docker.

### 1. Install Python 3.10 or newer

- **Windows:** in PowerShell run `winget install Python.Python.3.12`, or install it from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH**.
- **macOS:** from [python.org](https://www.python.org/downloads/macos/), or `brew install python`.
- **Ubuntu / Debian:** `sudo apt install python3 python3-venv`.

Optional, for the Repos page: **Git** ([git-scm.com](https://git-scm.com/downloads), or `sudo apt install git git-lfs`).

### 2. Download the app

On the [GitHub page](https://github.com/buyu151/model-vault), press **Code → Download ZIP** and unzip it into a folder that stays, such as `Documents\AI Models NAS Sync`. Downloading the ZIP is the easiest way on Windows: it needs no Git and no sign-in.

### 3. Start it

Open the `desktop` folder and start the file for your system:

- **Windows:** double-click `Start AI Models NAS Sync.cmd`. If Windows shows **"Windows protected your PC"**, press **More info → Run anyway** (the file came from the internet).
- **macOS:** double-click `start-macos.command`. If macOS blocks it, open **System Settings → Privacy & Security**, scroll down and press **Open Anyway** (on macOS 14 and older, right-click the file and choose **Open**).
- **Linux:** `bash start-linux.sh`.

The first start sets up Python for the app (about a minute, needs the internet), then opens **http://localhost:3104** in your browser. Keep the black window open; closing it stops the app.

### 4. Pick the archive folder

The first page asks where the archive goes: this computer's disk or a USB / external drive. A USB drive must be **exFAT or NTFS**: FAT32 can't hold files over 4 GB. Tick this computer's model folders and press **Save and start**. Details: [user guide, Part 4](docs/USER-GUIDE.md#part-4-run-it-on-a-pc-or-laptop-no-nas).

### Update later

Stop the app (**Settings → Stop the app**), download the ZIP again and unzip it over the old folder, then start it again. Your settings and archive stay.

---

## If something goes wrong

| What you see | What to do |
|---|---|
| `healthz` prints `archive not connected: ... can't be written` | The app's user can't write to the archive folder. Check the folder's permissions and `APP_UID` / `APP_GID` in `.env`, then run the `docker compose ... up -d` line again. |
| `MODELS_DIR` error when starting | `MODELS_DIR` in `.env` is empty. Fill it in. |
| Can't find `.env` or `.env.example` | They're hidden because the name starts with a dot. `ls -a` shows them. |
| `port is already allocated` | Something else uses 3104. Set `APP_PORT` to a free port in `.env` and open `http://<nas-ip>:<that port>`. |
| `scp` fails on a UGREEN NAS | Add `-O` and copy to your home folder, or drag the file into a shared folder in your file explorer. |
| `git clone` asks for a password | You don't need Git: use the `curl` line (NAS) or **Download ZIP** (PC). |
| Windows: "Python 3.10 or newer is needed" | Install Python (step B1), close the window and double-click the start file again. |
| The app in your NAS was replaced by another copy | You ran `docker compose` in a second copy of the folder. Go back to the folder you installed from and run `sudo docker compose -f compose.nas.yaml up -d --build` there. Your models and the original `nas/data` are untouched. |

Still stuck? See [troubleshooting in the setup guide](docs/SETUP-GUIDE.md#quick-troubleshooting) or open an issue on GitHub.
