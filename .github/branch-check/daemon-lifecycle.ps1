# Temporary (branch check only): run the real exes through the host daemon's life on Windows
# and print what is running and what starts at sign-in after every step.
param(
  [Parameter(Mandatory = $true)][string]$NewExe,
  [Parameter(Mandatory = $true)][string]$OldExe
)
$ErrorActionPreference = 'Continue'
$TaskName = 'GameSphereHostBridge'
$FeederName = 'GameSphereVBANFeeder'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$PidFile = Join-Path $env:LOCALAPPDATA 'GameSphere\host-bridge.pid'
$Images = @('GabeSphereCompanionTool.exe', 'GamesphereImportTool.exe')
$script:Checks = @()

function Get-ToolProcs {
  @(Get-CimInstance Win32_Process | Where-Object { $Images -contains $_.Name })
}

# One entry per running daemon. A one-file build runs as a loader plus a child with the
# same image and arguments; the loader is the one whose parent is not another copy.
function Get-Daemons {
  $all = @(Get-ToolProcs | Where-Object { $_.CommandLine -match '--host-daemon(\s|"|$)' })
  $ids = @($all | ForEach-Object { $_.ProcessId })
  @($all | Where-Object { $ids -notcontains $_.ParentProcessId })
}

function Get-RunValue([string]$name) {
  $props = Get-ItemProperty -Path $RunKey -ErrorAction SilentlyContinue
  if ($props -and ($props.PSObject.Properties.Name -contains $name)) { return [string]$props.$name }
  return '(none)'
}

function Get-TaskCommand {
  $xml = (& schtasks.exe /Query /TN $TaskName /XML 2>$null) -join "`n"
  if ($xml -match '<Command>(.*?)</Command>') { return $Matches[1] }
  return '(no task)'
}

function Show-State([string]$label) {
  $d = @(Get-Daemons)
  $byImage = (@($d | Group-Object Name | ForEach-Object { "$($_.Name) x$($_.Count)" }) -join ', ')
  $pidTxt = if (Test-Path $PidFile) { (Get-Content $PidFile -Raw).Trim() } else { '(none)' }
  $pidOwner = '-'
  if ($pidTxt -match '^\d+$') {
    $o = Get-CimInstance Win32_Process -Filter "ProcessId=$pidTxt"
    $pidOwner = if ($o) { $o.Name } else { 'no such process' }
  }
  $listeners = @(Get-NetTCPConnection -LocalPort 47998 -State Listen -ErrorAction SilentlyContinue |
      ForEach-Object { $_.OwningProcess } | Sort-Object -Unique)
  Write-Host ("STATE [{0}]" -f $label)
  Write-Host ("   daemons: {0} ({1})" -f $d.Count, $byImage)
  Write-Host ("   pid file: {0} -> {1}; processes listening on TCP 47998: {2}" -f $pidTxt, $pidOwner, $listeners.Count)
  Write-Host ("   sign-in Run entry: {0}" -f (Get-RunValue $TaskName))
  Write-Host ("   sign-in task runs: {0}" -f (Get-TaskCommand))
  Write-Host ("   mic feeder Run entry: {0}" -f (Get-RunValue $FeederName))
  return $d
}

function Invoke-Tool([string]$exe, [string]$arg, [int]$timeoutSec = 300) {
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $p = Start-Process -FilePath $exe -ArgumentList $arg -PassThru -WindowStyle Hidden
  $null = $p.Handle
  if (-not $p.WaitForExit($timeoutSec * 1000)) {
    Write-Host ("RAN   {0} {1} -> still running after {2}s" -f (Split-Path $exe -Leaf), $arg, $timeoutSec)
    return
  }
  Write-Host ("RAN   {0} {1} -> exit {2} in {3:n1}s" -f (Split-Path $exe -Leaf), $arg, $p.ExitCode, $sw.Elapsed.TotalSeconds)
}

