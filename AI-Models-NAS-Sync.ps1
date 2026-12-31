<#
.SYNOPSIS
    Backs up local AI models and setups (LM Studio, Ollama, ComfyUI) from this PC to a central NAS folder.

.DESCRIPTION
    NAS layout (under $NasRoot):
        LM_Studio\models\        shared LM Studio models from every PC   (publisher\model\file.gguf)
        Ollama\models\           shared Ollama store from every PC       (blobs\ + manifests\)
        ComfyUI\models\          shared ComfyUI models from every PC     (checkpoints\, loras\, vae\ ...)
        machines\<PC-NAME>\      per-PC runtimes, settings, presets, custom nodes, workflows, install snapshot
        machines\<PC-NAME>\extra\  any extra folders you chose
        Caches\huggingface\ + Caches\torch\   models that tools download silently (shared by all PCs)
        checksums.csv            SHA-256 of every backed-up model file (for -Verify)
        installers\              LM Studio / Ollama / ComfyUI installers
        logs\                    one log per PC per month
        inventory.csv            everything in the shared model stores, with sizes

    - Additive only: nothing on the NAS is ever deleted, so models from other PCs are safe.
    - Unchanged files are skipped, so later runs only copy what is new.
    - Interrupted copies resume on the next run.
    - Apps that are not installed on a PC are simply skipped.

    Settings: the defaults below, overridden by AI-Models-NAS-Sync.config.json (written by the GUI)
    when that file sits next to this script.

    Usage (PowerShell):
      .\AI-Models-NAS-Sync.ps1 -WhatIf      # dry run: shows what would be copied, copies nothing
      .\AI-Models-NAS-Sync.ps1              # run a backup now
      .\AI-Models-NAS-Sync.ps1 -Install     # schedule it: at logon + every day at the set time (admin)
      .\AI-Models-NAS-Sync.ps1 -Uninstall   # remove the scheduled task
      .\AI-Models-NAS-Sync.ps1 -Detect      # print settings + auto-detected folders (used by the GUI)
      .\AI-Models-NAS-Sync.ps1 -Restore -RestoreList <file.json>   # restore from NAS (the GUI builds the list)
      .\AI-Models-NAS-Sync.ps1 -Verify      # check every backed-up model file against its saved checksum

    Easiest: double-click "AI-Models-NAS-Sync GUI.cmd" instead.
#>
[CmdletBinding()]
param(
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$WhatIf,
    [switch]$Detect,
    [switch]$Verify,           # re-check every file listed in checksums.csv on the NAS
    [switch]$Restore,          # copy chosen items from the NAS back to this PC (used by the GUI)
    [string]$RestoreList = ''  # JSON file listing what to restore
)

# ======================= DEFAULT SETTINGS =======================
# The GUI saves your choices to AI-Models-NAS-Sync.config.json, which overrides these.

# NAS destination ROOT. Use the network path (\\NAS\share\...), NOT a drive letter:
# mapped drive letters are often invisible to scheduled tasks.
$NasRoot = '\\NAS\Local_AI_models'   # your NAS address and share: set it in the window

# Daily run time for the scheduled task (it also runs at every logon).
$DailyTime = '03:00'

# Which apps to back up.
$BackupLMStudio = $true
$BackupOllama   = $true
$BackupComfyUI  = $true

# --- LM Studio ---
# LM Studio keeps its data folder path in ~\.lmstudio-home-pointer. Older installs used ~\.cache\lm-studio.
function Get-DefaultLmsHome {
    $pointer = Join-Path $env:USERPROFILE '.lmstudio-home-pointer'
    if (Test-Path -LiteralPath $pointer) {
        try {
            $p = (Get-Content -LiteralPath $pointer -Raw).Trim()
            if ($p -and (Test-Path -LiteralPath $p)) { return $p }
        } catch {}
    }
    $new    = Join-Path $env:USERPROFILE '.lmstudio'
    $legacy = Join-Path $env:USERPROFILE '.cache\lm-studio'
    if (-not (Test-Path -LiteralPath $new) -and (Test-Path -LiteralPath $legacy)) { return $legacy }
    return $new
}
$LmsHome = Get-DefaultLmsHome
# Leave empty to auto-detect from LM Studio's settings (fallback: <LmsHome>\models).
$LmsModelsOverride = ''

# --- Ollama ---
# Leave empty to use the OLLAMA_MODELS environment variable, else %USERPROFILE%\.ollama\models.
$OllamaModelsOverride = ''

# --- ComfyUI ---
# Leave empty to auto-detect. Or list ComfyUI folders (the folder that CONTAINS "models" and "custom_nodes").
$ComfyRoots = @()
# Copy the whole ComfyUI install (Python env, custom nodes, settings) so it can be restored offline.
$ComfyFullInstall = $true
# Also back up generated images/videos (output folder).
$ComfyBackupOutputs = $false

# --- Installers ---
$BackupInstallers  = $true
$InstallersSource  = Join-Path $env:USERPROFILE 'Downloads'
# Built-in installer name patterns (always used).
$DefaultInstallerPatterns = @(
    'LM-Studio*.exe',            # LM Studio
    'Bionic-*.exe',              # Bionic (LM Studio)
    'OllamaSetup*.exe',          # Ollama
    'Comfy-Desktop*.exe',        # ComfyUI Desktop
    'ComfyUI*Setup*.exe', 'ComfyUI*.7z',   # older ComfyUI installers / portable builds
    'Claude*Setup*.exe',         # Claude desktop
    'opencode*.exe',             # OpenCode desktop
    'Hermes*Setup*.exe',         # Hermes
    'Cline_*.exe',               # Cline
    'kimi_*.exe',                # Kimi desktop
    'magnitude-desktop-windows-x64-*.exe',   # Magnitude desktop
    'ChatGPT Installer*.exe',    # ChatGPT desktop
    '*-desktop-win1*-64bit-*.exe', '*-notebook-win1*-64bit-*.exe',   # NVIDIA GeForce drivers
    'NVIDIA_app_*.exe'           # NVIDIA app
)
# Extra patterns of your own (the GUI's "Installer patterns..." button edits these), e.g. @('kimi_*.exe')
$InstallerPatterns = @()

# --- AI caches: models that Python tools / ComfyUI custom nodes download silently on first use ---
# Hugging Face (HF_HOME or %USERPROFILE%\.cache\huggingface) and PyTorch (TORCH_HOME or %USERPROFILE%\.cache\torch).
# Login tokens are never copied.
$BackupCaches = $true

# --- Model cards: save each LM Studio model's Hugging Face page (README) as MODEL_CARD.md on the NAS ---
$SaveModelCards = $true

# --- Checksums: keep a SHA-256 of every backed-up model file in checksums.csv (used by -Verify) ---
$KeepChecksums = $true
$ChecksumMinutesPerRun = 60   # time limit per run; the rest is done on the next runs

# --- Extra folders: any other folders to back up (copied to machines\<PC>\extra\<folder-name>) ---
$ExtraFolders = @()

# Parallel copy threads. 8 suits most NAS boxes; lower it if the NAS struggles.
$Threads = 8

# =================================================================

$ErrorActionPreference = 'Stop'
$TaskName   = 'AI models NAS backup'
$Machine    = $env:COMPUTERNAME
$ConfigPath = Join-Path $PSScriptRoot 'AI-Models-NAS-Sync.config.json'
$ConfigKeys = @('NasRoot', 'DailyTime', 'BackupLMStudio', 'BackupOllama', 'BackupComfyUI',
                'LmsHome', 'LmsModelsOverride', 'OllamaModelsOverride',
                'ComfyRoots', 'ComfyFullInstall', 'ComfyBackupOutputs',
                'BackupInstallers', 'InstallersSource', 'InstallerPatterns', 'ExtraFolders', 'Threads',
                'BackupCaches', 'SaveModelCards', 'KeepChecksums', 'ChecksumMinutesPerRun')
