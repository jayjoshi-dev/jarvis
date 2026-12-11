# Jarvis control script for Windows.
#
#   .\jarvis.cmd            start it and open the console
#   .\jarvis.cmd stop       shut it down
#   .\jarvis.cmd restart
#   .\jarvis.cmd status     is it up?
#   .\jarvis.cmd logs       follow the log
#
# Env:  JARVIS_MODEL=opus|sonnet|haiku|fable   JARVIS_VOICE=<piper voice>

param([string]$Cmd = "start")
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$Url = "http://127.0.0.1:8787"
$Log = "state\server.log"
$Pidf = "state\jarvis.pid"
New-Item -ItemType Directory -Force state | Out-Null

function Get-Py {
  foreach ($c in @("py", "python", "python3")) {
    $g = Get-Command $c -ErrorAction SilentlyContinue
    if ($g) { return $g.Source }
  }
  throw "Python not found. Run setup.ps1 first."
}

function Running {
  if (-not (Test-Path $Pidf)) { return $false }
  $p = Get-Process -Id (Get-Content $Pidf) -ErrorAction SilentlyContinue
  return [bool]$p
}

function Up {
  try { Invoke-WebRequest "$Url/api/state" -UseBasicParsing -TimeoutSec 1 | Out-Null; return $true }
  catch { return $false }
}

function Stop-All {
  if (Running) {
    # /T takes the whisper-server and piper children down with it
    taskkill /PID (Get-Content $Pidf) /T /F 2>$null | Out-Null
  }
  foreach ($port in 8787, 8788, 8789) {
    Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
      ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
  }
  Remove-Item $Pidf -ErrorAction SilentlyContinue
}

function Start-Jarvis {
  if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
    Write-Host "claude CLI not on PATH - install Claude Code first:  irm https://claude.ai/install.ps1 | iex"
    exit 1
  }
  if (Running) { Write-Host "already running - $Url"; Start-Process $Url; return }
  Stop-All
  $env:PYTHONUNBUFFERED = "1"
  $env:PYTHONIOENCODING = "utf-8"
  $p = Start-Process (Get-Py) -ArgumentList "server.py" -WindowStyle Hidden -PassThru `
         -RedirectStandardOutput $Log -RedirectStandardError "state\server.err.log"
  $p.Id | Set-Content $Pidf
  Write-Host -NoNewline "starting"
  for ($i = 0; $i -lt 60; $i++) {
    if (Up) { Write-Host " - ready"; Start-Process $Url; return }
    Write-Host -NoNewline "."; Start-Sleep -Milliseconds 500
  }
  Write-Host " - did not come up in 30s. Last log lines:"
  Get-Content $Log, "state\server.err.log" -Tail 15 -ErrorAction SilentlyContinue
  exit 1
}

switch ($Cmd) {
  "start"   { Start-Jarvis }
  "stop"    { Stop-All; Write-Host "stopped" }
  "restart" { Stop-All; Start-Jarvis }
  "status"  {
    if (Running) { Write-Host "running  pid $(Get-Content $Pidf)" } else { Write-Host "not running" }
    if (Up) {
      $d = Invoke-RestMethod "$Url/api/state"
      Write-Host "  model $($d.model) - voice $($d.voice) - speech $(if ($d.stt) {'on'} else {'off'})"
    }
  }
  "logs"    { Get-Content $Log -Wait -Tail 30 }
  default   { Get-Content $PSCommandPath -TotalCount 9 | Select-Object -Skip 2 }
}
