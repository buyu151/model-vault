AI Models NAS Sync - PC helper
==============================

These files set up a PC so that {{ 'the app' if standalone else 'the NAS app' }} at {{ url }}
can back up (pull) its LM Studio, Ollama, ComfyUI and Magnitude models, and so that you can send
models from {{ 'the archive' if standalone else 'the NAS' }} to this PC ("Send models to this PC").
No command line needed: everything is a double-click.

What it changes on the PC:
  - shares the LM Studio, Ollama, ComfyUI and Magnitude model folders READ-ONLY, to one local account
    ("{{ smb_user }}") that only {{ 'that computer' if standalone else 'the NAS' }} signs in with, and lets that in through the firewall
    from {{ host }} only, on Private networks only;
  - installs the "Send to PC" helper for the signed-in user (a hidden task that checks for
    models to copy in once a minute).
Nothing on the PC is deleted, and {{ 'the app' if standalone else 'the NAS' }} can only read the shared folders.


BEFORE YOU START
----------------
1. Sign in to the PC as the person who uses LM Studio, Ollama, ComfyUI or Magnitude there.
2. Right-click the downloaded .zip > Properties > tick "Unblock" (bottom right) > OK.
   (Without this, Windows may say "Windows protected your PC": press More info > Run anyway.)
3. Right-click the .zip > Extract All..., and open the extracted folder.
4. The PC's network must be "Private" (Windows Settings > Network & internet > your network).
   On a Public network {{ 'the app' if standalone else 'the NAS' }} can't reach the shares.

{% if auto %}
THE EASY WAY (automatic)
------------------------
Double-click "Set up this PC (automatic).cmd" and approve the administrator prompt.

It shares the model folders, adds {{ for_pc if for_pc else 'this PC' }} on the PCs page{{ ' (under the same name)' if for_pc }}, starts its first pull and
installs the Send to PC helper. Nothing to type or paste back, and no fixed address needed in the
router: the helper tells {{ 'the app' if standalone else 'the NAS' }} when the PC's address changes.
If ComfyUI isn't found it asks for its "models" folder (press Enter to skip it).

The setup code inside this download works ONCE, until {{ until|int|timestamp }}.
{% if for_pc %}It can only set up {{ for_pc }} again.{% else %}It can only add a NEW PC. For a PC that is already on the PCs page, use "Set up again"
(or "Download PC helper") on that PC's card instead.{% endif %}
Expired, or used already? Download the PC helper again, or use the files marked (by hand) below.
Keep this download to yourself until the PC is set up or the time has passed: the code in it
lets a PC get the password and token it needs to sign in to the NAS.

{% endif %}
BY HAND{{ ' (if you prefer, or the automatic setup could not be used)' if auto }}
-------{{ '-------------------------------------------------------------' if auto }}
1. Double-click "Share model folders (by hand).cmd" and approve the administrator prompt.
   - The first time on this PC it asks for a password for the "{{ smb_user }}" account: use the
     SMB password {{ 'from Settings in the app' if standalone else "from the NAS app's .env (SMB_PASSWORD)" }}, the same on every PC.
     It is not the app's sign-in password.
   - It ends by printing this PC's address and share paths, like
       \\192.168.1.20\ai-lmstudio-models
   - Give the PC a fixed address (a DHCP reservation in the router), so the paths keep working.
2. In the app ({{ url }}), open PCs > Add a PC > "Add a PC by hand": type the PC's name,
   paste the share paths into the matching boxes, press Add, then Pull now.
3. To be able to send models to this PC: double-click "Install Send to PC helper (by hand).cmd".
   It asks for the PC's name (exactly as on the PCs page) and the PULL_TOKEN
   {{ 'from Settings in the app' if standalone else "from the NAS app's .env" }}. It needs no administrator rights.

The window stays open at the end ("Press any key to continue") so you can read what happened.


UNDO
----
"Undo - stop sharing model folders.cmd"  removes the shares, the folder permissions and the
                                         firewall rule (keeps the "{{ smb_user }}" account).
"Undo - remove Send to PC helper.cmd"    stops and removes the helper (keeps its settings).
Then press Remove on the PC's card on the PCs page. Its models stay in the archive.


UBUNTU
------
The Ubuntu folder holds the same two tools for Linux (these need a terminal):
  sudo bash share-models-for-nas.sh --nas {{ host }}
  NAS_URL={{ url }} bash nas-fetch.sh --install
Then add the machine by hand on the PCs page with the share paths the first one prints.


Log of the Send to PC helper: %APPDATA%\ai-models-nas-sync\fetch.log
Help: {{ url }}/help#add-windows
