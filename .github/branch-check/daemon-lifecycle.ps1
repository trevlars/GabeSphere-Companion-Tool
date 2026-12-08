# Temporary (branch check only): run the real exes through the host daemon's life on Windows
# and print what is running and what starts at sign-in after every step.
param(
  [Parameter(Mandatory = $true)][string]$NewExe,
  [Parameter(Mandatory = $true)][string]$OldExe,
  [Parameter(Mandatory = $true)][ValidateSet('selftest', 'new', 'upgrade', 'update', 'old', 'probe')][string]$Phase,
  [string]$ProbeExe = ''
)
$ErrorActionPreference = 'Continue'
$TaskName = 'GameSphereHostBridge'
$FeederName = 'GameSphereVBANFeeder'
$RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$PidFile = Join-Path $env:LOCALAPPDATA 'GameSphere\host-bridge.pid'
$Images = @('GabeSphereCompanionTool.exe', 'GamesphereImportTool.exe')
$script:Checks = @()
$script:LastRun = $null

# Message boxes on screen: who owns them, their title and their text; optionally press OK.
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class GsWin {
  public delegate bool EnumProc(IntPtr hWnd, IntPtr lParam);
  [DllImport("user32.dll")] static extern bool EnumWindows(EnumProc cb, IntPtr lParam);
  [DllImport("user32.dll")] static extern bool EnumChildWindows(IntPtr parent, EnumProc cb, IntPtr lParam);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder sb, int max);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr hWnd, uint msg, IntPtr wParam, StringBuilder lParam, uint flags, uint timeout, out IntPtr result);
  [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);
  static string Text(IntPtr h) {
    var sb = new StringBuilder(4096); IntPtr r;
    SendMessageTimeout(h, 0x000D, (IntPtr)sb.Capacity, sb, 0x0002, 2000, out r);
    return sb.ToString();
  }
  static string Class(IntPtr h) { var sb = new StringBuilder(256); GetClassName(h, sb, sb.Capacity); return sb.ToString(); }
  public static List<string> Dialogs(uint[] pids, bool pressOk) {
    var found = new List<string>();
    var wanted = new HashSet<uint>(pids);
    EnumWindows((h, l) => {
      uint pid; GetWindowThreadProcessId(h, out pid);
      if (!wanted.Contains(pid) || !IsWindowVisible(h) || Class(h) != "#32770") return true;
      var parts = new List<string>();
      EnumChildWindows(h, (c, l2) => {
        if (Class(c) == "Static") { var t = Text(c); if (t.Length > 0) parts.Add(t.Replace("\r", " ").Replace("\n", " ")); }
        return true;
      }, IntPtr.Zero);
      found.Add("pid " + pid + " | title: " + Text(h) + " | text: " + string.Join(" / ", parts));
      if (pressOk) { PostMessage(h, 0x0111, (IntPtr)1, IntPtr.Zero); PostMessage(h, 0x0010, IntPtr.Zero, IntPtr.Zero); }
      return true;
    }, IntPtr.Zero);
    return found;
  }
}
'@

function Say([string]$text) { Write-Host ("{0:HH:mm:ss} {1}" -f (Get-Date), $text) }

function Get-ToolProcs {
  @(Get-CimInstance Win32_Process | Where-Object { $Images -contains $_.Name })
}

function Show-Procs {
  Get-ToolProcs | Sort-Object CreationDate | ForEach-Object {
    Write-Host ("         pid {0} parent {1}: {2}" -f $_.ProcessId, $_.ParentProcessId, $_.CommandLine)
  }
}