function Show-Status([string]$exe) {
  $out = Join-Path $env:RUNNER_TEMP ("status-" + [guid]::NewGuid().ToString('N') + ".txt")
  $p = Start-Process -FilePath $exe -ArgumentList '--host-daemon-status' -PassThru -RedirectStandardOutput $out -RedirectStandardError "$out.err"
  $null = $p.Handle
  $null = $p.WaitForExit(120000)
  $txt = if (Test-Path $out) { [string](Get-Content $out -Raw) } else { '' }
  if ($txt.Trim()) {
    try {
      $j = $txt | ConvertFrom-Json
      Write-Host ("STATUS {0} says: running={1} alive={2} pid={3} task_installed={4}" -f (Split-Path $exe -Leaf), $j.running, $j.alive, $j.pid, $j.task_installed)
      return $j
    } catch { Write-Host "STATUS raw: $txt" }
  } else {
    Write-Host ("STATUS {0}: no output captured (windowed exe)" -f (Split-Path $exe -Leaf))
  }
  return $null
}

function Check([string]$what, [bool]$ok) {
  $line = ("CHECK {0}: {1}" -f $(if ($ok) { 'ok    ' } else { 'FAILED' }), $what)
  Write-Host $line
  $script:Checks += $line
}

function Stop-Everything {
  Get-ToolProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 3
}

