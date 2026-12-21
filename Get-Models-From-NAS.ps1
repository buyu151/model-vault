<#
    Get-Models-From-NAS.ps1 - "Send to this PC" helper for Windows.

    The NAS app never writes to this PC (the shares stay read-only). When you click
    "Send models to this PC" in the NAS app, this helper picks the request up, downloads the
    files from the NAS over HTTP (token-protected, resumable) and puts them in this PC's
    LM Studio, Ollama or ComfyUI models folder.

    Install once, as your normal user (no administrator needed):
      .\Get-Models-From-NAS.ps1 -Install      # asks for the PC name and PULL_TOKEN, then runs hidden at sign-in
    Other uses:
      .\Get-Models-From-NAS.ps1 -Once         # check the NAS once now, in this window
      .\Get-Models-From-NAS.ps1 -Uninstall    # stop it

    Settings: %APPDATA%\ai-models-nas-sync\fetch.json (nas, pc, token, and optional lms / ollama / comfy
    folders to override the ones found). Log: %APPDATA%\ai-models-nas-sync\fetch.log
#>
param(
    [switch]$Install,
    [switch]$Uninstall,
    [switch]$Once,
    [string]$NasUrl = '',   # e.g. http://192.168.1.50:3104 (asked for at -Install if not given)
    [int]$EverySeconds = 60,
    [string]$PairCode = ''  # with -Install: from the NAS app's setup command (no questions asked)
)
$ErrorActionPreference = 'Stop'
$TaskName = 'AI Models NAS Sync - fetch from NAS'
$Dir = Join-Path $env:APPDATA 'ai-models-nas-sync'
$ConfPath = Join-Path $Dir 'fetch.json'
$LogPath = Join-Path $Dir 'fetch.log'
$Labels = @{ lms = 'LM Studio'; ollama = 'Ollama'; comfy = 'ComfyUI' }

# ---------- this PC's model folders (same search as Share-Models-For-NAS.ps1) ----------
function Get-LmsModels {
    $home_ = $env:USERPROFILE
    $lmsHome = Join-Path $home_ '.lmstudio'
    $pointer = Join-Path $home_ '.lmstudio-home-pointer'
    if (Test-Path -LiteralPath $pointer) {
        $p = (Get-Content -LiteralPath $pointer -Raw).Trim()
        if ($p -and (Test-Path -LiteralPath $p)) { $lmsHome = $p }
    } elseif (-not (Test-Path -LiteralPath $lmsHome) -and (Test-Path -LiteralPath (Join-Path $home_ '.cache\lm-studio'))) {
        $lmsHome = Join-Path $home_ '.cache\lm-studio'
    }
    $settings = Join-Path $lmsHome 'settings.json'
    if (Test-Path -LiteralPath $settings) {
        try {
            $s = Get-Content -LiteralPath $settings -Raw | ConvertFrom-Json
            foreach ($k in 'downloadsFolder', 'modelsDirectory', 'modelsFolder') {
                if ($s.$k -and (Test-Path -LiteralPath $s.$k)) { return [string]$s.$k }
            }
        } catch {}
    }
    return (Join-Path $lmsHome 'models')
}

function Get-OllamaModels {
    foreach ($scope in 'Process', 'User', 'Machine') {
        $v = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', $scope)
        if ($v) { return $v }
    }
    return (Join-Path $env:USERPROFILE '.ollama\models')
}

function Get-ComfyModels {
    $cands = @(
        (Join-Path $env:LOCALAPPDATA 'Comfy-Desktop\ComfyUI-Shared\models'),
        (Join-Path $env:USERPROFILE 'Documents\ComfyUI\models'),
        'D:\AI\ComfyUI\models', 'C:\ComfyUI\models')
    foreach ($c in $cands) { if ($c -and (Test-Path -LiteralPath $c)) { return $c } }
    return ''
}

function Write-Log([string]$msg) {
    $line = '{0:yyyy-MM-dd HH:mm:ss}  {1}' -f (Get-Date), $msg
    Write-Host $line
    try {
        if ((Test-Path -LiteralPath $LogPath) -and (Get-Item -LiteralPath $LogPath).Length -gt 1MB) {
            Move-Item -LiteralPath $LogPath -Destination "$LogPath.old" -Force
        }
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    } catch {}
}

