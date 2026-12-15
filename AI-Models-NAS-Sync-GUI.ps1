<#
    AI Models NAS Sync - settings window for AI-Models-NAS-Sync.ps1

    Start it by double-clicking "AI-Models-NAS-Sync GUI.cmd" (same folder).
    Keep these files together:
        AI-Models-NAS-Sync.ps1          the backup engine (also used by the scheduled task)
        AI-Models-NAS-Sync-GUI.ps1      this window
        AI-Models-NAS-Sync GUI.cmd      launcher
        AI-Models-NAS-Sync.config.json  your saved choices (created by "Save settings")
        assets\                         Pro Scientia logo and icon used by the window
#>
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName Microsoft.VisualBasic
[System.Windows.Forms.Application]::EnableVisualStyles()

$ScriptDir  = $PSScriptRoot
$ScriptPath = Join-Path $ScriptDir 'AI-Models-NAS-Sync.ps1'
$ConfigPath = Join-Path $ScriptDir 'AI-Models-NAS-Sync.config.json'
$TaskName   = 'AI models NAS backup'
$AppTitle   = 'AI Models NAS Sync'

$script:Proc      = $null
$script:RunFile   = $null
$script:LastLen   = -1
$script:RunHeader = ''
$script:State     = $null
$script:DialogOwner = $null
$script:RItems    = @()
$script:Populating = $false
$script:RestoreListFile = $null
$script:InstallerPatterns = @()          # your extra installer patterns (built-in ones come from the engine)
$script:DefaultPatterns   = @()
$script:ChecksumMinutes   = 60

function Show-Msg([string]$text, [string]$icon = 'Information', [string]$buttons = 'OK') {
    return [System.Windows.Forms.MessageBox]::Show($text, $AppTitle,
        [System.Windows.Forms.MessageBoxButtons]$buttons, [System.Windows.Forms.MessageBoxIcon]$icon)
}

if (-not (Test-Path -LiteralPath $ScriptPath)) {
    Show-Msg "Can't find AI-Models-NAS-Sync.ps1 in:`r`n$ScriptDir`r`n`r`nKeep the GUI and the backup script in the same folder." 'Error' | Out-Null
    exit 1
}

# ---------------------------------------------------------------
# Talk to the backup script
# ---------------------------------------------------------------
function Get-ScriptState {
    $ErrorActionPreference = 'Continue'   # don't let stderr text from the child abort the read
    $raw = (& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $ScriptPath -Detect 2>&1 | Out-String)
    $i = $raw.IndexOf('##JSON##')
    if ($i -lt 0) { throw "The backup script did not report its settings:`r`n`r`n$raw" }
    return ($raw.Substring($i + 8) | ConvertFrom-Json)
}

# ---------------------------------------------------------------
# Form and control helpers
# ---------------------------------------------------------------
$form = New-Object System.Windows.Forms.Form
$form.Text = "$AppTitle - $env:COMPUTERNAME"
$form.ClientSize = New-Object System.Drawing.Size(900, 858)
$form.StartPosition = 'CenterScreen'
$form.FormBorderStyle = 'FixedSingle'
$form.MaximizeBox = $false
$form.Font = New-Object System.Drawing.Font('Segoe UI', 9)
$form.AutoScaleMode = 'Dpi'

$tips = New-Object System.Windows.Forms.ToolTip

# ---------------------------------------------------------------
# Pro Scientia branding (proscientia.ai)
# ---------------------------------------------------------------
function Get-BrandColor([string]$hex) { return [System.Drawing.ColorTranslator]::FromHtml($hex) }
$Brand = @{
    Orange   = Get-BrandColor '#FF8D60'   # atom, buttons, highlights
    Bg       = Get-BrandColor '#0E181B'   # main background
    Deep     = Get-BrandColor '#081012'   # header, input boxes, contrast panels
    Text     = Get-BrandColor '#E6EDE9'   # text on dark
    Muted    = Get-BrandColor '#9AACA7'   # secondary text on dark
    Ink      = Get-BrandColor '#14191C'   # text on orange
    Hover    = Get-BrandColor '#1A2A2F'
}
$AssetsDir = Join-Path $ScriptDir 'assets'

# Images are read into memory so the files are not locked (git pull keeps working while the window is open).
function Get-BrandImage([string]$name) {
    $path = Join-Path $AssetsDir $name
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try { return [System.Drawing.Image]::FromStream((New-Object System.IO.MemoryStream(,[System.IO.File]::ReadAllBytes($path)))) } catch { return $null }
}

# Schibsted Grotesk is the brand font. It is used for the header only (if installed),
# so the fixed control layout below keeps the widths it was designed for.
function Get-BrandFont([single]$size, [System.Drawing.FontStyle]$style = 'Regular') {
    $installed = (New-Object System.Drawing.Text.InstalledFontCollection).Families | ForEach-Object { $_.Name }
    $family = if ($installed -contains 'Schibsted Grotesk') { 'Schibsted Grotesk' } else { 'Segoe UI' }
    return (New-Object System.Drawing.Font($family, $size, $style))
}

$script:BrandIcon = $null
$iconImg = Get-BrandImage 'pro-scientia-icon-512.png'
if ($iconImg) {
    try { $script:BrandIcon = [System.Drawing.Icon]::FromHandle((New-Object System.Drawing.Bitmap($iconImg, 64, 64)).GetHicon()) } catch {}
}
if ($script:BrandIcon) { $form.Icon = $script:BrandIcon }

function New-Ctl([string]$type, $parent, [int]$x, [int]$y, [int]$w, [int]$h, [string]$text = $null) {
    $c = New-Object "System.Windows.Forms.$type"
    $c.Location = New-Object System.Drawing.Point($x, $y)
    $c.Size = New-Object System.Drawing.Size($w, $h)
    if ($text) { $c.Text = $text }
    $parent.Controls.Add($c)
    return $c
}

function New-Group([string]$title, [int]$y, [int]$h) {
    return (New-Ctl 'GroupBox' $form 10 $y 880 $h $title)
}

function Select-Folder([string]$start, [string]$title) {
    $d = New-Object System.Windows.Forms.FolderBrowserDialog
    $d.Description = $title
    $d.ShowNewFolderButton = $true
    if ($start -and -not $start.StartsWith('\\') -and (Test-Path -LiteralPath $start)) { $d.SelectedPath = $start }
    $owner = if ($script:DialogOwner) { $script:DialogOwner } else { $form }
    if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { return $d.SelectedPath }
    return $null
}

# A label + text box + Browse button. The button finds its text box through .Tag.
function Add-PathRow($parent, [int]$y, [string]$label, [string]$title) {
    New-Ctl 'Label' $parent 12 ($y + 4) 150 20 $label | Out-Null
    $tb  = New-Ctl 'TextBox' $parent 165 $y 600 23 ''
    $btn = New-Ctl 'Button' $parent 772 ($y - 1) 95 25 'Browse...'
    $btn.Tag = @{ Box = $tb; Title = $title }
    $btn.Add_Click({
        $t = $this.Tag
        $p = Select-Folder $t.Box.Text $t.Title
        if ($p) { $t.Box.Text = $p }
    })
    return $tb
}

# A list of folders + Add / Remove buttons.
function Add-FolderList($parent, [int]$y, [int]$h, [string]$title) {
    $lb  = New-Ctl 'ListBox' $parent 12 $y 753 $h
    $lb.HorizontalScrollbar = $true
    $add = New-Ctl 'Button' $parent 772 $y 95 25 'Add...'
    $rem = New-Ctl 'Button' $parent 772 ($y + 30) 95 25 'Remove'
    $add.Tag = @{ List = $lb; Title = $title }
    $rem.Tag = @{ List = $lb }
    $add.Add_Click({
        $t = $this.Tag
        $p = Select-Folder '' $t.Title
        if ($p -and -not ($t.List.Items -contains $p)) { [void]$t.List.Items.Add($p) }
    })
    $rem.Add_Click({
        $l = $this.Tag.List
        if ($l.SelectedIndex -ge 0) { $l.Items.RemoveAt($l.SelectedIndex) }
    })
    return $lb
}

# ---------------------------------------------------------------
# Layout
# ---------------------------------------------------------------
# NAS
$gNas = New-Group 'NAS destination' 8 62
New-Ctl 'Label' $gNas 12 28 150 20 'NAS folder (network path):' | Out-Null
$tbNas = New-Ctl 'TextBox' $gNas 165 24 500 23 ''
$btnNasBrowse = New-Ctl 'Button' $gNas 672 23 95 25 'Browse...'
$btnNasTest   = New-Ctl 'Button' $gNas 772 23 95 25 'Test'
$tips.SetToolTip($tbNas, 'Use \\server\share\folder - not a drive letter (scheduled runs cannot see mapped drives).')