function Reset-All {
  & schtasks.exe /Delete /TN $TaskName /F 2>$null | Out-Null
  Remove-ItemProperty -Path $RunKey -Name $TaskName -ErrorAction SilentlyContinue
  Remove-ItemProperty -Path $RunKey -Name $FeederName -ErrorAction SilentlyContinue
  Stop-Everything
  Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

function Start-RunEntry {
  $run = Get-RunValue $TaskName
  if ($run -match '^\s*"([^"]+)"\s*(.*)$') { $exe = $Matches[1]; $rest = $Matches[2] }
  elseif ($run -match '^\s*(\S+)\s*(.*)$') { $exe = $Matches[1]; $rest = $Matches[2] }
  else { Write-Host "no Run entry to start"; return }
  Write-Host ("sign-in would start: {0} {1}" -f $exe, $rest)
  Start-Process -FilePath $exe -ArgumentList $rest -WindowStyle Hidden
}

Write-Host "new exe: $NewExe ($((Get-Item $NewExe).Length) bytes)"
Write-Host "old exe: $OldExe ($((Get-Item $OldExe).Length) bytes)"
Write-Host "session: $((Get-Process -Id $PID).SessionId), user: $env:USERNAME"

Write-Host "`n===== 1. v1.5.39 as released ====="
Reset-All
$null = Show-State 'clean'
$counts = @()
foreach ($i in 1..3) {
  Invoke-Tool $OldExe '--host-daemon-install'
  Start-Sleep -Seconds 15
  $counts += @(Show-State "1.5.39 after opening #$i").Count
}
$oldStatus = Show-Status $OldExe
Invoke-Tool $OldExe '--host-daemon-uninstall'
Start-Sleep -Seconds 6
$oldAfterUninstall = @(Show-State '1.5.39 after uninstall').Count
Write-Host ("SUMMARY 1.5.39: daemons after each opening = {0}; after uninstall = {1}" -f ($counts -join ', '), $oldAfterUninstall)

Write-Host "`n===== 2. this build ====="
Reset-All
$counts = @()
foreach ($i in 1..3) {
  Invoke-Tool $NewExe '--host-daemon-install'
  Start-Sleep -Seconds 15
  $counts += @(Show-State "this build after opening #$i").Count
}
$newStatus = Show-Status $NewExe
Check 'a daemon is running after the first opening' ($counts[0] -ge 1)
Check 'opening the app again starts no further daemon' ($counts[1] -eq $counts[0] -and $counts[2] -eq $counts[0])
if ($newStatus) { Check 'status reports the daemon as running' ([bool]$newStatus.running) }
$before = $counts[2]
Invoke-Tool $NewExe '--host-daemon-uninstall'
Start-Sleep -Seconds 6
$after = @(Show-State 'this build after uninstall').Count
Check 'uninstall stops the recorded daemon' ($after -lt $before)
Check 'uninstall removes the sign-in entries' ((Get-RunValue $TaskName) -eq '(none)' -and (Get-TaskCommand) -eq '(no task)')
Write-Host ("SUMMARY this build: daemons after each opening = {0}; after uninstall = {1}" -f ($counts -join ', '), $after)

Write-Host "`n===== 3. coming from 1.5.39: new exe saved next to the old one ====="
Reset-All
Invoke-Tool $OldExe '--host-daemon-install'
Start-Sleep -Seconds 15
Set-ItemProperty -Path $RunKey -Name $FeederName -Value ("{0} --vban-feeder" -f $OldExe)
$oldDaemons = @(Show-State '1.5.39 set up, mic feeder entry present').Count
Invoke-Tool $NewExe '--host-daemon-install'
Start-Sleep -Seconds 15
$mixed = @(Show-State 'new exe opened once')
Check 'sign-in Run entry now starts the new exe' ((Get-RunValue $TaskName) -like '*GabeSphereCompanionTool.exe*')
Check 'sign-in task now starts the new exe' ((Get-TaskCommand) -like '*GabeSphereCompanionTool.exe*')
Check 'mic feeder entry now starts the new exe' ((Get-RunValue $FeederName) -like '*GabeSphereCompanionTool.exe*--vban-feeder')
Check 'the 1.5.39 daemon is left running until the restart' (@($mixed | Where-Object { $_.Name -eq 'GamesphereImportTool.exe' }).Count -ge 1)
Invoke-Tool $NewExe '--host-daemon-install'
Start-Sleep -Seconds 10
$null = Show-State 'new exe opened twice'
$null = Show-Status $NewExe
Write-Host "-- a restart: everything stops, then sign-in starts the Run entry and the task --"
Stop-Everything
$null = Show-State 'everything stopped (PID file is stale now)'
Start-RunEntry
& schtasks.exe /Run /TN $TaskName
Start-Sleep -Seconds 20
$afterRestart = @(Show-State 'after the sign-in entries ran')
Check 'after a restart a daemon from the new exe is running' (@($afterRestart | Where-Object { $_.Name -eq 'GabeSphereCompanionTool.exe' }).Count -ge 1)
Check 'after a restart nothing runs from the old exe' (@(Get-ToolProcs | Where-Object { $_.Name -eq 'GamesphereImportTool.exe' }).Count -eq 0)
$n1 = $afterRestart.Count
Invoke-Tool $NewExe '--host-daemon-install'
Start-Sleep -Seconds 10
$n2 = @(Show-State 'new app opened after the restart').Count
Check 'opening the app after the restart starts no further daemon' ($n2 -eq $n1)
Remove-Item $OldExe -Force -ErrorAction SilentlyContinue
Check 'the old exe can be deleted after the restart' (-not (Test-Path $OldExe))

Write-Host "`n===== 4. in-app update of this build (the helper script) ====="
Reset-All
Invoke-Tool $NewExe '--host-daemon-install'
Start-Sleep -Seconds 15
$null = Show-State 'before the update'
$incoming = Join-Path $env:RUNNER_TEMP 'incoming'
New-Item -ItemType Directory -Force $incoming | Out-Null
$src = Join-Path $incoming 'GabeSphereCompanionTool.exe'
Copy-Item $NewExe $src
$marker = [byte[]](0) + [Text.Encoding]::ASCII.GetBytes('NEXT-BUILD')
$fs = [IO.File]::Open($src, 'Append'); $fs.Write($marker, 0, $marker.Length); $fs.Close()
$wanted = (Get-FileHash $src -Algorithm SHA256).Hash
$owner = Start-Process cmd.exe -ArgumentList '/c', 'exit 0' -PassThru -WindowStyle Hidden
$owner.WaitForExit()
$ps1 = Join-Path $incoming 'apply-update.ps1'
uv run python .github/branch-check/write_update_script.py $NewExe $src $owner.Id $ps1
powershell -NoProfile -ExecutionPolicy Bypass -File $ps1
Write-Host "helper exit code: $LASTEXITCODE"
Start-Sleep -Seconds 15
$afterUpdate = @(Show-State 'after the update helper')
Check 'the running exe was replaced while its daemon held it open' ((Get-FileHash $NewExe -Algorithm SHA256).Hash -eq $wanted)
Check 'the helper started the daemon again' ($afterUpdate.Count -ge 1)
Check 'the downloaded copy was cleaned up' (-not (Test-Path $src))
Reset-All

Write-Host "`n===== checks ====="
$script:Checks | ForEach-Object { Write-Host $_ }