# ---------- install / uninstall ----------
function Stop-OtherHelpers {
    # the helper running now (an older copy may have a window open): stop it, but not this script
    # only this user's session, so another user's helper on a shared PC is left alone
    $sid = (Get-Process -Id $PID).SessionId
    Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe' OR Name = 'pwsh.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $PID -and $_.SessionId -eq $sid -and $_.CommandLine -like '*Get-Models-From-NAS.ps1*' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | ForEach-Object {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Stop-OtherHelpers
    Write-Host "Stopped and removed '$TaskName'. Settings kept in $ConfPath."
    return
}

if ($Install) {
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    $old = if (Test-Path -LiteralPath $ConfPath) { Get-Content -LiteralPath $ConfPath -Raw | ConvertFrom-Json } else { $null }
    if ($PairCode) {
        # the one-command setup: the NAS gives the PC name it registered and the PULL_TOKEN
        if (-not $NasUrl) { throw '-PairCode needs -NasUrl.' }
        try {
            $r = Invoke-RestMethod -Method Post -Uri "$($NasUrl.TrimEnd('/'))/api/join/$PairCode/helper" -TimeoutSec 30 -UseBasicParsing
        } catch {
            $msg = $_.Exception.Message
            try { $msg = ($_.ErrorDetails.Message | ConvertFrom-Json).error } catch {}
            Write-Host "The NAS app said: $msg" -ForegroundColor Red
            exit 1
        }
        $pc = [string]$r.pc
        $token = [string]$r.token
        $pcSecret = [string]$r.pc_secret
    } else {
        if (-not $NasUrl) { $NasUrl = $old.nas }
        $u = Read-Host "NAS app address, for example http://192.168.1.50:3104$(if ($NasUrl) { " [Enter keeps $NasUrl]" })"
        if ($u) { $NasUrl = $u.Trim().TrimEnd('/') }
        if ($NasUrl -notmatch '^https?://') { throw 'The NAS app address must start with http:// or https://' }
        $pc = Read-Host "PC name as on the NAS PCs page [$env:COMPUTERNAME]"
        if (-not $pc) { $pc = $env:COMPUTERNAME }
        $sec = Read-Host "PULL_TOKEN from the NAS app's .env$(if ($old.token) { ' [Enter keeps the saved one]' })" -AsSecureString
        $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
        if (-not $token -and $old.token) { $token = $old.token }
        if (-not $token) { throw 'The PULL_TOKEN is needed (it is in the NAS app''s .env).' }
    }
    $conf = [ordered]@{
        nas    = $NasUrl.TrimEnd('/')
        pc     = $pc.Trim().ToUpper()
        token  = $token.Trim()
        # this PC's own secret from the setup command: lets the helper tell the NAS a new address
        pc_secret = $(if ($PairCode) { $pcSecret } elseif ($old.pc_secret -and $old.pc -eq $pc.Trim().ToUpper()) { $old.pc_secret } else { '' })
        lms    = $(if ($old.lms) { $old.lms } else { '' })
        ollama = $(if ($old.ollama) { $old.ollama } else { '' })
        comfy  = $(if ($old.comfy) { $old.comfy } else { '' })
    }
    $conf | ConvertTo-Json | Set-Content -LiteralPath $ConfPath -Encoding UTF8
    # the token file: this user (and SYSTEM / Administrators) only
    & icacls $ConfPath /inheritance:r /grant:r "${env:USERNAME}:(F)" 'SYSTEM:(F)' '*S-1-5-32-544:(F)' | Out-Null

    $dest = Join-Path $Dir 'Get-Models-From-NAS.ps1'
    if ($PSCommandPath -ne $dest) { Copy-Item -LiteralPath $PSCommandPath -Destination $dest -Force }
    $psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'   # 5.1, also when installed from pwsh
    $psArgs = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$dest`""
    $conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
    if ((Test-Path -LiteralPath $conhost) -and [Environment]::OSVersion.Version.Build -ge 17763) {
        # When Windows Terminal is the default console, -WindowStyle Hidden still leaves an empty
        # terminal window open. A headless console host never shows one (Windows 10 1809 and later).
        $action = New-ScheduledTaskAction -Execute $conhost -Argument "--headless `"$psExe`" $psArgs"
    } else {
        $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $psArgs
    }
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Stop-OtherHelpers
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Description "Fetches models you send from the NAS app ($($conf.nas)) into LM Studio, Ollama or ComfyUI." -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName

    Write-Host "`nInstalled for $($conf.pc). It runs hidden (no window) while you are signed in and checks the NAS every minute."
    Write-Host 'Folders it will fill:'
    Write-Host ("  LM Studio: {0}" -f $(if ($conf.lms) { $conf.lms } else { Get-LmsModels }))
    Write-Host ("  Ollama:    {0}" -f $(if ($conf.ollama) { $conf.ollama } else { Get-OllamaModels }))
    $c = if ($conf.comfy) { $conf.comfy } else { Get-ComfyModels }
    Write-Host ("  ComfyUI:   {0}" -f $(if ($c) { $c } else { '(not found: set "comfy" in ' + $ConfPath + ')' }))
    Write-Host "Log: $LogPath"
    return
}