$ListKeys   = @('ComfyRoots', 'InstallerPatterns', 'ExtraFolders')

# ---------- load GUI settings ----------
$ConfigError = $null
if (Test-Path -LiteralPath $ConfigPath) {
    try {
        $cfg = Get-Content -LiteralPath $ConfigPath -Raw | ConvertFrom-Json
        $names = @($cfg.PSObject.Properties | ForEach-Object { $_.Name })
        foreach ($k in $ConfigKeys) {
            if ($names -contains $k) {
                $v = $cfg.$k
                if ($ListKeys -contains $k) { $v = @(@($v) | Where-Object { $_ } | ForEach-Object { [string]$_ }) }
                elseif ($null -eq $v)       { $v = '' }
                Set-Variable -Name $k -Value $v
            }
        }
    } catch {
        $ConfigError = $_.Exception.Message
    }
}

# Blank values in the settings file fall back to the defaults.
if (-not $LmsHome)          { $LmsHome = Get-DefaultLmsHome }
if (-not $InstallersSource) { $InstallersSource = Join-Path $env:USERPROFILE 'Downloads' }
if (-not $DailyTime)        { $DailyTime = '03:00' }
if (-not $Threads -or [int]$Threads -lt 1) { $Threads = 8 }
if (-not $ChecksumMinutesPerRun -or [int]$ChecksumMinutesPerRun -lt 1) { $ChecksumMinutesPerRun = 60 }
# Installer patterns used = built-in + your extras (duplicates removed).
$AllInstallerPatterns = @(@($DefaultInstallerPatterns) + @($InstallerPatterns) | Where-Object { $_ } | Select-Object -Unique)

# =================================================================
# Helpers
# =================================================================
function Write-Log([string]$msg) {
    $line = '{0}  {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Write-Host $line
    if ($script:LogFile) { Add-Content -Path $script:LogFile -Value $line -Encoding UTF8 }
}

