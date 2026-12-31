<p align="center"><a href="https://proscientia.ai"><img src="assets/readme-banner.png" alt="Pro Scientia" width="640"></a></p>

# AI Models NAS Sync

**Keep every local AI model you own in one place, on your own NAS, and get any of them back onto any PC without the internet.**

Free and open source (MIT), made by [Pro Scientia](https://proscientia.ai). It backs up and archives the models and apps you run locally — **LM Studio, Ollama, ComfyUI and Magnitude**, plus models straight from **Hugging Face** — to a NAS or Linux server you control.

**[→ Install it](INSTALL.md)**: on a NAS with Docker (about 20 minutes) or on a PC or laptop with no NAS (about 5 minutes). No Git or GitHub account needed.

> **Want apps like this built for you?** Contact [Pro Scientia](https://proscientia.ai/): [info@proscientia.ai](mailto:info@proscientia.ai) · +44 (0) 203 916 6151

- A **web app in Docker** on your NAS downloads Hugging Face models, pulls new models from your PCs every day, keeps a checked library of everything, and sends models back to any PC on request.
- A **Windows app** (and Ubuntu scripts) on each PC backs up and restores models, runtimes, settings and installers.
- **No NAS?** The same web app runs on an ordinary **Windows, macOS or Linux PC or laptop**, without Docker, and keeps the archive on the computer's own disk or on a **USB / external drive**. Unplug the drive and everything pauses; plug it back in and it carries on.

Nothing leaves your network except the downloads you ask for. There is no account, no telemetry and no cloud service.

## Why

Open-weights models get pulled, re-licensed, renamed or quietly replaced. Installers change, and an update can break a setup that worked yesterday. If you run AI locally on more than one machine, you also end up downloading the same 100 GB model three times. This app keeps one verified copy of everything on your NAS, every version of the apps that run them, and puts them back on any machine in minutes, even offline.

## What it does

**NAS app** (Docker, web page on your LAN)

- **Downloads**: search Hugging Face, list a repo's files, filter with wildcards (`*Q4_K_M*`), and queue them straight into the LM Studio, ComfyUI (including automatic sorting of Comfy-Org repos) or plain Hugging Face folders. Resumable, parallel, SHA-256 checked, and the queue survives restarts and power-offs. Gated models work with a read token.
- **PCs**: the NAS pulls new and changed models from each PC's **read-only** shares, every day and on demand. Pulls only ever add files: nothing on the NAS is deleted because a PC changed.
- **Send models to a PC**: pick models on the NAS and a small helper on the PC copies them into LM Studio, Ollama or ComfyUI (Magnitude models go to the LM Studio folder, which Magnitude also reads). The PC shares stay read-only.
- **Library**: everything the NAS holds, per app, with:
  - **Missing files**: finds models missing a split GGUF part, vision projector, shard, config or tokenizer, and queues what's missing;
  - **Duplicates**: stores identical files once (Btrfs/XFS reflinks), deleting nothing;
  - **Checksums**: re-reads every file on a schedule and flags bit rot or damaged copies, with one-click re-download;
  - **Safety scan**: finds booby-trapped model files without ever loading them: pickles that run code when loaded, chat templates that reach Python internals, hidden instructions in templates and metadata, extra bytes in safetensors, files that no longer match Hugging Face's checksum or that Hugging Face's own scan flags, plus ClamAV for installers and other files. Dangerous files are quarantined: Send to PC refuses them until you approve or delete them.
- **Installers**: keeps every version of LM Studio, Ollama, ComfyUI, Cline, OpenCode, Magnitude, Claude, Claude Code, ChatGPT, Hermes, Colibri, Git, NVIDIA drivers and more, for Windows and Linux, so you can reinstall offline or roll back.
- **Repos**: keeps full Git copies of GitHub repositories (every branch, tag and the whole history) and checks them for new commits on a schedule. Branches or tags deleted or force-pushed upstream keep their old version, and a repo removed from GitHub stays on your NAS.
- **Servers and "Fits on"**: enter your machines' GPUs, RAM and SSD space, and filter models by what runs on each: on the GPUs, with GPU + RAM, or streamed from SSD with [Colibri](https://justvugg.github.io/colibri/).
- **Make GGUF**: turns a Hugging Face copy into GGUF files for LM Studio on the NAS with llama.cpp, in its own locked-down container (no network, archive read-only). Before you start it shows each size's memory at 8K and 32K of context and which of your machines can run it (GPU, GPU + experts in RAM for MoE models, GPU + RAM). Only models the safety scan passed.
- **Help** page with the whole setup guide built in.

**PC app** (Windows 10/11, PowerShell + WinForms)

- Backs up LM Studio models, runtimes (CUDA / llama.cpp engines), presets and settings; the Ollama store; ComfyUI models, custom nodes, workflows and a full install snapshot; Hugging Face and PyTorch caches (never login tokens); app installers; and any extra folders you pick.
- **Restore from NAS** window: pick models, see what's already on the PC and what's complete on the NAS, and set up a fresh PC offline.
- Completeness check, checksums and a schedule (daily and at logon). Incremental and resumable.

**Ubuntu**: scripts for read-only shares, "back up now", and receiving models sent from the NAS. Dual-boot machines are one entry on the NAS.

## How it fits together

```
                 Hugging Face, app vendors (downloads you ask for)
                                  │
                                  ▼
 ┌──────────── NAS (Docker) ─────────────┐        ┌──────── each PC ────────┐
 │  web app  http://<nas-ip>:3104        │  SMB   │  read-only shares:       │
 │  models folder (LM Studio / Ollama /  │◀───────│  ai-lmstudio-models      │
 │  ComfyUI / Hugging Face / installers) │  pull  │  ai-ollama-models        │
 │                                       │        │  ai-comfyui-models       │
 │                                       │        │  ai-magnitude-models     │
 │                                       │───────▶│  fetch helper (optional) │
 └───────────────────────────────────────┘  send  │  PC app: push / restore  │
                                                  └──────────────────────────┘
```

## Get started

**Follow the [installation guide](INSTALL.md).** It covers both ways to run the app, step by step, and what to do if something goes wrong.

In short:

1. **NAS**: download this repo onto the NAS, copy `nas/.env.example` to `nas/.env` (the names start with a dot, so `ls -a` shows them), set your models folder, user ID, passwords and time zone, and run `sudo docker compose -f compose.nas.yaml up -d --build` in `nas/`.
2. **Each PC**: on the NAS app's **PCs** page, press **Add a PC → Get a setup command** and paste it into PowerShell on the PC, or press **Download PC helper (.zip)** and double-click **Set up this PC (automatic).cmd** on the PC (Ubuntu: `linux/share-models-for-nas.sh`).
3. Open `http://<nas-ip>:3104`, search Hugging Face, and press **Pull now**.

Then the [step-by-step guide with screenshots](docs/USER-GUIDE.md) tours every page. **Full instructions, with notes for Synology, UGREEN, QNAP, TrueNAS SCALE and Unraid: [`docs/SETUP-GUIDE.md`](docs/SETUP-GUIDE.md).** Docker quick reference: [`nas/DEPLOY-NAS.md`](nas/DEPLOY-NAS.md).

### No NAS: on a PC or laptop

1. Install **Python 3.10+** (and Git, for the Repos page).
2. Download this repo (Code > Download ZIP, or `git clone`) and start the file for your system in [`desktop/`](desktop/): `Start AI Models NAS Sync.cmd` (Windows), `start-macos.command` (macOS) or `bash start-linux.sh` (Linux).
3. The app opens at http://localhost:3104. Pick the archive folder, on this computer or a USB / external drive (exFAT or NTFS, not FAT32), and tick this computer's model folders.

Details, including what happens when the drive is unplugged: [Part 10 of the guide](docs/SETUP-GUIDE.md#part-10-run-on-a-pc-or-laptop-no-nas).

### The PC app (Windows)

```powershell
cd D:\Scripts
git clone https://github.com/buyu151/model-vault.git AI-Models-NAS-Sync
cmdkey /add:<nas-ip> /user:<NAS user> /pass     # once per PC: save the NAS login for the share
```

Then double-click `AI-Models-NAS-Sync GUI.cmd`, set **NAS folder** to `\\<nas-ip>\Local_AI_models` (your share), and use **Save settings** → **Dry run** → **Back up now**. Update later with `git pull`; your settings (`AI-Models-NAS-Sync.config.json`) stay.

No Git? Download the repo as a ZIP from GitHub, unpack it, and right-click each `.ps1` → Properties → **Unblock**.

```powershell
.\AI-Models-NAS-Sync.ps1 -WhatIf      # dry run
.\AI-Models-NAS-Sync.ps1              # back up now
.\AI-Models-NAS-Sync.ps1 -Verify      # completeness check + checksum verification
.\AI-Models-NAS-Sync.ps1 -Install     # schedule (admin)
.\AI-Models-NAS-Sync.ps1 -Uninstall   # remove schedule
```

## Files

| File | Purpose |
|---|---|
| `nas/` | The NAS web app (Docker). Settings in `nas/.env` |
| `AI-Models-NAS-Sync GUI.cmd` | Double-click to open the PC app window |
| `AI-Models-NAS-Sync-GUI.ps1` | The PC app's settings and restore window (WinForms) |
| `AI-Models-NAS-Sync.ps1` | The PC backup engine; also what the scheduled task runs |
| `Share-Models-For-NAS.ps1` | Run once per Windows PC: read-only shares the NAS pulls from |
| `Get-Models-From-NAS.ps1` | Optional helper that receives models you send from the NAS |
| `linux/` | The same for Ubuntu: shares, "pull now" and the fetch helper |
| `INSTALL.md` | How to install it: on a NAS with Docker, or on a PC or laptop |
| `docs/USER-GUIDE.md` | Step-by-step deploy and user guide, with a screenshot of every page |
| `docs/SETUP-GUIDE.md` | The full guide (also shown on the app's Help page) |

## NAS layout

```
Local_AI_models/
  LM_Studio/models/<publisher>/<model>/    LM Studio models (+ MODEL_CARD.md, HF_FILES.json)
  Ollama/models/                           Ollama store (manifests + blobs)
  ComfyUI/models/                          ComfyUI models
  Magnitude/models/<owner>/<model>/        Magnitude models (pulled by the web app)
  HuggingFace/<owner>/<model>/             plain Hugging Face copies
  Colibri_test/<owner>/<model>/            quants for testing huge models with Colibri
  installers/<App>/<OS>/<version>/         every version of each app, with .sha256 files
  machines/<PC>/                           per-PC runtimes, settings, ComfyUI snapshot
  Caches/  logs/  inventory.csv  checksums.csv
```

## Security

- Built for a **home or office LAN**. Don't expose the port to the internet; use a VPN to reach it from outside, and a reverse proxy for HTTPS (see the guide).
- The PCs' shares are **read-only** and limited to one account (`nasbackup`) and, on the PC's firewall, to the NAS's address. The NAS only signs in to private LAN addresses, or to the ones you list in `SMB_ALLOWED_HOSTS`.
- The container runs as your NAS user with a read-only root filesystem, no capabilities and `no-new-privileges`.
- The **Safety** scan reads model files as bytes and never loads them, so a booby-trapped model can't run code on the NAS. The optional ClamAV container is reachable only by the app, not on the LAN.
- Secrets live only in `nas/.env` and the PCs' local settings. Logs you copy from the app leave out passwords and tokens.
- Found a security problem? Please open a private [security advisory](../../security/advisories/new) instead of a public issue.

## Contributing

Issues and pull requests are welcome. The NAS app is Python (Flask) with tests in `nas/tests`:

```bash
pip install -r nas/requirements.txt pytest
python -m pytest -q nas/tests
python3 tools/check_secrets.py      # also runs in CI: no tokens, keys or filled-in .env values
```

## About Pro Scientia

<a href="https://proscientia.ai"><b>Pro Scientia — intelligent process engineering.</b></a> We help businesses put AI to work on their own terms: local and private AI infrastructure, process automation, and AI tools built around how your team actually works. This app is one of the tools we built for our own AI servers and now share freely.

**Want apps like this built for you?** Get in touch with Pro Scientia, for local AI for your business or a tool built around how your team works:

- Website: [proscientia.ai](https://proscientia.ai/)
- Email: [info@proscientia.ai](mailto:info@proscientia.ai)
- Phone: [+44 (0) 203 916 6151](tel:+442039166151)

## Licence

[MIT](LICENSE). The Pro Scientia name and logo are trademarks of Pro Scientia and are not covered by the MIT licence; please remove them if you publish a modified version under your own name.