# >>> machine specs (the NAS app also serves this block as "Report this machine's specs": keep it self-contained)
function Get-MachineSpecs {
    # GPUs with their real VRAM, RAM, CPU and OS, for the NAS app's Servers page. No admin rights needed.
    $gpus = @()
    $smi = $null
    $cmd = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
    if ($cmd) { $smi = $cmd.Source } elseif (Test-Path "$env:SystemRoot\System32\nvidia-smi.exe") { $smi = "$env:SystemRoot\System32\nvidia-smi.exe" }
    if ($smi) {
        try {
            foreach ($line in @(& $smi --query-gpu=name,memory.total,display_active --format=csv,noheader,nounits 2>$null)) {
                $p = @(([string]$line) -split ',\s*')
                if ($p.Count -ge 2 -and $p[1] -match '^\d') {
                    $gpus += @{ name = $p[0].Trim(); vram_gb = [math]::Round([double]$p[1] / 1024, 2)
                                display = ($p.Count -ge 3 -and $p[2].Trim() -eq 'Enabled') }
                }
            }
        } catch {}
    }
    $smiListed = @($gpus).Count -gt 0
    # AMD and Intel (and NVIDIA when nvidia-smi is missing or fails): the driver's registry entry holds the real VRAM size
    # (Win32_VideoController's AdapterRAM stops at 4 GB). Only adapters that are present now count.
    $present = @(Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue)
    $names = @($present | ForEach-Object { [string]$_.Name })
    $shown = @($present | Where-Object { $_.CurrentHorizontalResolution } | ForEach-Object { [string]$_.Name })
    $class = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
    $seen = @{}
    foreach ($k in @(Get-ChildItem -LiteralPath $class -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -match '^\d{4}$' })) {
        $p = Get-ItemProperty -LiteralPath $k.PSPath -ErrorAction SilentlyContinue
        if (-not $p -or -not $p.DriverDesc) { continue }
        $name = [string]$p.DriverDesc
        if ($names -notcontains $name) { continue }
        if ($smiListed -and $name -match 'NVIDIA') { continue }   # nvidia-smi already gave this card (only if it worked)
        $n = @($names | Where-Object { $_ -eq $name }).Count       # two identical cards: two entries, no more
        if ($seen[$name] -ge $n) { continue }
        $bytes = $p.'HardwareInformation.qwMemorySize'
        if (-not $bytes) {
            $m = $p.'HardwareInformation.MemorySize'
            if ($m -is [byte[]] -and $m.Length -ge 4) { $bytes = [BitConverter]::ToUInt32($m, 0) } elseif ($m) { $bytes = [uint64]$m }
        }
        if (-not $bytes) { continue }
        $seen[$name] = 1 + [int]$seen[$name]
        $gpus += @{ name = $name; vram_gb = [math]::Round([double]$bytes / 1GB, 2); display = ($shown -contains $name) }
    }
    $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
    $cpu = Get-CimInstance Win32_Processor -ErrorAction SilentlyContinue | Select-Object -First 1
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
    $backend = ''
    if (@($gpus | Where-Object { $_.name -match 'NVIDIA|GeForce|RTX|Quadro|Tesla' }).Count) { $backend = 'CUDA' } elseif ($gpus.Count) { $backend = 'Vulkan' }
    return @{
        gpus    = @($gpus)
        ram_gb  = $(if ($cs) { [math]::Round([double]$cs.TotalPhysicalMemory / 1GB, 2) } else { 0 })
        cpu     = $(if ($cpu) { ([string]$cpu.Name).Trim() } else { '' })
        os      = $(if ($os) { (([string]$os.Caption) -replace '^Microsoft\s+', '') + " (build $($os.BuildNumber))" } else { '' })
        backend = $backend
    }
}
# <<< machine specs

# ---------- the helper ----------
if (-not (Test-Path -LiteralPath $ConfPath)) { throw "Not set up yet: run  .\Get-Models-From-NAS.ps1 -Install" }
$conf = Get-Content -LiteralPath $ConfPath -Raw | ConvertFrom-Json
$nas = ([string]$conf.nas).TrimEnd('/')
$pc = ([string]$conf.pc).Trim().ToUpper()
$base = "$nas/api/pc/$([Uri]::EscapeDataString($pc))/sends"
$auth = @{ Authorization = "Bearer $([string]$conf.token)" }