# Turn a local path into its network form if it sits on a mapped drive (Z:\x -> \\nas\share\x).
function Get-CanonicalPath([string]$p) {
    try { $p = (Resolve-Path -LiteralPath $p -ErrorAction Stop).ProviderPath } catch {}
    if ($p -match '^[A-Za-z]:') {
        $drv = Get-PSDrive -Name $p.Substring(0, 1) -ErrorAction SilentlyContinue
        if ($drv -and $drv.DisplayRoot) { $p = $drv.DisplayRoot.TrimEnd('\') + $p.Substring(2) }
    }
    return $p.TrimEnd('\')
}

# True when a local folder IS the NAS destination (the app already loads from the NAS).
function Test-SameFolder([string]$a, [string]$b) {
    if (-not (Test-Path -LiteralPath $a) -or -not (Test-Path -LiteralPath $b)) { return $false }
    return ((Get-CanonicalPath $a) -ieq (Get-CanonicalPath $b))
}

$script:Failures = 0
# Copy $src -> $dst with robocopy. Additive: never deletes anything at the destination.
# -Flat copies only the named files in $src (no subfolders).
function Invoke-Sync([string]$src, [string]$dst, [string]$label, [string[]]$excludeDirs = @(), [string[]]$Files = @('*.*'), [switch]$Flat, [string[]]$ExtraExcludeFiles = @()) {
    if (-not $src -or -not (Test-Path -LiteralPath $src)) { Write-Log "[$label] not present, skipped: $src"; return }
    if (Test-SameFolder $src $dst) { Write-Log "[$label] source and destination are the same folder ($dst) - nothing to copy."; return }
    $rcArgs = @($src, $dst) + $Files
    if (-not $Flat) { $rcArgs += '/E' }   # all subfolders
    $rcArgs += @(
        '/XO',              # never overwrite a NEWER file at the destination with an older one
        '/Z',               # restartable: big files resume after an interruption
        '/FFT',             # tolerate 2-second timestamp precision on NAS file systems
        '/R:2', '/W:15',    # retry locked/busy files twice, then move on (next run picks them up)
        "/MT:$Threads",
        '/NP', '/NDL', '/BYTES'
    )
    if ($script:LogFile) { $rcArgs += @("/UNILOG+:$script:LogFile", '/TEE') }
    $rcArgs += '/XF'
    $rcArgs += @('*.part', '*.partial', '*.download', '*.crdownload', '*.tmp', '*.lock', 'desktop.ini', 'Thumbs.db', '*.pyc')
    if ($ExtraExcludeFiles.Count -gt 0) { $rcArgs += $ExtraExcludeFiles }
    $rcArgs += '/XD'
    $rcArgs += @('__pycache__')
    if ($excludeDirs.Count -gt 0) { $rcArgs += $excludeDirs }
    if ($WhatIf) { $rcArgs += '/L' }
    # NOTE: no /MIR and no /PURGE - files are never deleted.
    Write-Log "[$label] $src  ->  $dst"
    & robocopy @rcArgs | Out-Null
    $code = $LASTEXITCODE
    # robocopy: 0-7 = success, 8+ = some files failed
    if ($code -ge 8) { $script:Failures++; Write-Log "[$label] FINISHED WITH ERRORS (robocopy code $code) - see log." }
    else             { Write-Log "[$label] OK (robocopy code $code)" }
}

function Copy-LooseFiles([string]$srcDir, [string]$filter, [string]$dstDir, [string]$label) {
    if (-not (Test-Path -LiteralPath $srcDir)) { return }
    $files = Get-ChildItem -LiteralPath $srcDir -File -Filter $filter -ErrorAction SilentlyContinue
    if (-not $files) { return }
    if (-not $WhatIf) {
        New-Item -ItemType Directory -Force -Path $dstDir | Out-Null
        $files | ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $dstDir -Force }
    }
    $verb = if ($WhatIf) { 'would copy' } else { 'copied' }
    Write-Log "[$label] $verb $(@($files).Count) file(s) matching $filter"
}


# ---------- model files in the shared stores (for checksums / verify) ----------
$ModelExts = @('.gguf', '.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.bin', '.onnx')
# Note: Get-ChildItem ignores -Include when used with -LiteralPath, so file types are filtered here instead.
function Get-ModelFilesIn([string]$dir, [string[]]$exts = $ModelExts) {
    if (-not (Test-Path -LiteralPath $dir)) { return @() }
    return @(Get-ChildItem -LiteralPath $dir -Recurse -File -ErrorAction SilentlyContinue |
             Where-Object { $exts -contains $_.Extension.ToLower() })
}
function Get-NasModelFiles {
    $list = New-Object System.Collections.Generic.List[object]
    foreach ($store in @('LM_Studio\models', 'ComfyUI\models')) {
        $d = Join-Path $NasRoot $store
        foreach ($f in (Get-ModelFilesIn $d)) { $list.Add($f) }
    }
    $b = Join-Path $NasRoot 'Ollama\models\blobs'
    if (Test-Path -LiteralPath $b) {
        foreach ($f in (Get-ChildItem -LiteralPath $b -File -ErrorAction SilentlyContinue)) { $list.Add($f) }
    }
    return $list.ToArray()
}

function Get-NasRelPath([string]$full) {
    $root = $NasRoot.TrimEnd('\') + '\'
    if ($full.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) { return $full.Substring($root.Length) }
    $c = Get-CanonicalPath $NasRoot
    if ($full.StartsWith($c + '\', [StringComparison]::OrdinalIgnoreCase)) { return $full.Substring($c.Length + 1) }
    return $full
}

# Keep checksums.csv up to date: hash files that are new or changed since they were last hashed.
# Time-limited per run; another PC updating at the same moment makes this run skip the step.
function Update-Checksums {
    $manifest = Join-Path $NasRoot 'checksums.csv'
    $lockPath = Join-Path $NasRoot 'checksums.lock'
    $lock = $null
    try { $lock = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
    catch { Write-Log '[checksums] another PC is updating checksums right now - skipped this run.'; return }
    try {
        $rows = @{}
        if (Test-Path -LiteralPath $manifest) {
            foreach ($r in (Import-Csv -LiteralPath $manifest)) { if ($r.Path) { $rows[$r.Path.ToLower()] = $r } }
        }
        $deadline = (Get-Date).AddMinutes([int]$ChecksumMinutesPerRun)
        $hashed = 0; $left = 0; $bytes = [double]0
        $save = {
            $tmp = "$manifest.tmp"
            $rows.Values | Sort-Object Path | Export-Csv -LiteralPath $tmp -NoTypeInformation -Encoding UTF8
            Move-Item -LiteralPath $tmp -Destination $manifest -Force
        }
        $all = @(Get-NasModelFiles)
        Write-Log ("[checksums] {0} model files on the NAS; hashing new or changed ones (up to {1} min this run)..." -f $all.Count, $ChecksumMinutesPerRun)
        foreach ($f in $all) {
            $rel = Get-NasRelPath $f.FullName
            $mod = $f.LastWriteTimeUtc.ToString('yyyy-MM-ddTHH:mm:ssZ')
            $old = $rows[$rel.ToLower()]
            if ($old -and [int64]$old.Size -eq $f.Length -and $old.Modified -eq $mod) { continue }
            if ((Get-Date) -gt $deadline) { $left++; continue }
            if ($f.DirectoryName -like '*\Ollama\models\blobs' -and $f.Name -match '^sha256-([0-9a-fA-F]{64})$') {
                $h = $Matches[1].ToUpper()      # Ollama names each blob by its SHA-256 already
            } else {
                if ($f.Length -ge 1GB) { Write-Log ("[checksums] hashing {0} ({1:N1} GB)" -f $f.Name, ($f.Length / 1GB)) }
                $h = (Get-FileHash -LiteralPath $f.FullName -Algorithm SHA256).Hash
            }
            $rows[$rel.ToLower()] = [pscustomobject]@{ Path = $rel; Size = $f.Length; Modified = $mod; SHA256 = $h; Hashed = (Get-Date -Format 'yyyy-MM-dd HH:mm') }
            $hashed++; $bytes += $f.Length
            if ($hashed % 25 -eq 0) { & $save; Write-Log "[checksums] $hashed file(s) hashed so far..." }
        }
        if ($hashed -gt 0) { & $save }
        $more = if ($left -gt 0) { "; $left still to do (continues next run)" } else { '' }
        Write-Log ("[checksums] {0} new/changed file(s) hashed ({1:N1} GB){2}; {3} files listed in checksums.csv" -f $hashed, ($bytes / 1GB), $more, $rows.Count)
    } catch {
        $script:Failures++
        Write-Log "[checksums] ERROR: $($_.Exception.Message)"
    } finally {
        if ($lock) { $lock.Close() }
    }
}

# Download one file from Hugging Face. Returns 'ok', 'notfound' (401/403/404) or 'offline'.
function Get-HfFile([string]$url, [string]$outFile) {
    try {
        Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 30 -OutFile $outFile -ErrorAction Stop
        return 'ok'
    } catch {
        if ((Test-Path -LiteralPath $outFile) -and (Get-Item -LiteralPath $outFile).Length -eq 0) { Remove-Item -LiteralPath $outFile -ErrorAction SilentlyContinue }
        $code = 0
        try { $code = [int]$_.Exception.Response.StatusCode } catch {}
        if ($code -in 401, 403, 404) { return 'notfound' }
        return 'offline'
    }
}

# For each LM Studio model on the NAS, save (once) its Hugging Face README as MODEL_CARD.md and its
# file list (names, sizes, SHA-256) as HF_FILES.json. The file list lets the completeness check compare
# every backed-up file with the original on Hugging Face - and keeps that record even if the repo disappears.
function Save-ModelInfo {
    $base = Join-Path $NasRoot 'LM_Studio\models'
    if (-not (Test-Path -LiteralPath $base)) { return }
    $missingFile = Join-Path $NasRoot 'logs\modelcards-not-found.txt'
    $missing = @{}
    if (Test-Path -LiteralPath $missingFile) { foreach ($l in (Get-Content -LiteralPath $missingFile)) { if ($l) { $missing[$l.Trim().ToLower()] = $true } } }
    try { [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12 } catch {}
    $cards = 0; $lists = 0; $notFound = 0; $todo = 0
    :pubs foreach ($pub in (Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue)) {
        foreach ($mod in (Get-ChildItem -LiteralPath $pub.FullName -Directory -ErrorAction SilentlyContinue)) {
            $repo = "$($pub.Name)/$($mod.Name)"
            $jobs = @(
                @{ Key = "card:$repo";  Out = (Join-Path $mod.FullName 'MODEL_CARD.md'); Url = "https://huggingface.co/$repo/raw/main/README.md" },
                @{ Key = "files:$repo"; Out = (Join-Path $mod.FullName 'HF_FILES.json'); Url = "https://huggingface.co/api/models/$repo/tree/main?recursive=true" }
            )
            foreach ($j in $jobs) {
                if ((Test-Path -LiteralPath $j.Out) -or $missing.ContainsKey($j.Key.ToLower()) -or $missing.ContainsKey($repo.ToLower())) { continue }
                if ($WhatIf) { $todo++; continue }
                $r = Get-HfFile $j.Url $j.Out
                if ($r -eq 'ok') { if ($j.Key -like 'card:*') { $cards++ } else { $lists++ } }
                elseif ($r -eq 'notfound') { Add-Content -LiteralPath $missingFile -Value $j.Key -Encoding UTF8; $notFound++ }
                else { Write-Log '[model info] Hugging Face not reachable (offline?) - will try again next run.'; break pubs }
            }
        }
    }
    if ($WhatIf) { Write-Log "[model info] $todo model card / file list download(s) would be done." }
    else { Write-Log "[model info] $cards model card(s) and $lists file list(s) saved$(if ($notFound) { ", $notFound not available on Hugging Face (see logs\modelcards-not-found.txt)" })." }
}

# ---------- completeness check ----------
function Read-FileBytes([string]$path, [int64]$offset, [int]$count) {
    $fs = [System.IO.File]::Open($path, 'Open', 'Read', 'ReadWrite')
    try {
        if ($offset -lt 0) { $offset = [Math]::Max([int64]0, $fs.Length + $offset) }
        $fs.Position = $offset
        $buf = New-Object byte[] $count
        $n = $fs.Read($buf, 0, $count)
        if ($n -lt $count) { $tmp = New-Object byte[] $n; [Array]::Copy($buf, $tmp, $n); $buf = $tmp }
        return , $buf
    } finally { $fs.Close() }
}

# Returns '' if the file looks whole, otherwise a short description of the problem.
function Test-ModelFile($f) {
    $ext = $f.Extension.ToLower()
    try {
        if ($f.Length -lt 16) { return 'empty file' }
        if ($ext -eq '.gguf') {
            if ([Text.Encoding]::ASCII.GetString((Read-FileBytes $f.FullName 0 4)) -ne 'GGUF') { return 'not a valid GGUF file' }
        } elseif ($ext -eq '.safetensors' -or $ext -eq '.sft') {
            # Header = 8-byte length + JSON that lists where every tensor ends -> tells us the full file size.
            $n = [BitConverter]::ToUInt64((Read-FileBytes $f.FullName 0 8), 0)
            if ($n -eq 0 -or $n -gt 200MB -or (8 + $n) -gt $f.Length) { return 'damaged header' }
            $json = [Text.Encoding]::UTF8.GetString((Read-FileBytes $f.FullName 8 ([int]$n)))
            $max = [int64]0
            foreach ($m in [regex]::Matches($json, '"data_offsets"\s*:\s*\[\s*\d+\s*,\s*(\d+)\s*\]')) {
                $e = [int64]$m.Groups[1].Value
                if ($e -gt $max) { $max = $e }
            }
            $expected = 8 + [int64]$n + $max
            if ($f.Length -lt $expected) { return ('truncated ({0:N2} of {1:N2} GB)' -f ($f.Length / 1GB), ($expected / 1GB)) }
        } elseif ($ext -in '.pt', '.pth', '.ckpt', '.bin') {
            # PyTorch zip format: a complete file ends with a zip "end of central directory" record.
            if ([Text.Encoding]::ASCII.GetString((Read-FileBytes $f.FullName 0 2)) -eq 'PK') {
                $tail = [int][Math]::Min([int64]65557, $f.Length)
                $t = [Text.Encoding]::GetEncoding(28591).GetString((Read-FileBytes $f.FullName (-$tail) $tail))
                $sig = [string][char]0x50 + [char]0x4B + [char]5 + [char]6
                if ($t.LastIndexOf($sig) -lt 0) { return 'truncated (archive end missing)' }
            }
        }
    } catch { return "could not be read ($($_.Exception.Message))" }
    return ''
}

function Get-HfFileMap([string]$dir) {
    $map = @{}
    $j = Join-Path $dir 'HF_FILES.json'
    if (-not (Test-Path -LiteralPath $j)) { return $map }
    try {
        $data = Get-Content -LiteralPath $j -Raw | ConvertFrom-Json   # assign first: Windows PowerShell returns a JSON array as one object
        foreach ($e in $data) {
            if ($e.type -ne 'file' -or -not $e.path) { continue }
            $size = if ($e.lfs -and $e.lfs.size) { [int64]$e.lfs.size } else { [int64]$e.size }
            $sha  = if ($e.lfs -and $e.lfs.oid) { ([string]$e.lfs.oid).ToUpper() } else { '' }
            $map[([IO.Path]::GetFileName([string]$e.path)).ToLower()] = @{ Size = $size; Sha = $sha }
        }
    } catch {}
    return $map
}

function Get-ChecksumMap {
    $map = @{}
    $m = Join-Path $NasRoot 'checksums.csv'
    if (Test-Path -LiteralPath $m) { foreach ($r in (Import-Csv -LiteralPath $m)) { if ($r.Path) { $map[$r.Path.ToLower()] = $r.SHA256 } } }
    return $map
}

# One LM Studio model folder -> overall status + per-file problems.
function Get-LmsModelStatus([string]$dir, $sums) {
    $files = @(Get-ModelFilesIn $dir @('.gguf', '.safetensors'))
    $issues = New-Object System.Collections.Generic.List[string]
    $fileIssue = @{}
    $hf = Get-HfFileMap $dir
    $hfMatched = 0
    # main weights = not a vision projector (mmproj*) and not a small MTP/draft file
    $main = @($files | Where-Object { $_.Name -notmatch '^mmproj' -and -not ($_.Name -match '(?i)mtp' -and $_.Length -lt 3GB) })
    if ($files.Count -eq 0) { $issues.Add('no model files') }
    elseif ($main.Count -eq 0) { $issues.Add('no main model file (only vision/draft files)') }
    # split models: name-00001-of-00003.gguf ... every part must be there
    $parts = @{}
    foreach ($f in $files) {
        if ($f.Name -match '^(.*)-(\d{5})-of-(\d{5})\.gguf$') {
            $k = $Matches[1].ToLower() + '|' + $Matches[3]
            if (-not $parts.ContainsKey($k)) { $parts[$k] = @{ Total = [int]$Matches[3]; Have = @{} } }
            $parts[$k].Have[[int]$Matches[2]] = $true
        }
    }
    foreach ($k in $parts.Keys) {
        $miss = @(1..$parts[$k].Total | Where-Object { -not $parts[$k].Have.ContainsKey($_) })
        if ($miss.Count) { $issues.Add("split model missing part(s) $($miss -join ', ') of $($parts[$k].Total)") }
    }
    foreach ($f in $files) {
        $p = Test-ModelFile $f
        if (-not $p -and $hf.Count) {
            $h = $hf[$f.Name.ToLower()]
            if ($h) {
                if ($h.Size -and $h.Size -ne $f.Length) { $p = ('size differs from Hugging Face ({0:N2} vs {1:N2} GB)' -f ($f.Length / 1GB), ($h.Size / 1GB)) }
                elseif ($h.Sha) {
                    $mine = $sums[(Get-NasRelPath $f.FullName).ToLower()]
                    if ($mine -and $mine -ne $h.Sha) { $p = 'checksum differs from Hugging Face' }
                    elseif ($mine) { $hfMatched++ }
                }
            }
        }
        if ($p) { $fileIssue[$f.FullName.ToLower()] = $p; $issues.Add("$($f.Name): $p") }
    }
    $status = if ($issues.Count) { 'INCOMPLETE: ' + ($issues -join '; ') }
              elseif ($hfMatched -gt 0 -and $hfMatched -eq $files.Count) { 'complete (checksums match Hugging Face)' }
              elseif ($hf.Count) { 'complete (sizes match Hugging Face)' }
              else { 'complete' }
    return [pscustomobject]@{ Status = $status; Files = $files; FileIssues = $fileIssue }
}

# Builds inventory.csv (with a Status column) and logs a completeness summary.
function Write-Inventory {
    $rows = New-Object System.Collections.Generic.List[object]
    $bad = New-Object System.Collections.Generic.List[string]
    $sums = Get-ChecksumMap
    $counts = @{}
    function Add-Count([string]$app, [bool]$ok) {
        if (-not $counts.ContainsKey($app)) { $counts[$app] = @{ Ok = 0; Bad = 0 } }
        if ($ok) { $counts[$app].Ok++ } else { $counts[$app].Bad++ }
    }

    # LM Studio: status per model folder
    $lms = Join-Path $NasRoot 'LM_Studio\models'
    if (Test-Path -LiteralPath $lms) {
        foreach ($pub in (Get-ChildItem -LiteralPath $lms -Directory -ErrorAction SilentlyContinue)) {
            foreach ($mod in (Get-ChildItem -LiteralPath $pub.FullName -Directory -ErrorAction SilentlyContinue)) {
                $st = Get-LmsModelStatus $mod.FullName $sums
                $ok = $st.Status -like 'complete*'
                Add-Count 'LM Studio' $ok
                if (-not $ok) { $bad.Add("LM Studio  $($pub.Name)/$($mod.Name): $($st.Status.Substring(12))") }
                if ($st.Files.Count -eq 0) {
                    $rows.Add([pscustomobject]@{ App = 'LM Studio'; Group = $pub.Name; Model = $mod.Name; File = '(no model files)'; SizeGB = 0
                        Modified = ''; Status = $st.Status; Path = "LM_Studio\models\$($pub.Name)\$($mod.Name)" })
                }
                foreach ($f in $st.Files) {
                    $fs = $st.FileIssues[$f.FullName.ToLower()]
                    $rows.Add([pscustomobject]@{ App = 'LM Studio'; Group = $pub.Name; Model = $mod.Name; File = $f.Name
                        SizeGB = [math]::Round($f.Length / 1GB, 2); Modified = $f.LastWriteTime.ToString('yyyy-MM-dd HH:mm')
                        Status = $(if ($fs) { "INCOMPLETE: $fs" } else { $st.Status }); Path = (Get-NasRelPath $f.FullName) })
                }
            }
        }
    }

    # Ollama: every blob a model needs must exist with the right size
    $oll = Join-Path $NasRoot 'Ollama\models\manifests'
    $blobs = Join-Path $NasRoot 'Ollama\models\blobs'
    if (Test-Path -LiteralPath $oll) {
        $base = (Get-CanonicalPath $oll) + '\'
        foreach ($mf in (Get-ChildItem -LiteralPath $oll -Recurse -File -ErrorAction SilentlyContinue)) {
            try {
                $m = Get-Content -LiteralPath $mf.FullName -Raw | ConvertFrom-Json
                $size = [double]0; $probs = New-Object System.Collections.Generic.List[string]
                foreach ($l in @(@($m.layers) + @($m.config) | Where-Object { $_ -and $_.digest })) {
                    if ($l.size) { $size += [double]$l.size }
                    $bp = Join-Path $blobs (([string]$l.digest) -replace ':', '-')
                    if (-not (Test-Path -LiteralPath $bp)) { $probs.Add('missing data blob') }
                    elseif ($l.size -and (Get-Item -LiteralPath $bp).Length -ne [int64]$l.size) { $probs.Add('data blob has wrong size') }
                }
                $p = (Get-CanonicalPath $mf.FullName).Substring($base.Length).Split('\')
                $model = if ($p.Count -ge 4 -and $p[0] -eq 'registry.ollama.ai' -and $p[1] -eq 'library') { "$($p[2]):$($p[3])" }
                         else { ($p[0..($p.Count - 2)] -join '/') + ':' + $p[-1] }
                $status = if ($probs.Count) { 'INCOMPLETE: ' + (($probs | Select-Object -Unique) -join '; ') } else { 'complete' }
                Add-Count 'Ollama' ($probs.Count -eq 0)
                if ($probs.Count) { $bad.Add("Ollama  ${model}: $($status.Substring(12))") }
                $rows.Add([pscustomobject]@{ App = 'Ollama'; Group = $(if ($p.Count -ge 2) { $p[1] } else { '' }); Model = $model
                    File = '(blobs)'; SizeGB = [math]::Round($size / 1GB, 2); Modified = $mf.LastWriteTime.ToString('yyyy-MM-dd HH:mm')
                    Status = $status; Path = 'Ollama\models' })
            } catch {}
        }
    }

    # ComfyUI: status per model file
    $cmf = Join-Path $NasRoot 'ComfyUI\models'
    if (Test-Path -LiteralPath $cmf) {
        foreach ($f in (Get-ModelFilesIn $cmf)) {
            $rel = Get-NasRelPath $f.FullName
            $p = Test-ModelFile $f
            $status = if ($p) { "DAMAGED: $p" } else { 'complete' }
            Add-Count 'ComfyUI' (-not $p)
            if ($p) { $bad.Add("ComfyUI  $($rel.Substring(15)): $p") }
            $parts = $rel.Split('\')
            $rows.Add([pscustomobject]@{ App = 'ComfyUI'; Group = $(if ($parts.Count -gt 2) { $parts[2] } else { '' })
                Model = [IO.Path]::GetFileNameWithoutExtension($f.Name); File = $f.Name; SizeGB = [math]::Round($f.Length / 1GB, 2)
                Modified = $f.LastWriteTime.ToString('yyyy-MM-dd HH:mm'); Status = $status; Path = $rel })
        }
    }

    if ($rows.Count -gt 0) {
        $inventory = Join-Path $NasRoot 'inventory.csv'
        $rows | Sort-Object App, Group, Model, File |
            Select-Object App, Group, Model, File, SizeGB, Status, Modified, Path |
            Export-Csv -LiteralPath $inventory -NoTypeInformation -Encoding UTF8
        foreach ($app in @('LM Studio', 'Ollama', 'ComfyUI')) {
            $g = @($rows | Where-Object { $_.App -eq $app })
            if (-not $g.Count) { continue }
            $sum = ($g | ForEach-Object { [double]$_.SizeGB } | Measure-Object -Sum).Sum
            $c = $counts[$app]
            $unit = if ($app -eq 'ComfyUI') { 'files' } else { 'models' }
            Write-Log ("[inventory] {0}: {1} {2} complete, {3} with problems, {4:N0} GB" -f $app, $c.Ok, $unit, $c.Bad, $sum)
        }
        foreach ($b in $bad) { Write-Log "[check] PROBLEM - $b" }
        if ($bad.Count -eq 0) { Write-Log '[check] every model in the backup is complete.' }
        Write-Log "[inventory] written to $inventory (see the Status column)"
    }
    return $bad.Count
}

# ---------- detection ----------
function Get-LmsModelsDir([switch]$IgnoreOverride) {
    if ($LmsModelsOverride -and -not $IgnoreOverride) { return $LmsModelsOverride }
    $settingsFile = Join-Path $LmsHome 'settings.json'
    if (Test-Path -LiteralPath $settingsFile) {
        try {
            $s = Get-Content -LiteralPath $settingsFile -Raw | ConvertFrom-Json
            foreach ($key in 'downloadsFolder', 'modelsDirectory', 'modelsFolder') {
                $v = $s.$key
                if ($v -and (Test-Path -LiteralPath $v)) { return $v }
            }
        } catch {}
    }
    return (Join-Path $LmsHome 'models')
}

function Get-OllamaModelsDir([switch]$IgnoreOverride) {
    if ($OllamaModelsOverride -and -not $IgnoreOverride) { return $OllamaModelsOverride }
    $v = $env:OLLAMA_MODELS
    if (-not $v) { $v = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', 'User') }
    if (-not $v) { $v = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', 'Machine') }
    if (-not $v) { $v = Join-Path $env:USERPROFILE '.ollama\models' }
    return $v
}

function Get-HfHome {
    if ($env:HF_HOME) { return $env:HF_HOME }
    $v = [Environment]::GetEnvironmentVariable('HF_HOME', 'User')
    if (-not $v) { $v = [Environment]::GetEnvironmentVariable('HF_HOME', 'Machine') }
    if (-not $v) { $v = Join-Path $env:USERPROFILE '.cache\huggingface' }
    return $v
}

function Get-TorchHome {
    if ($env:TORCH_HOME) { return $env:TORCH_HOME }
    $v = [Environment]::GetEnvironmentVariable('TORCH_HOME', 'User')
    if (-not $v) { $v = [Environment]::GetEnvironmentVariable('TORCH_HOME', 'Machine') }
    if (-not $v) { $v = Join-Path $env:USERPROFILE '.cache\torch' }
    return $v
}

# Model folders that ComfyUI loads from OUTSIDE its own models folder, read from
# <ComfyUI>\extra_model_paths.yaml and ComfyUI Desktop's %APPDATA%\ComfyUI\extra_models_config.yaml.
# Returns objects with Category (checkpoints, loras, ...) and Path.
function Get-ComfyExtraModelDirs([string]$root) {
    $out = New-Object System.Collections.Generic.List[object]
    $yamls = @((Join-Path $root 'extra_model_paths.yaml'), (Join-Path $env:APPDATA 'ComfyUI\extra_models_config.yaml'))
    foreach ($y in $yamls) {
        if (-not (Test-Path -LiteralPath $y)) { continue }
        $yDir = Split-Path $y -Parent
        $bases = @{}
        $pairs = New-Object System.Collections.Generic.List[object]
        $section = ''; $key = $null; $keyIndent = 0
        foreach ($raw in (Get-Content -LiteralPath $y -ErrorAction SilentlyContinue)) {
            if ($raw -match '^\s*#' -or -not $raw.Trim()) { continue }
            $line = $raw -replace '\s+#.*$', ''
            $indent = $line.Length - $line.TrimStart().Length
            $t = $line.Trim()
            if ($key -and $indent -gt $keyIndent) {                      # continuation line of a "key: |" list
                $pairs.Add([pscustomobject]@{ Section = $section; Category = $key; Value = $t.Trim('"', "'") })
                continue
            }
            $key = $null
            if ($indent -eq 0 -and $t -match '^([^:]+):\s*$') { $section = $Matches[1]; continue }
            if ($t -match '^([A-Za-z0-9_\-]+):\s*(.*)$') {
                $k = $Matches[1]; $v = $Matches[2].Trim().Trim('"', "'")
                if ($k -eq 'base_path') { $bases[$section] = $v; continue }
                if ($k -eq 'is_default' -or $k -eq 'download_model_base') { continue }
                if ($v -eq '' -or $v -eq '|' -or $v -eq '>') { $key = $k; $keyIndent = $indent; continue }
                $pairs.Add([pscustomobject]@{ Section = $section; Category = $k; Value = $v })
            }
        }
        foreach ($p in $pairs) {
            $v = $p.Value -replace '/', '\'
            if (-not $v) { continue }
            if (-not [IO.Path]::IsPathRooted($v)) {
                $b = if ($bases.ContainsKey($p.Section) -and $bases[$p.Section]) { $bases[$p.Section] -replace '/', '\' } else { $yDir }
                if (-not [IO.Path]::IsPathRooted($b)) { $b = Join-Path $yDir $b }
                $v = Join-Path $b $v
            }
            $out.Add([pscustomobject]@{ Category = $p.Category; Path = $v.TrimEnd('\'); Source = $y })
        }
    }
    return $out.ToArray()
}

function Find-ComfyRoots {
    $found = New-Object System.Collections.Generic.List[string]
    $candidates = New-Object System.Collections.Generic.List[string]

    # ComfyUI Desktop (older layout) keeps its base path in %APPDATA%\ComfyUI\config.json
    $desktopCfg = Join-Path $env:APPDATA 'ComfyUI\config.json'
    if (Test-Path -LiteralPath $desktopCfg) {
        try {
            $c = Get-Content -LiteralPath $desktopCfg -Raw | ConvertFrom-Json
            if ($c.basePath) { $candidates.Add([string]$c.basePath) }
        } catch {}
    }
    # Newer ComfyUI Desktop: %LOCALAPPDATA%\Comfy-Desktop\ComfyUI-Installs\<profile>\ComfyUI
    $installsDir = Join-Path $env:LOCALAPPDATA 'Comfy-Desktop\ComfyUI-Installs'
    if (Test-Path -LiteralPath $installsDir) {
        foreach ($prof in (Get-ChildItem -LiteralPath $installsDir -Directory -ErrorAction SilentlyContinue)) {
            $candidates.Add((Join-Path $prof.FullName 'ComfyUI'))
            $candidates.Add($prof.FullName)
        }
    }
    # comfy-cli's configured workspace, if comfy-cli is installed
    $comfyCliIni = Join-Path $env:LOCALAPPDATA 'comfy-cli\config.ini'
    if (Test-Path -LiteralPath $comfyCliIni) {
        foreach ($line in (Get-Content -LiteralPath $comfyCliIni -ErrorAction SilentlyContinue)) {
            if ($line -match '^\s*(default_workspace|recent_workspace)\s*=\s*(.+?)\s*$') { $candidates.Add($Matches[2]) }
        }
    }
    $docs = [Environment]::GetFolderPath('MyDocuments')   # handles OneDrive-redirected Documents
    if ($docs) { $candidates.Add((Join-Path $docs 'ComfyUI')) }
    $candidates.Add((Join-Path $env:USERPROFILE 'Documents\ComfyUI'))
    $candidates.Add((Join-Path $env:USERPROFILE 'ComfyUI'))
    foreach ($drive in (Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Root -match '^[A-Z]:\\$' -and -not $_.DisplayRoot })) {
        $candidates.Add((Join-Path $drive.Root 'ComfyUI'))
        $candidates.Add((Join-Path $drive.Root 'ComfyUI_windows_portable\ComfyUI'))
        $candidates.Add((Join-Path $drive.Root 'AI\ComfyUI'))
        $candidates.Add((Join-Path $drive.Root 'AI\ComfyUI_windows_portable\ComfyUI'))
    }
    foreach ($c in $candidates) {
        if ((Test-Path -LiteralPath (Join-Path $c 'models')) -and
            ((Test-Path -LiteralPath (Join-Path $c 'custom_nodes')) -or (Test-Path -LiteralPath (Join-Path $c 'main.py')))) {
            $canon = Get-CanonicalPath $c
            if (-not ($found | Where-Object { $_ -ieq $canon })) { $found.Add($canon) }
        }
    }
    return $found.ToArray()
}

# =================================================================
# -Detect: report settings and auto-detected folders as JSON (for the GUI)
# =================================================================
if ($Detect) {
    $settings = [ordered]@{}
    foreach ($k in $ConfigKeys) {
        $v = Get-Variable -Name $k -ValueOnly
        if ($ListKeys -contains $k) { $v = [string[]]@(@($v) | Where-Object { $_ }) }
        $settings[$k] = $v
    }
    $out = [ordered]@{
        Machine      = $Machine
        ConfigPath   = $ConfigPath
        ConfigExists = (Test-Path -LiteralPath $ConfigPath)
        ConfigError  = $ConfigError
        DefaultInstallerPatterns = [string[]]$DefaultInstallerPatterns
        Settings     = $settings
        Detected     = [ordered]@{
            LmsHome      = (Get-DefaultLmsHome)
            LmsModels    = (Get-LmsModelsDir -IgnoreOverride)
            OllamaModels = (Get-OllamaModelsDir -IgnoreOverride)
            ComfyRoots   = [string[]]@(Find-ComfyRoots)
            Downloads    = (Join-Path $env:USERPROFILE 'Downloads')
            HfHome       = (Get-HfHome)
            TorchHome    = (Get-TorchHome)
        }
    }
    '##JSON##'
    $out | ConvertTo-Json -Depth 5
    exit 0
}

# =================================================================
# -Install / -Uninstall: scheduled task
# =================================================================
if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Scheduled task '$TaskName' removed."
    return
}

if ($Install) {
    # Replace the older LM-Studio-only task if it was installed.
    Unregister-ScheduledTask -TaskName 'LM Studio NAS backup' -Confirm:$false -ErrorAction SilentlyContinue
    $scriptPath = $MyInvocation.MyCommand.Path
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' `
        -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`""
    $triggers = @(
        (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"),
        (New-ScheduledTaskTrigger -Daily -At $DailyTime)
    )
    $triggers[0].Delay = 'PT5M'   # give the network/NAS a few minutes after logon
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RunOnlyIfNetworkAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Hours 23) -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers `
        -Settings $settings -Principal $principal -Force | Out-Null
    Write-Host "Scheduled task '$TaskName' installed: at logon (+5 min) and daily at $DailyTime."
    Write-Host "Missed runs (PC off at $DailyTime) start as soon as the PC is back on."
    return
}

# =================================================================
# Backup run
# =================================================================
if (-not $NasRoot -or -not (Test-Path -LiteralPath $NasRoot)) {
    Write-Host "NAS folder not reachable: $NasRoot  - skipping this run (NAS off, asleep, path wrong, or login not saved)."
    exit 2
}

$LogDir = Join-Path $NasRoot 'logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$script:LogFile = Join-Path $LogDir ("{0}_{1}.log" -f $Machine, (Get-Date -Format 'yyyy-MM'))
$MachineDir = Join-Path $NasRoot ("machines\" + $Machine)

# =================================================================
# -Restore: copy chosen items from the NAS back to this PC
# =================================================================
if ($Restore) {
    $WhatIf = $false
    Write-Log "===== Restore start on $Machine ====="
    if (-not $RestoreList -or -not (Test-Path -LiteralPath $RestoreList)) {
        Write-Log "Restore list not found: $RestoreList"
        exit 3
    }
    $items = @((Get-Content -LiteralPath $RestoreList -Raw | ConvertFrom-Json).Items | Where-Object { $_ })
    Write-Log "$($items.Count) item(s) to restore."
    foreach ($it in $items) {
        $label = "Restore: $($it.Label)"
        switch ([string]$it.Kind) {
            'dir' {
                Invoke-Sync $it.Source $it.Dest $label
            }
            'file' {
                Invoke-Sync (Split-Path $it.Source -Parent) (Split-Path $it.Dest -Parent) $label @() @(Split-Path $it.Source -Leaf) -Flat
            }
            'ollama' {
                # An Ollama model = one manifest file + the blobs it lists (config + layers).
                $mf = Join-Path $it.Source ('manifests\' + $it.Rel)
                if (-not (Test-Path -LiteralPath $mf)) {
                    Write-Log "[$label] manifest not found on the NAS: $mf"
                    $script:Failures++
                    break
                }
                $m = Get-Content -LiteralPath $mf -Raw | ConvertFrom-Json
                $blobs = @(@($m.layers) + @($m.config) | Where-Object { $_ -and $_.digest } |
                           ForEach-Object { ([string]$_.digest) -replace ':', '-' } | Select-Object -Unique)
                if ($blobs.Count -gt 0) {
                    Invoke-Sync (Join-Path $it.Source 'blobs') (Join-Path $it.Dest 'blobs') "$label (model data)" @() $blobs -Flat
                }
                $relDir = Split-Path ('manifests\' + $it.Rel) -Parent
                Invoke-Sync (Join-Path $it.Source $relDir) (Join-Path $it.Dest $relDir) "$label (manifest)" @() @(Split-Path $mf -Leaf) -Flat
            }
            default { Write-Log "[$label] unknown item type '$($it.Kind)' - skipped." }
        }
    }
    if ($script:Failures -gt 0) {
        Write-Log "===== Restore finished with $($script:Failures) item(s) reporting errors ====="
        exit 1
    }
    Write-Log "===== Restore finished OK ====="
    exit 0
}

# =================================================================
# -Verify: check every file in checksums.csv
# =================================================================
if ($Verify) {
    Write-Log "===== Verify start (from $Machine) ====="
    Write-Log 'Step 1: completeness check (model files present, not truncated, match Hugging Face where known)...'
    $problems = Write-Inventory
    Write-Log 'Step 2: re-reading every file and comparing with its saved checksum...'
    $manifest = Join-Path $NasRoot 'checksums.csv'
    if (-not (Test-Path -LiteralPath $manifest)) {
        Write-Log 'No checksums.csv on the NAS yet - run a backup with checksums turned on first.'
        exit 3
    }
    $rows = @(Import-Csv -LiteralPath $manifest)
    $total = $rows.Count; $i = 0; $ok = 0; $bad = 0; $gone = 0; $changed = 0
    $started = Get-Date
    foreach ($r in $rows) {
        $i++
        $path = Join-Path $NasRoot $r.Path
        if (-not (Test-Path -LiteralPath $path)) { $gone++; Write-Log "MISSING: $($r.Path)"; continue }
        $f = Get-Item -LiteralPath $path
        if ($f.LastWriteTimeUtc.ToString('yyyy-MM-ddTHH:mm:ssZ') -ne $r.Modified -or [int64]$r.Size -ne $f.Length) {
            $changed++; Write-Log "CHANGED since it was hashed (re-hashed on the next backup): $($r.Path)"; continue
        }
        $h = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
        if ($h -ne $r.SHA256) { $bad++; Write-Log "CORRUPT (checksum mismatch): $($r.Path)" } else { $ok++ }
        if ($i % 10 -eq 0) {
            $el = ((Get-Date) - $started).TotalMinutes
            Write-Log ("[verify] {0}/{1} checked ({2:N0} min so far)" -f $i, $total, $el)
        }
    }
    Write-Log "===== Verify finished: $ok OK, $bad corrupt, $gone missing, $changed changed (of $total) ====="
    if ($problems -gt 0) { Write-Log "$problems model(s) are incomplete - see the [check] PROBLEM lines above." }
    if ($bad -gt 0 -or $gone -gt 0 -or $problems -gt 0) { exit 1 }
    exit 0
}

Write-Log "===== Backup start on $Machine$(if ($WhatIf) { ' (DRY RUN)' }) ====="
if ($ConfigError) { Write-Log "WARNING: settings file could not be read ($ConfigError) - using defaults." }
elseif (Test-Path -LiteralPath $ConfigPath) { Write-Log "Using settings from $ConfigPath" }

# ---------- 1. LM Studio ----------
if ($BackupLMStudio) {
    if (-not (Test-Path -LiteralPath $LmsHome)) {
        Write-Log "[LM Studio] not installed here ($LmsHome) - skipped."
    } else {
        $lmsModels = Get-LmsModelsDir
        Write-Log "[LM Studio] models folder: $lmsModels"
        $dstMachine = Join-Path $MachineDir 'LM_Studio'
        # nas-converted holds GGUFs the NAS made itself: a PC's copy of them never goes back over them
        Invoke-Sync $lmsModels (Join-Path $NasRoot 'LM_Studio\models') 'LM Studio models' @((Join-Path $lmsModels 'nas-converted'))
        Invoke-Sync (Join-Path $LmsHome 'extensions')     (Join-Path $dstMachine 'extensions')     'LM Studio runtimes'
        Invoke-Sync (Join-Path $LmsHome 'hub')            (Join-Path $dstMachine 'hub')            'LM Studio hub metadata'
        Invoke-Sync (Join-Path $LmsHome 'config-presets') (Join-Path $dstMachine 'config-presets') 'LM Studio config presets'
        Invoke-Sync (Join-Path $LmsHome 'presets')        (Join-Path $dstMachine 'presets')        'LM Studio presets'
        Invoke-Sync (Join-Path $LmsHome 'skills')         (Join-Path $dstMachine 'skills')         'LM Studio skills'
        Copy-LooseFiles $LmsHome '*.json' $dstMachine 'LM Studio settings'
    }
    if ($SaveModelCards) { Save-ModelInfo }
}

# ---------- 2. Ollama ----------
if ($BackupOllama) {
    $ollamaModels = Get-OllamaModelsDir
    if (-not (Test-Path -LiteralPath $ollamaModels)) {
        Write-Log "[Ollama] no model store here ($ollamaModels) - skipped."
    } else {
        Write-Log "[Ollama] models folder: $ollamaModels"
        # The store is content-addressed (blobs named by sha256), so stores from several PCs merge cleanly.
        Invoke-Sync $ollamaModels (Join-Path $NasRoot 'Ollama\models') 'Ollama models'
        Copy-LooseFiles (Join-Path $env:USERPROFILE '.ollama') '*.json' (Join-Path $MachineDir 'Ollama') 'Ollama settings'
    }
}

# ---------- 3. ComfyUI ----------
if ($BackupComfyUI) {
    $roots = @(@(if (@($ComfyRoots).Count -gt 0) { $ComfyRoots } else { Find-ComfyRoots }) | Where-Object { $_ })
    if ($roots.Count -eq 0) {
        Write-Log "[ComfyUI] no install found - skipped. (Choose the folder in the GUI if it lives somewhere unusual.)"
    }
    $i = 0
    foreach ($root in $roots) {
        $i++
        if (-not (Test-Path -LiteralPath $root)) { Write-Log "[ComfyUI] folder not found: $root"; continue }
        Write-Log "[ComfyUI] install: $root"
        # machines\<PC>\ComfyUI for one install; ComfyUI\install-1, install-2 ... when there are several.
        $dstMachine = Join-Path $MachineDir 'ComfyUI'
        if ($roots.Count -gt 1) { $dstMachine = Join-Path $dstMachine ("install-$i") }

        # Models -> shared store (checkpoints, loras, vae, text_encoders, diffusion_models ...)
        Invoke-Sync (Join-Path $root 'models') (Join-Path $NasRoot 'ComfyUI\models') 'ComfyUI models'

        # Model folders outside ComfyUI (extra_model_paths.yaml) -> same shared store, by category
        $doneDirs = @{}
        foreach ($x in @(Get-ComfyExtraModelDirs $root)) {
            if (-not (Test-Path -LiteralPath $x.Path)) { Write-Log "[ComfyUI extra models] listed in $(Split-Path $x.Source -Leaf) but not found: $($x.Path)"; continue }
            $canon = (Get-CanonicalPath $x.Path).ToLower()
            if ($doneDirs.ContainsKey($canon)) { continue }
            $doneDirs[$canon] = $true
            if ($canon -eq (Get-CanonicalPath (Join-Path $root ('models\' + $x.Category))).ToLower()) { continue }   # already covered above
            Invoke-Sync $x.Path (Join-Path $NasRoot ('ComfyUI\models\' + $x.Category)) "ComfyUI extra models: $($x.Category)"
        }

        if ($ComfyFullInstall) {
            # Everything else: code, Python env, custom nodes, workflows, settings.
            $skip = @((Join-Path $root 'models'), (Join-Path $root 'output'), (Join-Path $root 'temp'))
            $parent = Split-Path $root -Parent
            # ComfyUI Desktop keeps its Python env (.venv) next to or inside the ComfyUI folder.
            if (Test-Path -LiteralPath (Join-Path $parent '.venv')) {
                Invoke-Sync (Join-Path $parent '.venv') (Join-Path $dstMachine '.venv') 'ComfyUI Desktop Python env'
            }
            # Portable builds keep the Python env one level up (python_embeded).
            if (Test-Path -LiteralPath (Join-Path $parent 'python_embeded')) {
                Invoke-Sync (Join-Path $parent 'python_embeded') (Join-Path $dstMachine 'python_embeded') 'ComfyUI portable Python'
                Copy-LooseFiles $parent '*.bat' $dstMachine 'ComfyUI portable launchers'
            }
            Invoke-Sync $root (Join-Path $dstMachine 'ComfyUI') 'ComfyUI install' $skip
        } else {
            Invoke-Sync (Join-Path $root 'custom_nodes') (Join-Path $dstMachine 'ComfyUI\custom_nodes') 'ComfyUI custom nodes'
            Invoke-Sync (Join-Path $root 'user')         (Join-Path $dstMachine 'ComfyUI\user')         'ComfyUI workflows & settings'
            Copy-LooseFiles $root '*.yaml' (Join-Path $dstMachine 'ComfyUI') 'ComfyUI config'
        }
        if ($ComfyBackupOutputs) {
            Invoke-Sync (Join-Path $root 'output') (Join-Path $dstMachine 'output') 'ComfyUI outputs'
        }
    }
    Copy-LooseFiles (Join-Path $env:APPDATA 'ComfyUI') '*.json' (Join-Path $MachineDir 'ComfyUI\desktop-settings') 'ComfyUI Desktop settings'
}

# ---------- 3b. AI caches (Hugging Face, PyTorch) ----------
if ($BackupCaches) {
    # Shared by all PCs (files are content-addressed, so they merge cleanly). Login tokens and lock files are skipped.
    Invoke-Sync (Get-HfHome) (Join-Path $NasRoot 'Caches\huggingface') 'Hugging Face cache' @('.locks', 'xet') -ExtraExcludeFiles @('token', 'stored_tokens', '*.incomplete')
    Invoke-Sync (Get-TorchHome) (Join-Path $NasRoot 'Caches\torch') 'PyTorch cache'
}

# ---------- 4. Extra folders ----------
$extras = @(@($ExtraFolders) | Where-Object { $_ })
if ($extras.Count -gt 0) {
    $used = @{}
    foreach ($ef in $extras) {
        $leaf = Split-Path $ef -Leaf
        if (-not $leaf) { $leaf = ($ef -replace '[:\\/]', '_').Trim('_') }
        $name = $leaf; $n = 2
        while ($used.ContainsKey($name.ToLower())) { $name = "$leaf-$n"; $n++ }
        $used[$name.ToLower()] = $true
        Invoke-Sync $ef (Join-Path $MachineDir ("extra\" + $name)) "Extra: $name"
    }
}

# ---------- 5. Installers ----------
# Each installer is saved once. If a file with the same name but different content is already on the
# NAS (e.g. a newer "Claude Setup.exe"), the new one is saved alongside it with its date in the name.
if ($BackupInstallers) {
    $instDir = Join-Path $NasRoot 'installers'
    $saved = 0
    $already = 0
    $seen = @{}
    if ($InstallersSource -and (Test-Path -LiteralPath $InstallersSource)) {
        foreach ($pattern in $AllInstallerPatterns) {
            foreach ($f in (Get-ChildItem -LiteralPath $InstallersSource -File -Filter $pattern -ErrorAction SilentlyContinue)) {
                if ($seen.ContainsKey($f.FullName)) { continue }
                $seen[$f.FullName] = $true
                $target = Join-Path $instDir $f.Name
                if (Test-Path -LiteralPath $target) {
                    if ((Get-Item -LiteralPath $target).Length -eq $f.Length) { $already++; continue }   # same installer already saved
                    $stamp  = $f.LastWriteTime.ToString('yyyy-MM-dd')
                    $target = Join-Path $instDir ("{0} ({1}){2}" -f [IO.Path]::GetFileNameWithoutExtension($f.Name), $stamp, $f.Extension)
                    if (Test-Path -LiteralPath $target) { $already++; continue }
                }
                if (-not $WhatIf) {
                    New-Item -ItemType Directory -Force -Path $instDir | Out-Null
                    Copy-Item -LiteralPath $f.FullName -Destination $target
                }
                Write-Log "[installers] $(if ($WhatIf) { 'would save' } else { 'saved' }) $(Split-Path $target -Leaf)"
                $saved++
            }
        }
    }
    $verb = if ($WhatIf) { 'would be saved' } else { 'saved' }
    Write-Log "[installers] $saved new $verb, $already already on the NAS (from $InstallersSource)."
}

# ---------- 6. Inventory + completeness check ----------
if (-not $WhatIf) { [void](Write-Inventory) }

# ---------- 7. Checksums ----------
if ($KeepChecksums) {
    if ($WhatIf) { Write-Log '[checksums] new or changed model files would be hashed.' }
    else { Update-Checksums }
}

if ($script:Failures -gt 0) {
    Write-Log "===== Backup finished with $($script:Failures) section(s) reporting errors ====="
    exit 1
}
Write-Log "===== Backup finished OK ====="
exit 0
