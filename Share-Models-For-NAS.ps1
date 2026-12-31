<#
    Share-Models-For-NAS.ps1 - lets the NAS app pull this PC's AI models.

    Run once per PC, as administrator (right-click > Run with PowerShell, it asks to elevate):
      - creates a local Windows account (default "nasbackup") that the NAS signs in with,
      - shares the LM Studio, Ollama, ComfyUI and Magnitude model folders READ-ONLY to that account only,
      - allows SMB in through the firewall from the NAS only, on Private networks only,
      - prints the share paths to paste into the NAS app (PCs page).

    Easiest: on the NAS app's PCs page press "Get a setup command" (Add a PC) and paste that one line
    into PowerShell on the PC. It runs this script with -PairCode: the account name and password come
    from the NAS, and the PC is added on the NAS by itself (no paths to paste, no fixed address needed).

    Undo:  .\Share-Models-For-NAS.ps1 -Remove   (removes the shares, folder permissions and firewall rule; keeps the account)

    Use the same account name and password on every PC; put them in the NAS app's .env
    as SMB_USERNAME / SMB_PASSWORD.
#>
param(
    [string]$Account = 'nasbackup',
    [string]$ComfyUIModels = '',      # e.g. D:\AI\ComfyUI\models (asked for if not given and not found)
    [string]$LmStudioModels = '',     # normally found automatically (in the signed-in user's profile)
    [string]$OllamaModels = '',
    [string]$MagnitudeModels = '',
    [string]$NasAddress = '',     # your NAS's IP address (asked for if not given)
    [string]$NasUrl = '',             # with -PairCode: the NAS app, e.g. http://192.168.1.50:3104
    [string]$PairCode = '',           # from the NAS app's PCs page (Add a PC); the setup command passes it
    [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$Pairing = [bool]$PairCode
if ($NasUrl) {
    # the NAS app's address (the setup command and the PC helper download pass it): its host is the NAS
    $NasUrl = $NasUrl.TrimEnd('/')
    $h = ([Uri]$NasUrl).Host
    $ipObj = $null
    if ([Net.IPAddress]::TryParse($h, [ref]$ipObj)) { $NasAddress = $h }
    else {
        $NasAddress = ([Net.Dns]::GetHostAddresses($h) | Where-Object { $_.AddressFamily -eq 'InterNetwork' } | Select-Object -First 1).IPAddressToString
        if (-not $NasAddress) { throw "Can't find the NAS's address ($h)." }
    }
}
if (-not $Remove -and -not $Pairing) {
    while ($NasAddress -notmatch '^\d{1,3}(\.\d{1,3}){3}$') {
        $NasAddress = (Read-Host "Your NAS's IP address, for example 192.168.1.50").Trim()
    }
}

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

function Get-MagnitudeModels {
    # the folder chosen in Magnitude's Settings > Storage (Model storage), else its default
    $base = Join-Path $env:USERPROFILE '.magnitude'
    $store = Join-Path $base 'models'
    try {
        $m = [string](Get-Content -LiteralPath (Join-Path $base 'config.json') -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json).modelsDirectory
        $m = $m.Trim()
        # like Magnitude, ignore anything but a full path
        if ($m -match '^([A-Za-z]:[\\/]|\\\\)' -and (Test-Path -LiteralPath $m -PathType Container)) { $store = $m }
    } catch {}
    return $store
}

function Get-MagnitudeHub([string]$Store) {
    # only its "hub" folder (the downloads) is shared: the store can be any folder, even a whole drive
    $p = $Store.Trim().Replace('/', '\').TrimEnd('\')
    if (-not $p) { return '' }
    if (-not (Test-Path -LiteralPath "$p\hub") -and ($p -split '[\\/]')[-1] -eq 'hub') { return $p }
    return "$p\hub"
}

function Get-ComfyModels {
    $cands = @(
        (Join-Path $env:LOCALAPPDATA 'Comfy-Desktop\ComfyUI-Shared\models'),   # Comfy Desktop (hidden AppData folder)
        (Join-Path $env:USERPROFILE 'Documents\ComfyUI\models'),
        'D:\AI\ComfyUI\models', 'C:\ComfyUI\models')
    foreach ($c in $cands) { if ($c -and (Test-Path -LiteralPath $c)) { return $c } }
    return ''
}

# Elevate if needed. The model folders are found here, as the signed-in user, and passed on:
# if an administrator approves with a different account, the elevated copy would otherwise
# look in that administrator's profile and share the wrong folders.
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not (New-Object Security.Principal.WindowsPrincipal($id)).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    if (-not $LmStudioModels) { $LmStudioModels = Get-LmsModels }
    if (-not $OllamaModels) { $OllamaModels = Get-OllamaModels }
    if (-not $ComfyUIModels) { $ComfyUIModels = Get-ComfyModels }
    if (-not $MagnitudeModels) { $MagnitudeModels = Get-MagnitudeModels }
    $MagnitudeModels = Get-MagnitudeHub $MagnitudeModels
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-NoExit', '-File', "`"$PSCommandPath`"", '-Account', $Account,
                 '-LmStudioModels', "`"$LmStudioModels`"", '-OllamaModels', "`"$OllamaModels`"",
                 '-MagnitudeModels', "`"$MagnitudeModels`"")
    if ($ComfyUIModels) { $argList += @('-ComfyUIModels', "`"$ComfyUIModels`"") }
    if ($NasAddress) { $argList += @('-NasAddress', $NasAddress) }
    if ($NasUrl) { $argList += @('-NasUrl', $NasUrl) }
    if ($Pairing) {
        # wait for the administrator window and pass its result on to the setup command
        $argList = @($argList | Where-Object { $_ -ne '-NoExit' }) + @('-PairCode', $PairCode)
        try { $p = Start-Process powershell.exe -Verb RunAs -ArgumentList $argList -Wait -PassThru }
        catch { Write-Host 'The administrator prompt was declined, so nothing was shared.' -ForegroundColor Red; exit 1 }
        exit $p.ExitCode
    }
    if ($Remove) { $argList += '-Remove' }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argList
    return
}

# with -PairCode the windows close by themselves: on a problem, keep this one open so the message can be read
trap {
    if (-not $Pairing) { break }
    Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
    Read-Host 'Stopped. Press Enter to close'
    exit 1
}
if ($Pairing) {
    try {
        $cred = Invoke-RestMethod -Method Post -Uri "$NasUrl/api/join/$PairCode/smb" -TimeoutSec 30 -UseBasicParsing
    } catch {
        $msg = $_.Exception.Message
        try { $msg = ($_.ErrorDetails.Message | ConvertFrom-Json).error } catch {}
        throw "The NAS app said: $msg"
    }
    $Account = [string]$cred.username
    $NasPassword = ConvertTo-SecureString ([string]$cred.password) -AsPlainText -Force
}

if (-not $LmStudioModels) { $LmStudioModels = Get-LmsModels }
if (-not $OllamaModels) { $OllamaModels = Get-OllamaModels }
if (-not $MagnitudeModels) { $MagnitudeModels = Get-MagnitudeModels }
$MagnitudeModels = Get-MagnitudeHub $MagnitudeModels
Write-Host "Running as $($id.Name). LM Studio models: $LmStudioModels  Ollama models: $OllamaModels  Magnitude models: $MagnitudeModels"

$shares = [ordered]@{
    'ai-lmstudio-models' = @{ Label = 'LM Studio models'; Path = $LmStudioModels }
    'ai-ollama-models'   = @{ Label = 'Ollama models';    Path = $OllamaModels }
    'ai-comfyui-models'  = @{ Label = 'ComfyUI models';   Path = $ComfyUIModels }
    'ai-magnitude-models' = @{ Label = 'Magnitude models'; Path = $MagnitudeModels }
}

if (-not $shares['ai-comfyui-models'].Path) {
    $shares['ai-comfyui-models'].Path = Get-ComfyModels
    if (-not $Remove -and -not $shares['ai-comfyui-models'].Path) {
        Write-Host 'ComfyUI models folder not found. Comfy Desktop shows it in Settings > Folders'
        Write-Host '(often C:\Users\<you>\AppData\Local\Comfy-Desktop\ComfyUI-Shared\models).'
        $ans = Read-Host 'Paste the ComfyUI "models" folder, or press Enter to skip'
        $shares['ai-comfyui-models'].Path = $ans.Trim('"', ' ')
    }
}

if ($Remove) {
    foreach ($name in $shares.Keys) {
        $s = Get-SmbShare -Name $name -ErrorAction SilentlyContinue
        if ($s) {
            # folder permission first, so an interrupted run can be repeated (the share still says where it is)
            Write-Host "Removing '$Account' from $($s.Path). This can take a few minutes; nothing to type..."
            & icacls $s.Path /remove:g $Account /T /C /Q | Out-Null
            if ($LASTEXITCODE -ne 0) { Write-Warning "Could not remove all of $Account's permissions on $($s.Path) (icacls exit $LASTEXITCODE). Share kept; run -Remove again." ; continue }
            Remove-SmbShare -Name $name -Force
            Write-Host "Removed share $name ($($s.Path))"
        }
    }
    Get-NetFirewallRule -Name 'AI-Models-NAS-Sync-SMB-In' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    Write-Host "`nDone. The '$Account' account was kept; remove it with: Remove-LocalUser $Account"
    return
}

# Account the NAS signs in with
$user = Get-LocalUser -Name $Account -ErrorAction SilentlyContinue
if ($Pairing) {
    # the password the NAS signs in with (from its .env), so nothing has to be typed
    if (-not $user) {
        New-LocalUser -Name $Account -Password $NasPassword -PasswordNeverExpires -UserMayNotChangePassword `
            -Description 'Read-only access for the NAS model backup' | Out-Null
        $usersGroup = (New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')).Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
        Add-LocalGroupMember -Group $usersGroup -Member $Account -ErrorAction SilentlyContinue
        Write-Host "Done: created the local account '$Account' with the password stored in the NAS app. Nothing to type."
    } else {
        Set-LocalUser -Name $Account -Password $NasPassword
        Write-Host "Done: the account '$Account' now has the password stored in the NAS app. Nothing to type."
    }
} elseif (-not $user) {
    Write-Host "Creating local account '$Account' (use the same password on every PC, and in the NAS .env)."
    $pw = Read-Host "Password for $Account" -AsSecureString
    New-LocalUser -Name $Account -Password $pw -PasswordNeverExpires -UserMayNotChangePassword `
        -Description 'Read-only access for the NAS model backup' | Out-Null
    $usersGroup = (New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')).Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
    Add-LocalGroupMember -Group $usersGroup -Member $Account -ErrorAction SilentlyContinue
} else {
    Write-Host "Using existing local account '$Account' (password not changed; to change it: net user $Account *)."
}

# Firewall: one rule of our own, SMB (TCP 445) in, Private networks only, from the NAS only
$fwName = 'AI-Models-NAS-Sync-SMB-In'
Get-NetFirewallRule -Name $fwName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -Name $fwName -DisplayName 'AI models for the NAS (SMB in, from the NAS only)' `
    -Direction Inbound -Protocol TCP -LocalPort 445 -Profile Private -RemoteAddress $NasAddress -Action Allow | Out-Null
$prof = Get-NetConnectionProfile | Where-Object { $_.IPv4Connectivity -ne 'Disconnected' }
foreach ($p in $prof) {
    if ($p.NetworkCategory -eq 'Public') {
        Write-Warning "Network '$($p.Name)' is set to Public; the NAS can't reach shares on it. Set it to Private in Settings > Network."
    }
}

# The NAS container can't resolve Windows PC names, so the share paths use this PC's LAN address.
$ip = $null
if ($Pairing) {
    # the address this PC uses to reach the NAS (right even with several network cards or a VPN)
    $ip = (Find-NetRoute -RemoteIPAddress $NasAddress -ErrorAction SilentlyContinue |
           Where-Object { $_.IPAddress } | Select-Object -First 1).IPAddress
}
if (-not $ip) { $ip = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
       Where-Object { ($_.IPAddress -like '192.168.*' -or $_.IPAddress -like '10.*' -or $_.IPAddress -match '^172\.(1[6-9]|2\d|3[01])\.') -and $_.PrefixOrigin -ne 'WellKnown' } |
       Select-Object -First 1).IPAddress }
$hostPart = if ($ip) { $ip } else { $env:COMPUTERNAME }
if ($ip -and -not $Pairing) { Write-Host "This PC's LAN address: $ip (give it a fixed address / DHCP reservation in the router so it doesn't change)." }
if ($Pairing -and -not $ip) { throw "Can't find this PC's LAN address, so the NAS can't reach its shares." }


$out = @()
foreach ($name in $shares.Keys) {
    $s = $shares[$name]
    if (-not $s.Path -or -not (Test-Path -LiteralPath $s.Path)) {
        $why = if ($s.Path) { "$($s.Path) does not exist" } else { 'no folder' }
        # an old share for this store (folder moved or app removed) would leave the NAS reading a dead path
        $stale = Get-SmbShare -Name $name -ErrorAction SilentlyContinue
        if ($stale) {
            if (Test-Path -LiteralPath $stale.Path) {
                Write-Host "Removing '$Account' from the old folder $($stale.Path). This can take a few minutes; nothing to type..."
                & icacls $stale.Path /remove:g $Account /T /C /Q | Out-Null
            }
            Remove-SmbShare -Name $name -Force
            Write-Host "Removed old share $name (was $($stale.Path)). Clear its box on the NAS PCs page."
        }
        Write-Host "Skipped $($s.Label) ($why)."
        continue
    }
    $existing = Get-SmbShare -Name $name -ErrorAction SilentlyContinue
    if ($existing -and $existing.Path -ne $s.Path) {
        # the folder moved: take the account's permission off the old folder before re-sharing
        if (Test-Path -LiteralPath $existing.Path) {
            Write-Host "Removing '$Account' from the old folder $($existing.Path). This can take a few minutes; nothing to type..."
            & icacls $existing.Path /remove:g $Account /T /C /Q | Out-Null
        }
        Remove-SmbShare -Name $name -Force; $existing = $null
        Write-Host "Moved share $name from its old folder. The share path stays the same."
    }
    if (-not $existing) {
        New-SmbShare -Name $name -Path $s.Path -ReadAccess $Account -Description "AI models for the NAS (read-only)" | Out-Null
    } else {
        # reusing our own share: make sure the account only has Read on it
        Revoke-SmbShareAccess -Name $name -AccountName $Account -Force -ErrorAction SilentlyContinue | Out-Null
        Grant-SmbShareAccess -Name $name -AccountName $Account -AccessRight Read -Force | Out-Null
    }
    # Folder permission: read only, inherited by everything inside (icacls prints nothing and can take minutes)
    Write-Host "Sharing $($s.Label): giving '$Account' read access to every file. This can take a few minutes; nothing to type..."
    & icacls $s.Path /grant "${Account}:(OI)(CI)RX" /T /C /Q | Out-Null
    $unc = "\\$hostPart\$name"
    Write-Host ("Shared {0,-17} {1}  ->  {2}" -f $s.Label, $s.Path, $unc)
    $out += [pscustomobject]@{ Store = $s.Label; Share = $unc; Name = $name }
}

if ($Pairing) {
    if (-not $out) { throw 'No LM Studio, Ollama, ComfyUI or Magnitude model folder was found on this PC, so nothing was shared.' }
    $body = @{ name = $env:COMPUTERNAME; address = $ip; shares = @($out | ForEach-Object { $_.Name }) } | ConvertTo-Json -Compress
    try {
        $r = Invoke-RestMethod -Method Post -Uri "$NasUrl/api/join/$PairCode/register" -ContentType 'application/json' `
             -Body $body -TimeoutSec 30 -UseBasicParsing
    } catch {
        $msg = $_.Exception.Message
        try { $msg = ($_.ErrorDetails.Message | ConvertFrom-Json).error } catch {}
        throw "The folders are shared, but the NAS app did not add this PC: $msg"
    }
    Write-Host ("`n{0} {1} on the NAS app's PCs page." -f $r.pc, $(if ($r.added) { 'was added' } else { 'was updated' })) -ForegroundColor Green
    if ($r.pull_started) { Write-Host 'Its first pull has started; follow it in the log on the PCs page.' }
    else { Write-Host 'It is pulled at the next daily pull (or press Pull now on the PCs page).' }
    Write-Host 'This window closes in 15 seconds.'
    Start-Sleep -Seconds 15
    if (-not $r.helper) { exit 3 }
    exit 0
}


Write-Host "`nIn the NAS app ($(if ($NasUrl) { $NasUrl } else { "http://$($NasAddress):3104" }), PCs page > Add a PC > Add a PC by hand) add PC '$env:COMPUTERNAME' with:"
$out | Format-Table -AutoSize | Out-String | Write-Host
Write-Host "The NAS can only read these folders. To push from this PC instead, use 'Back up now' in the PC app."
Write-Host "To get models from the NAS onto this PC ('Send models to this PC' in the NAS app), install the helper once,"
Write-Host "in a normal PowerShell:  powershell -ExecutionPolicy Bypass -File .\Get-Models-From-NAS.ps1 -Install"
Write-Host "(or double-click 'Install Send to PC helper.cmd' in the PC helper download from the PCs page)."