Add-Type -AssemblyName System.Net.Http
$client = New-Object System.Net.Http.HttpClient
$client.Timeout = [TimeSpan]::FromMinutes(10)
$client.DefaultRequestHeaders.Authorization = New-Object System.Net.Http.Headers.AuthenticationHeaderValue('Bearer', [string]$conf.token)

function Send-Report($sid, [hashtable]$body) {
    try {
        return Invoke-RestMethod -Method Post -Uri "$base/$sid" -Headers $auth -ContentType 'application/json' `
            -Body ($body | ConvertTo-Json -Compress) -TimeoutSec 30 -UseBasicParsing
    } catch { return $null }
}

function Get-StoreDir([string]$kind) {
    switch ($kind) {
        'lms'    { if ($conf.lms) { return [string]$conf.lms } else { return Get-LmsModels } }
        'ollama' { if ($conf.ollama) { return [string]$conf.ollama } else { return Get-OllamaModels } }
        'comfy'  { if ($conf.comfy) { return [string]$conf.comfy } else { return Get-ComfyModels } }
    }
    return ''
}

class CancelledOnNas : Exception { }
# The NAS is paused (Pause everything) or its archive is away: keep the partial file and carry on later
class NasPaused : Exception { NasPaused([string]$m) : base($m) { } }

function Receive-Model($s) {
    $root = Get-StoreDir $s.kind
    if (-not $root) { throw "No $($Labels[$s.kind]) models folder on $pc. Set `"$($s.kind)`" in $ConfPath" }
    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $sep = [IO.Path]::DirectorySeparatorChar
    $rroot = [IO.Path]::GetFullPath($root).TrimEnd($sep) + $sep
    Send-Report $s.id @{ status = 'fetching' } | Out-Null
    [long]$done = 0
    $last = [DateTime]::MinValue
    $buf = New-Object byte[] (1MB)
    foreach ($f in $s.files) {
        $parts = ([string]$f.dest).Split('/')
        if ($parts | Where-Object { $_ -in @('', '.', '..') -or $_ -match '[:\\]' }) { throw "Bad path from the NAS: $($f.dest)" }
        $dest = [IO.Path]::GetFullPath([IO.Path]::Combine([string[]](@($root) + $parts)))
        if (-not $dest.StartsWith($rroot, [StringComparison]::OrdinalIgnoreCase)) { throw "Bad path from the NAS: $($f.dest)" }
        [long]$size = $f.size
        if ((Test-Path -LiteralPath $dest -PathType Leaf) -and (Get-Item -LiteralPath $dest).Length -eq $size) { $done += $size; continue }
        New-Item -ItemType Directory -Force -Path ([IO.Path]::GetDirectoryName($dest)) | Out-Null
        $part = "$dest.part"
        [long]$have = if (Test-Path -LiteralPath $part) { (Get-Item -LiteralPath $part).Length } else { 0 }
        if ($have -gt $size) { Remove-Item -LiteralPath $part -Force; $have = 0 }
        if ($have -lt $size) {
            $req = New-Object System.Net.Http.HttpRequestMessage([System.Net.Http.HttpMethod]::Get, "$base/$($s.id)/file/$($f.i)")
            if ($have -gt 0) { $req.Headers.Range = New-Object System.Net.Http.Headers.RangeHeaderValue($have, $null) }
            $resp = $client.SendAsync($req, [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
            try {
                if ([int]$resp.StatusCode -eq 503) { throw [NasPaused]::new("NAS is paused or its archive is away") }
                if (-not $resp.IsSuccessStatusCode) { throw "NAS answered $([int]$resp.StatusCode) for $($f.dest)" }
                if ([int]$resp.StatusCode -ne 206) { $have = 0 }
                $mode = if ($have -gt 0) { [IO.FileMode]::Append } else { [IO.FileMode]::Create }
                $in = $resp.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
                $out = New-Object IO.FileStream($part, $mode, [IO.FileAccess]::Write, [IO.FileShare]::Read)
                try {
                    while ($true) {
                        try { $n = $in.Read($buf, 0, $buf.Length) } catch { throw [NasPaused]::new("the NAS stopped sending (paused?)") }
                        if ($n -le 0) { break }
                        $out.Write($buf, 0, $n)
                        $have += $n
                        if (((Get-Date) - $last).TotalSeconds -gt 3) {
                            $last = Get-Date
                            $r = Send-Report $s.id @{ done = $done + $have }
                            if ($r -and $r.cancelled) {
                                $out.Dispose(); $out = $null
                                Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
                                throw [CancelledOnNas]::new()
                            }
                        }
                    }
                } finally { if ($out) { $out.Dispose() }; $in.Dispose() }
            } finally { $resp.Dispose() }
        }
        $got = (Get-Item -LiteralPath $part).Length
        if ($got -lt $size) { throw [NasPaused]::new("the NAS stopped sending (paused?)") }    # resumed with Range next time
        if ($got -ne $size) { throw "$($f.dest): got $got bytes, expected $size" }
        Move-Item -LiteralPath $part -Destination $dest -Force
        $done += $size
        Write-Log "  $($f.dest)"
    }
    Send-Report $s.id @{ status = 'done' } | Out-Null
}

# The NAS's IP address, to find which of this PC's addresses reaches it
$nasHost = ([Uri]$nas).Host
$nasIp = $null
if (-not [Net.IPAddress]::TryParse($nasHost, [ref]$nasIp)) { $nasIp = $null }

function Get-MyAddress {
    # this PC's current LAN address towards the NAS. The NAS updates the PC's share paths when it
    # changes (only for PCs added with the setup command), so no fixed address is needed in the router.
    try {
        $ip = $nasIp
        if (-not $ip) { $ip = [Net.Dns]::GetHostAddresses($nasHost) | Where-Object { $_.AddressFamily -eq 'InterNetwork' } | Select-Object -First 1 }
        if (-not $ip) { return $null }
        return (Find-NetRoute -RemoteIPAddress $ip.IPAddressToString -ErrorAction Stop |
                Where-Object { $_.IPAddress } | Select-Object -First 1).IPAddress
    } catch { return $null }
}

function Invoke-Check {
    $h = @{} + $auth
    if ($conf.pc_secret) {
        $me = Get-MyAddress
        if ($me) { $h['X-PC-Address'] = [string]$me; $h['X-PC-Secret'] = [string]$conf.pc_secret }
    }
    try {
        $items = (Invoke-RestMethod -Uri $base -Headers $h -TimeoutSec 30 -UseBasicParsing).items
    } catch {
        $code = $null
        try { $code = [int]$_.Exception.Response.StatusCode } catch {}
        if ($code) { Write-Log "NAS answered $code for $pc (wrong token, or PC name not on the NAS PCs page?)" }
        return     # NAS off (00:30-08:30) or not reachable: try again next time
    }
    foreach ($s in @($items)) {
        if (-not $s) { continue }
        Write-Log "Fetching $($Labels[$s.kind]) $($s.name) into $(Get-StoreDir $s.kind)"
        try {
            Receive-Model $s
            Write-Log "Done: $($s.name)"
        } catch [CancelledOnNas] {
            Write-Log "Cancelled on the NAS: $($s.name)"
        } catch [NasPaused] {
            Write-Log "Waiting: $($s.name): $($_.Exception.Message). It carries on from where it stopped later."
            return
        } catch {
            Write-Log "Failed: $($s.name): $($_.Exception.Message)"
            Send-Report $s.id @{ status = 'failed'; message = $_.Exception.Message } | Out-Null
        }
    }
}

function Send-MachineSpecs {
    # this PC's GPUs, RAM, CPU and OS for the NAS app's Servers page (at start, then once a day)
    $h = @{} + $auth
    if ($conf.pc_secret) { $h['X-PC-Secret'] = [string]$conf.pc_secret }
    try {
        $body = [Text.Encoding]::UTF8.GetBytes((Get-MachineSpecs | ConvertTo-Json -Depth 4 -Compress))
        $r = Invoke-RestMethod -Method Post -Uri "$nas/api/pc/$([Uri]::EscapeDataString($pc))/specs" -Headers $h `
            -ContentType 'application/json' -Body $body -TimeoutSec 30 -UseBasicParsing
        if ($r.result -ne 'same') { Write-Log "Sent this PC's specs to the NAS ($($r.result))" }
        return $true
    } catch { return $false }     # NAS off, or an older NAS app without the specs page: try again in an hour
}

if ($Once) { Invoke-Check; return }
$nextSpecs = [datetime]::MinValue
while ($true) {
    Invoke-Check
    if ((Get-Date) -ge $nextSpecs) {
        $nextSpecs = $(if (Send-MachineSpecs) { (Get-Date).AddDays(1) } else { (Get-Date).AddHours(1) })
    }
    Start-Sleep -Seconds $EverySeconds
}
