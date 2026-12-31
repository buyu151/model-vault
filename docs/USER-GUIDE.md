# AI Models NAS Sync: deploy it and use it, step by step

This guide walks through the whole app in the order you meet it: pick how to run it, install it, then use every page. Every screen has a picture.

All screenshots come from the app running with **demo data** (sample models, example PCs called `GPU-SERVER`, `DESKTOP` and `LAPTOP`, example addresses such as `10.0.0.21`). Your own pages show your own models and machines.

Just want it installed? The short [installation guide](../INSTALL.md) has only the install steps and a table of common problems.

For every detail and the less common cases (other NAS brands, Ubuntu machines, dual boot, HTTPS, troubleshooting), see the full [setup guide](SETUP-GUIDE.md). It is also built into the app's **Help** page.

**Contents**

- [Part 1: What the app does](#part-1-what-the-app-does)
- [Part 2: Choose how to run it](#part-2-choose-how-to-run-it)
- [Part 3: Deploy on a NAS with Docker](#part-3-deploy-on-a-nas-with-docker)
- [Part 4: Run it on a PC or laptop (no NAS)](#part-4-run-it-on-a-pc-or-laptop-no-nas)
- [Part 5: Download models from Hugging Face](#part-5-download-models-from-hugging-face)
- [Part 6: Back up your PCs](#part-6-back-up-your-pcs)
- [Part 7: Send models back to a PC](#part-7-send-models-back-to-a-pc)
- [Part 8: The Library](#part-8-the-library)
- [Part 9: Servers and "Fits on"](#part-9-servers-and-fits-on)
- [Part 10: Installers](#part-10-installers)
- [Part 11: Repos](#part-11-repos)
- [Part 12: Help](#part-12-help)
- [Part 13: Keeping it up to date](#part-13-keeping-it-up-to-date)
- [Want apps like this built?](#want-apps-like-this-built)
- [Video running order](#video-running-order)

---

## Part 1: What the app does

AI Models NAS Sync keeps every local AI model you own in one place, and gets any of them back onto any PC, even without the internet. It is free and open source (MIT), made by [Pro Scientia](https://proscientia.ai). Get it from the [GitHub repository][repo].

- **Downloads** Hugging Face models straight into your archive: LM Studio, ComfyUI or plain Hugging Face folders.
- **Backs up your PCs**: copies new LM Studio, Ollama, ComfyUI and Magnitude models from each PC every day.
- **Sends models back** to any PC when you ask.
- **Checks the archive**: finds missing files, damaged files and duplicates, and scans for malware and booby-trapped models.
- **Keeps every version** of the AI apps you use (LM Studio, Ollama, ComfyUI, Git, NVIDIA drivers and more), so you can reinstall offline or roll back.
- **Keeps full copies of GitHub repos**, with every branch, tag and release.

Nothing leaves your network except the downloads you ask for. There is no account, no telemetry and no cloud service.

---

## Part 2: Choose how to run it

The same web app runs in two ways, and every page from Part 5 on works in both. On a PC or laptop, two settings take the place of the NAS's `.env` file: to back up **other** PCs over their network shares (Part 6), enter their Windows account in **Settings → Other PCs' shared folders**; to **send models to other PCs** (Part 7), make a **Helper token** in Settings and choose **Other computers on my network too**.

| | **On a NAS (Docker)** | **On a PC or laptop (no NAS)** |
|---|---|---|
| Good for | A home lab with several PCs and a NAS or Linux server that is always on | One computer, or anyone without a NAS |
| The archive lives on | A shared folder on the NAS | A folder on the computer's own disk, or on a USB / external drive |
| You need | Docker with Docker Compose v2, and SSH access | Python 3.10 or newer (and Git, for the Repos page) |
| Setup time | About 30 minutes | About 5 minutes |
| Go to | [Part 3](#part-3-deploy-on-a-nas-with-docker) | [Part 4](#part-4-run-it-on-a-pc-or-laptop-no-nas) |

---

## Part 3: Deploy on a NAS with Docker

Works on Synology (Container Manager), UGREEN (UGOS Docker), QNAP (Container Station), TrueNAS SCALE, Unraid, or any Linux server with Docker.

### Step 1: Turn on SSH

In your NAS's settings, turn on SSH:

- **Synology DSM:** Control Panel → Terminal & SNMP → Enable SSH service.
- **UGREEN UGOS:** Control Panel → Terminal → SSH.
- **QNAP QTS:** Control Panel → Network & File Services → Telnet / SSH.
- **TrueNAS SCALE:** System → Services → SSH.
- **Unraid:** use the built-in terminal.

Then connect from your PC: `ssh <your-nas-user>@<nas-ip>`.

### Step 2: Make the models folder

1. In the NAS's web interface, create a shared folder for the archive, for example `Local_AI_models`, and give your own user read and write access.
2. Note its full path on the NAS, for example `/volume1/Local_AI_models` (Synology, UGREEN), `/share/Local_AI_models` (QNAP), `/mnt/<pool>/Local_AI_models` (TrueNAS) or `/mnt/user/Local_AI_models` (Unraid).
3. Over SSH, run `id`. It prints something like `uid=1026(you) gid=100(users)`. Keep those two numbers for step 4.

A **Btrfs** volume is best: duplicates and repeated downloads can then share disk space.

### Step 3: Choose two passwords

| Setting | What it is |
|---|---|
| `APP_PASSWORD` | The password for the web page. You make it up. |
| `SMB_PASSWORD` | A new password you make up for the account `nasbackup`, which the NAS uses to read your PCs' model folders. Every PC uses the same one. |

Don't use `$` in either: Docker Compose would cut the value short.

### Step 4: Download and configure

```bash
cd ~
git clone https://github.com/buyu151/model-vault.git model-vault
cd model-vault/nas
mkdir -p data
sudo cp .env.example .env && sudo chmod 600 .env
sudo nano .env
```

In `.env`, fill in at least:

| Setting | Example | What it is |
|---|---|---|
| `MODELS_DIR` | `/volume1/Local_AI_models` | The folder from step 2 |
| `APP_UID` / `APP_GID` | `1026` / `100` | The numbers from `id` |
| `APP_PASSWORD` | | From step 3 |
| `SMB_PASSWORD` | | From step 3 |
| `TZ` | `Europe/Berlin` | Your time zone, so daily jobs run at your local time |
| `APP_PORT` | `3104` | Change it only if 3104 is already used |

Optional: `HF_TOKEN` (a Hugging Face **Read** token, only for gated models such as Llama or Gemma) and `GITHUB_TOKEN` (only for private repos). Save with Ctrl+O, Enter, Ctrl+X.

No `git` on the NAS? Download the repo as a ZIP from GitHub (**Code → Download ZIP**), copy it to the NAS and unpack it there.

### Step 5: Start it

```bash
sudo chown "$(id -u):$(id -g)" data && chmod 750 data
sudo sh prepare-dirs.sh      # folders the containers write to (data/gguf, LM_Studio/models/nas-converted), owned by APP_UID:APP_GID
sudo docker compose -f compose.nas.yaml up -d --build
sleep 30; sudo docker compose -f compose.nas.yaml ps; curl -s http://localhost:3104/healthz; echo
```

The last command prints `ok` when the app is up. If it prints `archive not connected: The models folder /models can't be written by the app, so it can't be set up as the archive...`, the app's user can't write into the models folder: check the folder permissions from step 2 and the `APP_UID` / `APP_GID` numbers in `.env`, then run the `docker compose` line again.

### Step 6: Open it and sign in

On any PC on your network, open `http://<nas-ip>:3104` and sign in with `APP_PASSWORD`.

![Sign-in page](images/guide/01-sign-in.png)

The app is for your **LAN only**. Don't forward its port on your router. To use it from outside, use a VPN to your home network (WireGuard, Tailscale).

Now go to [Part 5](#part-5-download-models-from-hugging-face).

---

## Part 4: Run it on a PC or laptop (no NAS)

The app runs on Windows 10/11, macOS or Linux, without Docker. The archive goes into a folder on the computer's own disk or on a USB / external drive.

### Step 1: Install Python

- **Windows:** install Python 3.10 or newer from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH**. Or run `winget install Python.Python.3.12` in PowerShell.
- **macOS:** install it from [python.org](https://www.python.org/downloads/macos/), or run `brew install python`.
- **Ubuntu / Debian:** `sudo apt install python3 python3-venv`.

For the Repos page, also install **Git** ([git-scm.com](https://git-scm.com/download/win) on Windows, `xcode-select --install` on macOS, `sudo apt install git git-lfs` on Ubuntu).

A USB drive for the archive should be formatted **exFAT** or **NTFS**. **FAT32 can't hold files over 4 GB**, and big models are much larger than that.

### Step 2: Download and start the app

1. On the [GitHub repository][repo], press **Code → Download ZIP**, unzip it somewhere that stays (for example `Documents`), or use `git clone`.
2. Open the `desktop` folder and start the file for your system:
   - **Windows:** double-click `Start AI Models NAS Sync.cmd`.
   - **macOS:** double-click `start-macos.command`. If macOS blocks it, right-click it and choose **Open**.
   - **Linux:** run `bash start-linux.sh`.
3. The first start sets up Python for the app (about a minute, needs the internet). Then the app opens in your browser at **http://localhost:3104**.
4. Keep the black window open; you can minimise it. Closing it stops the app.

### Step 3: Pick the archive folder

The first page asks where the archive should go.

![First start: choose the archive folder](images/guide/02-pc-first-start.png)

1. **Archive folder:** press **Use ...** next to a drive to fill in a folder called `AI Models Archive` on it, or type any folder.
   - On Windows, give a USB drive a fixed letter (**Disk Management → right-click the drive → Change Drive Letter and Paths**), so it always comes back as the same letter.
2. **Back up this computer:** the app finds this computer's LM Studio, Ollama, ComfyUI and Magnitude model folders. Tick the ones to copy into the archive.
3. **Space, tokens and access:**
   - **Free space to keep on the drive:** leave it empty for automatic (5% of the drive, 5 to 50 GB).
   - **Hugging Face token** and **GitHub token:** optional, only for gated models and private repos.
   - **Other PCs' shared folders:** only to back up other PCs over the network. Enter the Windows account and password that the share script creates on them ([Part 6](#part-6-back-up-your-pcs)).
   - **Helper token:** only to send models to other PCs ([Part 7](#part-7-send-models-back-to-a-pc)). Tick **make a new one**; the token then shows in a box to copy.
   - **Who can open the app:** **Only this computer** is the default. If other computers should open it too, choose the other option and set a password.
   - **Start with the computer:** tick it to start the app in the background when you sign in, so backups and downloads run without opening anything.
4. Press **Save and start**. The app restarts with the new settings in a few seconds.

You can change all of this later on the **Settings** page, which only exists in this mode. **Stop the app** at the bottom stops it, also when it runs in the background.

![Settings page](images/guide/03-pc-settings.png)

### Step 4: Make the first backup of this computer

Go to **PCs** and press **Pull now from all PCs**. The log at the bottom shows what was copied. After that it runs every day at the time you set.

![This computer on the PCs page, after the first pull](images/guide/04-pc-backup-this-computer.png)

### Unplugging the drive

The app puts a small hidden file, `.model-archive.json`, in the archive folder to recognise the drive. Leave it there.

- **While the drive is unplugged,** every page says the archive is not connected, and everything waits: downloads, backups, installers, repos and checks. The queue and settings stay on the computer, so nothing is lost.
- **Plug it back in** and the app carries on by itself within 15 seconds. A download resumes where it stopped.

---

## Part 5: Download models from Hugging Face

**Getting around.** Every page has a sidebar on the left with all the pages (on a phone it slides out from the ☰ button) and a top bar with a search box, a pill that says what is running now, and **Pause everything**. The app opens on **Home**, which shows the archive at a glance: its size, what is still to download, safety findings waiting for you, free space, the next downloads, each PC's last pull and the second copy. The search box finds models already in your Library as you type; press **Enter** to search Hugging Face instead.

The **Downloads** page is the home page.

### Step 1: Find a model

Type in the search box, for example `qwen3`. Results show downloads, likes, date and task, and a **GGUF** tag for files that LM Studio and Ollama can use. Tick **GGUF only** to see only those. You can also paste `owner/name` or a Hugging Face link.

![Searching Hugging Face](images/guide/05-downloads-search.png)

Pick a result and press **List files**.

### Step 2: Choose files and where they go

![Choosing files and the destination](images/guide/06-choose-files.png)

1. **Save to:**
   - **LM Studio** puts the files in `LM_Studio/models/<owner>/<name>/`, where LM Studio finds them.
   - **ComfyUI** puts them in a ComfyUI models folder.
   - **Hugging Face copy** keeps the repo as it is, in `HuggingFace/<owner>/<name>/`. Use it to archive original weights.
   - **Colibri test** keeps GGUF quants apart, for trying huge models with [Colibri](https://justvugg.github.io/colibri/).
2. **Filter** the list: type part of a name or use wildcards, for example `*Q4_K_M*`. **Tick shown** ticks only the files you can see.
3. **Fits on** (right-hand column) shows how each file runs on your own machines: **GPU** (fast), **+RAM** (needs system RAM too, slower) or **Colibri** (streamed from SSD, slowest). The machines come from the Servers page ([Part 9](#part-9-servers-and-fits-on)).
4. Press **Download to NAS** (queue and go to the queue), or **Add to queue** (queue and stay, to pick more).

For Comfy-Org style repos, choose **ComfyUI** and **Auto: the folder in each file's path**. Each file then goes to its own folder (`diffusion_models`, `text_encoders`, `vae` ...), and each row shows where it lands.

![ComfyUI repo with automatic folders](images/guide/07-comfyui-auto-folder.png)

### Step 3: Watch the queue

![Download queue with two files downloading](images/guide/08-queue-downloading.png)

- The top line shows the speed and the time left for everything queued.
- **At once** (1 to 4) sets how many files download at the same time.
- A button per model shows only that model's files; **All** shows them all.
- **Stop** pauses one file and keeps the partial file, so **Retry** carries on. **Cancel** deletes the partial file and removes it from the queue.
- Downloads carry on with the browser closed. If the NAS or computer switches off, they resume where they stopped.
- Every file is checked against Hugging Face's SHA-256 before it is kept.

### Step 4: Pause everything

**Pause all** stops every download at once, for example to free the disks for a big copy. Partial files are kept. **Resume all** carries on.

To hold *everything* the app does (pulls, checksum checks, repos, installers and the duplicate check as well as downloads), press **Pause everything** in the top bar of any page. Next to it, choose how long: until you resume, 1, 3 or 8 hours, or until 08:00. A yellow **Paused** strip shows until you press **Resume everything**, and the pause is kept even if the app restarts.

![Queue paused](images/guide/09-queue-paused.png)

### Step 5: The Finished tab

Finished files move to the **Finished** tab. Each model shows **complete** when none of its files are still queued, or how many are left. **Clear finished** clears only the list; files on the disk are never deleted.

![Finished tab](images/guide/10-finished-tab.png)

---

## Part 6: Back up your PCs

The **PCs** page copies new and changed models from each PC into the archive, every day and when you press **Pull now**. The PC's folders are shared **read-only**, and nothing in the archive is ever deleted because a PC changed.

![PCs page with two PCs and the pull log](images/guide/11-pcs.png)

### Add a Windows PC with the PC helper (no command line)

1. In the app, open **PCs → Add a PC** and press **Download PC helper (.zip)**.
2. Copy the .zip to the PC and sign in there as the person who uses LM Studio, Ollama, ComfyUI or Magnitude.
3. Right-click the .zip → **Properties** → tick **Unblock** → **OK**, then right-click → **Extract All…**.
4. Double-click **Set up this PC (automatic).cmd** and approve the administrator prompt. It shares the model folders read-only, adds the PC on the **PCs** page, starts its first pull and installs the Send to PC helper (Part 7).

The download carries a one-time setup code that works for 30 minutes. If it has expired, download it again, or use the files marked **(by hand)** in the same .zip: **Share model folders** prints the share paths for **Add a PC by hand**, and **Install Send to PC helper** asks for the PC name and `PULL_TOKEN`. **READ ME FIRST.txt** inside has every step, the undo files and the Ubuntu scripts. You can also press **Get a setup command** and paste one line into PowerShell instead: it does the same.

### Add a Windows PC by hand

1. On the PC, download `Share-Models-For-NAS.ps1` from the top folder of the repo (on GitHub, open it and press **Download raw file**).
2. Open a **normal** PowerShell (not as administrator) and run:

   ```powershell
   cd $env:USERPROFILE\Downloads
   Unblock-File .\Share-Models-For-NAS.ps1
   powershell -ExecutionPolicy Bypass -File .\Share-Models-For-NAS.ps1
   ```

3. It asks for the NAS address and for the `nasbackup` password: type the `SMB_PASSWORD` from Part 3. It asks for administrator rights itself.
4. It prints the PC's address and a share path for each app, such as `\\<pc-ip>\ai-lmstudio-models`. In your router, reserve that address for the PC so it never changes.
5. In the app: **PCs → Add a PC**. Type the PC name, paste each share path into its box (leave a box empty if the PC doesn't have that app), and press **Add**.
6. Press **Pull now**. The log shows each folder finishing with a line like `1 copied (0.2 GB), 4 already on the NAS, 0 failed`.

**Ubuntu machines** use `linux/share-models-for-nas.sh` instead (see the setup guide, Part 7).

**Running without a NAS?** Other PCs are added the same way. Enter the `nasbackup` account and its password once in **Settings → Other PCs' shared folders** (there is no `.env` on a PC). You can also type a folder the computer can see into a box, such as another PC's share mapped as a network drive (`Z:\`).

### Set the daily time

Tick **Pull every day at**, set a time when the PCs are usually on, and press **Save**. A PC that is off is skipped and tried again next time; the log says so, like `GPU-SERVER` in the picture.

### Copy log

**Copy log** and **Download log** give you the PC list, recent downloads and the full pull log, without passwords or tokens, ready to paste into an AI chat when something goes wrong.

---

## Part 7: Send models back to a PC

**PCs → Send models to this PC** copies models from the archive into that PC's LM Studio, Ollama or ComfyUI folder. Magnitude models go to the LM Studio folder, which Magnitude also reads, under a name that includes their revision. The PC's shares stay read-only: a small helper on the PC checks every minute and copies what you sent.

![Send models to a PC](images/guide/12-send-to-pc.png)

### Once: install the helper on the PC

1. **On a PC or laptop running the app:** in **Settings**, tick **Helper token → make a new one**, choose **Other computers on my network too** (other PCs can't reach the app otherwise), set a password, and press **Save and restart the app**. Copy the token from Settings, then go to step 2.

   **On a NAS:** add a `PULL_TOKEN` to `.env` (a long random value, for example from `openssl rand -hex 32`) and restart the app:

   ```bash
   cd ~/model-vault/nas
   sudo nano .env               # PULL_TOKEN=<that value>
   sudo docker compose -f compose.nas.yaml up -d
   ```

2. On the Windows PC, download `Get-Models-From-NAS.ps1` from the repo and run it with `-Install`:

   ```powershell
   cd $env:USERPROFILE\Downloads
   Unblock-File .\Get-Models-From-NAS.ps1
   powershell -ExecutionPolicy Bypass -File .\Get-Models-From-NAS.ps1 -Install
   ```

3. It asks for the app's address (`http://<nas-ip>:3104`, or the address of the computer running the app), the PC name exactly as on the PCs page, and the token.

Ubuntu machines use `bash linux/nas-fetch.sh --install`. Until the helper checks in, the page shows **helper not seen yet**.

### Sending

1. Tick the models. The filter takes wildcards such as `*Q4_K_M*`.
2. The **Fit on** column says how well each model runs on that PC: **best fit · GPU**, **+RAM**, **Colibri** or **too big**. It uses the PC's entry on the Servers page (same name).
3. Press **Send to** the PC. Progress shows at the bottom of the page, with **Cancel** and **Retry**. Files already on the PC are skipped, and an interrupted copy resumes.

---

## Part 8: The Library

The **Library** shows everything in the archive, with a tab per app. The cards at the top count models and space, and show the free space.

### The model lists

**LM Studio** lists each model folder with its files, size, checksum state and where it fits.

![Library, LM Studio tab](images/guide/13-library-lmstudio.png)

**Ollama** lists each model by its tag.

![Library, Ollama tab](images/guide/14-library-ollama.png)

**ComfyUI** lists each file by its folder.

![Library, ComfyUI tab](images/guide/15-library-comfyui.png)

**Magnitude** lists each model Magnitude downloaded on a PC, as plain files. Its models are copied once, although Magnitude's own folder shows each file twice.

**Hugging Face copies** lists the repos kept as they are on Hugging Face.

![Library, Hugging Face copies tab](images/guide/16-library-hf-copies.png)

The **Fits on** menus at the top filter every list by what runs on one of your machines.

### Missing files

Press **Check every model**. It finds models that can't load or are incomplete: a missing split GGUF part, a missing vision projector, an LM Studio folder with only the projector, a missing safetensors shard, config or tokenizer, ComfyUI models without their text encoder or VAE, and Ollama models with missing blobs. **Queue missing files** downloads exactly what is missing from Hugging Face.

![Missing files](images/guide/17-missing-files.png)

### Checksums

The checksum check reads every model file again and compares it with its reference: Hugging Face's SHA-256 for downloads, the name of each Ollama blob, and for files copied from PCs the checksum from their first check. **Damaged** means the bytes changed although nothing wrote to the file, which points at the disk.

- **Check what's due** reads only files not checked within the set number of days. **Check everything** reads every file (hours for terabytes; you can stop and carry on later).
- It runs by itself every day at the set time, a slice at a time.
- **Download again** fetches a damaged Hugging Face file again. The damaged copy is kept beside it until you delete it.

![Checksums](images/guide/18-checksums.png)

### Safety

Some AI model files can carry an attack. Old PyTorch files (`.pt`, `.pth`, `.bin`, `.ckpt`) are "pickles" that can run any program the moment an app loads them, and a GGUF chat template is code that runs on every chat. The **Safety** tab scans the archive for this **without ever loading a model**, and each store tab has a **Safety** column with the result per model.

- **Pickle files**: their code is read, never run, and every Python function they would call is listed. Calls such as `os.system`, `eval`, `subprocess` or network access are **dangerous**; anything outside the usual PyTorch and NumPy set is listed for **review** (often harmless, such as a training library's class).
- **Chat templates and metadata** (GGUF files, Ollama blobs, `tokenizer_config.json`, `chat_template.jinja`): templates that reach Python internals (`__globals__`, `__subclasses__`) are **dangerous**. Hidden instructions are listed for review: "ignore previous instructions", "don't tell the user", asking to send passwords or keys, web addresses and shell commands in templates, long encoded blocks and invisible characters.
- **Safetensors** can't run code, but extra bytes after the tensors or a broken header are listed. Python code that ships with a model is listed when it runs commands or reaches the network. A plain `model.eval()` (PyTorch switching a model to inference mode) isn't counted.
- **ClamAV** checks installers, archives, scripts and other files that aren't big model weights for ordinary malware. Its signatures update themselves once a day: the ClamAV box shows their date and warns if they are more than 3 days old.

**Safety scan** at the top of the Library scans what's due now (after a stopped or interrupted scan it carries on where it stopped; **Scan everything** on the Safety tab reads every file again), and **Scan** on a model's row scans just that model (its Safety cell updates in place; if another scan is running it waits its turn). While any scan runs, a **Safety scan 12/340** chip in the header shows its progress on every page.

Installers, archives and AppImages over 64 MB wait for a **deep scan** that ClamAV runs one by one straight after the main pass, so one slow archive can't hold up the rest. Until then, and for files ClamAV can't finish (over 2 GB, or an hour on one file), the model shows **Partly scanned**, never Clean. **Scan** on a model's row always runs the full check.
- Files that no longer match Hugging Face's checksum, and files Hugging Face's own scan marks unsafe or suspicious, are listed too.

**Quarantined** files can't be sent to a PC. Check where the file came from, then press **Approve** if it is fine (it is flagged again if the file or its findings change), or **Safely dispose** of just that file (it is deleted for good, without being opened, after you type a code, and that exact file is never downloaded again), or **Delete model**. **Review** files can still be sent.

**VirusTotal second opinion:** paste a free VirusTotal API key under *VirusTotal second opinion* on the Safety tab (or set `VIRUSTOTAL_API_KEY` in `nas/.env`) and the app looks up each quarantined file's SHA-256 on VirusTotal by itself. Only the hash is sent; files are never uploaded. Next to **Approve** you then see how many of VirusTotal's ~70 antivirus engines flag the same file and whether it is signed, so a false alarm on a signed installer is easy to spot. Without a key, each quarantined file still shows its SHA-256 and an *open on VirusTotal* link. The scan never deletes or moves anything. It runs once by itself after you install or update, then on every new download and PC copy, and every day at 11:00 for new or changed files (every file again every 30 days). Model files are only read at the start, so even terabytes take minutes.

![Safety scan](images/guide/25-safety.png)

### Deleting a model

**Delete** at the end of each model's row deletes its files from the NAS for good. It says how many files and how much space first, and only deletes once you type the short code it shows. For Ollama, blobs that another model also uses are kept, and it deletes nothing if any Ollama manifest can't be read. Models copied from a PC come back with that PC's next pull if the PC still has them, so delete them on the PC too.

### Keeping a record: Download CSV

**Download CSV** at the top of the Library (also on the Repos and Installers pages) saves one spreadsheet of everything backed up: a row for each model in every tab, each GitHub repository and each kept installer version. It lists the name, where it came from (the Hugging Face repo, "Copied from a PC", the GitHub address or the download link), revision or version, folder, size, file count, date last changed, and the Checksum and Safety results. It opens in Excel, Google Sheets or LibreOffice, so you can keep a list of your archive somewhere else. It uses the lists the app already has, so it doesn't read the disks again.

### Duplicates

**Check for duplicates** finds the same file stored under more than one path. On Btrfs (or XFS with reflinks), **Store once** makes them share their disk space while every path stays, so nothing breaks. On other file systems it lists them, so you can delete the copy you don't need. Files that already share their space need nothing done: they aren't counted on the tab, and are listed under **Already shared**.

Duplicates, Missing files, Checksums and Safety remember their last results, and keep their logs, across restarts and updates (in `nas/data`), so you don't have to run them again after an update.

![Duplicates](images/guide/19-duplicates.png)

---

## Part 9: Servers and "Fits on"

The **Servers** page lists the machines that run models: their GPUs, RAM and SSD space for models. Two examples are there to start with: edit them to match your own machines, or remove them, and add yours.

You rarely need to type the specs in. Every PC with the Send to PC helper reports its own GPUs, video memory, RAM, CPU and system once a day, so it appears here by itself with the right figures, and the examples go away. For a machine that doesn't back up to the archive, use **Report a machine's specs** at the bottom of the page: it gives you one line to paste (or a file to double-click on Windows) that sends that machine's specs once and installs nothing. Anything you type yourself is never overwritten; if a machine later reports something different, such as a new graphics card, its card shows the difference and asks before using it.

![Servers page](images/guide/20-servers.png)

From these specs the app labels every model and file:

- **GPU**: fits in GPU memory, in one GPU or split across them. Fast.
- **+RAM**: needs the GPUs and system RAM together. Runs, much slower.
- **Colibri**: too big for VRAM and RAM, but fits on the SSD, so [Colibri](https://justvugg.github.io/colibri/) can stream it. Slowest.

It is an estimate from file sizes (size plus 10%, plus 1.5 GB for context). Long contexts need more. Give a server the same name as its entry on the PCs page, and **Send to PC** shows the labels for it too.

### Make GGUF for LM Studio

LM Studio loads GGUF files, but Hugging Face downloads are usually the original weights (safetensors). **Make GGUF** (in the sidebar, or the **Make GGUF** button on a **Library › Hugging Face copies** row) converts one on the NAS with llama.cpp. The original download is never changed.

1. Pick the model and press **Check this model**. The page shows its type, size, whether it can see images, and its safety-scan result. Only models the safety scan passed, that have finished downloading and whose type llama.cpp knows can be converted.
2. Tick the sizes. For each one the table shows the file size, the memory it needs at **8K** and **32K** of context (context is a setting when you load the model in LM Studio, so both are shown), and for each machine on **Servers**: **GPU**, **GPU + experts in RAM** (mixture-of-experts models: the shared part on the GPU, the experts in system RAM), **GPU + RAM**, or **Too big**. **Q4_K_M** is the usual choice. Tick **BF16** to keep the full-precision file too. A size already made shows **made** and is skipped unless you also tick **Make ticked sizes again**; the old file is then kept beside the new one as `.old-<date>` for you to delete.
3. The line under the table says how much space the work needs and roughly how long it takes. Press **Make GGUF**. The **Jobs** list shows the progress; **Cancel** removes the half-made files.

The files go to `LM_Studio/models/nas-converted/<model>-GGUF/`, with the model's licence. They appear in the Library under LM Studio, are safety-scanned, and **Send to PC** sends them like any other model. Converting runs at the lowest priority and freezes while you **Pause everything**.

The converter is the **gguf-worker** container, which `docker compose up` downloads (llama.cpp, about 1 GB) and starts with the app. If it isn't running, the page shows the commands to start it, with or without internet. If a big model fails with "ran out of memory", raise `GGUF_MEM_LIMIT` in `.env` and run the `docker compose` line again. Make GGUF isn't available when the app runs on a PC or laptop without Docker.

---

## Part 10: Installers

The **Installers** page keeps the installers for LM Studio, LM Studio Bionic, Ollama, ComfyUI, Cline, OpenCode, Magnitude, Claude, Claude Code, ChatGPT, Hermes, Colibri, Git and Git LFS, plus the NVIDIA GPU driver, for Windows and Linux. **Every version is kept**, so you can set up a PC with no internet, or roll back after a bad update. If you'd rather save space on some of them, keep only the newest few (see **Keep** below).

![Installers page](images/guide/21-installers.png)

- **Check for new versions** checks every ticked app now. **Check once a day by itself** keeps them current.
- Untick the apps you don't use and press **Save**.
- Each tab lists the versions kept, with size and SHA-256. **Download** gets one from your browser; on the network share they are in `installers\<App>\<OS>\<version>\`.
- Installers you put into the `installers` folder yourself are listed too.
- **Space used**: the line at the top says how much all installers use; each tab shows its number of versions and size, and each installer its size.
- **Keep**: each installer has a box set to **every version**. Choose **newest 1** to **newest 20** to keep only that many (say every LM Studio version, but just the newest 2 NVIDIA drivers). The page first shows which older versions it would delete and how much space that frees, and asks. After that, each time a new version is kept, the oldest past the limit is deleted by itself and the log says so.
- The page always leaves free space for models: 50 GB on a NAS (`INSTALLERS_MIN_FREE_GB` in `.env`), or the **Free space to keep on the drive** from Settings on a PC or laptop.

The **Git** tab keeps the four newest Git for Windows releases (installer and portable), Git LFS, and the Git source for Linux, so Git itself is there when you restore a repo offline.

![Installers, Git tab](images/guide/22-installers-git.png)

---

## Part 11: Repos

The **Repos** page keeps a full copy of GitHub repositories (inference engines, ComfyUI, tools you rely on), with every branch, every tag and the whole history. They survive even if they are deleted or rewritten on GitHub.

![Repos page](images/guide/23-repos.png)

1. **Add one:** paste `owner/name` or a GitHub link, for example `ggml-org/llama.cpp`, and press **Add and copy**.
2. **Releases** (ticked by default) also keeps the built files and release notes from GitHub Releases: the notes of every release and the files of the newest 5 (change the number at the top; 0 = all).
3. **Also LFS files** fetches big files kept in Git LFS. They can be hundreds of GB, so it is off by default.
4. The app checks every repo for new commits every 24 hours (change it at the top). **Check now** checks one repo; **Check all now** checks them all.
5. **Nothing is lost:** a branch or tag that is deleted or force-pushed upstream keeps its old version under `refs/archived/<date>`, and a repo that disappears from GitHub stays in the archive.
6. **Download** gives you a ZIP of the current files. **Remove** stops updating a repo but keeps its copy. **Delete** also deletes its copy and release files from the NAS, after you type the short code it shows (so a stray click can't).

The copies are in `GitHub\<owner>\<name>.git` on the share, releases in `<name>.releases`.

### Restore a repository offline

On any PC, with Git from the Installers page:

```bash
git clone \\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.git <name>
cd <name>
git lfs pull        # only for repos with LFS ticked
```

Copying the `.git` folder to the PC first is quicker and avoids Git's "dubious ownership" warning on network shares. The **Restore a repository offline** link on the page opens the full steps, including how to get old versions back from `refs/archived`.

---

## Part 12: Help

The **Help** page has quick answers (add a Windows PC, add an Ubuntu machine, where the model folders are, sending models, updating, fixing problems) and the whole setup guide underneath, so it works without the internet.

![Help page](images/guide/24-help.png)

At the bottom of every page, and in the Help page's **Want apps like this built?** card, are Pro Scientia's contact details.

**On a phone or tablet**, open the same address in the phone's browser while it's on your home network. Every page fits the screen: the menu is a row you swipe sideways, and each list shows one card per row (`Size: 4.0 GB`, `Status: queued`, then the buttons), with a **Sort by** box above it. On a big monitor the pages use more of the width.

---

## Part 13: Keeping it up to date

**On a NAS:**

```bash
cd ~/model-vault
sudo cp -a nas/data "../model-vault-data-backup-$(date +%Y%m%d-%H%M%S)"
ls -1d ../model-vault-data-backup-* | sort | head -n -5 | xargs -r sudo rm -rf
git pull --ff-only
cd nas && sudo sh prepare-dirs.sh && sudo docker compose -f compose.nas.yaml up -d --build
sudo docker compose -f compose.nas.yaml restart gguf-worker      # it runs the app's own gguf_worker.py: reload it
sleep 30; curl -s http://localhost:3104/healthz; echo
```

It should print `ok` (see [Part 3, step 5](#step-5-start-it) if it doesn't). The first two lines keep a copy of the app's data (queue, PC list, settings), the newest 5 copies. Read `CHANGELOG.md` for what changed.

**On a PC or laptop:** stop the app, replace the folder with the new version (download the ZIP again, or `git pull`), and start it again. Your settings and archive stay as they are.

---

## Want apps like this built?

This app is free, made by [Pro Scientia](https://proscientia.ai/). If you'd like local AI set up for your business, or an app like this built around how your team works, get in touch:

- Website: [proscientia.ai](https://proscientia.ai/)
- Email: [info@proscientia.ai](mailto:info@proscientia.ai)
- Phone: [+44 (0) 203 916 6151](tel:+442039166151)

---

## Video running order

A suggested order for a walkthrough video, one scene per row.

| # | Scene | Show | Section |
|---|---|---|---|
| 1 | Why keep your own model archive | Library, LM Studio tab | [Part 1](#part-1-what-the-app-does) |
| 2 | Two ways to run it | The table in Part 2 | [Part 2](#part-2-choose-how-to-run-it) |
| 3 | Install on a NAS with Docker | Terminal: `git clone`, `.env`, `docker compose up`, `ok` | [Part 3](#part-3-deploy-on-a-nas-with-docker) |
| 4 | Sign in | `01-sign-in` | [Part 3, step 6](#step-6-open-it-and-sign-in) |
| 5 | No NAS: start it on a laptop | `02-pc-first-start`, `03-pc-settings` | [Part 4](#part-4-run-it-on-a-pc-or-laptop-no-nas) |
| 6 | First backup of the laptop | `04-pc-backup-this-computer` | [Part 4, step 4](#step-4-make-the-first-backup-of-this-computer) |
| 7 | Search Hugging Face | `05-downloads-search` | [Part 5](#part-5-download-models-from-hugging-face) |
| 8 | Pick files, see what fits | `06-choose-files`, `07-comfyui-auto-folder` | [Part 5, step 2](#step-2-choose-files-and-where-they-go) |
| 9 | Queue, Pause all, Finished | `08`, `09`, `10` | [Part 5, steps 3 to 5](#step-3-watch-the-queue) |
| 10 | Back up your PCs | `11-pcs` | [Part 6](#part-6-back-up-your-pcs) |
| 11 | Send a model back to a PC | `12-send-to-pc` | [Part 7](#part-7-send-models-back-to-a-pc) |
| 12 | Library tour | `13` to `16` | [Part 8](#part-8-the-library) |
| 13 | Missing files, checksums, duplicates | `17`, `18`, `19` | [Part 8](#missing-files) |
| 14 | Your machines and "Fits on" | `20-servers` | [Part 9](#part-9-servers-and-fits-on) |
| 15 | Every version of your AI apps | `21`, `22` | [Part 10](#part-10-installers) |
| 16 | GitHub repos, releases, offline restore | `23-repos` | [Part 11](#part-11-repos) |
| 17 | Help, updates, where to get it, who made it | `24-help`, the GitHub page | [Parts 12 and 13](#part-12-help), [Want apps like this built?](#want-apps-like-this-built) |

<!-- The repository's address is in two places only: the [repo] link below and the git clone line in Part 3, step 4. -->
[repo]: https://github.com/buyu151/model-vault