# LM Studio
$gLms = New-Group 'LM Studio' 76 100
$cbLms = New-Ctl 'CheckBox' $gLms 12 20 300 22 'Back up LM Studio'
$tbLmsModels = Add-PathRow $gLms 44 'Models folder:' 'Choose the LM Studio models folder (shown in LM Studio > My Models)'
$tbLmsHome   = Add-PathRow $gLms 70 'LM Studio data folder:' 'Choose the LM Studio data folder (usually C:\Users\<you>\.lmstudio)'

# Ollama
$gOll = New-Group 'Ollama' 182 74
$cbOll = New-Ctl 'CheckBox' $gOll 12 20 300 22 'Back up Ollama'
$tbOllModels = Add-PathRow $gOll 44 'Models folder:' 'Choose the Ollama models folder (contains blobs and manifests)'

# ComfyUI
$gCmf = New-Group 'ComfyUI' 262 158
$cbCmf = New-Ctl 'CheckBox' $gCmf 12 20 300 22 'Back up ComfyUI'
New-Ctl 'Label' $gCmf 12 44 700 18 'Install folders (each one contains "models" and "custom_nodes"):' | Out-Null
$lbCmf = Add-FolderList $gCmf 64 62 'Choose a ComfyUI folder (the one containing models and custom_nodes)'
$cbFull = New-Ctl 'CheckBox' $gCmf 12 130 430 22 'Include full install + Python environment (offline restore)'
$cbOut  = New-Ctl 'CheckBox' $gCmf 450 130 400 22 'Include outputs (generated images / videos)'

# Extra folders
$gExt = New-Group 'Extra folders (copied to machines\<PC>\extra\<folder name>)' 426 98
$lbExtra = Add-FolderList $gExt 22 66 'Choose an extra folder to back up'

# Options
$gOpt = New-Group 'Options' 530 110
$cbInst = New-Ctl 'CheckBox' $gOpt 12 22 150 22 'Save installers from:'
$tbInstSrc = New-Ctl 'TextBox' $gOpt 165 22 600 23 ''
$btnInstBrowse = New-Ctl 'Button' $gOpt 772 21 95 25 'Browse...'
$btnInstBrowse.Tag = @{ Box = $tbInstSrc; Title = 'Choose the folder where you keep LM Studio / Ollama / ComfyUI installers' }
$btnInstBrowse.Add_Click({ $t = $this.Tag; $p = Select-Folder $t.Box.Text $t.Title; if ($p) { $t.Box.Text = $p } })
New-Ctl 'Label' $gOpt 12 54 100 20 'Daily run time:' | Out-Null
$dtpTime = New-Ctl 'DateTimePicker' $gOpt 112 50 75 23
$dtpTime.Format = 'Custom'
$dtpTime.CustomFormat = 'HH:mm'
$dtpTime.ShowUpDown = $true
New-Ctl 'Label' $gOpt 215 54 90 20 'Copy threads:' | Out-Null
$numThreads = New-Ctl 'NumericUpDown' $gOpt 305 50 55 23
$numThreads.Minimum = 1
$numThreads.Maximum = 32
$numThreads.Value = 8
New-Ctl 'Label' $gOpt 380 54 385 20 'The backup only adds and updates on the NAS - it never deletes.' | Out-Null
$btnPatterns = New-Ctl 'Button' $gOpt 772 49 95 25 'Installers...'
$cbCaches = New-Ctl 'CheckBox' $gOpt 12 80 300 22 'Back up AI caches (Hugging Face, PyTorch)'
$cbCards  = New-Ctl 'CheckBox' $gOpt 320 80 220 22 'Save model cards (LM Studio)'
$cbSums   = New-Ctl 'CheckBox' $gOpt 550 80 310 22 'Keep checksums (for Verify NAS files)'
$tips.SetToolTip($cbCaches, 'Models that ComfyUI custom nodes and Python tools download silently on first use. Needed to work offline. Login tokens are never copied.')
$tips.SetToolTip($cbCards, 'Saves each model''s Hugging Face page (licence, prompt format, settings) as MODEL_CARD.md on the NAS.')
$tips.SetToolTip($cbSums, 'Keeps a SHA-256 of every backed-up model file so corruption on the NAS can be detected. Up to 60 min per run; continues next run.')
$tips.SetToolTip($btnPatterns, 'Which installer files to save from the folder above (built-in list + your own patterns).')
$btnPatterns.Add_Click({
    $builtIn = ($script:DefaultPatterns -join ', ')
    $current = ($script:InstallerPatterns -join ', ')
    $prompt = "Installers saved automatically (built-in):`r`n$builtIn`r`n`r`n" +
              "Add your own name patterns, separated by commas. * matches anything.`r`n" +
              "Example:  kimi_*.exe, Cline_*.exe"
    $ans = [Microsoft.VisualBasic.Interaction]::InputBox($prompt, "$AppTitle - installers", $current)
    if ($ans -eq '' -and $current -ne '') {
        $r = Show-Msg 'Remove all your extra installer patterns? (The built-in ones stay.)' 'Question' 'YesNo'
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }
    }
    $script:InstallerPatterns = @($ans -split '[,;]' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    $tbOut.AppendText("Extra installer patterns: $(if ($script:InstallerPatterns.Count) { $script:InstallerPatterns -join ', ' } else { '(none)' }). Click Save settings to keep them.`r`n")
})

# Action buttons
$y = 648
$btnDetect  = New-Ctl 'Button' $form 10  $y 100 30 'Auto-detect'
$btnSave    = New-Ctl 'Button' $form 115 $y 100 30 'Save settings'
$btnDry     = New-Ctl 'Button' $form 230 $y 90  30 'Dry run'
$btnRun     = New-Ctl 'Button' $form 325 $y 105 30 'Back up now'
$btnStop    = New-Ctl 'Button' $form 435 $y 70  30 'Stop'
$btnInstall = New-Ctl 'Button' $form 520 $y 120 30 'Install schedule'
$btnRemove  = New-Ctl 'Button' $form 645 $y 120 30 'Remove schedule'
$btnRestore = New-Ctl 'Button' $form 770 $y 120 30 'Restore from NAS...'
$btnStop.Enabled = $false
$tips.SetToolTip($btnDetect, 'Fill the folder boxes with what this PC actually has (does not save).')
$tips.SetToolTip($btnDry, 'Show what would be copied. Copies nothing.')
$tips.SetToolTip($btnRestore, 'Copy backed-up models from the NAS to this PC (no internet needed).')
$tips.SetToolTip($btnInstall, 'Run automatically at logon and every day at the time above. Asks for administrator approval.')

$lblStatus = New-Ctl 'Label' $form 10 684 880 20 'Schedule: checking...'

$tbOut = New-Ctl 'TextBox' $form 10 706 880 112 ''
$tbOut.Multiline = $true
$tbOut.ReadOnly = $true
$tbOut.ScrollBars = 'Vertical'
$tbOut.Font = New-Object System.Drawing.Font('Consolas', 9)

$btnLog   = New-Ctl 'Button' $form 10  824 120 28 'Open this PC''s log'
$btnNas   = New-Ctl 'Button' $form 135 824 120 28 'Open NAS folder'
$btnInv   = New-Ctl 'Button' $form 260 824 120 28 'Open inventory'
$btnClose = New-Ctl 'Button' $form 790 824 100 28 'Close'
$btnVerify = New-Ctl 'Button' $form 385 824 130 28 'Verify NAS files'
$tips.SetToolTip($btnVerify, 'Re-reads every backed-up model file on the NAS and checks it against its checksum. Can take an hour or more.')

# ---------------------------------------------------------------
# Settings <-> form
# ---------------------------------------------------------------
function Set-ListItems($list, $items) {
    $list.Items.Clear()
    foreach ($i in @($items)) { if ($i) { [void]$list.Items.Add([string]$i) } }
}

