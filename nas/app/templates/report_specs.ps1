# AI Models NAS Sync: send this machine's specs (GPUs, VRAM, RAM, CPU, OS) to the NAS app's Servers page, once.
# Installs nothing and changes nothing on this machine. The code in it works once, for 30 minutes.
$ErrorActionPreference = 'Stop'
$nas = {{ nas }}
$code = {{ code }}
$server = {{ server }}

{{ block }}

$specs = Get-MachineSpecs
Write-Host "This machine ($server):"
foreach ($g in @($specs.gpus)) { Write-Host ("  GPU: {0}, {1} GB" -f $g.name, $g.vram_gb) }
if (-not @($specs.gpus).Count) { Write-Host '  GPU: none found' }
Write-Host ("  RAM: {0} GB   CPU: {1}" -f $specs.ram_gb, $specs.cpu)
Write-Host ("  OS:  {0}" -f $specs.os)
try {
    $body = [Text.Encoding]::UTF8.GetBytes(($specs | ConvertTo-Json -Depth 4 -Compress))
    $r = Invoke-RestMethod -Method Post -Uri "$nas/api/specs/$code" -ContentType 'application/json' -Body $body -TimeoutSec 30 -UseBasicParsing
    Write-Host "`n$($r.message)"
} catch {
    Write-Host "`nNot sent: $($_.Exception.Message)"
    Write-Host 'Make a new code on the NAS app''s Servers page (Report a machine''s specs) and run it again.'
}