function Get-Boxes([switch]$PressOk) {
  $ids = [uint32[]]@(Get-ToolProcs | ForEach-Object { [uint32]$_.ProcessId })
  if ($ids.Count -eq 0) { return @() }
  @([GsWin]::Dialogs($ids, [bool]$PressOk))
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

function Get-Listeners {
  @(Get-NetTCPConnection -LocalPort 47998 -State Listen -ErrorAction SilentlyContinue |
      ForEach-Object { $_.OwningProcess } | Sort-Object -Unique)
}

function Get-UnpackDirs { @(Get-ChildItem $env:TEMP -Directory -Filter '_MEI*' -ErrorAction SilentlyContinue).Count }

function Get-UnpackMB {
  $sum = 0
  Get-ChildItem $env:TEMP -Directory -Filter '_MEI*' -ErrorAction SilentlyContinue | ForEach-Object {
    $sum += (Get-ChildItem -LiteralPath $_.FullName -Recurse -File -Force -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
  }
  [math]::Round($sum / 1MB)
}

function Get-Feeders {
  $all = @(Get-ToolProcs | Where-Object { $_.CommandLine -match '--vban-feeder(\s|"|$)' })
  $ids = @($all | ForEach-Object { $_.ProcessId })
  @($all | Where-Object { $ids -notcontains $_.ParentProcessId })
}

# Files the in-app update left in TEMP (its folder is gs-import-upd-*).
function Get-UpdateLeftovers {
  @(Get-ChildItem $env:TEMP -Directory -Filter 'gs-import-upd-*' -ErrorAction SilentlyContinue | ForEach-Object {
      Get-ChildItem -LiteralPath $_.FullName -Force | ForEach-Object { $_.Name }
    })
}

function Show-File([string]$path) {
  $leaf = Split-Path $path -Leaf
  if (Test-Path -LiteralPath $path) { Get-Content -LiteralPath $path | ForEach-Object { Write-Host ("         {0}: {1}" -f $leaf, $_) } }
  else { Write-Host ("         {0}: (not written)" -f $leaf) }
}

function Show-State([string]$label, [switch]$Procs) {
  $d = @(Get-Daemons)
  $byImage = (@($d | Group-Object Name | ForEach-Object { "$($_.Name) x$($_.Count)" }) -join ', ')
  $pidTxt = if (Test-Path $PidFile) { (Get-Content $PidFile -Raw).Trim() } else { '(none)' }
  $pidOwner = '-'
  if ($pidTxt -match '^\d+$') {
    $o = Get-CimInstance Win32_Process -Filter "ProcessId=$pidTxt"
    $pidOwner = if ($o) { $o.Name } else { 'no such process' }
  }
  Say ("STATE [{0}]" -f $label)
  Write-Host ("         daemons: {0} ({1}); mic feeders: {4}; all tool processes: {2}; unpack folders in TEMP: {3} ({5} MB)" -f $d.Count, $byImage, @(Get-ToolProcs).Count, (Get-UnpackDirs), @(Get-Feeders).Count, (Get-UnpackMB))
  Write-Host ("         pid file: {0} -> {1}; processes listening on TCP 47998: {2}" -f $pidTxt, $pidOwner, @(Get-Listeners).Count)
  Write-Host ("         sign-in Run entry: {0}" -f (Get-RunValue $TaskName))
  Write-Host ("         sign-in task runs: {0}" -f (Get-TaskCommand))
  Write-Host ("         mic feeder Run entry: {0}" -f (Get-RunValue $FeederName))
  foreach ($b in @(Get-Boxes)) { Write-Host ("         box on screen: {0}" -f $b) }
  if ($Procs) { Show-Procs }
  return $d
}

# Wait until the number of daemons has stopped changing (or the time is up).
function Wait-Settled([int]$maxSec = 45) {
  $deadline = (Get-Date).AddSeconds($maxSec); $last = -1; $same = 0
  while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    $n = @(Get-Daemons).Count
    if ($n -eq $last) { $same++ } else { $same = 0 }
    $last = $n
    if ($same -ge 3) { break }
  }
}

# Run the exe as a person would, and wait for it. A message box from any copy of the tool is
# printed with its text and then answered with OK, as the person would have to.
function Invoke-Tool([string]$exe, [string[]]$arguments, [int]$timeoutSec = 120) {
  $leaf = Split-Path $exe -Leaf
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $p = Start-Process -FilePath $exe -ArgumentList $arguments -PassThru -WindowStyle Hidden
  $null = $p.Handle
  $boxes = @()
  $gaveUp = $false
  while (-not $p.WaitForExit(2000)) {
    if (@(Get-Boxes).Count -gt 0) {
      Start-Sleep -Milliseconds 700
      Say ("BOX   on screen {0:n0}s after starting {1} {2}; the tool's processes:" -f $sw.Elapsed.TotalSeconds, $leaf, ($arguments -join ' '))
      Show-Procs
      foreach ($b in @(Get-Boxes -PressOk)) { $boxes += $b; Write-Host ("         box: {0}" -f $b) }
    }
    if ($sw.Elapsed.TotalSeconds -gt $timeoutSec) {
      $gaveUp = $true
      Say ("RAN   {0} {1} -> STILL RUNNING after {2}s; its processes:" -f $leaf, ($arguments -join ' '), $timeoutSec)
      Show-Procs
      Get-ToolProcs | Where-Object { $_.CommandLine -notmatch '--host-daemon(\s|"|$)' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
      break
    }
  }
  $code = if ($p.HasExited) { $p.ExitCode } else { $null }
  $script:LastRun = [pscustomobject]@{ GaveUp = $gaveUp; ExitCode = $code; Boxes = $boxes; Seconds = $sw.Elapsed.TotalSeconds }
  if (-not $gaveUp) {
    Say ("RAN   {0} {1} -> exit {2} in {3:n1}s; message boxes answered on the way: {4}" -f $leaf, ($arguments -join ' '), $code, $sw.Elapsed.TotalSeconds, $boxes.Count)
  }
}

function Show-Status([string]$exe) {
  $out = Join-Path $env:RUNNER_TEMP ("status-" + [guid]::NewGuid().ToString('N') + ".txt")
  $p = Start-Process -FilePath $exe -ArgumentList '--host-daemon-status' -PassThru -RedirectStandardOutput $out -RedirectStandardError "$out.err"
  $null = $p.Handle
  if (-not $p.WaitForExit(60000)) { Say "STATUS: no answer in 60s"; Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue; return $null }
  $txt = if (Test-Path $out) { [string](Get-Content $out -Raw) } else { '' }
  if ($txt -and $txt.Trim()) {
    try {
      $j = $txt | ConvertFrom-Json
      Say ("STATUS {0} says: running={1} alive={2} pid={3} task_installed={4}" -f (Split-Path $exe -Leaf), $j.running, $j.alive, $j.pid, $j.task_installed)
      return $j
    } catch { Say "STATUS raw: $txt" }
  } else {
    Say ("STATUS {0}: no output captured (windowed exe)" -f (Split-Path $exe -Leaf))
  }
  return $null
}

function Check([string]$what, [bool]$ok) {
  $line = ("CHECK {0}: {1}" -f $(if ($ok) { 'ok    ' } else { 'FAILED' }), $what)
  Say $line
  $script:Checks += $line
}

function Stop-Everything {
  $null = Get-Boxes -PressOk
  Get-ToolProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 3
}

function Reset-All {
  & schtasks.exe /Delete /TN $TaskName /F 2>$null | Out-Null
  Remove-ItemProperty -Path $RunKey -Name $TaskName -ErrorAction SilentlyContinue
  Remove-ItemProperty -Path $RunKey -Name $FeederName -ErrorAction SilentlyContinue
  Stop-Everything
  Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
  Get-ChildItem $env:TEMP -Directory -Filter '_MEI*' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
}

function Start-RunEntry {
  $run = Get-RunValue $TaskName
  if ($run -match '^\s*"([^"]+)"\s*(.*)$') { $exe = $Matches[1]; $rest = $Matches[2] }
  elseif ($run -match '^\s*(\S+)\s*(.*)$') { $exe = $Matches[1]; $rest = $Matches[2] }
  else { Say "no Run entry to start"; return }
  Say ("sign-in would start: {0} {1}" -f $exe, $rest)
  Start-Process -FilePath $exe -ArgumentList $rest -WindowStyle Hidden
}

# Returns one record per opening: daemons afterwards, message boxes shown, whether the launch ended by itself.
function Open-ThreeTimes([string]$exe, [string]$label) {
  $rounds = @()
  foreach ($i in 1..3) {
    Invoke-Tool $exe '--host-daemon-install'
    $run = $script:LastRun
    Wait-Settled
    $n = @(Show-State "$label after opening #$i" -Procs).Count
    $rounds += [pscustomobject]@{ Daemons = $n; Boxes = @($run.Boxes).Count; GaveUp = $run.GaveUp; Seconds = $run.Seconds }
  }
  return $rounds
}

Say "phase: $Phase; session $((Get-Process -Id $PID).SessionId); user $env:USERNAME; interactive: $([Environment]::UserInteractive)"
Reset-All

if ($Phase -eq 'selftest') {
  # Proves the message-box reader on a box this script puts up itself, before any build time is spent.
  $dir = Join-Path $env:RUNNER_TEMP 'selftest'
  New-Item -ItemType Directory -Force $dir | Out-Null
  $cs = Join-Path $dir 'box.cs'
  $boxExe = Join-Path $dir 'GabeSphereCompanionTool.exe'
  Set-Content -Path $cs -Encoding UTF8 -Value @'
using System;
using System.Runtime.InteropServices;
public static class P {
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int MessageBoxW(IntPtr h, string text, string caption, uint flags);
  public static void Main() { MessageBoxW(IntPtr.Zero, "Selftest: text of the box", "Warning", 0x30); }
}
'@
  powershell -NoProfile -Command "Add-Type -Path '$cs' -OutputAssembly '$boxExe' -OutputType WindowsApplication"
  if (-not (Test-Path $boxExe)) { throw 'selftest exe was not built' }
  Invoke-Tool $boxExe 'x' 40
  $r = $script:LastRun
  Check 'selftest: the box was seen and its text read' (@($r.Boxes | Where-Object { $_ -like '*title: Warning*text: Selftest: text of the box*' }).Count -eq 1)
  Check 'selftest: pressing OK let the process end by itself' (-not $r.GaveUp -and $r.ExitCode -eq 0)
  $null = Show-State 'selftest' -Procs
  if (@($script:Checks | Where-Object { $_ -like '*CHECK FAILED*' }).Count -gt 0) { Say 'selftest failed'; exit 1 }
}

if ($Phase -eq 'new') {
  Say "===== this build: open three times, status, uninstall ====="
  $null = Show-State 'clean'
  $rounds = @(Open-ThreeTimes $NewExe 'this build')
  $counts = @($rounds | ForEach-Object { $_.Daemons })
  $status = Show-Status $NewExe
  Check 'a daemon is running after the first opening' ($counts[0] -ge 1)
  Check 'the opening that starts the daemon ends by itself' (-not $rounds[0].GaveUp)
  Check 'no message box on any of the three openings' ((@($rounds | Where-Object { $_.Boxes -gt 0 })).Count -eq 0)
  Check 'opening the app again starts no further daemon' ($counts[1] -eq $counts[0] -and $counts[2] -eq $counts[0])
  if ($status) { Check 'status reports the daemon as running' ([bool]$status.running) }
  Check 'one process listens on the bridge port' (@(Get-Listeners).Count -eq 1)
  $before = $counts[2]
  Invoke-Tool $NewExe '--host-daemon-uninstall'
  Start-Sleep -Seconds 6
  $after = @(Show-State 'this build after uninstall' -Procs).Count
  Check 'uninstall stops the recorded daemon' ($after -lt $before)
  Check 'uninstall removes the sign-in entries' ((Get-RunValue $TaskName) -eq '(none)' -and (Get-TaskCommand) -eq '(no task)')
  Say ("SUMMARY this build: daemons after each opening = {0}; message boxes per opening = {1}; seconds per opening = {2}; after uninstall = {3}" -f ($counts -join ', '), (($rounds | ForEach-Object { $_.Boxes }) -join ', '), (($rounds | ForEach-Object { '{0:n0}' -f $_.Seconds }) -join ', '), $after)
}

if ($Phase -eq 'old') {
  Say "===== v1.5.39 as released: open three times, status, uninstall ====="
  $rounds = @(Open-ThreeTimes $OldExe '1.5.39')
  $null = Show-Status $OldExe
  Invoke-Tool $OldExe '--host-daemon-uninstall'
  Start-Sleep -Seconds 6
  $after = @(Show-State '1.5.39 after uninstall' -Procs).Count
  Say ("SUMMARY 1.5.39: daemons after each opening = {0}; message boxes per opening = {1}; after uninstall = {2}" -f (($rounds | ForEach-Object { $_.Daemons }) -join ', '), (($rounds | ForEach-Object { $_.Boxes }) -join ', '), $after)
}

if ($Phase -eq 'upgrade') {
  Say "===== coming from 1.5.39: new exe saved next to the old one ====="
  Invoke-Tool $OldExe '--host-daemon-install'
  Wait-Settled
  Set-ItemProperty -Path $RunKey -Name $FeederName -Value ("{0} --vban-feeder" -f $OldExe)
  $null = Show-State '1.5.39 set up, mic feeder entry present'
  Invoke-Tool $NewExe '--host-daemon-install'
  $firstNew = $script:LastRun
  Wait-Settled
  $mixed = @(Show-State 'new exe opened once' -Procs)
  Check 'sign-in Run entry now starts the new exe' ((Get-RunValue $TaskName) -like '*GabeSphereCompanionTool.exe*')
  Check 'sign-in task now starts the new exe' ((Get-TaskCommand) -like '*GabeSphereCompanionTool.exe*')
  Check 'mic feeder entry now starts the new exe' ((Get-RunValue $FeederName) -like '*GabeSphereCompanionTool.exe*--vban-feeder')
  Check 'the 1.5.39 daemon is left running until the restart' (@($mixed | Where-Object { $_.Name -eq 'GamesphereImportTool.exe' }).Count -ge 1)
  Check 'no daemon was started from the new exe before the restart' (@($mixed | Where-Object { $_.Name -eq 'GabeSphereCompanionTool.exe' }).Count -eq 0)
  Check 'the new exe showed no message box' (@($firstNew.Boxes).Count -eq 0 -and -not $firstNew.GaveUp)
  $null = Show-Status $NewExe
  Say "-- a restart: everything stops, then sign-in starts the Run entry and the task --"
  Stop-Everything
  $null = Show-State 'everything stopped (PID file is stale now)'
  Start-RunEntry
  & schtasks.exe /Run /TN $TaskName
  Wait-Settled
  $afterRestart = @(Show-State 'after the sign-in entries ran' -Procs)
  Check 'after a restart a daemon from the new exe is running' (@($afterRestart | Where-Object { $_.Name -eq 'GabeSphereCompanionTool.exe' }).Count -ge 1)
  Check 'after a restart nothing runs from the old exe' (@(Get-ToolProcs | Where-Object { $_.Name -eq 'GamesphereImportTool.exe' }).Count -eq 0)
  $n1 = $afterRestart.Count
  Invoke-Tool $NewExe '--host-daemon-install'
  Wait-Settled 20
  $n2 = @(Show-State 'new app opened after the restart').Count
  Check 'opening the app after the restart starts no further daemon' ($n2 -eq $n1)
  $copy = "$OldExe.deleted-test"
  Copy-Item $OldExe $copy
  Remove-Item $OldExe -Force -ErrorAction SilentlyContinue
  Check 'the old exe can be deleted after the restart' (-not (Test-Path $OldExe))
  Move-Item $copy $OldExe -Force
}

if ($Phase -eq 'update') {
  Say "===== the update helper script, run by hand against this build: daemons and a mic feeder running ====="
  Invoke-Tool $NewExe '--host-daemon-install'
  Wait-Settled
  # A mic feeder from this build, as on a PC where the mic was set up.
  Start-Process -FilePath $NewExe -ArgumentList '--vban-feeder' -WindowStyle Hidden
  Start-Sleep -Seconds 15
  $before = @(Show-State 'before the update' -Procs)
  $feedersBefore = @(Get-Feeders).Count
  $incoming = Join-Path $env:RUNNER_TEMP 'incoming'
  New-Item -ItemType Directory -Force $incoming | Out-Null
  $src = Join-Path $incoming 'GabeSphereCompanionTool.exe'
  Copy-Item $NewExe $src
  $marker = [byte[]](0) + [Text.Encoding]::ASCII.GetBytes('NEXT-BUILD')
  $fs = [IO.File]::Open($src, 'Append'); $fs.Write($marker, 0, $marker.Length); $fs.Close()
  $wanted = (Get-FileHash $src -Algorithm SHA256).Hash
  $backup = Join-Path $incoming 'previous.exe'
  Copy-Item $NewExe $backup
  $log = Join-Path $incoming 'update.log'
  Remove-Item $log -Force -ErrorAction SilentlyContinue
  $owner = Start-Process cmd.exe -ArgumentList '/c', 'exit 0' -PassThru -WindowStyle Hidden
  $owner.WaitForExit()
  $ps1 = Join-Path $incoming 'apply-update.ps1'
  uv run python .github/branch-check/write_update_script.py $NewExe $src $backup $owner.Id $ps1 $log
  $sw = [Diagnostics.Stopwatch]::StartNew()
  powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $ps1
  Say ("helper exit code: {0} after {1:n1}s" -f $LASTEXITCODE, $sw.Elapsed.TotalSeconds)
  Show-File $log
  Wait-Settled
  $afterUpdate = @(Show-State 'after the update helper' -Procs)
  $feedersAfter = @(Get-Feeders).Count
  Say ("mic feeders before = {0}, after = {1}; daemons before = {2}, after = {3}; unpack folders now = {4}" -f $feedersBefore, $feedersAfter, $before.Count, $afterUpdate.Count, (Get-UnpackDirs))
  Check 'the exe was replaced while its daemons and feeder had it open' ((Get-FileHash $NewExe -Algorithm SHA256).Hash -eq $wanted)
  Check 'the helper started one daemon again' ($afterUpdate.Count -eq 1)
  Check 'the daemon listens' (@(Get-Listeners).Count -eq 1)
  Check 'a mic feeder was running before the update (else the next check says nothing)' ($feedersBefore -ge 1)
  Check 'the mic feeder is running again' ($feedersAfter -eq [math]::Min($feedersBefore, 1))
  Check 'the downloaded copy and the previous file were removed' (-not (Test-Path $src) -and -not (Test-Path $backup))
  Check 'no unpack folder was left behind: one per running copy' ((Get-UnpackDirs) -eq ($afterUpdate.Count + $feedersAfter))
  Check 'no message box' (@(Get-Boxes).Count -eq 0)
  # For information: the sign-in task restarts a daemon that ended with an error after two minutes.
  Start-Sleep -Seconds 135
  $later = @(Show-State 'a little over two minutes after the update' -Procs)
  Say ("INFO daemons two minutes after the update: {0}; listening: {1}" -f $later.Count, @(Get-Listeners).Count)
}

# What the helper script is doing right now: is it running, and who holds the app's old process ID.
function Show-Helper([string]$when, [int]$appPid) {
  $helpers = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -like '*apply-update.ps1*' })
  $holder = if ($appPid -gt 0) { Get-Process -Id $appPid -ErrorAction SilentlyContinue } else { $null }
  Say ("HELPER {0}: helper script processes = {1}; process now holding the app's ID {2} = {3}" -f $when, $helpers.Count, $appPid, $(if ($holder) { $holder.ProcessName } else { 'none' }))
}

