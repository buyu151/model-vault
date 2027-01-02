# Setup guide: AI Models NAS Sync, from scratch

This guide sets up the whole system: the NAS app on your NAS or Linux server, every Windows or Ubuntu machine that has models, Hugging Face downloads, and an optional dashboard card.

**What you end up with:**

- **NAS app** at `http://<nas-ip>:3104` (your NAS's address and the port you choose):
  - downloads Hugging Face models straight into your models folder on the NAS;
  - pulls new models from every PC once a day, or when you press **Pull now**;
  - shows everything the NAS holds on its **Library** page;
  - sends models back to a PC when you ask (**Send models to this PC**, Part 8).
- **PC app** (`AI-Models-NAS-Sync GUI.cmd`): pushes from a PC when you choose (**Back up now**), and restores models to a PC.

**No NAS?** The same app runs on an ordinary Windows, macOS or Linux PC or laptop and keeps the archive on its own disk or on a USB / external drive. See [Part 10](#part-10-run-on-a-pc-or-laptop-no-nas).

**You need:**

- A NAS or Linux box that runs **Docker with Docker Compose v2** and can be reached over SSH: Synology (Container Manager), UGREEN (UGOS Docker), QNAP (Container Station), TrueNAS SCALE, Unraid, or any Linux server.
- A shared folder on it for the models, with plenty of space. Large models are tens to hundreds of GB each.
- A **Btrfs** (or XFS with reflink) volume is best: the duplicate finder and repeated downloads then share disk space instead of using it twice. ext4 and ZFS work too, just without that saving.
- PCs on the same LAN, with LM Studio, Ollama, ComfyUI or Magnitude.

Wherever this guide says `<nas-ip>`, use your NAS's LAN address, for example `192.168.1.50`.

**Time needed:** about 30 minutes for the NAS, and about 10 minutes for each PC.

**No NAS?** The same app runs on an ordinary Windows, macOS or Linux PC or laptop and keeps the archive on its own disk or on a USB / external drive. See [Part 10](#part-10-run-on-a-pc-or-laptop-no-nas).

---

## Part 1: The NAS app (once)

All commands run on the NAS over SSH, as a user that can use `sudo`. Turn on SSH in your NAS's settings first if it is off:

- **Synology DSM:** Control Panel → Terminal & SNMP → Enable SSH service.
- **UGREEN UGOS:** Control Panel → Terminal → SSH.
- **QNAP QTS:** Control Panel → Network & File Services → Telnet / SSH.
- **TrueNAS SCALE:** System → Services → SSH. Run the commands from the shell, or install the app as a Custom App with the same compose file.
- **Unraid:** use the built-in terminal, with the Docker Compose Manager plugin.

### 1.1 Make the models folder and find your user's IDs

1. In your NAS's web interface, create a shared folder for the models, for example `Local_AI_models`. Note its full path on the NAS:
   - Synology: `/volume1/Local_AI_models`
   - UGREEN: `/volume1/Local_AI_models` (or whichever volume you chose)
   - QNAP: `/share/Local_AI_models`
   - TrueNAS SCALE: `/mnt/<pool>/Local_AI_models`
   - Unraid: `/mnt/user/Local_AI_models`
2. Give your own NAS user read and write access to it.
3. Over SSH, find that user's IDs:

   ```bash
   id
   ```

   It prints something like `uid=1026(you) gid=100(users)`. You need the two numbers in step 1.4: the app runs as that user, so the files it writes are yours.

### 1.2 Check that the port is free

The app uses port 3104 by default. Check that nothing else uses it:

```bash
sudo ss -ltn 'sport = :3104'
sudo docker ps --format '{{.Names}} {{.Ports}}' | grep 3104
```

Both commands should print nothing. If something already uses 3104, pick another free port and set `APP_PORT` in step 1.4.

### 1.3 Choose the secrets

Decide these values before you edit `.env`, and save them in your password manager:

| Setting | What it is |
|---|---|
| `APP_PASSWORD` | The password for the web page. You make it up. |
| `SMB_PASSWORD` | A **new password you make up** for the account `nasbackup`, which the NAS uses to read the PCs' model folders. Every PC uses this same password (step 2.2). It is **not** the app password, and not your Windows password. |
| `HF_TOKEN` | Optional, and only needed for **gated** models such as Llama or Gemma. See Part 3. You can leave it empty and add it later. |

Don't use `$` in any value. Docker Compose treats `$` as the start of a variable and cuts the value short.

### 1.4 Install

Clone the app into your home folder (or any folder you like; then change the `cd` lines in this guide to match):

```bash
cd ~
git clone https://github.com/buyu151/model-vault.git
cd model-vault/nas
mkdir -p data
sudo cp .env.example .env && sudo chmod 600 .env
sudo nano .env
```

In `.env`, fill in at least:

| Setting | Example | What it is |
|---|---|---|
| `MODELS_DIR` | `/volume1/Local_AI_models` | The models folder from step 1.1 |
| `APP_UID` / `APP_GID` | `1026` / `100` | The numbers from `id` in step 1.1 |
| `APP_PASSWORD`, `SMB_PASSWORD` | | From step 1.3 |
| `TZ` | `Europe/Berlin` | Your time zone, so the daily pull runs at your local time |
| `APP_PORT` | `3104` | Only if you picked another port in step 1.2 |

Then start it:

```bash
sudo chown "$(id -u):$(id -g)" data && chmod 750 data
sudo sh prepare-dirs.sh      # folders the containers write to (data/gguf, LM_Studio/models/nas-converted), owned by APP_UID:APP_GID
sudo docker compose -f compose.nas.yaml up -d --build
sleep 30; sudo docker compose -f compose.nas.yaml ps; curl -s http://localhost:3104/healthz; echo
```

The last command should print `ok`. If it prints `models folder not writable`, give the user from step 1.1 read and write access to the models folder in your NAS's shared-folder permissions, and check `APP_UID` / `APP_GID`.

No `git` on the NAS? Synology has it in the Package Center (**Git Server**), and on UGREEN or QNAP you can download the repo as a ZIP from GitHub and unpack it instead (updates are then a new ZIP).

### 1.5 Check it in a browser

Open `http://<nas-ip>:3104` and sign in with `APP_PASSWORD`. The Downloads page shows the NAS's free space.

The app is meant for your **LAN only**. Don't forward its port on your router. To use it from outside, use a VPN to your home network (WireGuard, Tailscale), and see **Optional extras** for HTTPS.

---

## Part 2: Each PC (once per PC)

Repeat this part on every PC that has LM Studio, Ollama, ComfyUI or Magnitude models, such as your desktop, your GPU server and your laptop.

### 2.0 The quick way: one setup command (Windows)

This does steps 2.2 to 2.4 and Part 8.2 in one go. It needs `SMB_USERNAME`, `SMB_PASSWORD` and (for the Send to PC helper) `PULL_TOKEN` in the NAS `.env` (Part 1.3 and 8.1).

1. In the NAS app, open **PCs → Add a PC** and press **Get a setup command**, then **Copy**.
2. On the new PC, signed in as the person who uses LM Studio, Ollama, ComfyUI or Magnitude, open **PowerShell** (or Command Prompt). Paste the command and press Enter. It looks like:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -Command "irm http://<nas-ip>:3104/join/K7QF2M9X | iex"
   ```

3. Approve the **administrator prompt**. A second window:
   - finds the LM Studio, Ollama, ComfyUI and Magnitude model folders (if ComfyUI isn't found it asks for the folder; Enter skips it, see 2.1),
   - creates the `nasbackup` account with the password from the NAS app (or sets an existing account's password to it), so nothing has to be typed,
   - shares the folders read-only and opens the firewall for the NAS only (same as step 2.2),
   - adds the PC on the NAS PCs page with the right share paths and starts its first pull,
   - and closes by itself after 15 seconds. If something goes wrong it stays open with the reason.

   It can sit on a "Sharing …" line for a few minutes while it goes through a big model folder. Leave it open. If the window's title starts with "Select", a click has paused it: press Esc.

   If you pasted the command into a PowerShell that already runs as administrator, there is no prompt and no second window. It all happens in that window, which stays open.
4. The first window then installs the **Send to PC** helper (Part 8.2) and says **All done**.

Notes:

- **Which password is it talking about?** `nasbackup` is a separate Windows account that the setup makes on the PC, only so the NAS can read the shared model folders (its name is `SMB_USERNAME`, if you chose another one). Its password is `SMB_PASSWORD` from the NAS `.env` (Part 1.3; in PC mode, **Settings → Other PCs' shared folders**), the same on every PC. It is not your Windows password or the app's sign-in password. The setup command and `Set up this PC (automatic).cmd` (2.0b) get it from the NAS and set it for you, also when you set up a PC again, so you don't type it. You only type it when you run the share script by hand on a PC that doesn't have the account yet (2.2), on Ubuntu (Part 7), or if you change it by hand. To change it, change it on the NAS first and then on every PC (6.5): changed only on a PC, its pulls fail, and **Set up again** puts the NAS's value back.
- **No router reservation needed (step 2.3).** The helper checks in with the NAS every minute and tells it the PC's current address, signed with a secret only that PC's helper has (from its setup command). If the address changed, the NAS updates that PC's share paths and writes a line in the pull log. This only applies to PCs added with the setup command (or set up again with it).
- **The code works once, for 30 minutes,** and restarting the app cancels it. It is the only thing that lets the PC get the `nasbackup` password and `PULL_TOKEN` from the NAS, so don't post the command anywhere. After 10 wrong codes in a minute, the NAS refuses all codes for a minute.
- **The command downloads over plain HTTP on your network**, like the rest of the app, and the `nasbackup` password and `PULL_TOKEN` travel the same way. Only use it on your own network. If you reach the app through HTTPS (a reverse proxy, see Optional extras), open the PCs page that way: the command then uses HTTPS too.
- **To set up a PC that is already on the list again** (after moving a model folder, reinstalling Windows or an app, or to switch a PC you added by hand to the setup command), press **Set up again** on its card. That gives a command tied to that PC: it updates the PC's entry and keeps its name. A plain **Get a setup command** code only adds new PCs, so it can never change a PC that is already on the list.
- If a network is **Public**, it warns you: set it to **Private** (Windows Settings → Network) and run a new command.
- **Ubuntu** machines still use the steps in Part 7.

### 2.0b No command line: the PC helper download (Windows)

The same set-up as 2.0, as a .zip of double-click files. Use it when you'd rather not open PowerShell, or to carry the set-up to a PC on a USB stick.

1. In the NAS app, open **PCs → Add a PC** and press **Download PC helper (.zip)**. For a PC that is already on the list, press **Download PC helper** on its card instead (like **Set up again**, it keeps its name).
2. Copy the .zip to the PC and sign in there as the person who uses LM Studio, Ollama, ComfyUI or Magnitude.
3. Right-click the .zip → **Properties** → tick **Unblock** → **OK**. Then right-click → **Extract All…** and open the folder. (If you skip Unblock, Windows may say "Windows protected your PC": **More info** → **Run anyway**.)
4. Double-click **Set up this PC (automatic).cmd** and approve the administrator prompt. It does exactly what the setup command does (steps 3 and 4 of 2.0): shares, adds the PC on the PCs page, starts the first pull and installs the Send to PC helper.

The .zip holds:

| File | What it does |
|---|---|
| `READ ME FIRST.txt` | These steps, with the NAS app's address filled in |
| `Set up this PC (automatic).cmd` | Everything in one go, with a one-time setup code (30 minutes, used once; only there when `SMB_USERNAME`/`SMB_PASSWORD` are set) |
| `Share model folders (by hand).cmd` | Step 2.2: shares the folders and prints the paths for **Add a PC by hand** (asks for the `nasbackup` password the first time) |
| `Install Send to PC helper (by hand).cmd` | Part 8.2: asks for the PC name and `PULL_TOKEN` |
| `Undo - stop sharing model folders.cmd`, `Undo - remove Send to PC helper.cmd` | Part 6's undo steps |
| `scripts\` | The PowerShell scripts the .cmd files run |
| `Ubuntu\` | The Linux scripts from Part 7 (these still need a terminal) |

The setup code in the download isn't shown on the PCs page, so it doesn't replace a command you made there. Once it has expired, the by-hand files still work: download the helper again for a fresh code.

The rest of this part is the same setup by hand.

### 2.1 Find the ComfyUI models folder first (if the PC has ComfyUI)

- **Comfy Desktop:** the models live in a **hidden** folder, so a normal search won't find them. To see the path, open Comfy Desktop and go to **Settings → Folders**. It is usually:
  `C:\Users\<you>\AppData\Local\Comfy-Desktop\ComfyUI-Shared\models`
  The script checks this folder for you.
- **Portable or manual ComfyUI:** use the `models` folder inside the ComfyUI folder.

If ComfyUI wants to update when you open it, let it finish first.

### 2.2 Run the share script

1. Download `Share-Models-For-NAS.ps1` from the top folder of the repo. Open it on GitHub, click **Download raw file**, and save it to Downloads.
2. Open a **normal** PowerShell window (not "Run as administrator") and paste:

   ```powershell
   cd $env:USERPROFILE\Downloads
   Unblock-File .\Share-Models-For-NAS.ps1
   powershell -ExecutionPolicy Bypass -File .\Share-Models-For-NAS.ps1
   ```

   - `Unblock-File` and `Bypass` stop Windows from blocking a script downloaded from the internet.
   - The script finds your folders while running as you. Then it asks for administrator rights and carries on in a new window that stays open.
   - If ComfyUI isn't in the usual place, add `-ComfyUIModels "D:\path\to\ComfyUI\models"` to the end of the command.

3. **NAS address:** the script asks for your NAS's IP address (or add `-NasAddress <nas-ip>` to the command). The PC's firewall lets only that address in.
4. **Password for `nasbackup`:** on the first run the script asks for one. Type the same value as `SMB_PASSWORD` in the NAS `.env` file, and use that same value on every PC. The script can't check the password against the NAS, so a wrong one only shows up later, when a pull fails to sign in.
5. Read what it prints:
   - **Running as …, LM Studio models: …, Ollama models: …, Magnitude models: …** Check that these folders are right.
   - **This PC's LAN address: 192.168.1.x.** Reserve this address for the PC in the router (step 2.3).
   - **Sharing …: giving 'nasbackup' read access to every file.** This can take a few minutes for a big folder.
   - **Shared … -> \\192.168.1.x\ai-…-models.** There is one line for each folder it shared, then a table of paths for the NAS app.
   - If it warns that a network is **Public**, open **Windows Settings → Network**, set that network to **Private**, and run the script again.

**If you typed the wrong `nasbackup` password:** open PowerShell **as administrator** and run the command below. Then type the `SMB_PASSWORD` value twice.

```powershell
net user nasbackup *
```

Running the script again doesn't change the password of an account that already exists.

**To undo everything on a PC:** run the same command with `-Remove` added to the end. This removes the shares, the folder permissions and the firewall rule. The `nasbackup` account stays. To delete it as well, run `Remove-LocalUser nasbackup` in an admin PowerShell.

### 2.3 Fix the PC's address in the router

Not needed for a PC added with the setup command (2.0). The share paths use the PC's IP address. In the router, add a DHCP reservation for that PC so its address never changes. For example, `192.168.1.20`.

### 2.4 Add the PC in the NAS app

1. Open http://<nas-ip>:3104 → **PCs → Add a PC**.
2. Type the PC name, for example `GPU-PC`.
3. Paste each share path from the script's table into its box. Leave a box empty if the PC doesn't have that app.
4. Leave **Include in the daily pull** ticked and click **Add**. Then press the PC's **Pull now** button.
5. Watch the log on the same page. Each folder finishes with a line like `N copied, N already on the NAS, 0 failed`.

If the log says `skipped - can't open \\192.168.1.x\…`, or shows a sign-in or logon error:

- The PC is off or asleep, or its network is set to Public.
- Or `SMB_PASSWORD` doesn't match the `nasbackup` password on that PC. Use the `net user nasbackup *` fix above.

### 2.5 Set the daily time

On the **PCs** page, tick **Pull every day at**, set the time, for example `21:00`, and click **Save**. Pick a time when the PCs and the NAS are usually on.

### 2.6 The PC app

With the NAS pulling every day, the PC doesn't need its own scheduled backup. In the PC app, use **Remove schedule**, but keep **Back up now** for pushing whenever you want. Use the PC app for **Restore from NAS**, and to back up LM Studio runtimes, settings and installers. **Back up now** doesn't cover Magnitude models: the NAS pulls those.

---

## Part 3: Hugging Face (optional token)

Public models download without a token. Gated models, such as Meta Llama or Google Gemma, need both of these:

1. On the model's Hugging Face page, accept its licence. Use the same account the token belongs to.
2. Create a token at **huggingface.co → Settings → Access Tokens → Create new token**. Set the type to **Read**.

Put the token on the NAS:

```bash
cd ~/model-vault/nas
sudo nano .env                 # HF_TOKEN=hf_...
sudo docker compose -f compose.nas.yaml up -d
sleep 20; curl -s http://localhost:3104/healthz; echo
```

Keep the token only in `.env` and your password manager.

**Test download:**

1. On the **Downloads** page, paste a model, for example `Qwen/Qwen3-0.6B-GGUF`.
2. Click **List files**, tick one small file, and choose **LM Studio**.
3. Check that the download finishes and the model appears under **Library**.

---

## Part 4: Dashboard card (optional)

If you use a dashboard such as [Homepage](https://gethomepage.dev), add a card for the app. For Homepage, add this under a group in `services.yaml`, then restart Homepage:

```yaml
    - AI Models NAS Sync:
        icon: mdi-brain
        href: http://<nas-ip>:3104
        description: Model downloads, PC pulls and library
        siteMonitor: http://<nas-ip>:3104/healthz
```

`/healthz` answers `ok` without signing in, so any uptime monitor (Uptime Kuma and the like) can watch it too.

---

## Part 5: Updating later

When a new version is out on GitHub, run this on the NAS:

```bash
cd ~/model-vault
sudo cp -a nas/data "../model-vault-data-backup-$(date +%Y%m%d-%H%M%S)"
ls -1d ../model-vault-data-backup-* | sort | head -n -5 | xargs -r sudo rm -rf
git pull --ff-only
cd nas && sudo sh prepare-dirs.sh && sudo docker compose -f compose.nas.yaml up -d --build
sudo docker compose -f compose.nas.yaml restart gguf-worker      # it runs the app's own gguf_worker.py: reload it
sleep 30; sudo docker compose -f compose.nas.yaml ps; curl -s http://localhost:3104/healthz; echo
```

- **Backups:** the second and third lines save a copy of `nas/data` (queue, PC list, settings) and keep the 5 newest copies (`../model-vault-data-backup-<date>`); older copies are deleted. Nothing else is touched.
- **Logs:** `sudo docker compose -f compose.nas.yaml logs --tail=100`, run in `nas/`.
- **Stop the app:** `sudo docker compose -f compose.nas.yaml down`. Your models, `data/` and `.env` stay.
- Read `CHANGELOG.md` for what changed, and check `.env.example` for new settings.

If the share script changes, download it again on each PC and run it again. Your shares and the `nasbackup` password stay as they are.

---

## Part 6: When something changes on a PC

Pulls only ever **add** files to the NAS. An empty, moved or missing folder on a PC never removes anything from the NAS. At worst, that PC's pull reports a problem until you fix the steps below.

### 6.1 You moved a model folder (for example to another drive)

1. **Move it the app's own way,** so the app keeps finding its models:
   - **LM Studio:** change the models folder in LM Studio's own setting (on the **My Models** page). Then move the files there, or let LM Studio do it if it offers to.
   - **Ollama:**
     1. Quit Ollama from the tray.
     2. Move the `models` folder.
     3. Set a user environment variable `OLLAMA_MODELS` to the new path: Start → "Edit environment variables for your account".
     4. Start Ollama again.
   - **ComfyUI:** Comfy Desktop **Settings → Folders**. For portable ComfyUI, move the folder or point `extra_model_paths.yaml` at the new place.
2. **Share the folders again**, from a new PowerShell window so it sees the new `OLLAMA_MODELS`: press **Set up again** on the PC's card on the PCs page and run that command (nothing to type), or run the share script by hand (step 2.2).
   - It notices the new folder, removes the old share and its permissions, and shares the new folder **under the same name**.
   - The share path (`\\192.168.1.x\ai-…-models`) doesn't change, so **nothing needs changing in the NAS app**.
   - If ComfyUI isn't found automatically, it asks for the folder. By hand you can also add `-ComfyUIModels "<new path>"` to the share script's command.
3. In the PC app, point **Backup now** at the new folder with **Browse**.
4. In the NAS app, press **Pull now** for that PC. Moving files keeps their dates, so the log should say `0 copied, N already on the NAS`. If some are copied again, they go to the same place on the NAS, so you don't get a second copy.

### 6.2 You reinstalled LM Studio, Ollama or ComfyUI

1. Install the app. Check where it keeps models (see 6.1), because a new version may use a new default folder. Comfy Desktop, for example, uses `AppData\Local\Comfy-Desktop\ComfyUI-Shared\models`.
2. **Get the models back without downloading them again:** in the PC app, use **Restore from NAS**. Tick the models and restore them into the app's models folder.
3. **Share the folders again:** press **Set up again** on the PC's card and run that command (nothing to type), or run the share script by hand (step 2.2). If the folder is the same as before, it only confirms the shares. If it moved, see 6.1.
4. Press **Pull now** for that PC in the NAS app.

### 6.3 You reinstalled Windows

The NAS still has every model. Until the PC is set up again, its pull just reports `can't open …`. To keep the daily log clean in the meantime, untick **Include in the daily pull** for that PC.

1. **Network:** after joining your network, set it to **Private** (Windows Settings → Network).
2. **Address:** the router reservation is tied to the network card, so the PC normally gets the same `192.168.1.x` address back. Check it with `ipconfig`.
3. Install LM Studio, Ollama and ComfyUI. Get the PC app from the repo's latest release.
4. **Restore the models** with the PC app's **Restore from NAS**, into each app's models folder.
5. **Share the folders again.** The quick way is **Set up again** on the PC's card: run that command on the PC. It creates the `nasbackup` account with the right password, updates the share paths and installs the Send to PC helper, so skip step 6. Or run the share script by hand (step 2.2):
   - It creates the `nasbackup` account again. Give it the **same password as `SMB_PASSWORD`** in the NAS `.env`.
   - If you type a different one, fix it with `net user nasbackup *` in an admin PowerShell.
6. In the NAS app, compare the share paths the script printed with that PC's boxes:
   - **Same address:** nothing to change.
   - **New address:** paste the new paths, then click **Save**.
7. Tick **Include in the daily pull** again and press **Pull now**. Restored files keep their dates, so almost nothing is copied.

### 6.4 The PC got a new address

This happens with a new network card, a new router, or a lost reservation.

**PC added with the setup command (2.0):** nothing to do. Within a minute of the PC signing in, its helper tells the NAS, and the NAS updates the share paths (the pull log says `PC address changed from … to …`). Only if you use `SMB_ALLOWED_HOSTS` add the new address there too (step 3 below).

**PC added by hand:**

1. In the router, reserve the new address for the PC.
2. Run the share script once to see the new share paths. Then paste them into that PC's boxes on the PCs page and click **Save**.
3. If you use `SMB_ALLOWED_HOSTS` in `.env`, add the new address there too. Then restart the app with `sudo docker compose -f compose.nas.yaml up -d`.

### 6.5 You want to change the `nasbackup` password

1. On the NAS, change `SMB_PASSWORD` in `nas/.env`, then run `sudo docker compose -f compose.nas.yaml up -d` in the `nas` folder. Without this restart the app keeps using the old password. (PC mode: type the new one in **Settings → Other PCs' shared folders** and press **Save and restart the app**.)
2. On **every** Windows PC, set the same password. Either press **Set up again** on the PC's card and run the command on that PC, which sets it for you, or open an admin PowerShell there, run `net user nasbackup *` and type the same password.
3. On Ubuntu machines, run `sudo smbpasswd nasbackup` and type the same password.

### 6.6 You retire a PC

1. In the NAS app, click **Remove** on that PC. Its models stay on the NAS.
2. On the PC, run the share script with `-Remove` added to the end.

---

## Part 7: Ubuntu machines and dual boot

Ubuntu machines work the same way as Windows PCs. A read-only share lets the NAS pull from the machine, and a script lets you push from it whenever you want. The scripts are in the repo's `linux/` folder.

### 7.1 Share the model folders (once, and again after moving a folder)

1. Get the scripts. Either clone the repo (`git clone https://github.com/buyu151/model-vault.git`), or download `linux/share-models-for-nas.sh` and `linux/nas-pull-now.sh` from GitHub.
2. Run the share script **from your normal account with sudo**. Don't run it as root, because it needs to find *your* model folders.

   ```bash
   sudo bash share-models-for-nas.sh
   ```

   It finds these folders on its own:
   - **LM Studio:** `~/.lmstudio/models`, or the folder set in LM Studio's settings.
   - **Ollama:** the system service's folder `/usr/share/ollama/.ollama/models`, or `OLLAMA_MODELS`, or `~/.ollama/models`.
   - **ComfyUI:** `~/ComfyUI/models` and a few other usual places.
   - **Magnitude:** the folder chosen in its **Settings → Storage**, or `~/.magnitude/models`. Magnitude makes its files readable by you only, so this share reads them as your user (`force user`), still read-only and only after `nasbackup` signs in. Links that lead out of the shared folder aren't followed. Only the `hub` folder inside it (the downloads) is shared. If Magnitude hasn't downloaded a model yet there is no such folder: run the script again after the first download (on Windows, **Set up again**).

   To point it at a folder yourself, use `--comfy <path>`, `--lmstudio <path>`, `--ollama <path>` or `--magnitude <path>`.
   It asks for your NAS's IP address, or pass it with `--nas <nas-ip>`.
3. It installs Samba if needed and creates the system user `nasbackup`, which can't log in. It then asks for that user's Samba password. Type **the same password as `SMB_PASSWORD`** in the NAS `.env`, the same one your Windows PCs use.
4. It shares each folder **read-only**, to `nasbackup` only, and only to the NAS's address. The share names are the same as on Windows: `ai-lmstudio-models`, `ai-ollama-models`, `ai-comfyui-models` and `ai-magnitude-models`. If `ufw` is on, it opens port 445 for the NAS only.
5. It prints the share paths, for example `\\192.168.1.40\ai-lmstudio-models`. Reserve that address in the router (step 2.3), then add the machine on the NAS **PCs** page (step 2.4) and press **Pull now**.

**Run it again** after moving a model folder. It takes `nasbackup`'s access off the old folder and shares the new one under the same name. Nothing changes on the NAS.

**To undo:** run `sudo bash share-models-for-nas.sh --remove`. The `nasbackup` user stays. To delete it too, run `sudo smbpasswd -x nasbackup && sudo userdel nasbackup`.

**To change the password:** run `sudo smbpasswd nasbackup`.

### 7.2 Back up now (push on demand)

On Ubuntu there's no PC app. Instead, `nas-pull-now.sh` asks the NAS to pull this machine straight away and shows the progress.

1. Once, on the NAS, add a long random `PULL_TOKEN` to `nas/.env` and restart the app:

   ```bash
   cd ~/model-vault/nas
   openssl rand -hex 32          # copy the output
   sudo nano .env                # PULL_TOKEN=<that value>
   sudo docker compose -f compose.nas.yaml up -d
   sleep 20; curl -s http://localhost:3104/healthz; echo
   ```

2. On the Ubuntu machine, run:

   ```bash
   bash nas-pull-now.sh
   ```

   The first time, it asks for the NAS app's address, the PC name exactly as it appears on the NAS PCs page, and the `PULL_TOKEN`. It saves them in `~/.config/ai-models-nas-sync.conf`, readable only by you. After that, one command starts the pull and prints its log. The command exits with an error if something failed, so you can also run it from cron or a desktop shortcut.

To restore models to an Ubuntu machine, copy them back from the NAS share `Local_AI_models` (for example in the Files app: **Other Locations → smb://<nas-ip>/Local_AI_models**), into the app's models folder.

### 7.3 Dual boot (Windows and Ubuntu on the same machine)

**Recommendation: one entry on the NAS PCs page, not two.**

- Both scripts use **the same share names**. A machine with one network card gets **the same address** from its router reservation in both OSes, because the reservation follows the card's MAC address. So the share paths are identical, and the NAS pulls from whichever OS is running.
- Every PC writes into the **same NAS folders** (`LM_Studio/models/<publisher>/<model>`, `Ollama/models/blobs/sha256-…` and so on). A model that exists under both OSes is stored once, not twice. Ollama files are named after their own checksum, so they can never be duplicated. The Library's Duplicates check catches anything that does end up under another path.
- Run each OS's share script once: `Share-Models-For-NAS.ps1` under Windows and `share-models-for-nas.sh` under Ubuntu. Use the same `nasbackup` password in both.

To make this work:

- **Same address in both OSes.** Check with `ipconfig` on Windows and `hostname -I` on Ubuntu.
  - Ubuntu may use a random Wi-Fi MAC address. Turn that off for your network: Settings → Wi-Fi → your network → Identity → MAC address set to **Permanent**. A wired connection avoids the problem.
  - If the two OSes still get different addresses, make two entries instead, for example `GPU-PC-WIN` and `GPU-PC-UBUNTU`. Because the NAS folders are shared, you still won't get two copies.
- **Models on a shared NTFS partition.** LM Studio and ComfyUI can use the same folder on an NTFS partition from both OSes, which saves disk space on the machine itself.
  - In Ubuntu, mount the partition permanently in `/etc/fstab` with read access for others, for example `uid=1000,gid=1000,umask=022`. NTFS has no Linux ACLs, so the script relies on these mount permissions and tells you if `nasbackup` can't read the folder.
  - Point the app at the folder in both OSes, then run each share script.
- **Ollama** is simplest with its own folder in each OS. On Linux, its service runs as the `ollama` user, which often can't write to an NTFS partition. Separate folders cost no NAS space, because identical blobs are stored once.
- **The daily pull** reaches whichever OS is running at that time. If one OS is rarely running then, use **Back up now** (Windows) or `nas-pull-now.sh` (Ubuntu) after adding models there.

---

## Part 8: Send models from the NAS to a PC

You can copy any model stored on the NAS back into a PC's LM Studio, Ollama or ComfyUI folder from the NAS app. The NAS still never writes to a PC, and the shares stay read-only. Instead, a small helper on the PC checks the NAS every minute and copies the models you sent.

### 8.1 Once on the NAS: PULL_TOKEN

The helper signs in with `PULL_TOKEN` from the NAS `.env`. If you already set it for `nas-pull-now.sh` (step 7.2), skip this.

```bash
cd ~/model-vault/nas
openssl rand -hex 32          # copy the output
sudo nano .env                # PULL_TOKEN=<that value>
sudo docker compose -f compose.nas.yaml up -d
sleep 20; curl -s http://localhost:3104/healthz; echo
```

### 8.2 Once on each Windows PC

1. Download `Get-Models-From-NAS.ps1` from the top folder of the repo on GitHub (**Download raw file**).
2. Open a **normal** PowerShell (not as administrator) and run:

   ```powershell
   cd $env:USERPROFILE\Downloads
   Unblock-File .\Get-Models-From-NAS.ps1
   powershell -ExecutionPolicy Bypass -File .\Get-Models-From-NAS.ps1 -Install
   ```

3. It asks for the NAS app's address (for example `http://192.168.1.50:3104`), the PC name, exactly as on the NAS PCs page, and the `PULL_TOKEN`. It saves them in `%APPDATA%\ai-models-nas-sync\fetch.json`, readable only by you, and adds a scheduled task, **AI Models NAS Sync - fetch from NAS**. The task runs hidden whenever you're signed in: no window appears (if an empty terminal window stays open, an older version is installed: run `-Install` again).
4. It prints the LM Studio, Ollama and ComfyUI folders it will fill. To change one, set `lms`, `ollama` or `comfy` in `fetch.json`.

The log is in `%APPDATA%\ai-models-nas-sync\fetch.log`. To check straight away in a window, run `.\Get-Models-From-NAS.ps1 -Once`. To remove it, run `-Uninstall`.

### 8.3 Once on each Ubuntu machine

```bash
bash nas-fetch.sh --install
```

It uses the same `~/.config/ai-models-nas-sync.conf` as `nas-pull-now.sh`, so if you set that up already it asks nothing. It adds a systemd user timer that checks every minute. To change a folder, add `LMS_DIR=`, `OLLAMA_DIR=` or `COMFY_DIR=` to the conf file.

- To read the log, run `journalctl --user -u ai-models-nas-fetch -n 50`.
- For a server nobody signs in to, run `sudo loginctl enable-linger $USER` so the timer runs anyway.
- If Ollama runs as the system service, its folder belongs to the `ollama` user. Run `sudo usermod -aG ollama $USER && sudo chmod -R g+w /usr/share/ollama/.ollama/models` once, then sign out and in.

### 8.4 Sending

1. In the NAS app, go to **PCs → Send models to this PC**. The page says whether that PC's helper has checked in.
2. Tick the models (the filter takes wildcards such as `*Q4_K_M*`) and press **Send**. The **Fit on <PC>** column says how well each model runs on that PC, from the PC's entry on the **Servers** page (9.8; same name, case doesn't matter): green **best fit · GPU** runs fully in its GPU memory, yellow **+RAM** needs system RAM too (slower), grey **Colibri** only streams from SSD, orange **too big** doesn't fit (the page asks before sending one). A folder with several quants names the biggest quant that runs best, but Send copies the whole folder. The list next to the filter shows all models, best fit only, or everything that runs (GPU or +RAM); click **Fit on** to sort. Each section heading counts its best fits. If the PC has no entry, or no GPU and RAM, on Servers, the page says so and shows no labels.
3. Within a minute the PC starts copying. The page shows progress, with **Cancel** (deletes the partial file on the PC) and **Retry**.

Files already on the PC with the same size are skipped, and an interrupted copy resumes where it stopped. If the NAS is off, the helper simply waits. Ollama models arrive data first and manifest last, so Ollama never sees half a model. LM Studio and ComfyUI may need a refresh to show new files. Magnitude models go to the PC's LM Studio folder, which Magnitude reads too (its **Settings → Storage → Model locations**); nothing is written into Magnitude's own storage. Their folder has the revision in its name (`<model>-rev-<commit>`), so they never replace a model LM Studio downloaded itself. A pull doesn't copy them back into the archive's LM Studio folder while the archive still has them under Magnitude.

## Part 9: Using the app day to day

Every page has a **sidebar** on the left with all the pages (on a phone it slides out from the ☰ button) and a **top bar** with a search box, a pill that says what is running now (a download, a safety scan, a pause, or the archive not being connected) and **Pause everything**. The app opens on **Home**: tiles for the size of the archive, what is still to download, safety findings waiting for you and free space, then the next downloads, the last finished ones, each PC's last pull, the models per app and the second copy (Mirror). The top bar's search finds models already in the Library as you type (pick one to open it on its Library tab); **Enter**, or the last row, searches Hugging Face on Downloads.

### 9.1 Downloads: get a model from Hugging Face

1. **Find it.** Type in the search box (at least 3 letters) and pick a result, or paste a repo name or link such as `unsloth/Qwen3-30B-A3B-GGUF`. Gated models show a lock: accept the licence on Hugging Face first (Part 3).
2. **List files.** Click a column header to sort by name, size or checksum, and click again to reverse.
3. **Filter.** Type part of a name, or use wildcards: `*` for any characters, `?` for one character. For example, `*-Q4_K_M.gguf` matches every Q4_K_M file, and `*-Q4_K_M.gguf, mmproj*f16*` matches either. **Tick shown** ticks only the files you can see.
   The list opens with the **recommended files already ticked**, and a line above the list says why:
   - **LM Studio** (a GGUF repo): for each server on the Servers page, the biggest size that runs on its GPUs (or with GPU + RAM if nothing fits the GPUs); a bigger server shares a size already ticked for a smaller one when it runs there at the same level and is nearly as big (85%) as its own best. Plus one vision projector (`mmproj`, BF16 first), the README and the imatrix file. Draft/MTP heads (`dflash`, `mtp`...) are never ticked. Choose a server under **Fits on** to tick only its size. When no server has specs, a middle size such as `UD-Q4_K_XL` or `Q4_K_M`; when servers have specs but nothing runs on them, nothing.
   - **Hugging Face copy** (the archival copy): everything needed to rebuild the model: weights, configs, tokenizer, chat template, licence, README. Left out: the same weights again in another format (`pytorch_model*.bin`, `original/*.pth`, `*.fp16.safetensors` and `tf_model.h5`/`flax_model.msgpack`/`rust_model.ot` next to the full safetensors), re-packs for other runtimes in their own folders (ONNX, MLX, OpenVINO, ExecuTorch, INT4, GGUF...), training state and draft/MTP heads (only when other weights remain: an ONNX-only repo keeps its ONNX files); hover the line for the list. For a GGUF repo: the full-precision master (BF16, else F16, F32, else the biggest size) plus the sizes your servers run, the projector and every small file.
   - **ComfyUI** and **Colibri test** tick nothing.
   Only rows you can see are ticked (the filter and **Fits on** hide rows; the projector, README and configs only together with a model file), and a file already in that folder on the NAS is left unticked, so a file that changed on Hugging Face is never downloaded over your copy unless you tick it. The line says how many of each. The ticks follow **Save to**, **Fits on** and the filter until you change one by hand; **Tick recommended** puts them back; once you have ticked files yourself it only adds the recommended ones and never unticks yours, and if nothing would be ticked it keeps your ticks and says why. If you change **Save to** after ticks of your own, files the recommendation ticked are unticked unless the new choice recommends them too and they aren't already in its folder, and the line warns about your own ticks that are already there (also after a reload). While the archive isn't connected nothing is pre-ticked. Change any tick before queueing.
4. **Choose where it goes:**
   - **LM Studio** puts it in `LM_Studio/models/<owner>/<model>/`.
   - **ComfyUI** puts it in a ComfyUI folder. For Comfy-Org style repos (`split_files/diffusion_models/…`, `text_encoders/`, `vae/`), choose **Auto** and each file goes to its own folder. Each row shows where it will land.
   - **Plain Hugging Face copy** puts it in `HuggingFace/<owner>/<model>/`.
   - **Colibri test** puts it in `Colibri_test/<owner>/<model>/`, apart from the original-weight archive. Use it for GGUF quants you want to try with [Colibri](https://justvugg.github.io/colibri/) (see 9.7).
5. **Queue it.** **Add to queue** queues the ticked files and keeps you on the same list, so you can change the filter or folder and add more. **Download to NAS** queues them and opens the queue.

### 9.2 The download queue

- Each file shows its speed and time left, and the top shows the total for everything queued. While the next file is starting, the total keeps the estimate from the last measured speed instead of disappearing.
- Files download in the order they were queued, model by model. The list shows them in that order: the one downloading, then everything still queued (all of it, however long the queue is), then failed and stopped files. The queue scrolls in its own box, so the page stays short. When more than one model is queued, a button for each model (with its files and size left, in download order) shows only that model's files; **All** shows them all again.
- Finished files move to the **Finished** tab (next to **Queue**; both show how many files they hold). It has a button per model, most recently finished first, with its files and size, marked **complete** when nothing of that model is left in the queue (otherwise it says how many files are still queued). Picking a model shows only its files, with the time each one finished. **Clear finished** then clears only that model's finished files from the list; with **All** picked it clears every finished and stopped file, as before. Files on the NAS are never deleted.
- On a file list (after **List files**), the bar with **Selected**, **Add to queue** and **Download to NAS** stays at the bottom of the window, so you don't have to scroll to the end of a long list.
- **At once** (1 to 4) sets how many files download at the same time. Use more than 1 when a single download doesn't fill your connection.
- **Stop** pauses a download and keeps the partial file, so **Retry** carries on from there. **Cancel** asks first, then deletes the partial file (unless another entry of the same file still needs it) and removes it from the queue. Finished files are never deleted. Files that fail move to the **Failed** tab (beside **Queue** and **Finished**, with a count), with **Retry**, **Retry all** (all, or the model picked) and **Cancel**. A file that changed on Hugging Face after it was queued (size or checksum no longer matching) is looked up again and fetched at its current version; the log and the Finished tab say so, because files of that model fetched earlier may be the older version (list the model again to check). Neither **Download again** nor **Retry** ever puts a newer version over a copy that reached the archive after the file was queued, and **Retry** leaves such a file alone: they say the copy was kept (queue the file again from the model's file list to replace it). A copy that was already there when you queued the file is replaced, as you asked. **Resume all** leaves such stopped files stopped and says how many. **Retry**, **Retry all** and **Resume all** leave failed and stopped files as they are while the archive drive isn't connected.
- **Pause all** stops every download at once and starts nothing new, even after the NAS restarts. Partial files are kept. **Resume all** carries on from where each file stopped, and also restarts files you stopped one by one. Use it to free the NAS disks for a big copy, or to check whether the app is what slows the NAS down. To free the disks completely, use **Pause everything** instead (below).
- **Pause everything** (in the top bar of every page) holds all the app's work: downloads, pulls from PCs, checksum checks, repo and release fetches, installer checks, the duplicate check and Send to PC. Running work stops at its next safe point and keeps its partial files. Pick how long next to the button: until you resume, 1, 3 or 8 hours, or until 08:00. A yellow **Paused** strip shows on every page while it lasts, and the pause is kept across restarts and updates. **Resume everything** carries on where each job stopped; scheduled runs that came due during the pause start then. The health check still says ok while paused.
- Downloads carry on with the browser closed. If the NAS switches off overnight, they resume when it starts again.
- A file that is already on the NAS, anywhere, is copied with a reflink instead of downloaded again.

### 9.3 Library

- **Everything on the NAS**: the totals are at the top, and each store has its own tab (**LM Studio**, **Ollama**, **ComfyUI**, **Magnitude**, **Hugging Face copies**), with **Missing files**, **Checksums** and **Duplicates** as tabs too. The number on a tab is how many models it lists. Click a column header to sort.
- **Missing files: Check every model.** This lists models that have no model file at all (for example, only the vision projector, or only a draft or MTP head: "no main weights"), or that lack a split GGUF part, a vision projector (`mmproj`), a safetensors shard, a config or tokenizer file, or a ComfyUI text encoder or VAE. It also lists Ollama models with missing blobs. **Queue missing files** downloads what's missing next to the model. Sources marked **guess: check it** came from a Hugging Face search, so check them before queueing. **Queue all** leaves the guesses out. Files already in the download queue (from any page) show as queued, with their progress, and are never offered again.
- **Delete** (last column of each store tab) deletes that model's files from the NAS for good: the model folder for LM Studio, Magnitude, Hugging Face copies and Colibri test, the file for ComfyUI, and for Ollama the model's manifest and the blobs no other Ollama model uses (shared blobs stay). It first says how many files and how much space, and shows a short code; type the code to delete it, so a stray click can't. It waits while a pull from the PCs, a checksum check or a duplicates check is running, or while files for that folder are still in the download queue, including failed or stopped ones (cancel those first). For Ollama it also refuses if any Ollama manifest can't be read, since it then can't tell which blobs other models use. LM Studio, Ollama, ComfyUI and Magnitude models come from the PCs, so if a PC still has the model, its next pull copies it back: the question names the PCs that still had it at their last pull (see **From PC** below), so delete it there too. This can't be undone.
- **Magnitude** models are kept as plain files in `Magnitude/models/<owner>/<model>`, not in the cache layout Magnitude uses on the PC (where every file shows twice: once under `blobs`, once under `snapshots`). Only finished downloads are copied. Each folder holds one revision of the model. The first one kept has the plain name; any other revision, from the same PC or another, goes to `<model>-rev-<start of its commit>`. So files of two revisions are never mixed, and a file already kept is never replaced. A small hidden file, `.magnitude.json`, records the full commit. Models Magnitude only borrows from LM Studio or Ollama are backed up from those apps' folders. Models it borrows from the Hugging Face cache aren't backed up.
- **From PC** (column on the LM Studio, Ollama, ComfyUI and Magnitude tabs) shows which PC each model was copied from. Every pull walks each PC's model folders, copied or not, so the app also knows which PCs still have each model: a name struck through was no longer on that PC at its last pull, and `?` means not known yet. Hover for dates. Models copied before this column existed are filled in once from the pull log (`nas/data/pull.log`) and from the old PowerShell PC app's logs in the archive's `logs` folder (pushed files are matched by file name and size). Anything else shows *not known yet* until the next pull. The pull log also gets one line per PC and store listing the models that pull copied. The records are kept in `nas/data/origins.db`.
- **Download CSV** (top of the Library, and on the Repos and Installers pages) saves one spreadsheet of everything backed up, for keeping a record outside the app. It has one row per model (every Library tab), per GitHub repo and per kept installer version, with these columns: Type, Name, Source (the Hugging Face repo a download came from, `Copied from` and the PC names, the GitHub address or the installer's download link), On PCs (last pull) (the PCs that still had it at their last pull), Revision / version, Folder on the NAS, Size (bytes and GB), Files, Last changed (newest file), Checksum, Safety and Notes (PC app status; branches, tags and releases for repos). It opens in Excel, Google Sheets or LibreOffice. It uses the lists the Library already has (at most 10 minutes old) and the app's own records, so it doesn't read the disks again.
- **Duplicates: Check for duplicates**, then **Store once**. This finds identical model files under different paths and makes them share the same disk space (Btrfs reflinks). Nothing is deleted. The number on the tab counts only files that take extra space; files already shared are listed under **Already shared**, with nothing to do. LM Studio runtime DLLs under `machines/<PC>/` are not model files and are never listed, so don't delete those by hand: each PC's restore needs them. The last results of Duplicates, Missing files, Checksums and Safety, and their logs, are kept in `nas/data` and survive restarts and updates.
- **Checksums: are the files still intact?** Each store tab has a **Checksum** column (**Verified**, **N failed** or **Not checked**). The **Checksums** tab reads every model file again from disk and compares it with its reference:
  - Hugging Face downloads: Hugging Face's SHA-256. Every download is already checked against it when it finishes; older downloads get it from the queue history or the folder's `HF_FILES.json`.
  - Ollama blobs: the SHA-256 in the blob's own name.
  - Files copied from PCs: the checksum from their first check on the NAS.

  Results: **Damaged** means the bytes changed while the file's size and date didn't, so nothing wrote to it (a disk or copy error). **Not matching** means it isn't the Hugging Face file. **Unreadable** means the disk returned an error (Btrfs does this when its own block checksums fail). A file that was legitimately copied again (new date) just gets a new reference. For a Hugging Face file, **Download again** renames the bad copy to `<name>.damaged-<date>` (kept, so delete it by hand once the new copy shows Verified) and queues a fresh download. For a PC copy, press **Pull now** on PCs, or restore it from the PC.
  - **Check what's due** reads only files never checked or checked more than the set number of days ago. **Check everything** reads them all, which takes hours for terabytes. **Stop** is safe: the next run carries on with the files checked longest ago.
  - By default the NAS re-checks each file every 30 days, starting each day at 10:00 (change it at the bottom of the tab). Nothing is ever deleted or changed by a check.

- **Safety: malware and booby-trapped models.** Each store tab has a **Safety** column (**Clean**, **Review (N)**, **Quarantined (N)**, **Approved** or **Not scanned**), and the **Safety** tab lists every flagged file with the reason. Nothing is ever loaded or run:
  - Old PyTorch **pickle** files (`.pt`, `.pth`, `.bin`, `.ckpt`, `.pkl`) can run any code the moment a program loads them. The scan reads their code without running it and lists every Python function they would call. Anything from Python's own library that weights don't need (`os.system`, `eval`, `subprocess`, `cProfile.run`, ...) is **dangerous**; anything outside the usual PyTorch/NumPy set is listed for **review** (often harmless, such as a training library's class).
  - **GGUF chat templates** (also in Ollama blobs) run on every chat. Templates that reach Python internals (`__globals__`, `__subclasses__`, ...) are **dangerous**: that has been used to run code through llama.cpp-based apps. Templates, metadata, `tokenizer_config.json`, `chat_template.jinja` and Ollama template/system blobs are also checked for **hidden instructions**: "ignore previous instructions", "don't tell the user", asking to send passwords or keys, web addresses and shell commands in templates, long base64 blocks and invisible characters.
  - **Safetensors** can't run code, but extra bytes after the tensors or a broken header are listed. **Python code** shipped with a model (`trust_remote_code`) is listed when it runs commands, loads pickles or reaches the network. PyTorch's `model.eval()` (no arguments: it only switches the model to inference mode) is not counted; `eval(...)` that runs text as code is.
  - **ClamAV** (its own container, started with the app) checks installers, archives, scripts, PC runtime backups and GitHub release files for ordinary malware. Big weight files skip it: the model checks cover those.
  - Files that no longer match Hugging Face's checksum, and files Hugging Face's own scan marks unsafe or suspicious, are listed too.

  - **VirusTotal second opinion**: with a free VirusTotal API key (Library > Safety > *VirusTotal second opinion*, or `VIRUSTOTAL_API_KEY` in `nas/.env`), the app looks up each quarantined file's SHA-256 on VirusTotal within a few minutes. Only the hash is sent: files are never uploaded. The row then shows how many of VirusTotal's ~70 engines flag the same file (green 0, amber 1 or 2, red 3 or more), whether it is signed and by whom, and when it was checked. **VirusTotal has never seen this file** means nobody has uploaded it there, so there is no second opinion. The free key allows 4 lookups a minute and 500 a day, so lookups are spaced 16 seconds apart; each file is looked up again after a week, or straight away with **Check again**. Without a key the row still shows the SHA-256 with an *open on VirusTotal* link to check by hand.
  - **Safely dispose** deletes one flagged file for good after you type the code it shows: straight away (not into the recycle bin) and without opening it, with its `.sha256` file if it has one. Its SHA-256 is remembered, so the installers and Repos checks never download that exact file again (an installer version disposed of this way stays off the Installers page). If the file came from a PC, delete it there too, or the next pull copies it back.

  **Quarantined** files can't be sent to a PC (Send to PC hides the tick box, and a send already requested stops at that file: a file already being copied at that moment finishes, the next one is refused). Check where the file came from, then press **Approve** if it is fine (it is flagged again if the file or its findings change), or **Safely dispose** of just that file, or **Delete model** (both ask for the code). **Review** files can still be sent. The scan never deletes or moves anything. It runs once by itself after the update (as soon as nothing else is busy, at the latest at the daily time), then on each new download and PC copy, daily at 11:00 for new or changed files, and every file again every 30 days. Model files are only read at the start, so it is quick, and it runs at low disk priority; ClamAV reads its files in full, straight from its own read-only mount of the archive (no temporary copy of each file). ClamAV needs about 1.5 GB of RAM (it is capped at 3 GB, the peak when it loads new signatures once a day), and keeps its signatures in `nas/clamav-db`; without it (`CLAMAV_ADDRESS` removed from `compose.nas.yaml`) the model checks still run.

### 9.4 PCs

- **Add a PC** gives a one-line setup command for a new Windows PC (2.0). **Add a PC by hand** is underneath, for Ubuntu or shares you made yourself.
- **Pull now** pulls one PC, and **Pull now from all PCs** pulls them all. The daily time is at the top of the page.
- **Send models to this PC** copies models from the NAS to that PC (Part 8).
- **Copy log** and **Download log** give the PC list, recent downloads and the pull log, without passwords or tokens, ready to paste into an AI chat when something goes wrong.

### 9.5 Installers: every version of your AI apps (or the newest few)

The **Installers** page keeps the app installers on the NAS, for Windows and Ubuntu, and keeps every version unless you set a limit (see **Keep newest** below). That lets you set up a reinstalled PC without the internet, or roll back when a new version breaks something. Each app has its own tab (LM Studio, Ollama, ComfyUI, Bionic, Cline, OpenCode, Magnitude, Claude, Claude Code, ChatGPT, Hermes, Colibri, Git, NVIDIA driver, nvdriver (experimental), Kimi, NAS Sync PC app, Other), showing its Windows, Linux and other versions. The settings and the log stay at the top.

| App | Windows | Ubuntu |
|---|---|---|
| LM Studio | Installer `.exe` | AppImage |
| Ollama | `OllamaSetup.exe` | `ollama-linux-amd64.tar.zst`. To update an existing install: `sudo tar x -C /usr -f <file>`, then `sudo systemctl restart ollama`. On a clean machine, see below |
| ComfyUI | Comfy Desktop installer, plus the portable (NVIDIA) `.7z` | The release source `.tar.gz` (Linux runs ComfyUI from source) |
| LM Studio Bionic | Installer `.exe` | The Linux build, if lmstudio.ai offers one |
| Cline | VS Code extension `.vsix` (any OS), and the Cline Desktop installer `.exe` | Cline Desktop `.deb`. The Cline CLI is kept as its npm package `.tgz` |
| OpenCode | Terminal app `.zip`, and the OpenCode Desktop installer `.exe` | Terminal app `.tar.gz`, and OpenCode Desktop AppImage and `.deb` |
| Magnitude | Desktop app installer `.exe`, plus its inference engine `.tar.gz` and `magnitude-release.json` | Desktop app `.deb`, plus the same two files for Linux |
| Claude | Claude desktop app `.msix` (it includes Claude Code) | |
| Claude Code | Terminal app `claude.exe` | Terminal app `claude` |
| ChatGPT | ChatGPT desktop app `.msix`, plus `ChatGPT-License.xml` for offline installs | |
| Hermes (Nous Research) | Hermes Desktop `.msixbundle`, plus the `Hermes-Setup.exe` bootstrap installer | The Hermes Agent release source `.tar.gz` (any OS) |
| NVIDIA driver | GeForce Game Ready driver `.exe` (Windows 10/11 64-bit, DCH) | `NVIDIA-Linux-x86_64-<version>.run` (latest branch) |
| nvdriver (experimental) | Source of each `nvdriver/nvdriver-windows` release | Source of each `nvdriver/nvdriver` release (Rust kernel driver) |
| Git (with Git LFS) | Git for Windows installer `.exe` and portable Git `.7z.exe` (both include Git LFS), plus the Git LFS installer | Git source `.tar.xz` from kernel.org, and the Git LFS `linux-amd64` `.tar.gz` |
| AI Models NAS Sync (PC app) | This project's own PC app `.zip` files, as the PC app saved them | |

- The NAS checks once a day by itself. To turn that off, or to turn off one app, use the boxes at the top and press **Save**. **Check for new versions** checks now.
- Each version has a **Download** button. The same files are on the share at `\\<nas-ip>\Local_AI_models\installers\<App>\<OS>\<version>\`, each with a `.sha256` file.
- **Installers already in the folder**: the PC app saves installers straight into `installers` (from your Downloads folder). The NAS lists those too, under their app, with "(installers folder)" after the name. They stay where they are and nothing is copied. The version comes from the file name, or from the installer's own version info, or else the file's date. Kimi, this project's PC app zips (`AI-Models-NAS-Sync*.zip`) and any other installers it finds are listed under **Kimi**, **AI Models NAS Sync (PC app)** and **Other installers**, without an online check. From v5.7, files that v5.6 listed under Other installers but now have an app of their own (Hermes, the PC app) move to that app's list. Only the list changes: the files stay where they are.
- Before v5.6 the NAS app used a separate `Installers` folder (capital I). Windows can't tell the two apart, so v5.6 moves its contents into `installers` when it starts. Nothing is deleted: if a name is already taken, that item stays in `Installers` and the log says so.
- **Installing the others**:
  - Cline in VS Code: open Extensions, click the `...` menu, choose **Install from VSIX...** and pick the `.vsix`.
  - Cline Desktop on Ubuntu: `sudo apt install ./Cline_<version>_amd64.deb`.
  - Cline CLI: `npm install -g ./cline-<version>.tgz`. It needs Node.js, and the internet for its dependencies.
  - OpenCode terminal app: on Windows, unzip it and put `opencode.exe` in a folder on your PATH. On Ubuntu, run `tar xzf opencode-linux-x64.tar.gz` and move `opencode` to `~/.local/bin`.
  - Magnitude: run the `.exe`, or on Ubuntu `sudo apt install ./magnitude-desktop_*_amd64.deb`. On its first start it downloads its inference engine from GitHub. The engine is kept too, for a PC with no internet: make a folder, for example `mag`, with the folders `@magnitudedev/cli@<version>` inside it, and copy the `.tar.gz` and `magnitude-release.json` of the same version into the innermost one. In `mag` itself (the folder that contains `@magnitudedev`), run `python -m http.server 8099 --bind 127.0.0.1` (Windows doesn't come with Python: install the one kept on the Installers page first). Quit Magnitude completely, its background service too, set the environment variable `MAGNITUDE_RELEASE_BASE_URL` to `http://127.0.0.1:8099`, and start it again. Remove the variable afterwards. (Worked out from Magnitude's source, not tried on a PC yet.) Magnitude often releases several times a week, so its **Keep newest** box is worth setting.
  - Claude desktop app: double-click the `.msix`, or run `Add-AppxPackage .\Claude*.msix` in PowerShell.
  - Claude Code: on Windows, put `claude.exe` in `%USERPROFILE%\.local\bin` (add it to your PATH). On Ubuntu, run `chmod +x claude` and move it to `~/.local/bin`. The NAS checks each file against Anthropic's signed release manifest.
  - ChatGPT: double-click the `.msix`. For an offline install for every user, run this as admin: `DISM /Online /Add-ProvisionedAppxPackage /PackagePath:ChatGPT-x64.msix /LicensePath:ChatGPT-License.xml`.
  - Hermes Desktop: double-click the `.msixbundle`, or run `Add-AppxPackage .\HermesBundled-*.msixbundle` in PowerShell (Windows 10/11). `Hermes-Setup.exe` is Nous Research's bootstrap installer: it downloads and builds the app, so it needs the internet. The Hermes Agent source can be installed by following its `README.md`; the official online install is `curl -fsSL https://hermesagent.com/install.sh | bash` on Ubuntu, or `iex (irm https://hermesagent.com/install.ps1)` in PowerShell.
  - OpenCode Desktop on Ubuntu: `sudo apt install ./opencode-desktop-linux-amd64.deb`, or run the AppImage after `chmod +x`.
  - NVIDIA driver, to roll back on Windows: run the older `.exe`, choose **Custom**, and tick **Perform a clean installation**. On Ubuntu, the `apt` packages (`nvidia-driver-<branch>`) are the usual way; the `.run` file is for a fixed version: stop the desktop (`sudo systemctl isolate multi-user.target`), then `sudo sh NVIDIA-Linux-x86_64-<version>.run`. Each driver is about 600 to 900 MB, and every version is kept unless you set **Keep newest** for it.
  - nvdriver is **experimental**. It is an open-source replacement for NVIDIA's own kernel driver, and it works with NVIDIA's CUDA libraries. The NAS keeps each release's source as an archive and **nothing installs it**: not this app, the PC app or any script. Read its README first, and try it only on a machine you can recover, with the NVIDIA driver kept here at hand.
- **Git, for using the Repos page offline**: the **Git** tab keeps the 4 newest releases of Git for Windows, the Git source and Git LFS (on its first check it fetches all 4, not only the latest), and every newer one after that. Older versions are never deleted.
  - Windows: run `Git-<version>-64-bit.exe`, or for no install, run `PortableGit-<version>-64-bit.7z.exe`, which unpacks to a folder; then use `git-bash.exe` or `cmd\git.exe` from there. Both include Git LFS.
  - Ubuntu: Git is usually installed already (`git --version`); online, `sudo apt install git git-lfs`. Fully offline, build it from the kept source: `tar xf git-<version>.tar.xz && cd git-<version> && make prefix=/usr/local all && sudo make prefix=/usr/local install`. That needs `build-essential`, `libcurl4-gnutls-dev`, `libexpat1-dev`, `gettext`, `zlib1g-dev` and `libssl-dev` already on the machine. Git LFS: `tar xzf git-lfs-linux-amd64-v<version>.tar.gz`, then `sudo ./git-lfs-<version>/install.sh`.
  - Every file is checked against the publisher's SHA-256 (GitHub's for Git for Windows and Git LFS, kernel.org's list for the source).
- **Ollama on a clean Ubuntu machine** (offline): the archive has the program but not the service. Run:

  ```bash
  sudo tar x -C /usr -f ollama-linux-amd64.tar.zst
  sudo useradd -r -s /bin/false -U -m -d /usr/share/ollama ollama
  sudo usermod -a -G ollama $(whoami)
  for g in render video; do getent group $g >/dev/null && sudo usermod -a -G $g ollama; done   # GPU access (AMD)
  printf '[Unit]\nDescription=Ollama Service\nAfter=network-online.target\n\n[Service]\nExecStart=/usr/bin/ollama serve\nUser=ollama\nGroup=ollama\nRestart=always\nRestartSec=3\n\n[Install]\nWantedBy=multi-user.target\n' | sudo tee /etc/systemd/system/ollama.service
  sudo systemctl daemon-reload && sudo systemctl enable --now ollama
  ```
- **Space used**: the line under the intro says how much space all installers use on the NAS (and how many versions and files). Each tab shows its number of versions and its size, and each installer shows its size next to its name.
- **Keep for all installers**: the box at the top of the page sets how many versions every installer keeps: **every version** (the default) or **newest 1** to **newest 20**. Press **Preview**: it lists each installer that would lose versions, which versions, how many files and how much space it frees, and the total. If anything would be deleted, type the 5-letter code it shows and press **Delete ... and save** (the code lasts 5 minutes; if a check keeps a new version in between, press **Preview** again). A number that deletes nothing saves straight away. Installers with their own **Keep** setting (below) keep it, unless you tick **also installers with their own setting**.
- **Keep newest**: each installer has a **Keep** box, set to **as for all (...)** by default, so it follows the box at the top. Choose **every version** or a number to give that installer its own setting, which wins over the one for all. Choose **newest 1** to **newest 20** to keep only that many versions of that installer (for example 2 for the NVIDIA driver, every version for LM Studio). If that deletes anything, the page first says which versions, how many files and how much space it frees, and only deletes after you press OK. From then on, each time a check keeps a new version, the oldest one past the limit is deleted by itself, and the log says so. Installers the PC app saved straight into `installers` count as versions too, so an older one past the limit is deleted from that folder. For Git and Git LFS, a limit under 4 also means a check only fetches that many releases. Set it back to **every version** (or **as for all** while that is every version) to stop deleting; versions already deleted aren't brought back (Git's are fetched again if they are still among its 4 newest).
- **Space**: the NAS always leaves at least 50 GB free on the models volume for model downloads. An installer that would go below that is refused and the log says so. To change it, set `INSTALLERS_MIN_FREE_GB` in `.env`. Without a **Keep newest** limit, old versions are never deleted by the app. If you delete the newest version, the next check downloads it again; deleted versions drop off the page when the next new version is kept.
- **Checking a file**: the NAS checks a file against the publisher's checksum only when GitHub lists a SHA-256 for it (the Ollama files and the Comfy Desktop and portable downloads usually have one), and refuses a mismatch. The ComfyUI Linux source tarball, LM Studio, and any download from a fallback link have no publisher checksum: for those the `.sha256` file only records the bytes the NAS received, so you can tell later if the file changed, not that it is the publisher's file. A version folder only appears on the share once all its files are complete.
- **To roll back**, uninstall the app (your models and settings stay), then run the older installer from its version folder. Turn off the app's auto-update afterwards if you want to stay on that version.

### 9.6 Help

**Help** in the sidebar of every page has the quick steps (adding a PC, Ubuntu, sending models, folder locations, fixes) and this whole guide.

### 9.7 Testing huge models with Colibri

[Colibri](https://justvugg.github.io/colibri/) ([GitHub](https://github.com/JustVugg/colibri)) is a free, open-source inference engine written in C. It keeps what fits in VRAM and RAM and streams the rest from an SSD, so models far bigger than your memory can run, slowly. It reads the published GGUFs (from IQ1_S up to BF16) from unsloth, Prism ML and the model authors. Its supported list includes DeepSeek V4, GLM-5.3, Kimi K3, Mistral Large 4 and Qwen3.8. Check its site before downloading a model that isn't listed.

1. **Get Colibri.** The **Installers** page keeps the Colibri releases it finds from now on (each daily check takes the latest GitHub release; older releases aren't fetched) in its **Colibri** tab: Windows (CPU and CUDA `.zip`) and Linux (`.tar.gz`), with `SHA256SUMS.txt`. Files are checked against GitHub's SHA-256 where GitHub lists one. On Windows, unzip it, install Python 3 and run `.\coli.cmd info` in that folder (`coli.cmd` is the launcher in the release zip). On Ubuntu, unpack it and run `python3 coli info`.
2. **Get a quant.** On **Downloads**, search for a GGUF repo of the model (for example an unsloth one), **List files**, filter for one quant (`*Q4_K_M*`, `*IQ2_XXS*`, `*UD-Q2_K_XL*`), tick all of its parts, choose **Colibri test** and queue it. Q4 or smaller is a good start. The originals in your archive stay as they are, and nothing already queued changes.
3. **Run it from a local NVMe drive.** Copy the model folder from `\\<nas-ip>\Local_AI_models\Colibri_test\<owner>\<model>` to a fast NVMe drive on the PC. Colibri reads the weights again and again while it runs, and the network is far slower than NVMe; two NVMe drives add their speed together. Then import it once and chat with the imported folder:

   ```bash
   ./coli import /nvme/models/<model>/<name>-00001-of-0000N.gguf   # the first part of a split GGUF (Windows: .\coli.cmd import D:\models\...)
   ./coli chat --model /nvme/models/<model>/<name>.colibri
   ```

   `coli import` writes a small `<name>.colibri` folder next to the GGUF (config, tokenizer, chat template) that points at the GGUF; it doesn't copy the weights. It refuses a model whose architecture Colibri doesn't support.
4. The **Library** page lists what's in `Colibri_test` in its own **Colibri test** tab.

### 9.8 Servers and "Fits on"

The **Servers** page lists the PCs and servers that run models: GPUs (name and VRAM), RAM, SSD space for models, CPU, OS, GPU backend and the VRAM each GPU keeps free. It starts with two **examples** (GPU-SERVER and DESKTOP): edit them to match your own machines, or remove them; they go away by themselves once a machine reports its own specs. Edit any server and press **Save**, add one with **Add a server** at the bottom, or **Remove** it. The list is saved in `nas/data/servers.json`.

**Machines report their own specs (v5.22).** The Send to PC helper on each PC (Windows and Ubuntu) sends the PC's GPUs with their real VRAM, RAM, CPU and OS when it starts and then once a day, so a new PC appears on the Servers page by itself. On Windows it reads NVIDIA cards with `nvidia-smi` and AMD/Intel cards from the driver's registry entry; on Ubuntu `nvidia-smi` and `/sys/class/drm` (amdgpu). No admin rights are needed. A PC set up with the setup command or the PC helper download signs its report with its own secret; reinstall the helper on older PCs ("Set up again" on the PC's card) to get the reporting part.

- **VRAM kept free**: a GPU that also drives a screen loses about 1 GB, so a reported machine gets 1 GB (0.5 GB when no screen is attached) taken off each GPU for **Fits on** and **Fit on <PC>**. You can change it.
- **What you typed wins.** A figure typed on the page is never overwritten. If the machine reports something else (say, a new GPU), its card lists the difference and offers **Use the reported specs**. Fields you never changed keep following the reports. Entries from before v5.22 count as typed, except fields that were empty, which a report fills in.
- **Old reports**: each card says when the machine last reported; after 60 days it says the specs may be old.
- **A machine that doesn't back up to the NAS** (a server that only runs models): **Report a machine's specs** at the bottom of the page. Type the name it should have here and press **Make a one-off report**; the page shows a PowerShell line and a `.cmd` download for Windows and a terminal line for Ubuntu. Run one on that machine: it sends the specs once and installs nothing. The code works once, for 30 minutes, and can't be used to set up a PC.

GPUs are written one per line, name then VRAM in GB, for example `RTX 3090, 24`.

**Fits on** (Library, and the Hugging Face file list on Downloads): choose a server and how it may run the model:

- **on its GPUs**: the model fits in one GPU, or split across the server's GPUs (LM Studio and llama.cpp can split layers).
- **GPUs + RAM (slower)**: some layers or experts sit in system RAM.
- **with Colibri (slowest)**: too big for VRAM and RAM, but it fits on the server's SSD space for models, so [Colibri](https://justvugg.github.io/colibri/) can stream it from disk.

Rows that don't fit are hidden, and the **Fits on** column names each server with the way it runs there. In the Library, a folder with several quants shows the biggest quant that still runs that way. On the file list, the parts of a split GGUF count together, and `mmproj`, configs and READMEs always stay visible. It is an estimate from file sizes: a model needs about its size plus 10% and 1.5 GB for a modest context, and long contexts need more. The choice is remembered in the browser.

Each chip names the quant it used, such as `Q4_K_M`. If a file name has no quant tag, the chip shows `?`, and the full file name is in its tooltip. **draft/aux only** means the folder or file is only a draft or MTP head for speculative decoding (for example a 0.9 GB `FastMTP` file for a 27B model). It can't run on its own, so download the full model as well. Missing files flags such a folder as **no main weights**.

The chip colours: green = fits in GPU memory (fast), yellow = needs GPU and system RAM (slower), grey = Colibri from SSD (slowest) or draft/aux only. The key is next to the filter.

### 9.9 Repos: GitHub repositories kept on the NAS

The **Repos** page keeps a full copy of GitHub repositories on the NAS (inference engines, ComfyUI, tools you rely on), so they survive even if they are deleted or rewritten on GitHub.

- **Add one**: paste `owner/name` or a `github.com` link (for example `ggml-org/llama.cpp`) and press **Add and copy**. The NAS copies it straight away, with every branch, every tag and the whole history. Pull requests are not copied (they can be bigger than the repo itself).
- **Where**: `\\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.git`. This is a "bare" Git copy: it holds the history, not a folder of files. To get the files:
  - **Download .zip** on the page gives the files of the default branch as they are now.
  - On any PC with Git: `git clone \\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.git` (Windows) or `git clone /mnt/<share>/GitHub/<owner>/<name>.git` (Ubuntu) makes a normal working folder, offline. Any branch or tag can be checked out from it.
- **Keeping up to date**: the NAS checks every repo by itself every 24 hours (change the hours, or turn it off, at the top of the page) and fetches what is new. A check only downloads the new commits. If the NAS was off when a check was due, it runs soon after the NAS starts. **Check now** checks one repo; **Check all now** checks every repo that has **Keep up to date** ticked.
- **Nothing is lost**: if a branch or tag is deleted or force-pushed on GitHub, the NAS first keeps its old commit under `refs/archived/<date>/heads/<branch>` (or `.../tags/<tag>`), and the status says how many old versions were kept. To look at one: `git log refs/archived/<date>/heads/main` in a clone (run `git fetch origin "refs/archived/*:refs/archived/*"` first). If a repo disappears from GitHub, the status says **Not found on GitHub** and the copy on the NAS stays as it was.
- **Releases**: GitHub Releases (the built files, such as installers and binaries, and the release notes) are not part of Git. Tick **Releases** (on by default when you add a repo) and the NAS keeps them next to the Git copy, in `GitHub\<owner>\<name>.releases\<tag>\`: a `RELEASE.md` with the notes for **every** release, and the files of the **newest 5** releases, each with a `.sha256`. Change "Release files for the newest ... releases" at the top of the page (0 = every release; some repos, like llama.cpp, publish hundreds of GB). Files are checked against GitHub's SHA-256, and anything kept is never deleted: a later check only adds. If release notes are edited on GitHub, the old text is kept as `RELEASE.before-<date>.md`. The release list comes from GitHub's API, which allows 60 requests an hour without a token; if it runs out, the code is still updated and the status says the releases are checked next time. GitHub's release list only goes back 1,000 releases; for repos with more (llama.cpp publishes one per build), the older ones are looked up by tag, a few hundred per check, and the status says how many tags are still to look up. You can tick **Releases** or **LFS** on a repo that is already copied: the NAS then fetches the missing releases or LFS files straight away, on top of the existing copy (no new clone).
- **LFS**: some repos keep big files (often model weights) in Git LFS. Tick **LFS** to fetch those too, for every branch and tag. They can be hundreds of GB, so it is off by default.
- **Release files per repo, and Trim**: under **Releases** each repo has its own **files for newest** box. Leave it empty to use the number at the top of the page, or set, say, 3 for a repo whose releases are big. It saves as you change it. Lowering it deletes nothing by itself: the files already kept stay. To free that space, press **Trim release files** on the row. It first shows how many files and how much space it would delete (only from releases older than the newest N), and deletes nothing unless you confirm. Release notes stay for every release, and `releases.json` keeps a record of what was trimmed. Raising the number again later fetches the missing files at once. **Trim release files (all repos)**, above the list, does the same for every repo in one go, after one preview with the totals.
- **Sizes**: the Size column shows each repo's total on the NAS (code plus releases), with the split under it, and the line above the list gives the total for all repos.
- **Which release files to keep (files matching)**: some projects publish one big file per system (ollama has macOS, Linux, Windows, ARM, Jetson and ROCm builds, several GB each). The **files matching** box under **Releases** chooses which files to keep, with wildcards separated by spaces: a plain pattern keeps only files that match (`*windows-amd64* *linux-amd64*`), and a pattern starting with `!` leaves files out (`!*darwin* !*arm64*`). Patterns ignore upper and lower case. Leave it empty to keep every file. Release notes are always kept, and each file's `.sha256` follows its file. New releases only download what passes. Files already kept that the filter leaves out stay until you press **Trim release files**, which shows them in its count first. Example for ollama without macOS and ARM (Jetson builds are ARM too) but with AMD ROCm: `!*darwin* !*.dmg !*arm64*`. To bring ARM back later, remove `!*arm64*`; the next check fetches those files for the newest releases.
- **Search**: the box above the table filters the repos as you type, by owner, name, description or status. Several words must all match (`ggml cpp`). Press `/` to jump to it and Esc to clear it.
- **Remove** takes a repo off the list and stops updating it. Its copy stays on the NAS.
- **Delete** takes a repo off the list **and** deletes its copy from the NAS: the `<name>.git` folder (with its LFS files) and the `<name>.releases` folder (release files and notes). It first says how much it deletes and shows a short code; type the code to delete it, so a stray click can't. A code works once, for 5 minutes. It waits while a check is running. Press **Download .zip** first if you want to keep the files somewhere else. This can't be undone.
- **Space**: like installers, a repo is not copied if the NAS would drop below 50 GB free (`REPOS_MIN_FREE_GB` in `.env`). The NAS also watches free space while it fetches, and stops a fetch (including LFS files) that gets that low. What was already archived stays as it was.
- **GitHub token (optional, recommended)**: without one, GitHub allows only 60 API calls an hour, so with many repos the release checks stop at "API limit reached", and private repos can't be copied. Press **Set token** (the **GitHub token** line at the top of the Repos page), follow the steps there (on GitHub: Settings > Developer settings > Fine-grained tokens > Generate new token; **Public repositories** access is enough, or **Contents: Read-only** on the private repos you pick), paste the token and press **Save token**. The app checks it with GitHub and keeps it in `nas/data/secrets` (readable by the app only); the page only ever shows its last 4 characters, and it is never logged. `GITHUB_TOKEN=` in `.env` still works too; a token saved on the page is used instead of it, so you can replace an expired token from the page without editing `.env`. The box says which one is in use (last 4 characters), and **Remove** goes back to the `.env` one. Tokens with an expiry date are safer: the box shows the date, and from 14 days before it a warning shows on the Repos page and in the health check (`/healthz` then answers `ok (warning: GitHub token needs attention, see the Repos page)`, without details, since it needs no login). When it has expired, checks say so; make a new token and paste it in the box. On a PC, set it in **Settings**.
- **Progress and Copy log**: during a long copy (a big repo, LFS files or release files) the log says every minute how far it is, and each release file says when it starts. If a copy's folder doesn't grow for 30 minutes and git does no work at all in that time (no CPU, no reading or writing; a stuck connection), the app stops it and tries again at the next check (`REPOS_STALL_MIN` in `.env` changes the 30). Every other git step has a time limit too, so one stuck step can't hold up the rest of the check. When nothing has been logged for 10 minutes, the log says which repo and step it is on. If the app is restarted (an update, or the NAS restarting) during a check, the log says so after the restart; press **Check all now** to finish it. **Copy log** above the log copies the whole Repos log; the Installers page and the Library's checksum log have one too.
- The Library, checksum check and duplicate check leave the `GitHub` folder alone.

### 9.10 Restore a repository offline

Everything you need is on the NAS: the Git copy (`<name>.git`, with every branch, tag and the whole history), its release files (`<name>.releases`, if **Releases** was ticked) and Git itself (**Installers > Git**). No internet is needed.

**1. Install Git** (only if the PC doesn't have it; check with `git --version`)

- Windows: from `\\<nas-ip>\Local_AI_models\installers\Git\Windows\<version>\`, run `Git-<version>-64-bit.exe`. For no install, run `PortableGit-<version>-64-bit.7z.exe`, which unpacks to a folder, and use `git-bash.exe` from there. Both include Git LFS.
- Ubuntu: see the **Git** notes in 9.5.

**2. Copy the repository off the NAS** (recommended: it is quicker to work on, and it avoids Git's "dubious ownership" warning for folders on a network share)

- Windows (PowerShell or Command Prompt): `robocopy \\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.git C:\Repos\<name>.git /E`
- Ubuntu: `cp -a /mnt/<share>/GitHub/<owner>/<name>.git ~/repos/`

**3. Check that the copy is complete**

```bash
git -C <name>.git fsck --full
```

It should end without `error:` or `missing` lines (`dangling` lines are fine).

**4. Make a normal working folder from it**

```bash
git clone <name>.git <name>
cd <name>
```

That checks out the default branch, as it was on GitHub at the last check.

**5. Look around**

```bash
git log --oneline -20      # the latest commits
git branch -a              # every branch (remotes/origin/...)
git tag                    # every tag (release versions)
git switch <branch>        # work on another branch
git switch --detach v1.2.3 # look at the code of a release tag
```

`git log`, `git branch` and `git tag` open a pager when the list is long: press **q** to leave it, **space** for the next page.

**6. Large files (Git LFS)**, only for repos with **LFS** ticked on the Repos page: in the working folder, run `git lfs install` once, then `git lfs pull`. The files come from the copy, not from the internet.

**7. Old versions that were deleted or force-pushed on GitHub** are kept under `refs/archived`. They are not cloned by default; to get them:

```bash
git fetch origin "refs/archived/*:refs/archived/*"
git for-each-ref refs/archived            # list them
git switch -c rescued refs/archived/<date>/heads/<branch>
```

**8. Release files** (installers, binaries) are in `\\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.releases\<tag>\`, with `RELEASE.md` (the release notes) and a `.sha256` for each file. To check a file on Windows: `certutil -hashfile <file> SHA256`; on Ubuntu: `sha256sum -c <file>.sha256`.

**Without copying** (quick look): `git clone \\<nas-ip>\Local_AI_models\GitHub\<owner>\<name>.git` also works. If Git stops with "detected dubious ownership", copy the folder first (step 2), or allow that one path once with the `git config --global --add safe.directory ...` line that Git prints.

### 9.11 Using the app on a phone or tablet

Open the same address (`http://<nas-ip>:3104`) in the phone's browser while it is on the home network. Every page fits the screen: the menu becomes a row you can swipe sideways, **Pause everything** and **Log out** sit under it, and every list shows one card per row (for example `Size: 4.0 GB`, `Status: queued`, then the buttons). Column headers are hidden on a phone, so lists that can be sorted have a **Sort by** box above them instead. Tablets keep the normal tables; a table wider than the screen scrolls sideways inside its box. On a big monitor the pages use more of the width.

### 9.12 Offline kit: rebuild with no internet

The **Offline kit** page keeps what you'd need to set your AI machines up again if the internet were gone tomorrow, in `Local_AI_models\offline` on the share. Models, installers and GitHub repos already have their own pages; this page adds the rest.

| Tab | What it keeps | Where |
|---|---|---|
| Kiwix | Offline Wikipedia (about 110 GB with pictures), Stack Overflow (about 75 GB), Ask Ubuntu, Super User, Unix and Linux, iFixit, DevDocs (Python, PyTorch, NumPy, Docker, Git, Bash). Tick more, or add any book by name from library.kiwix.org | `offline\kiwix` |
| Operating systems | Ubuntu ISOs (newest point release of each version you list), checked against `SHA256SUMS`. Folders for the Windows ISO and NAS firmware, which you download by hand | `offline\os` |
| CUDA and cuDNN | NVIDIA's offline archives for Windows and Linux, each checked against NVIDIA's SHA-256, with `HOW-TO-INSTALL.txt` | `offline\nvidia` |
| Python packages | Wheels for Linux and Windows (Python 3.12 to start): PyTorch with CUDA, ComfyUI's requirements, vLLM, Unsloth, everyday tools and any you add. Install with `pip install --no-index --find-links <folder> <package>` | `offline\python-wheels` |
| Docker images | Every image the NAS's Docker has, saved with `docker save` (through the read-only `docker-proxy` container), plus any public image you type under **Pull and save** (pulled through the pull-only `docker-pull` container, only if the NAS doesn't have it yet). Restore with `gunzip -c <file> \| docker load` | `offline\docker-images` |
| VS Code | Your extensions as `.vsix` (paste `code --list-extensions`) | `offline\vscode\extensions` |
| ComfyUI nodes | Adds custom node repos to the Repos page in one go | `GitHub\<owner>\<name>.git` |
| Starter models | Queues Whisper large v3, Kokoro, BGE-M3 and Qwen3 4B GGUF (about 15 GB) on Downloads | the usual model folders |

- **Get everything now** fetches whatever is missing or has a newer version; **Get now** on a tab does just that tab. The first run is several hundred GB, mostly Kiwix.
- **Resumes**: a stopped, paused or interrupted download carries on where it stopped next time (the half-file is `<name>.part`). If a mirror stalls or drops the connection mid-file, the app asks again from where it stopped, up to 5 times in a row without progress (waiting 30 seconds, then longer each time), and at most 30 times per file in a run, not counting tries that brought 1 GB or more before the connection dropped; a server that can't be reached gets one more try. Downloads wait while the NAS is busy, and stop for **Pause everything**.
- **Monthly updates**: tick **Look for new versions by itself** (every 7 to 90 days, 30 by default). Off until you tick it. When it is on and a tab didn't finish because of a network problem (a stall, a dropped connection, a busy server), or a restart cut an automatic run short, that tab is tried again 6 hours later (for a cut-short run, 6 hours after it started), up to 8 times, without moving the regular date. Other failures (not found, no free space, a checksum mismatch) wait for the regular run. **Stop** during a run, or turning it off, cancels that; **Pause everything** only delays it.
- **Old versions**: each tab has a **Keep newest** number. An older version is deleted only after the newer one is complete and checked.
- **Space**: it leaves 100 GB free for models (`OFFLINE_MIN_FREE_GB` in `.env`); a file that doesn't fit is left for later and the log says so.
- **Windows 11 ISO**: Microsoft only gives it to a browser, so download it from microsoft.com/software-download/windows11 (or with Rufus's Download button) into `offline\os\windows`. Do it again once or twice a year. Rufus is on the Installers page; when you write the USB stick, tick its options to remove the online Microsoft account requirement and create a local account, so setup works with no network.
- **Drivers**: put each PC's network, Wi-Fi and chipset drivers in `offline\drivers\<PC>`. A fresh Windows without its network driver can't download anything else.
- **ComfyUI**: keep the **portable** version (Installers › ComfyUI); it brings its own Python and PyTorch, while Comfy Desktop downloads PyTorch on its first start.
- **This app**: its image is among the saved Docker images. With no internet, load it, run `sudo sh prepare-dirs.sh` in the app's `nas` folder, and start it without building: `docker compose -f compose.nas.yaml up -d --no-build --pull never` (see `offline/docker-images/HOW-TO-RESTORE.txt`). If the kit has no llama.cpp image (saved before Make GGUF), add `ai-models-nas-sync clamav docker-proxy docker-pull` to that line to start everything but the converter.
- **Ready for a day without internet?** at the top of the page lists what is kept and what is still missing, each with a link to fix it.

To rebuild a PC from all this, see the app's Help page, **Rebuild with no internet**.

### 9.13 Mirror: a second copy on another NAS

The **Mirror** page keeps a second copy of the parts of the archive you choose on another NAS (or any SMB share), in case this NAS is lost. A small 2-bay NAS can't hold every model, so mirror what is hard to get again: the `offline` folder, `installers`, `GitHub`, **This app's data** and your favourite models. It is **off until you set it up**, and only what you tick goes across.

**On the second NAS** (once): make a shared folder (for example `Backup`), turn on SMB, and give one user read and write permission on it. On a UGREEN NAS: Control Panel › Shared folder › Create, then Control Panel › File service › SMB, then give the user Read/Write on the folder.

**On the Mirror page:**

1. **Second NAS**: where the copy goes, as `\\<second NAS IP>\Backup\Local_AI_models` (the last folder is made if it isn't there), with that user and password. **Check the connection** shows the space free there. The password is saved in `nas/data/secrets`, readable only by the app.
2. **What to mirror**: tabs for whole **Folders** (each top-level folder of the archive, plus **This app's data**: its settings, lists and logs), **LM Studio**, **Ollama**, **ComfyUI**, **Magnitude** and **Hugging Face** models one by one, and **Repos** one by one. The line at the top adds up what is ticked against the space free on the second NAS. **Save what to mirror**.
3. **Check what needs copying** walks the ticked items and the copy, and says how much needs copying and whether it fits. It writes nothing.
4. **Mirror now** copies what is new or changed. Tick **Mirror by itself every day / N days at HH:MM** for a scheduled run.

How it behaves:

- **Same layout**: the copy looks like `Local_AI_models` (`offline\...`, `LM_Studio\models\...`), with the app's data in `_app-data`. To restore, copy the folders back into `Local_AI_models` and `_app-data` into `nas/data`.
- **Only new and changed files** (by size and date) are copied. A file is written as `<name>.mirror-part` and renamed only when complete; with **Check each copy** (on by default) it is read back from the second NAS and compared with the original's SHA-256 first.
- **Carries on where it stopped** after **Stop**, a restart, **Pause everything**, or the second NAS going away (it tries again by itself every 30 minutes, up to 6 times, then waits for the next scheduled run). It waits while this NAS is busy, like the safety scan, and has an optional **speed limit**.
- **Space**: it keeps the space you set free on the second NAS (50 GB to start); a file that doesn't fit is left out and the run says so.
- **Deletions**: a file deleted here stays on the second NAS. With **Keep it exact** it is moved into `.mirror-removed\<date>` there and deleted after 30 days (`MIRROR_REMOVED_DAYS` in `.env`). Unticking an item never deletes its copy.
- **Saved keys** (GitHub token, VirusTotal key, the sign-in secret, `nas/.env`) only go with the app's data when you tick **Include saved keys**.
- **Safety**: a `.model-mirror.json` file at the top of the copy makes sure it only ever writes to the folder it was set up in. If it's missing (a different share, an emptied folder), the run stops and writes nothing until you press **Use this folder**.
- Instead of an SMB address, a folder of the second NAS mounted on this NAS (UGOS Remote Mount) can be mounted into the app under `/mirror` (see the comment in `compose.nas.yaml`) and given as `/mirror/<name>`. The app refuses a `/mirror` folder that is on this NAS's own disk (an unmounted share).
- Log: `nas/data/logs/mirror.log`, with **Copy log** on the page.

### 9.14 Make GGUF: turn a Hugging Face copy into files for LM Studio

LM Studio loads GGUF files, but the archive keeps the original Hugging Face weights (safetensors). **Make GGUF** (in the sidebar, or the **Make GGUF** button on a **Library › Hugging Face copies** row) converts one on the NAS with llama.cpp, and leaves the original untouched.

1. **Pick the model** and press **Check this model**. The page shows its type, size, whether it has vision, and its safety-scan result. It only converts models the safety scan passed, that have finished downloading, and whose type this llama.cpp knows.
2. **Pick the sizes.** Each row shows the file size, the memory it needs at **8K** and **32K** of context (context is a setting when you load the model in LM Studio, so both are shown), and for each machine on **Servers**: **GPU**, **GPU + experts in RAM** (MoE models: the shared part on the GPU, the experts in system RAM), **GPU + RAM**, or **Too big**. **Q4_K_M** is ticked by default. Tick **BF16** to keep the full-precision file as well (otherwise it is removed at the end). A size already made shows **made** and is refused unless you also tick **Make ticked sizes again**; the old file is then kept beside the new one as `.old-<date>` for you to delete. A vision model also gets its vision projector (`mmproj-...-F16.gguf`) unless you tick **Text only**.
3. The line under the table says how much space the work needs (the BF16 in between plus every size) and about how long it takes on this NAS (the estimate learns from the jobs it has done). **Make GGUF** queues it.
4. The **Jobs** list shows each step with a progress bar. **Cancel** stops it and removes the half-made files; **Log** shows everything llama.cpp printed.

The files go to `LM_Studio/models/nas-converted/<model>-GGUF/`, with the model's licence and `gguf-source.json` (where it came from, the llama.cpp version). The Library shows them under **LM Studio**, they are safety-scanned by themselves, and **Send to PC** sends them like any other LM Studio model.

The converting is done by the **gguf-worker** container, which `docker compose up` installs and starts with the app (no network, archive read-only except its own work folder `nas-converted/.gguf-work`, at most 1024 processes, lowest priority, frozen during **Pause everything**; the app itself checks the finished files and copies them into place as new files). If a big model fails with "ran out of memory", raise `GGUF_MEM_LIMIT` in `.env`. If it isn't running, the page shows the commands to start it, with and without internet (from the copy the Offline kit saved). Details: `nas/DEPLOY-NAS.md`, "Make GGUF". Not available when the app runs on a PC or laptop (Part 10).

### 9.15 Space views: what each part takes

Home's **Where your space goes** and the **Space** card at the top of **Library**, **Repos**, **Installers**, **Offline kit**, **Downloads** and **Mirror** show how much each part of the archive takes, next to the free space, with a breakdown: per app in the Library (and what Make GGUF made; Ollama models that share parts count them once), code vs the releases **Trim release files** keeps vs the older ones it would delete vs the files a repo's filter leaves out on Repos, newest vs older versions on Installers, each part of the Offline kit, part-downloaded files vs what the queue still needs, and what the Mirror copies to the second NAS (with the free space there from its last run). Older versions are highlighted, with a pointer to the button that frees them (**Trim release files** on Repos, **Keep newest** on Installers). "Other files on this volume" is space used by files this app doesn't keep. Copies that **Find duplicates** made share their space are counted at full size, so the sections can add up to more than the disk uses (Home says so).

Pick how they look under **Space view** at the bottom of Home:

- **A** (default): a coloured bar of the whole disk plus a box per section.
- **B**: a ring chart and a table.
- **C**: a map of the disk where each block's area is its size, and each section's size in the menu.
- **Off**: the pages without the space views, as before (only the **Space view** choice stays at the bottom of Home, so you can turn them back on).

`SPACE_VIEW=a` (or `b`, `c`, `off`) in `.env` sets the default for a new install; the choice made on Home is kept in `data/ui.json`. The Library and Downloads numbers are always current (no disk reads). Repos, Installers and the Offline kit are worked out on a side thread when a page with a space view is opened and the last numbers are more than 30 minutes old (`SPACE_MAX_AGE_MINUTES`), or when you press **Refresh** (the automatic one waits while the NAS is busy, on Linux with pressure info), so an idle NAS keeps its disks asleep. Each card says when its numbers are from, and offers to show new ones when they're ready.

## Part 10: Run on a PC or laptop (no NAS)

The app doesn't need a NAS or Docker. It can run on any Windows 10/11, macOS or Linux computer and keep the archive (models, Hugging Face downloads, installers, repos) on that computer's own disk or on a USB / external drive. Everything in Part 9 works the same way. The only difference is that "the NAS" is now the archive folder you pick.

### 10.1 What you need

- **Python 3.10 or newer.**
  - Windows: install it from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH**, or run `winget install Python.Python.3.12` in PowerShell.
  - macOS: install it from [python.org](https://www.python.org/downloads/macos/) or run `brew install python`. The `python3` that comes with macOS is too old.
  - Ubuntu/Debian: `sudo apt install python3 python3-venv`.
- **Git**, only for the Repos page. Windows: [git-scm.com](https://git-scm.com/download/win). macOS: `xcode-select --install`. Ubuntu: `sudo apt install git git-lfs`.
- **A drive with room.** One large model can be 100 GB or more. A USB drive should be formatted **exFAT** (works on Windows and Mac) or **NTFS** (Windows). **FAT32 can't hold files over 4 GB**, and the Settings page warns you if the drive uses it. Reformatting erases the drive, so copy off anything on it first.

### 10.2 Start it

1. Download the app: **Code > Download ZIP** on GitHub, then unzip it, or use `git clone`. Put it somewhere that stays, such as `Documents`.
2. Open the `desktop` folder and start the file for your system:
   - **Windows:** double-click `Start AI Models NAS Sync.cmd`.
   - **macOS:** double-click `start-macos.command`. If macOS says it can't be opened, right-click it and choose **Open**, or run `bash start-macos.command` in Terminal.
   - **Linux:** run `bash start-linux.sh`.
3. The first start sets up Python for the app, which takes about a minute. It needs the internet for this step. The app then opens in your browser at **http://localhost:3104**.
4. Keep the black window open (you can minimise it). Closing it stops the app. A download that was running carries on from where it stopped next time.

### 10.3 First start: the Settings page

1. **Archive folder.** Press **Use ...** next to a drive to fill in the suggested folder (`AI Models Archive` on that drive), or type any folder.
   - On Windows, give a USB drive a fixed letter (**Disk Management > right-click the drive > Change Drive Letter and Paths**) so it always comes back as the same letter.
2. **Back up this computer.** The app looks for this computer's LM Studio, Ollama, ComfyUI and Magnitude model folders, including folders that LM Studio, Magnitude or `OLLAMA_MODELS` moved. Tick the ones to copy into the archive. You can change the paths later on the **PCs** page.
3. **Free space to keep.** Leave it empty for automatic: 5% of the drive, between 5 and 50 GB. Downloads, installers and repos stop short of it.
4. **Tokens.** These are optional: a Hugging Face token for gated models, and a GitHub token for private repos.
5. **Who can open the app.** The default is **Only this computer**. If you choose **Other computers on my network too**, you must set a password, and the other computers then open `http://<this computer's address>:3104`.
6. **Start with the computer.** When this is ticked, the app starts in the background when you sign in, so the daily backup and the downloads run without you opening anything. Its output goes to `app.log` in the settings folder. Use **Stop the app** at the bottom of Settings to stop it.
7. Press **Save and start**. The app restarts with the new settings, which takes a few seconds.

Then use **PCs > Pull now** to make the first backup of this computer. After that it runs every day at the time you set. Other PCs on your network can still be added on the PCs page, the same way as in Part 2.

### 10.4 Unplugging the drive

The app puts a small hidden file, `.model-archive.json`, in the archive folder so that it can recognise the drive. Leave that file there.

- **While the drive is unplugged:** every page shows **Archive not connected: everything is paused**. Downloads, pulls, installers, repos, checksums and the duplicate check all wait. The queue, settings and checksum records stay on this computer, so nothing is lost and the app still opens.
- **Plug it back in:** the app notices within 15 seconds and carries on by itself. A download resumes from where it stopped, and a daily pull that was missed while the drive was away runs the same day.
- **On Linux and macOS:** an unmounted drive can leave an empty folder behind at its mount point. The app never writes into that folder, so it can't fill your system disk by mistake. It also doesn't treat a different drive that shows up under the same letter or path as the archive.
- **Only one copy of the app per archive.** While it is working, the app also writes `.model-archive-in-use.json` once a minute (never while idle, so the drive can spin down). If another copy of the app (another computer, or a NAS app on a network folder) is using the archive, this one pauses until the other has been stopped for 5 minutes. To back up a PC into a NAS that already runs the app, add the PC on the NAS app's PCs page instead.
- **"This folder is my archive":** use this button only if you deleted the marker file, or if you copied the archive to a new drive yourself.

### 10.5 Moving the archive, or using it on another computer

- **Move it to a bigger drive:**
  1. Stop the app.
  2. Copy the whole archive folder to the new drive. Include the hidden `.model-archive.json` file.
  3. Start the app and pick the new folder in **Settings**.
  The app doesn't move files by itself.
- **Use the drive on another computer:** install the app there too and pick the same folder. The app recognises the archive by its marker. That computer keeps its own queue and settings.

### 10.6 Where things are

| What | Windows | macOS | Linux |
|---|---|---|---|
| Settings (`config.json`), queue and checksum records (`data/`), `app.log` | `%APPDATA%\AI Models NAS Sync` | `~/Library/Application Support/AI Models NAS Sync` | `~/.config/ai-models-nas-sync` |
| The app's Python environment (safe to delete; it's set up again at the next start) | `%LOCALAPPDATA%\AI Models NAS Sync\venv` | `~/Library/Application Support/AI Models NAS Sync/venv` | `~/.local/share/ai-models-nas-sync/venv` |

`config.json` holds your tokens and the password, so keep it private. To start over, stop the app and delete `config.json`. Your archive isn't touched.

### 10.7 Updating

1. Stop the app.
2. Replace the app folder with the new version: download the ZIP again, or run `git pull`.
3. Start the app again.

New Python packages are installed by themselves at the next start, and your settings and archive stay as they are.

### 10.8 Differences from the NAS version

- **Duplicates** are found on every system. Sharing their space (reflinks) needs a Btrfs or XFS drive on Linux. On Windows and macOS the Library only lists the duplicates.
- **Safety scan**: the model checks run, but there is no ClamAV unless you run one yourself and set `CLAMAV_ADDRESS=host:3310`.
- **Make GGUF** needs Docker (its converter is a separate locked-down container), so it isn't available here. The page says how to convert by hand with llama.cpp.
- **The PC app** (`AI-Models-NAS-Sync GUI.cmd`) and **Send models to this PC** are still meant for the NAS setup. On a single computer, copy models back out of the archive folder, or point LM Studio at it.

## Optional extras

- **HTTPS.** On plain http, the app password crosses the LAN unencrypted. To fix that:
  1. Put the app behind a reverse proxy with a certificate (Nginx Proxy Manager, Caddy, Traefik, or your NAS's own reverse proxy).
  2. In `.env`, set `BIND_ADDRESS=127.0.0.1` so plain http is only reachable from the NAS itself (or put the app on the proxy's Docker network).
  3. In `.env`, set `COOKIE_SECURE=true`.
  4. Run `sudo docker compose -f compose.nas.yaml up -d`.
- **Listen on one address only.** If the NAS has several network cards, set `BIND_ADDRESS` in `.env` to its LAN address.
- **Allow only your PCs.** In `.env`, add `SMB_ALLOWED_HOSTS=192.168.1.20,192.168.1.21` with your PCs' addresses. Then the NAS signs in only to those PCs.
- **Back up the app's own data.** Include `model-vault/nas/data` in your NAS's backup or sync job. That folder holds the queue, the PC list and the session key. The models themselves already live in the models folder.
- **Pull a folder that is mounted on the NAS.** If your NAS mounts a PC's folder itself (a remote mount), add it to `compose.nas.yaml` under `/import`, read-only, for example `- /volume1/RemoteMounts/GPU-PC-lmstudio:/import/GPU-PC-lmstudio:ro`, and use `/import/GPU-PC-lmstudio` as that PC's source.

## Quick troubleshooting

| Problem | Fix |
|---|---|
| `healthz` says `models folder not writable` | Give the user in `APP_UID` read and write access to the models folder (step 1.4). |
| Pull log: `can't open \\…` or a logon error | Check the PC is on and its network is Private. Make sure the `nasbackup` password matches `SMB_PASSWORD` (`net user nasbackup *`). |
| Pull log: `not a private LAN address` / `not in SMB_ALLOWED_HOSTS` | Use the PC's `192.168.1.x` address, or add it to `SMB_ALLOWED_HOSTS`. |
| Pull log: `can't open` for one store after you moved or uninstalled an app | Run the share script again (6.1). It removes a share whose folder is gone and tells you to clear that box on the PCs page. |
| Ubuntu: `can't open` but the share script worked | The NAS reaches the share only from the NAS's address. If the NAS's address changed, run the script with `--nas <address>`. If `ufw` was turned on later, run the script again. |
| ComfyUI skipped by the script | Run the script with `-ComfyUIModels "<path from Comfy Desktop Settings → Folders>"`. |
| Hugging Face `401` | The model is gated. Accept its licence and set `HF_TOKEN` (Part 3). |
| Send to PC: "helper not seen yet" | Install the helper on that PC (8.2 or 8.3) with the PC name exactly as on the PCs page. Check `fetch.log` (Windows) or `journalctl --user -u ai-models-nas-fetch` (Ubuntu). A `401` there means the token doesn't match `PULL_TOKEN`. |
| Send to PC: failed, "can't write to …" | On Ubuntu with Ollama as a service, see 8.3. Otherwise set the right folder in `fetch.json` or the conf file. |
| An Ollama model is missing after a pull | Its blobs didn't all copy, so the NAS held back its manifest. Check the log, then press **Pull now** again. |