function Set-FormFromState($st, [switch]$PathsOnly) {
    $s = $st.Settings
    $d = $st.Detected
    if (-not $PathsOnly) {
        $tbNas.Text       = [string]$s.NasRoot
        $cbLms.Checked    = [bool]$s.BackupLMStudio
        $cbOll.Checked    = [bool]$s.BackupOllama
        $cbCmf.Checked    = [bool]$s.BackupComfyUI
        $cbFull.Checked   = [bool]$s.ComfyFullInstall
        $cbOut.Checked    = [bool]$s.ComfyBackupOutputs
        $cbInst.Checked   = [bool]$s.BackupInstallers
        $tbInstSrc.Text   = if ($s.InstallersSource) { [string]$s.InstallersSource } else { [string]$d.Downloads }
        $t = [int]$s.Threads
        if ($t -lt 1) { $t = 8 }
        $numThreads.Value = [Math]::Min(32, $t)
        try { $dtpTime.Value = [datetime]::ParseExact([string]$s.DailyTime, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture) }
        catch { $dtpTime.Value = [datetime]::Today.AddHours(3) }
        Set-ListItems $lbExtra $s.ExtraFolders
        $cbCaches.Checked = [bool]$s.BackupCaches
        $cbCards.Checked  = [bool]$s.SaveModelCards
        $cbSums.Checked   = [bool]$s.KeepChecksums
        if ([int]$s.ChecksumMinutesPerRun -gt 0) { $script:ChecksumMinutes = [int]$s.ChecksumMinutesPerRun }
        $script:InstallerPatterns = @(@($s.InstallerPatterns) | Where-Object { $_ } | ForEach-Object { [string]$_ })
        $script:DefaultPatterns   = @(@($st.DefaultInstallerPatterns) | Where-Object { $_ } | ForEach-Object { [string]$_ })
    }
    $tbLmsHome.Text   = if (-not $PathsOnly -and $s.LmsHome)              { [string]$s.LmsHome }              else { [string]$d.LmsHome }
    $tbLmsModels.Text = if (-not $PathsOnly -and $s.LmsModelsOverride)    { [string]$s.LmsModelsOverride }    else { [string]$d.LmsModels }
    $tbOllModels.Text = if (-not $PathsOnly -and $s.OllamaModelsOverride) { [string]$s.OllamaModelsOverride } else { [string]$d.OllamaModels }
    $roots = @($s.ComfyRoots | Where-Object { $_ })
    if ($PathsOnly -or $roots.Count -eq 0) { $roots = @($d.ComfyRoots | Where-Object { $_ }) }
    Set-ListItems $lbCmf $roots
}

function Get-FormSettings {
    return [ordered]@{
        NasRoot              = $tbNas.Text.Trim()
        DailyTime            = $dtpTime.Value.ToString('HH:mm')
        BackupLMStudio       = $cbLms.Checked
        BackupOllama         = $cbOll.Checked
        BackupComfyUI        = $cbCmf.Checked
        LmsHome              = $tbLmsHome.Text.Trim()
        LmsModelsOverride    = $tbLmsModels.Text.Trim()
        OllamaModelsOverride = $tbOllModels.Text.Trim()
        ComfyRoots           = [string[]]@($lbCmf.Items | ForEach-Object { [string]$_ })
        ComfyFullInstall     = $cbFull.Checked
        ComfyBackupOutputs   = $cbOut.Checked
        BackupInstallers     = $cbInst.Checked
        InstallersSource     = $tbInstSrc.Text.Trim()
        InstallerPatterns    = [string[]]$script:InstallerPatterns
        ExtraFolders         = [string[]]@($lbExtra.Items | ForEach-Object { [string]$_ })
        Threads              = [int]$numThreads.Value
        BackupCaches         = $cbCaches.Checked
        SaveModelCards       = $cbCards.Checked
        KeepChecksums        = $cbSums.Checked
        ChecksumMinutesPerRun = [int]$script:ChecksumMinutes
    }
}

function Save-Settings([switch]$Quiet) {
    $s = Get-FormSettings
    if (-not $s.NasRoot) { Show-Msg 'Enter the NAS folder first.' 'Warning' | Out-Null; return $false }
    if ($s.NasRoot -match '^[A-Za-z]:') {
        $r = Show-Msg ("The NAS folder uses a drive letter ($($s.NasRoot.Substring(0,2))).`r`n`r`n" +
            "Scheduled runs usually cannot see mapped drives, so automatic backups may skip.`r`n" +
            "Use the network path instead, e.g. \\192.168.1.50\Local_AI_models`r`n`r`nSave anyway?") 'Warning' 'YesNo'
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return $false }
    }
    try {
        ($s | ConvertTo-Json -Depth 4) | Set-Content -LiteralPath $ConfigPath -Encoding UTF8
    } catch {
        Show-Msg "Could not save settings to:`r`n$ConfigPath`r`n`r`n$($_.Exception.Message)" 'Error' | Out-Null
        return $false
    }
    if (-not $Quiet) { $tbOut.AppendText("Settings saved to $ConfigPath`r`n") }
    Update-TaskStatus
    return $true
}

# ---------------------------------------------------------------
# Scheduled task status
# ---------------------------------------------------------------
function Format-Result($code) {
    switch ([int64]$code) {
        0       { 'OK' }
        1       { 'finished with errors' }
        2       { 'NAS not reachable' }
        267009  { 'running' }
        267011  { 'not run yet' }
        default { "code $code" }
    }
}

function Update-TaskStatus {
    try {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $i = $t | Get-ScheduledTaskInfo
        $last = if ($i.LastRunTime -and $i.LastRunTime.Year -gt 2000) {
            $i.LastRunTime.ToString('dd/MM HH:mm') + ' (' + (Format-Result $i.LastTaskResult) + ')'
        } else { 'never' }
        $next = if ($i.NextRunTime -and $i.NextRunTime.Year -gt 2000) { $i.NextRunTime.ToString('dd/MM HH:mm') } else { '-' }
        $daily = $t.Triggers | Where-Object { $_.CimClass.CimClassName -eq 'MSFT_TaskDailyTrigger' } | Select-Object -First 1
        $dailyTxt = '?'
        if ($daily -and $daily.StartBoundary) { try { $dailyTxt = ([datetime]$daily.StartBoundary).ToString('HH:mm') } catch {} }
        $txt = "Schedule: ON - daily at $dailyTxt and at logon  |  last run: $last  |  next: $next"
        if ($dailyTxt -ne '?' -and $dailyTxt -ne $dtpTime.Value.ToString('HH:mm')) {
            $txt += '  |  click Install schedule to apply the new time'
        }
        $lblStatus.Text = $txt
        $lblStatus.ForeColor = $Brand.Text
    } catch {
        $lblStatus.Text = 'Schedule: OFF - click Install schedule to back up automatically.'
        $lblStatus.ForeColor = $Brand.Orange
    }
}

# ---------------------------------------------------------------
# Running the backup (in a hidden PowerShell, output shown live)
# ---------------------------------------------------------------
function Set-Busy([bool]$busy) {
    foreach ($b in @($btnDetect, $btnSave, $btnDry, $btnRun, $btnInstall, $btnRemove, $btnRestore, $btnVerify)) { $b.Enabled = -not $busy }
    $btnStop.Enabled = $busy
}

function Start-Run([string]$mode, [string]$label) {
    if ($script:Proc -and -not $script:Proc.HasExited) { return }
    if (-not (Save-Settings -Quiet)) { return }
    $script:RunFile = Join-Path $env:TEMP ('ai-nas-sync-' + [guid]::NewGuid().ToString('N') + '.log')
    $cmd = "& '" + $ScriptPath.Replace("'", "''") + "' $mode *> '" + $script:RunFile.Replace("'", "''") + "'; exit `$LASTEXITCODE"
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $psi.Arguments = "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $enc"
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $script:RunHeader = ">>> $label started $(Get-Date -Format 'HH:mm:ss')`r`n"
    $script:LastLen = -1
    $tbOut.Text = $script:RunHeader
    $script:Proc = [System.Diagnostics.Process]::Start($psi)
    Set-Busy $true
    $timer.Start()
}

function Update-Output {
    $txt = $null
    if ($script:RunFile -and (Test-Path -LiteralPath $script:RunFile)) {
        try {
            $fs = [System.IO.File]::Open($script:RunFile, 'Open', 'Read', 'ReadWrite')
            $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8, $true)
            $txt = $sr.ReadToEnd()
            $sr.Close(); $fs.Close()
        } catch { $txt = $null }
    }
    if ($null -ne $txt -and $txt.Length -ne $script:LastLen) {
        $script:LastLen = $txt.Length
        $tbOut.Text = $script:RunHeader + $txt
        $tbOut.SelectionStart = $tbOut.TextLength
        $tbOut.ScrollToCaret()
    }
    if ($script:Proc -and $script:Proc.HasExited) {
        $timer.Stop()
        $code = $script:Proc.ExitCode
        $msg = switch ($code) {
            0       { 'Finished OK.' }
            1       { 'Finished with problems - see the lines above or click "Open this PC''s log".' }
            3       { 'Nothing to do yet (see the message above).' }
            2       { 'NAS not reachable - check the NAS folder, that the NAS is on, and the saved login (Test button).' }
            default { "Stopped (exit code $code)." }
        }
        $tbOut.AppendText("`r`n>>> $msg`r`n")
        $script:Proc = $null
        try { Remove-Item -LiteralPath $script:RunFile -ErrorAction SilentlyContinue } catch {}
        if ($script:RestoreListFile) {
            try { Remove-Item -LiteralPath $script:RestoreListFile -ErrorAction SilentlyContinue } catch {}
            $script:RestoreListFile = $null
        }
        Set-Busy $false
        Update-TaskStatus
    }
}

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 700
$timer.Add_Tick({ Update-Output })