if ($Phase -eq 'probe') {
  # The in-app update as the app really does it: a one-file windowed app downloads the new
  # exe, launches the helper script and closes; the helper swaps the file and starts the
  # daemon. Each case below changes one thing.
  $wantedHash = (Get-FileHash $NewExe -Algorithm SHA256).Hash
  $url = ([Uri]$NewExe).AbsoluteUri
  $size = (Get-Item $NewExe).Length
  $cases = @(
    [pscustomobject]@{ Name = 'as-built';                Extra = @('--linger', '6') },
    [pscustomobject]@{ Name = 'no-reset';                Extra = @('--linger', '6', '--no-reset') },
    [pscustomobject]@{ Name = 'no-console';              Extra = @('--linger', '6', '--flags', 'none') },
    [pscustomobject]@{ Name = 'as-built-closes-at-once'; Extra = @() },
    [pscustomobject]@{ Name = 'awkward-folder';          Extra = @('--linger', '6') },
    [pscustomobject]@{ Name = 'as-built-again';          Extra = @('--linger', '6') }
  )
  # A folder name with letters outside ASCII, an apostrophe, "&" and "$" (built from codes so this file stays ASCII).
  # Square brackets are covered by the unit tests, where Python sets the folder up.
  $awkward = 'probe-Jos' + [char]0xE9 + ' & S' + [char]0xF8 + "n's " + '$x'
  $results = [ordered]@{}
  foreach ($case in $cases) {
    $mode = $case.Name
    Say "===== in-app update through a real one-file app: $mode ====="
    Reset-All
    Get-ChildItem $env:TEMP -Directory -Filter 'gs-import-upd-*' -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    $dir = Join-Path $env:RUNNER_TEMP $(if ($mode -eq 'awkward-folder') { $awkward } else { "probe-$mode" })
    Remove-Item -LiteralPath $dir -Recurse -Force -ErrorAction SilentlyContinue
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
    $app = Join-Path $dir 'GabeSphereCompanionTool.exe'
    Copy-Item -LiteralPath $ProbeExe -Destination $app
    Say ("app under test: {0}" -f $app)
    $env:GS_PROBE_LOG = Join-Path $dir 'probe.log'
    $env:GS_PROBE_HELPER_LOG = Join-Path $dir 'helper.log'
    Invoke-Tool $app (@($url, "$size") + @($case.Extra)) 90
    $appExit = $script:LastRun.ExitCode
    $appPid = 0
    if (Test-Path -LiteralPath $env:GS_PROBE_LOG) {
      $first = Get-Content -LiteralPath $env:GS_PROBE_LOG | Where-Object { $_ -match '^pid (\d+) ' } | Select-Object -First 1
      if ($first -match '^pid (\d+) ') { $appPid = [int]$Matches[1] }
    }
    Show-Helper 'just after the app closed' $appPid
    # Wait for the swap (by size; reading the file here could get in the helper's way).
    $deadline = (Get-Date).AddSeconds(40)
    while ((Get-Date) -lt $deadline -and (Get-Item -LiteralPath $app).Length -ne $size) { Start-Sleep -Seconds 1 }
    Show-Helper 'after waiting for the swap' $appPid
    # Then for the daemon to listen, or for a message box.
    $boxes = @()
    $deadline = (Get-Date).AddSeconds(50)
    while ((Get-Date) -lt $deadline) {
      Start-Sleep -Seconds 2
      if (@(Get-Boxes).Count -gt 0) { Start-Sleep -Milliseconds 700; $boxes = @(Get-Boxes); break }
      if (@(Get-Listeners).Count -ge 1) { break }
    }
    $null = Show-State "$mode, at the end" -Procs
    Show-Helper 'at the end' $appPid
    $swapped = (Get-FileHash -LiteralPath $app -Algorithm SHA256 -ErrorAction SilentlyContinue).Hash -eq $wantedHash
    $listening = @(Get-Listeners).Count
    Show-File $env:GS_PROBE_LOG
    Show-File $env:GS_PROBE_HELPER_LOG
    $left = @(Get-UpdateLeftovers)
    Write-Host ("         files left in the update's TEMP folder: {0}" -f $(if ($left.Count) { $left -join ', ' } else { '(none)' }))
    $results[$mode] = [pscustomobject]@{ Swapped = $swapped; Listening = $listening; Boxes = $boxes; AppExit = $appExit; Unpack = (Get-UnpackDirs); Left = $left.Count }
    Say ("RESULT {0}: file swapped = {1}; processes listening on TCP 47998 = {2}; message boxes = {3}; the app's exit code = {4}; unpack folders = {5}; files left = {6}" -f $mode, $swapped, $listening, $boxes.Count, $appExit, $results[$mode].Unpack, $left.Count)
    $null = Get-Boxes -PressOk
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" | Where-Object { $_.CommandLine -like '*apply-update.ps1*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  }
  foreach ($k in @('as-built', 'as-built-closes-at-once', 'awkward-folder', 'as-built-again')) {
    $r = $results[$k]
    Check "${k}: the file is swapped" ($r.Swapped)
    Check "${k}: the daemon the helper starts comes up and listens" ($r.Listening -eq 1)
    Check "${k}: no message box" (@($r.Boxes).Count -eq 0)
    Check "${k}: the closing app ended by itself (exit 0), its loader was not stopped" ($r.AppExit -eq 0)
    Check "${k}: one unpack folder at the end, the new daemon's" ($r.Unpack -eq 1)
    Check "${k}: nothing left in the update's TEMP folder" ($r.Left -eq 0)
  }
  Check 'without the reset line the daemon is refused with a message box' (@($results['no-reset'].Boxes | Where-Object { $_ -like '*Security validation failure*' }).Count -ge 1 -and $results['no-reset'].Listening -eq 0)
  Check 'without a console the helper does nothing' (-not $results['no-console'].Swapped -and $results['no-console'].Listening -eq 0)
  foreach ($k in $results.Keys) {
    Say ("SUMMARY probe {0}: swapped = {1}; listening = {2}; boxes = {3}; app exit = {4}; unpack folders = {5}; files left = {6}" -f $k, $results[$k].Swapped, $results[$k].Listening, @($results[$k].Boxes).Count, $results[$k].AppExit, $results[$k].Unpack, $results[$k].Left)
  }
}

Reset-All
Say "===== checks ($Phase) ====="
$script:Checks | ForEach-Object { Write-Host $_ }
# The step's result is this script's, not that of the last schtasks call in Reset-All.
exit 0
