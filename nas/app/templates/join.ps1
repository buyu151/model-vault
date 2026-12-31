# AI Models NAS Sync: add this Windows PC to the NAS app in one go.
# Made by the NAS app's PCs page (Add a PC). The setup code in it works once, for 30 minutes.
{% if local %}#  1. uses Share-Models-For-NAS.ps1 and Get-Models-From-NAS.ps1 next to this file (PC helper download),
{% else %}#  1. downloads Share-Models-For-NAS.ps1 and Get-Models-From-NAS.ps1 from the NAS,
{% endif %}
#  2. shares this PC's LM Studio, Ollama, ComfyUI and Magnitude model folders read-only to the NAS
#     (asks for administrator approval) and adds the PC on the NAS, which starts a first pull,
#  3. installs the Send to PC helper for you (no administrator needed).
{% if local %}$here = $PSScriptRoot
{% endif %}& {
    $ErrorActionPreference = 'Stop'
    $nas = {{ nas }}
    $code = {{ code }}
    try {
        if ($env:OS -ne 'Windows_NT') { throw 'This setup command is for Windows. For Ubuntu, see the Help page (Add an Ubuntu machine).' }
{% if local %}
        $dir = $here
        # ask the NAS first (uses nothing up): can this PC reach it, and is the code still good?
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "$nas/join/$code/files/Get-Models-From-NAS.ps1" -TimeoutSec 30 | Out-Null
        } catch {
            $msg = $_.Exception.Message
            try { $msg = ($_.ErrorDetails.Message | ConvertFrom-Json).error } catch {}
            throw "Can't use this download to set up the PC: $msg`nThe setup code in it works once, for 30 minutes. Download the PC helper again on the PCs page, or use the files marked (by hand)."
        }
{% else %}
        $dir = Join-Path $env:LOCALAPPDATA 'ai-models-nas-sync\setup'
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
        foreach ($f in 'Share-Models-For-NAS.ps1', 'Get-Models-From-NAS.ps1') {
            Invoke-WebRequest -UseBasicParsing -Uri "$nas/join/$code/files/$f" -OutFile (Join-Path $dir $f)
        }
{% endif %}
        $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

        Write-Host "`nStep 1 of 2: sharing this PC's model folders with the NAS. Approve the administrator prompt;" -ForegroundColor Cyan
        Write-Host 'a second window shows what it does and closes by itself when it is done.'
        & $ps -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dir 'Share-Models-For-NAS.ps1') -NasUrl $nas -PairCode $code
        if ($LASTEXITCODE -eq 3) {
            Write-Host "`nThis PC is on the NAS now, but the NAS app has no PULL_TOKEN, so the Send to PC helper was not installed." -ForegroundColor Yellow
            return
        }
        if ($LASTEXITCODE -ne 0) { throw 'Sharing did not finish (see the other window). Nothing else was changed; make a new setup code (or download the PC helper again) and try again.' }

        Write-Host "`nStep 2 of 2: installing the Send to PC helper ..." -ForegroundColor Cyan
        & $ps -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dir 'Get-Models-From-NAS.ps1') -Install -NasUrl $nas -PairCode $code
        if ($LASTEXITCODE -ne 0) { throw 'The Send to PC helper was not installed. The PC is on the NAS and is backed up; to add the helper later, see the Help page.' }

        Write-Host "`nAll done. This PC is on the NAS app's PCs page." -ForegroundColor Green
        Write-Host "No fixed address is needed in the router: the helper tells the NAS if this PC's address changes."
    } catch {
        Write-Host "`n$($_.Exception.Message)" -ForegroundColor Red
    }
}