# ---------------------------------------------------------------
# Restore from NAS window
# ---------------------------------------------------------------
function Get-DirSize([string]$p) {
    if (-not $p -or -not (Test-Path -LiteralPath $p)) { return [double]0 }
    $m = Get-ChildItem -LiteralPath $p -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum
    return [double]$m.Sum
}

function Get-RelPath([string]$full, [string]$base) {
    $b = $base.TrimEnd('\') + '\'
    if ($full.StartsWith($b, [StringComparison]::OrdinalIgnoreCase)) { return $full.Substring($b.Length) }
    return $full
}

# Completeness status from the last backup's inventory.csv (Status column).
function Get-NasStatusMap([string]$nas) {
    $map = @{}
    $ip = Join-Path $nas 'inventory.csv'
    if (-not (Test-Path -LiteralPath $ip)) { return $map }
    foreach ($r in (Import-Csv -LiteralPath $ip)) {
        if (-not $r.Status) { continue }
        $k = $null
        switch ($r.App) {
            'LM Studio' { $k = 'lms|' + ($r.Group + '\' + $r.Model).ToLower() }
            'Ollama'    { $k = 'oll|' + ([string]$r.Model).ToLower() }
            'ComfyUI'   { $rp = [string]$r.Path; if ($rp -like 'ComfyUI\models\*') { $k = 'cmf|' + $rp.Substring(15).ToLower() } }
        }
        if (-not $k) { continue }
        if (-not $map.ContainsKey($k) -or $r.Status -notlike 'complete*') { $map[$k] = [string]$r.Status }   # a problem wins over 'complete'
    }
    return $map
}

function Get-ShortStatus([string]$s) {
    if (-not $s) { return 'not checked' }
    if ($s -like 'complete*') { return 'complete' }
    return ($s -split ':')[0]
}

function Get-NasModelList([string]$nas, [string]$lmsDest, [string]$ollDest, [string]$cmfDest) {
    $list = New-Object System.Collections.Generic.List[object]
    $nasStatus = Get-NasStatusMap $nas

    # LM Studio: one entry per publisher\model folder
    $base = Join-Path $nas 'LM_Studio\models'
    if (Test-Path -LiteralPath $base) {
        foreach ($pub in (Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue)) {
            foreach ($mod in (Get-ChildItem -LiteralPath $pub.FullName -Directory -ErrorAction SilentlyContinue)) {
                $rel = $pub.Name + '\' + $mod.Name
                $size = Get-DirSize $mod.FullName
                $local = if ($lmsDest) { Get-DirSize (Join-Path $lmsDest $rel) } else { 0 }
                $st = if ($local -le 0) { 'no' } elseif ($local -ge $size) { 'yes' } else { 'incomplete' }
                $list.Add([pscustomobject]@{ App = 'LM Studio'; Name = $rel; Rel = $rel; Size = $size; Status = $st; Checked = $false
                                             NasStatus = [string]$nasStatus['lms|' + $rel.ToLower()] })
            }
        }
    }

    # Ollama: one entry per manifest (model:tag)
    $mbase = Join-Path $nas 'Ollama\models\manifests'
    if (Test-Path -LiteralPath $mbase) {
        foreach ($f in (Get-ChildItem -LiteralPath $mbase -Recurse -File -ErrorAction SilentlyContinue)) {
            try {
                $m = Get-Content -LiteralPath $f.FullName -Raw | ConvertFrom-Json
                $size = [double]0
                foreach ($l in @($m.layers)) { if ($l.size) { $size += [double]$l.size } }
                if ($m.config.size) { $size += [double]$m.config.size }
                $rel = Get-RelPath $f.FullName $mbase
                $p = $rel.Split('\')
                $name = if ($p.Count -ge 4 -and $p[0] -eq 'registry.ollama.ai' -and $p[1] -eq 'library') { "$($p[2]):$($p[3])" }
                        elseif ($p.Count -ge 2) { ($p[0..($p.Count - 2)] -join '/') + ':' + $p[-1] } else { $rel }
                $st = if ($ollDest -and (Test-Path -LiteralPath (Join-Path $ollDest ('manifests\' + $rel)))) { 'yes' } else { 'no' }
                $list.Add([pscustomobject]@{ App = 'Ollama'; Name = $name; Rel = $rel; Size = $size; Status = $st; Checked = $false
                                             NasStatus = [string]$nasStatus['oll|' + $name.ToLower()] })
            } catch {}
        }
    }

    # ComfyUI: one entry per model file (category\file)
    $cbase = Join-Path $nas 'ComfyUI\models'
    if (Test-Path -LiteralPath $cbase) {
        $exts = @('.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.bin', '.gguf', '.onnx')
        # (-Include is ignored together with -LiteralPath, so filter by extension here)
        foreach ($f in @(Get-ChildItem -LiteralPath $cbase -Recurse -File -ErrorAction SilentlyContinue | Where-Object { $exts -contains $_.Extension.ToLower() })) {
            $rel = Get-RelPath $f.FullName $cbase
            $st = 'no'
            if ($cmfDest) {
                $lp = Join-Path $cmfDest ('models\' + $rel)
                if (Test-Path -LiteralPath $lp) { $st = if ((Get-Item -LiteralPath $lp).Length -ge $f.Length) { 'yes' } else { 'incomplete' } }
            }
            $list.Add([pscustomobject]@{ App = 'ComfyUI'; Name = $rel; Rel = $rel; Size = [double]$f.Length; Status = $st; Checked = $false
                                         NasStatus = [string]$nasStatus['cmf|' + $rel.ToLower()] })
        }
    }
    return ($list | Sort-Object App, Name)
}

$dlg = New-Object System.Windows.Forms.Form
$dlg.Text = "Restore from NAS to $env:COMPUTERNAME"
$dlg.ClientSize = New-Object System.Drawing.Size(900, 678)
$dlg.StartPosition = 'CenterParent'
$dlg.FormBorderStyle = 'FixedSingle'
$dlg.MaximizeBox = $false
$dlg.MinimizeBox = $false
$dlg.Font = $form.Font
$dlg.AutoScaleMode = 'Dpi'
if ($script:BrandIcon) { $dlg.Icon = $script:BrandIcon }

$gDest = New-Ctl 'GroupBox' $dlg 10 8 880 112 'Restore to (folders on this PC)'
$tbRLms = Add-PathRow $gDest 22 'LM Studio models:' 'Where LM Studio keeps models on this PC'
$tbROll = Add-PathRow $gDest 50 'Ollama models:' 'Where Ollama keeps models on this PC (contains blobs and manifests)'
$tbRCmf = Add-PathRow $gDest 78 'ComfyUI folder:' 'The ComfyUI folder on this PC (the one containing models and custom_nodes)'

New-Ctl 'Label' $dlg 12 132 50 20 'Search:' | Out-Null
$tbRFilter = New-Ctl 'TextBox' $dlg 62 128 260 23 ''
$cbRMissing = New-Ctl 'CheckBox' $dlg 340 129 330 22 'Only show models missing or incomplete here'
$btnRScan = New-Ctl 'Button' $dlg 790 126 100 27 'Rescan'
$tips.SetToolTip($btnRScan, 'Read the NAS again and re-check what is already on this PC (use after changing a folder above).')

$lvR = New-Ctl 'ListView' $dlg 10 160 880 330
$lvR.View = 'Details'
$lvR.CheckBoxes = $true
$lvR.FullRowSelect = $true
$lvR.GridLines = $true
[void]$lvR.Columns.Add('App', 90)
$lvR.ShowItemToolTips = $true
[void]$lvR.Columns.Add('Model', 450)
[void]$lvR.Columns.Add('Size', 90, [System.Windows.Forms.HorizontalAlignment]::Right)
[void]$lvR.Columns.Add('Backup', 110)
[void]$lvR.Columns.Add('On this PC', 90)

$btnRAll  = New-Ctl 'Button' $dlg 10 498 120 27 'Tick all shown'
$btnRNone = New-Ctl 'Button' $dlg 135 498 100 27 'Untick all'
$lblRSel  = New-Ctl 'Label' $dlg 250 503 640 20 'Selected: nothing'

$cbRRt  = New-Ctl 'CheckBox' $dlg 12 534 470 22 'Also restore LM Studio runtimes (needed to load models offline) from:'
$cmbRRt = New-Ctl 'ComboBox' $dlg 485 533 200 23
$cmbRRt.DropDownStyle = 'DropDownList'

$cbRCache = New-Ctl 'CheckBox' $dlg 12 560 600 22 'Also restore AI caches (Hugging Face, PyTorch) - models tools download silently'
$lblRNote = New-Ctl 'Label' $dlg 12 590 740 36 ("New PC? Install the apps first from the NAS installers folder. Existing newer files are kept and " +
    "nothing is deleted. Restart Ollama afterwards to see restored Ollama models.")
$btnRInst = New-Ctl 'Button' $dlg 760 590 130 27 'Open installers'

$btnRGo     = New-Ctl 'Button' $dlg 640 636 140 32 'Restore selected'
$btnRCancel = New-Ctl 'Button' $dlg 790 636 100 32 'Cancel'
$dlg.CancelButton = $btnRCancel

function Format-Size([double]$b) {
    if ($b -ge 1GB) { return ('{0:N2} GB' -f ($b / 1GB)) }
    return ('{0:N0} MB' -f ($b / 1MB))
}

function Update-RestoreSelection {
    $sel = @($script:RItems | Where-Object { $_.Checked })
    $sum = [double]0
    foreach ($i in $sel) { $sum += $i.Size }
    $lblRSel.Text = if ($sel.Count -eq 0) { 'Selected: nothing' } else { "Selected: $($sel.Count) model(s), $(Format-Size $sum)" }
}

function Update-RestoreList {
    $script:Populating = $true
    $lvR.BeginUpdate()
    $lvR.Items.Clear()
    $f = $tbRFilter.Text.Trim()
    foreach ($it in $script:RItems) {
        if ($cbRMissing.Checked -and $it.Status -eq 'yes') { continue }
        if ($f -and ($it.Name -notlike "*$f*") -and ($it.App -notlike "*$f*")) { continue }
        $li = New-Object System.Windows.Forms.ListViewItem($it.App)
        [void]$li.SubItems.Add($it.Name)
        [void]$li.SubItems.Add((Format-Size $it.Size))
        [void]$li.SubItems.Add((Get-ShortStatus $it.NasStatus))
        [void]$li.SubItems.Add($it.Status)
        $li.ToolTipText = if ($it.NasStatus) { "Backup: $($it.NasStatus)" } else { 'Backup: not checked yet (run a backup to update the inventory)' }
        if ($it.Status -eq 'yes') { $li.ForeColor = $Brand.Muted }
        if ($it.NasStatus -and $it.NasStatus -notlike 'complete*') { $li.ForeColor = $Brand.Orange }
        $li.Tag = $it
        $li.Checked = [bool]$it.Checked
        [void]$lvR.Items.Add($li)
    }
    $lvR.EndUpdate()
    $script:Populating = $false
    Update-RestoreSelection
}

function Invoke-RestoreScan {
    $nas = $tbNas.Text.Trim()
    $dlg.Cursor = [System.Windows.Forms.Cursors]::WaitCursor
    $lblRSel.Text = 'Reading the NAS...'
    $dlg.Refresh()
    try {
        $script:RItems = @(Get-NasModelList $nas $tbRLms.Text.Trim() $tbROll.Text.Trim() $tbRCmf.Text.Trim())
    } catch {
        $script:RItems = @()
        Show-Msg "Could not read the NAS:`r`n$($_.Exception.Message)" 'Error' | Out-Null
    }
    $cmbRRt.Items.Clear()
    $mdir = Join-Path $nas 'machines'
    if (Test-Path -LiteralPath $mdir) {
        foreach ($m in (Get-ChildItem -LiteralPath $mdir -Directory -ErrorAction SilentlyContinue)) {
            if (Test-Path -LiteralPath (Join-Path $m.FullName 'LM_Studio\extensions')) { [void]$cmbRRt.Items.Add($m.Name) }
        }
    }
    if ($cmbRRt.Items.Count -gt 0) {
        $idx = $cmbRRt.Items.IndexOf($env:COMPUTERNAME)
        $cmbRRt.SelectedIndex = if ($idx -ge 0) { $idx } else { 0 }
        $cbRRt.Enabled = $true
    } else {
        $cbRRt.Checked = $false
        $cbRRt.Enabled = $false
    }
    $hasCaches = (Test-Path -LiteralPath (Join-Path $nas 'Caches\huggingface')) -or (Test-Path -LiteralPath (Join-Path $nas 'Caches\torch'))
    $cbRCache.Enabled = $hasCaches
    if (-not $hasCaches) { $cbRCache.Checked = $false }
    $dlg.Cursor = [System.Windows.Forms.Cursors]::Default
    Update-RestoreList
    if ($script:RItems.Count -eq 0) { $lblRSel.Text = 'No backed-up models found on the NAS yet.' }
}

# Scan the NAS each time the window opens (after it is visible, so the user sees it working).
$dlg.Add_VisibleChanged({ if ($dlg.Visible) { Invoke-RestoreScan } })

$lvR.Add_ItemChecked({
    if ($script:Populating) { return }
    $_.Item.Tag.Checked = $_.Item.Checked
    Update-RestoreSelection
})
$tbRFilter.Add_TextChanged({ Update-RestoreList })
$cbRMissing.Add_CheckedChanged({ Update-RestoreList })
$btnRScan.Add_Click({ Invoke-RestoreScan })
$btnRAll.Add_Click({
    foreach ($li in $lvR.Items) { $li.Checked = $true }
})
$btnRNone.Add_Click({
    foreach ($it in $script:RItems) { $it.Checked = $false }
    Update-RestoreList
})
$btnRInst.Add_Click({
    $p = Join-Path $tbNas.Text.Trim() 'installers'
    if (Test-Path -LiteralPath $p) { Invoke-Item -LiteralPath $p } else { Show-Msg "No installers folder yet at:`r`n$p" | Out-Null }
})
$btnRCancel.Add_Click({ $dlg.DialogResult = [System.Windows.Forms.DialogResult]::Cancel })

$btnRGo.Add_Click({
    $nas = $tbNas.Text.Trim()
    $sel = @($script:RItems | Where-Object { $_.Checked })
    $wantRt = $cbRRt.Checked -and $cmbRRt.SelectedItem
    $wantCache = $cbRCache.Checked -and $cbRCache.Enabled
    if ($sel.Count -eq 0 -and -not $wantRt -and -not $wantCache) { Show-Msg 'Tick at least one model to restore.' | Out-Null; return }

    $dests = @{ 'LM Studio' = $tbRLms.Text.Trim(); 'Ollama' = $tbROll.Text.Trim(); 'ComfyUI' = $tbRCmf.Text.Trim() }
    foreach ($app in @($sel | ForEach-Object { $_.App } | Select-Object -Unique)) {
        if (-not $dests[$app]) { Show-Msg "Choose the $app folder on this PC first (top of this window)." 'Warning' | Out-Null; return }
    }
    if ($wantRt -and -not $tbLmsHome.Text.Trim()) { Show-Msg 'Set the LM Studio data folder in the main window first.' 'Warning' | Out-Null; return }

    $items = New-Object System.Collections.Generic.List[object]
    $need = @{}   # bytes needed per drive letter
    foreach ($it in $sel) {
        switch ($it.App) {
            'LM Studio' {
                $dest = Join-Path $dests['LM Studio'] $it.Rel
                $items.Add([ordered]@{ Kind = 'dir'; Label = "LM Studio $($it.Name)"; Source = (Join-Path $nas ('LM_Studio\models\' + $it.Rel)); Dest = $dest })
            }
            'Ollama' {
                $dest = $dests['Ollama']
                $items.Add([ordered]@{ Kind = 'ollama'; Label = "Ollama $($it.Name)"; Source = (Join-Path $nas 'Ollama\models'); Rel = $it.Rel; Dest = $dest })
            }
            'ComfyUI' {
                $dest = Join-Path $dests['ComfyUI'] ('models\' + $it.Rel)
                $items.Add([ordered]@{ Kind = 'file'; Label = "ComfyUI $($it.Name)"; Source = (Join-Path $nas ('ComfyUI\models\' + $it.Rel)); Dest = $dest })
            }
        }
        if ($dest -match '^([A-Za-z]):') {
            $d = $Matches[1].ToUpper()
            if (-not $need.ContainsKey($d)) { $need[$d] = [double]0 }
            if ($it.Status -ne 'yes') { $need[$d] += $it.Size }
        }
    }
    if ($wantRt) {
        $mName = [string]$cmbRRt.SelectedItem
        $items.Add([ordered]@{ Kind = 'dir'; Label = "LM Studio runtimes (from $mName)";
                               Source = (Join-Path $nas "machines\$mName\LM_Studio\extensions");
                               Dest = (Join-Path $tbLmsHome.Text.Trim() 'extensions') })
    }

    if ($wantCache) {
        $hfHome = if ($script:State -and $script:State.Detected.HfHome) { [string]$script:State.Detected.HfHome } else { Join-Path $env:USERPROFILE '.cache\huggingface' }
        $thHome = if ($script:State -and $script:State.Detected.TorchHome) { [string]$script:State.Detected.TorchHome } else { Join-Path $env:USERPROFILE '.cache\torch' }
        $items.Add([ordered]@{ Kind = 'dir'; Label = 'Hugging Face cache'; Source = (Join-Path $nas 'Caches\huggingface'); Dest = $hfHome })
        $items.Add([ordered]@{ Kind = 'dir'; Label = 'PyTorch cache'; Source = (Join-Path $nas 'Caches\torch'); Dest = $thHome })
    }

    # Enough free space?
    foreach ($d in $need.Keys) {
        $drv = Get-PSDrive -Name $d -ErrorAction SilentlyContinue
        if ($drv -and $drv.Free -lt $need[$d]) {
            Show-Msg ("Not enough free space on drive ${d}:`r`n`r`nNeeded: $(Format-Size $need[$d])`r`nFree:   $(Format-Size $drv.Free)`r`n`r`n" +
                      'Untick some models or choose a folder on another drive.') 'Warning' | Out-Null
            return
        }
    }

    $total = [double]0
    foreach ($it in $sel) { $total += $it.Size }
    $what = "$($sel.Count) model(s), $(Format-Size $total)"
    if ($wantRt) { $what += ' + LM Studio runtimes' }
    if ($wantCache) { $what += ' + AI caches' }
    $broken = @($sel | Where-Object { $_.NasStatus -and $_.NasStatus -notlike 'complete*' })
    $warn = ''
    if ($broken.Count) {
        $warn = "`r`n`r`nWarning: $($broken.Count) of these are incomplete on the NAS and may not work:`r`n" +
                (($broken | Select-Object -First 5 | ForEach-Object { " - $($_.Name)" }) -join "`r`n") +
                "`r`nDownload those again from Hugging Face if you can."
    }
    $r = Show-Msg "Restore $what from the NAS to this PC?`r`n`r`nNothing on this PC or the NAS is deleted.$warn" 'Question' 'YesNo'
    if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }

    $script:RestoreListFile = Join-Path $env:TEMP ('ai-nas-restore-' + [guid]::NewGuid().ToString('N') + '.json')
    try {
        (@{ Items = [object[]]$items.ToArray() } | ConvertTo-Json -Depth 5) | Set-Content -LiteralPath $script:RestoreListFile -Encoding UTF8
    } catch {
        Show-Msg "Could not prepare the restore:`r`n$($_.Exception.Message)" 'Error' | Out-Null
        $script:RestoreListFile = $null
        return
    }
    $dlg.DialogResult = [System.Windows.Forms.DialogResult]::OK
})

function Open-Restore {
    $nas = $tbNas.Text.Trim()
    $form.Cursor = [System.Windows.Forms.Cursors]::WaitCursor
    $ok = $false
    try { $ok = $nas -and (Test-Path -LiteralPath $nas) } catch {}
    $form.Cursor = [System.Windows.Forms.Cursors]::Default
    if (-not $ok) { Show-Msg "Can't reach the NAS folder:`r`n$nas`r`n`r`nCheck it with the Test button first." 'Warning' | Out-Null; return }

    $tbRLms.Text = $tbLmsModels.Text.Trim()
    $tbROll.Text = $tbOllModels.Text.Trim()
    $tbRCmf.Text = if ($lbCmf.Items.Count -gt 0) { [string]$lbCmf.Items[0] } else { '' }
    $tbRFilter.Text = ''
    $script:DialogOwner = $dlg
    $script:RItems = @()
    $script:RestoreListFile = $null
    Update-RestoreList
    $res = $dlg.ShowDialog($form)   # the NAS is scanned as soon as the window appears (VisibleChanged)
    $script:DialogOwner = $null
    if ($res -eq [System.Windows.Forms.DialogResult]::OK -and $script:RestoreListFile) {
        $mode = "-Restore -RestoreList '" + $script:RestoreListFile.Replace("'", "''") + "'"
        Start-Run $mode 'Restore from NAS'
    }
}

# ---------------------------------------------------------------
# Events
# ---------------------------------------------------------------
$btnNasBrowse.Add_Click({
    $p = Select-Folder '' 'Choose the NAS folder (open Network > your NAS > the share)'
    if ($p) { $tbNas.Text = $p }
})

$btnNasTest.Add_Click({
    $nas = $tbNas.Text.Trim()
    if (-not $nas) { return }
    $form.Cursor = [System.Windows.Forms.Cursors]::WaitCursor
    $ok = $false
    try { $ok = Test-Path -LiteralPath $nas } catch {}
    $form.Cursor = [System.Windows.Forms.Cursors]::Default
    if ($ok) {
        Show-Msg "Connected: $nas is reachable." | Out-Null
    } else {
        $nasHost = if ($nas -match '^\\\\([^\\]+)') { $Matches[1] } else { '<nas-address>' }
        Show-Msg ("Can't reach $nas.`r`n`r`nCheck that the NAS is on and the path is right.`r`n" +
                  "If the NAS needs a login, save it once in PowerShell:`r`n`r`n" +
                  "    cmdkey /add:$nasHost /user:YOUR_NAS_USER /pass`r`n`r`n" +
                  "(replace YOUR_NAS_USER with your real NAS username)") 'Warning' | Out-Null
    }
})

$btnDetect.Add_Click({
    $form.Cursor = [System.Windows.Forms.Cursors]::WaitCursor
    try {
        $script:State = Get-ScriptState
        Set-FormFromState $script:State -PathsOnly
        $tbOut.AppendText("Auto-detected folders filled in. Click Save settings to keep them.`r`n")
    } catch { Show-Msg $_.Exception.Message 'Error' | Out-Null }
    $form.Cursor = [System.Windows.Forms.Cursors]::Default
})

$btnSave.Add_Click({ [void](Save-Settings) })
$btnDry.Add_Click({ Start-Run '-WhatIf' 'Dry run' })
$btnRun.Add_Click({ Start-Run '' 'Backup' })

$btnStop.Add_Click({
    if ($script:Proc -and -not $script:Proc.HasExited) {
        # /T also stops the robocopy copies started by the backup
        & taskkill.exe /PID $script:Proc.Id /T /F | Out-Null
        $tbOut.AppendText("`r`n>>> Stop requested. Run again later to resume where it stopped.`r`n")
    }
})

$btnInstall.Add_Click({
    if (-not (Save-Settings -Quiet)) { return }
    try {
        Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -WindowStyle Hidden `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $ScriptPath + '"'), '-Install')
        $tbOut.AppendText("Schedule installed (daily at $($dtpTime.Value.ToString('HH:mm')) and at logon).`r`n")
    } catch {
        Show-Msg 'The schedule was not installed (administrator approval was cancelled).' 'Warning' | Out-Null
    }
    Update-TaskStatus
})

$btnRemove.Add_Click({
    $r = Show-Msg 'Remove the automatic backup schedule from this PC? (Nothing on the NAS is deleted.)' 'Question' 'YesNo'
    if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { return }
    try {
        Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -WindowStyle Hidden `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $ScriptPath + '"'), '-Uninstall')
        $tbOut.AppendText("Schedule removed.`r`n")
    } catch {
        Show-Msg 'The schedule was not removed (administrator approval was cancelled).' 'Warning' | Out-Null
    }
    Update-TaskStatus
})

function Open-NasPath([string]$rel, [string]$what) {
    $nas = $tbNas.Text.Trim()
    $p = if ($rel) { Join-Path $nas $rel } else { $nas }
    if ($nas -and (Test-Path -LiteralPath $p)) { Invoke-Item -LiteralPath $p }
    else { Show-Msg "No $what yet at:`r`n$p" | Out-Null }
}
$btnLog.Add_Click({ Open-NasPath ("logs\{0}_{1}.log" -f $env:COMPUTERNAME, (Get-Date -Format 'yyyy-MM')) 'log for this month' })
$btnNas.Add_Click({ Open-NasPath '' 'NAS folder' })
$btnInv.Add_Click({ Open-NasPath 'inventory.csv' 'inventory (it is created after the first real backup)' })
$btnClose.Add_Click({ $form.Close() })
$btnRestore.Add_Click({ Open-Restore })
$btnVerify.Add_Click({
    $r = Show-Msg ("Check every backed-up model file on the NAS against its saved checksum?`r`n`r`n" +
                   "This reads all the files over the network and can take an hour or more. You can stop it any time.") 'Question' 'YesNo'
    if ($r -eq [System.Windows.Forms.DialogResult]::Yes) { Start-Run '-Verify' 'Verify NAS files' }
})

$form.Add_FormClosing({
    if ($script:Proc -and -not $script:Proc.HasExited) {
        $r = Show-Msg 'A backup is still running. Close this window and let it carry on in the background?' 'Question' 'YesNo'
        if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { $_.Cancel = $true }
    }
})

$form.Add_Shown({
    $form.Cursor = [System.Windows.Forms.Cursors]::WaitCursor
    $tbOut.Text = "Reading settings and detecting folders...`r`n"
    $form.Refresh()
    try {
        $script:State = Get-ScriptState
        Set-FormFromState $script:State
        if ($script:State.ConfigError) {
            $tbOut.AppendText("Warning: the settings file could not be read ($($script:State.ConfigError)). Showing defaults.`r`n")
        } elseif ($script:State.ConfigExists) {
            $tbOut.AppendText("Loaded your saved settings.`r`n")
        } else {
            $tbOut.AppendText("No saved settings yet - showing defaults and auto-detected folders. Check them, then click Save settings.`r`n")
        }
    } catch {
        Show-Msg $_.Exception.Message 'Error' | Out-Null
    }
    Update-TaskStatus
    $form.Cursor = [System.Windows.Forms.Cursors]::Default
})

# ---------------------------------------------------------------
# Branded header and dark theme (applied after the layout is built)
# ---------------------------------------------------------------
# Extra shades for the modern look (derived from the brand dark background).
$Brand.Card   = Get-BrandColor '#122024'   # section cards
$Brand.Line   = Get-BrandColor '#25383E'   # subtle borders
$Brand.Raised = Get-BrandColor '#172A2F'   # secondary buttons
$Brand.Hover  = Get-BrandColor '#1F363C'

# Rounded-rectangle path for the section cards.
function New-RoundedPath([System.Drawing.Rectangle]$r, [int]$radius) {
    $d = $radius * 2
    $p = New-Object System.Drawing.Drawing2D.GraphicsPath
    $p.AddArc($r.X, $r.Y, $d, $d, 180, 90)
    $p.AddArc($r.Right - $d, $r.Y, $d, $d, 270, 90)
    $p.AddArc($r.Right - $d, $r.Bottom - $d, $d, $d, 0, 90)
    $p.AddArc($r.X, $r.Bottom - $d, $d, $d, 90, 90)
    $p.CloseFigure()
    return $p
}

$script:CardTitleFont = New-Object System.Drawing.Font('Segoe UI Semibold', 9)

# Group boxes are painted as flat rounded cards with an orange accent next to the title.
function Set-CardStyle($gb) {
    $gb.BackColor = $Brand.Card
    $gb.ForeColor = $Brand.Text
    $gb.Add_Paint({
        param($s, $e)
        $g = $e.Graphics
        $g.SmoothingMode = 'AntiAlias'
        $g.Clear($s.Parent.BackColor)
        $rect = New-Object System.Drawing.Rectangle(0, 0, ($s.Width - 1), ($s.Height - 1))
        $path = New-RoundedPath $rect 8
        $fill = New-Object System.Drawing.SolidBrush($Brand.Card)
        $pen  = New-Object System.Drawing.Pen($Brand.Line)
        $acc  = New-Object System.Drawing.SolidBrush($Brand.Orange)
        $g.FillPath($fill, $path)
        $g.DrawPath($pen, $path)
        $g.SmoothingMode = 'None'
        $g.FillRectangle($acc, 10, 5, 3, 13)
        [System.Windows.Forms.TextRenderer]::DrawText($g, $s.Text, $script:CardTitleFont,
            (New-Object System.Drawing.Point(16, 3)), $Brand.Text)
        $fill.Dispose(); $pen.Dispose(); $acc.Dispose(); $path.Dispose()
    })
}

function Set-BrandTheme($parent) {
    foreach ($c in $parent.Controls) {
        switch ($c.GetType().Name) {
            { $_ -in 'TextBox', 'ListBox', 'ListView', 'ComboBox', 'NumericUpDown' } {
                $c.BackColor = $Brand.Deep; $c.ForeColor = $Brand.Text
                if ($_ -in 'TextBox', 'ListBox', 'ListView') { $c.BorderStyle = 'FixedSingle' }
                if ($_ -eq 'ComboBox') { $c.FlatStyle = 'Flat' }
            }
            'Button' {
                $c.FlatStyle = 'Flat'
                $c.UseVisualStyleBackColor = $false
                $c.BackColor = $Brand.Raised
                $c.ForeColor = $Brand.Text
                $c.FlatAppearance.BorderColor = $Brand.Line
                $c.FlatAppearance.MouseOverBackColor = $Brand.Hover
                $c.FlatAppearance.MouseDownBackColor = $Brand.Deep
                $c.Cursor = [System.Windows.Forms.Cursors]::Hand
                $c.Add_MouseEnter({ if ($this.BackColor -ne $Brand.Orange) { $this.FlatAppearance.BorderColor = $Brand.Orange } })
                $c.Add_MouseLeave({ if ($this.BackColor -ne $Brand.Orange) { $this.FlatAppearance.BorderColor = $Brand.Line } })
            }
            'CheckBox' {
                $c.ForeColor = $Brand.Text
                $c.FlatStyle = 'Flat'
                $c.FlatAppearance.BorderColor = $Brand.Muted
                $c.FlatAppearance.CheckedBackColor = $Brand.Orange
                $c.Cursor = [System.Windows.Forms.Cursors]::Hand
            }
            'GroupBox' { Set-CardStyle $c }
            'Label'    { $c.ForeColor = $Brand.Text }
        }
        if ($c.Controls.Count -gt 0 -and $c.GetType().Name -notin 'NumericUpDown', 'DateTimePicker') { Set-BrandTheme $c }
    }
}

# Main actions in solid brand orange.
function Set-PrimaryButton($b) {
    $b.BackColor = $Brand.Orange
    $b.ForeColor = $Brand.Ink
    $b.FlatAppearance.BorderSize = 0
    $b.FlatAppearance.MouseOverBackColor = Get-BrandColor '#FFA47F'
    $b.FlatAppearance.MouseDownBackColor = Get-BrandColor '#E67A50'
    $b.Font = New-Object System.Drawing.Font('Segoe UI Semibold', $form.Font.Size)
}

# Cascadia Mono (Windows 11 / Terminal) for the live output, else Consolas.
$monoInstalled = (New-Object System.Drawing.Text.InstalledFontCollection).Families | ForEach-Object { $_.Name }
if ($monoInstalled -contains 'Cascadia Mono') { $tbOut.Font = New-Object System.Drawing.Font('Cascadia Mono', 9) }

# Restore list: dark column headers (rows keep their normal drawing and checkboxes).
$lvR.OwnerDraw = $true
$lvR.Add_DrawColumnHeader({
    param($s, $e)
    $bg = New-Object System.Drawing.SolidBrush($Brand.Card)
    $e.Graphics.FillRectangle($bg, $e.Bounds)
    $pen = New-Object System.Drawing.Pen($Brand.Line)
    $e.Graphics.DrawLine($pen, $e.Bounds.Left, ($e.Bounds.Bottom - 1), $e.Bounds.Right, ($e.Bounds.Bottom - 1))
    $e.Graphics.DrawLine($pen, ($e.Bounds.Right - 1), ($e.Bounds.Top + 4), ($e.Bounds.Right - 1), ($e.Bounds.Bottom - 5))
    $flags = [System.Windows.Forms.TextFormatFlags]'VerticalCenter, EndEllipsis'
    if ($e.Header.TextAlign -eq 'Right') { $flags = $flags -bor [System.Windows.Forms.TextFormatFlags]::Right }
    $r = New-Object System.Drawing.Rectangle(($e.Bounds.X + 6), $e.Bounds.Y, ($e.Bounds.Width - 12), $e.Bounds.Height)
    [System.Windows.Forms.TextRenderer]::DrawText($e.Graphics, $e.Header.Text, $script:CardTitleFont, $r, $Brand.Muted, $flags)
    $bg.Dispose(); $pen.Dispose()
})
$lvR.Add_DrawItem({ param($s, $e) $e.DrawDefault = $true })
$lvR.Add_DrawSubItem({ param($s, $e) $e.DrawDefault = $true })
$lvR.GridLines = $false

# Dark title bar (Windows 10 20H1+ / 11; caption and border colours on Windows 11) and dark scrollbars.
try {
    Add-Type -Namespace ProScientia -Name Chrome -MemberDefinition @'
[DllImport("dwmapi.dll")] public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
[DllImport("uxtheme.dll", CharSet = CharSet.Unicode)] public static extern int SetWindowTheme(IntPtr hwnd, string app, string idList);
'@ -ErrorAction Stop
    $script:HasChrome = $true
} catch { $script:HasChrome = $false }

function Get-ColorRef($c) { return [int]($c.R -bor ($c.G -shl 8) -bor ($c.B -shl 16)) }

function Set-DarkScrollbars($parent) {
    foreach ($c in $parent.Controls) {
        if ($c.GetType().Name -in 'TextBox', 'ListBox', 'ListView', 'Panel') {
            [void][ProScientia.Chrome]::SetWindowTheme($c.Handle, 'DarkMode_Explorer', $null)
        }
        if ($c.Controls.Count -gt 0) { Set-DarkScrollbars $c }
    }
}

function Set-DarkChrome($f) {
    if (-not $script:HasChrome) { return }
    try {
        $on = 1
        if ([ProScientia.Chrome]::DwmSetWindowAttribute($f.Handle, 20, [ref]$on, 4) -ne 0) {
            [void][ProScientia.Chrome]::DwmSetWindowAttribute($f.Handle, 19, [ref]$on, 4)
        }
        $caption = Get-ColorRef $Brand.Deep
        $border  = Get-ColorRef $Brand.Line
        [void][ProScientia.Chrome]::DwmSetWindowAttribute($f.Handle, 35, [ref]$caption, 4)
        [void][ProScientia.Chrome]::DwmSetWindowAttribute($f.Handle, 34, [ref]$border, 4)
        [void][ProScientia.Chrome]::SetWindowTheme($f.Handle, 'DarkMode_Explorer', $null)
        Set-DarkScrollbars $f
    } catch {}
}

foreach ($f in $form, $dlg) { $f.BackColor = $Brand.Bg; $f.ForeColor = $Brand.Text; Set-BrandTheme $f }
foreach ($b in $btnRun, $btnSave, $btnRGo) { Set-PrimaryButton $b }

# Header band (approved >atom_ logo, app name, PC name, thin orange rule) docked at the top,
# and everything else in a scrolling panel below it, so the window can be resized or maximised
# and all buttons stay reachable on short screens (high DPI scaling, laptops).
$HeaderH = 68
$body = New-Object System.Windows.Forms.Panel
$body.Dock = 'Fill'
$body.AutoScroll = $true
$body.BackColor = $Brand.Bg
foreach ($c in @($form.Controls)) { $form.Controls.Remove($c); $body.Controls.Add($c) }

$header = New-Object System.Windows.Forms.Panel
$header.Dock = 'Top'
$header.Height = $HeaderH
$header.BackColor = $Brand.Deep

$rule = New-Object System.Windows.Forms.Panel
$rule.Dock = 'Bottom'
$rule.Height = 3
$rule.BackColor = $Brand.Orange
$header.Controls.Add($rule)

$logoImg = Get-BrandImage 'pro-scientia-logo-dark-bg.png'
$titleX = 16
if ($logoImg) {
    $logo = New-Object System.Windows.Forms.PictureBox
    $logo.Location = New-Object System.Drawing.Point(14, 6)
    $logo.Size = New-Object System.Drawing.Size(86, 53)
    $logo.SizeMode = 'Zoom'
    $logo.Image = $logoImg
    $logo.BackColor = $Brand.Deep
    $header.Controls.Add($logo)
    $titleX = 120
}
$lblTitle = New-Object System.Windows.Forms.Label
$lblTitle.Text = $AppTitle
$lblTitle.Font = Get-BrandFont 16 ([System.Drawing.FontStyle]::Bold)
$lblTitle.ForeColor = $Brand.Text
$lblTitle.AutoSize = $true
$lblTitle.Location = New-Object System.Drawing.Point($titleX, 7)
$header.Controls.Add($lblTitle)

$lblSub = New-Object System.Windows.Forms.Label
$lblSub.Text = "> back up and restore local AI models on $env:COMPUTERNAME" + '_'
$lblSub.Font = Get-BrandFont 9.5
$lblSub.ForeColor = $Brand.Muted
$lblSub.AutoSize = $true
$lblSub.Location = New-Object System.Drawing.Point(($titleX + 2), 39)
$header.Controls.Add($lblSub)

# Pro Scientia contact, right side of the header. Part of the public app: keep it in every release.
$contact = New-Object System.Windows.Forms.Panel
$contact.Dock = 'Right'
$contact.Width = 250
$contact.BackColor = $Brand.Deep
$header.Controls.Add($contact)
function New-ContactLine([string]$text, [string]$target, [int]$y) {
    $l = if ($target) { New-Object System.Windows.Forms.LinkLabel } else { New-Object System.Windows.Forms.Label }
    $l.Text = $text
    $l.Font = New-Object System.Drawing.Font('Segoe UI', 8.5)
    $l.AutoSize = $false
    $l.Size = New-Object System.Drawing.Size(236, 17)
    $l.Location = New-Object System.Drawing.Point(0, $y)
    $l.TextAlign = 'MiddleRight'
    $l.BackColor = $Brand.Deep
    if ($target) {
        $l.LinkColor = $Brand.Orange; $l.ActiveLinkColor = $Brand.Text; $l.VisitedLinkColor = $Brand.Orange
        $l.LinkBehavior = 'HoverUnderline'
        $l.Tag = $target
        $l.Add_LinkClicked({ try { Start-Process -FilePath ([string]$this.Tag) } catch { } })
        $tips.SetToolTip($l, $target)
    } else {
        $l.ForeColor = $Brand.Muted
    }
    $contact.Controls.Add($l)
}
New-ContactLine 'Want apps like this built? Pro Scientia' '' 6
New-ContactLine 'proscientia.ai  ·  info@proscientia.ai' 'https://proscientia.ai/' 24
New-ContactLine '+44 (0) 203 916 6151' 'tel:+442039166151' 42

$form.Controls.Add($body)
$form.Controls.Add($header)
$body.BringToFront()          # the Fill panel must dock last, below the header

# Resizable and maximisable. Border style first, then the client size (keeps the layout's size).
$form.FormBorderStyle = 'Sizable'
$form.MaximizeBox = $true
# Room for a vertical scrollbar so a short window never needs a horizontal one.
$form.ClientSize = New-Object System.Drawing.Size(
    ($form.ClientSize.Width + [System.Windows.Forms.SystemInformation]::VerticalScrollBarWidth),
    ($form.ClientSize.Height + $HeaderH))

$dlgSize = $dlg.ClientSize
$dlg.FormBorderStyle = 'Sizable'
$dlg.MaximizeBox = $true
$dlg.AutoScroll = $true
$dlg.ClientSize = $dlgSize

# Never open taller than the screen's working area (above the taskbar). Runs after DPI scaling.
function Limit-ToWorkingArea($f) {
    $wa = [System.Windows.Forms.Screen]::FromControl($f).WorkingArea
    if ($f.Height -gt $wa.Height) {
        $f.Height = $wa.Height
        $f.Top = $wa.Top
    }
    $f.MinimumSize = New-Object System.Drawing.Size([Math]::Min($f.Width, $wa.Width), [Math]::Min(400, $wa.Height))
}
# Load is before the window appears; Shown again in case DPI scaling changed the size after Load.
foreach ($f in $form, $dlg) {
    $f.Add_Load({ Set-DarkChrome $this; Limit-ToWorkingArea $this })
    $f.Add_Shown({ Limit-ToWorkingArea $this })
}
# Let the last Restore column fill the rest of the header row.
$dlg.Add_Load({ $lvR.Columns[$lvR.Columns.Count - 1].Width = -2 })

try {
    [void]$form.ShowDialog()
} catch {
    Show-Msg "Unexpected error:`r`n$($_.Exception.Message)" 'Error' | Out-Null
}
