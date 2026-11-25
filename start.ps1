<#
InfraSight AI: one-click start for Windows.

  .\start.cmd            (or double-click it) checks everything, starts the backend and the frontend in their own
                         windows and opens the browser
  .\start.cmd -Check     only runs the checks and prints the two commands

It checks:
  - the Python environment and the frontend packages are installed;
  - Ollama is running (it starts the Ollama app if needed) and both models are installed;
  - the laptop is plugged in (the local AI is about 3x slower on battery);
  - the ports are free. If another program holds 8000 or 5173, the next free port is used and the frontend is
    pointed at it, so "WinError 10013" cannot happen.

The backend runs WITHOUT --reload: with --reload a running AI job keeps the old code alive after an edit.
Stop the app by closing its two windows (or Ctrl+C in them).
#>
param([int]$ApiPort = 8000, [int]$WebPort = 5173, [switch]$Check, [switch]$Hidden, [switch]$NoBrowser)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root '.venv\Scripts\python.exe'
$problems = 0

function Step($text) { Write-Host "`n> $text" -ForegroundColor Cyan }
function Ok($text) { Write-Host "  OK  $text" -ForegroundColor Green }
function Warn($text) { Write-Host "  !!  $text" -ForegroundColor Yellow; $script:problems++ }
function Test-Url($url) { try { Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 3 | Out-Null; $true } catch { $false } }
function Get-FreePort([int]$port) {
    while (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) { $port++ }
    return $port
}

Step 'Project files'
if (-not (Test-Path $python)) { throw "The Python environment is missing ($python). Follow the Setup steps in README.md first." }
if (-not (Test-Path (Join-Path $root 'frontend\node_modules'))) { throw "frontend\node_modules is missing. Run: cd frontend; npm.cmd install" }
Ok 'Python environment and frontend packages found'

Step 'Local AI (Ollama)'
$ollamaDir = Join-Path $env:LOCALAPPDATA 'Programs\Ollama'
if (-not (Get-Command ollama -ErrorAction SilentlyContinue) -and (Test-Path $ollamaDir)) { $env:Path += ";$ollamaDir" }
if (-not (Test-Url 'http://127.0.0.1:11434/api/version')) {
    $app = Join-Path $ollamaDir 'ollama app.exe'
    if (-not $Check -and (Test-Path $app)) {
        Write-Host '  ..  Ollama is not running; starting it'
        Start-Process $app
        foreach ($i in 1..30) { if (Test-Url 'http://127.0.0.1:11434/api/version') { break }; Start-Sleep -Seconds 1 }
    }
}
if (Test-Url 'http://127.0.0.1:11434/api/version') {
    Push-Location (Join-Path $root 'backend')
    $wanted = & $python -c "from app.config import settings; print(settings.text_model); print(settings.vision_model)"
    Pop-Location
    $installed = (Invoke-RestMethod 'http://127.0.0.1:11434/api/tags').models.name
    foreach ($model in $wanted) {
        if ($installed -contains $model) { Ok "$model installed" }
        else { Warn "$model is missing. Run: ollama pull $model   (use a network that does not intercept HTTPS, e.g. a phone hotspot)" }
    }
} else { Warn 'Ollama is not running. Start the Ollama app; AI uploads fail until it runs.' }

Step 'Power'
$battery = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1
if ($battery -and $battery.BatteryStatus -eq 1) {
    Warn "On battery ($($battery.EstimatedChargeRemaining)%). Plug in: the AI is about 3x slower on battery and long DPRs can time out."
} else { Ok 'Plugged in' }

Step 'Ports'
$api = Get-FreePort $ApiPort
$web = Get-FreePort $WebPort
if ($api -ne $ApiPort) { Write-Host "  ..  Port $ApiPort is used by another program; the backend uses $api" } else { Ok "Backend port $api" }
if ($web -ne $WebPort) { Write-Host "  ..  Port $WebPort is in use; the frontend uses $web" } else { Ok "Frontend port $web" }

$backendCmd = "Set-Location '$root\backend'; & '$python' -m uvicorn app.main:app --host 127.0.0.1 --port $api"
$frontendCmd = "Set-Location '$root\frontend'; `$env:API_URL = 'http://127.0.0.1:$api'; npm.cmd run dev -- --host 127.0.0.1 --port $web --strictPort"
if ($Check) {
    Step 'Commands (not started because of -Check)'
    Write-Host "  Backend : $backendCmd"
    Write-Host "  Frontend: $frontendCmd"
    exit $problems
}

Step 'Starting'
$style = if ($Hidden) { 'Hidden' } else { 'Normal' }
$backend = Start-Process powershell -ArgumentList '-NoExit', '-NoProfile', '-Command', $backendCmd -WindowStyle $style -PassThru
$frontend = Start-Process powershell -ArgumentList '-NoExit', '-NoProfile', '-Command', $frontendCmd -WindowStyle $style -PassThru
foreach ($i in 1..60) { if (Test-Url "http://127.0.0.1:$api/api/health") { break }; Start-Sleep -Seconds 1 }
foreach ($i in 1..60) { if (Test-Url "http://127.0.0.1:$web/") { break }; Start-Sleep -Seconds 1 }
if (Test-Url "http://127.0.0.1:$api/api/health") { Ok "Backend  http://127.0.0.1:$api/docs   (window $($backend.Id))" }
else { Warn "The backend did not answer; read the error in its window (process $($backend.Id))." }
if (Test-Url "http://127.0.0.1:$web/") { Ok "Frontend http://localhost:$web   (window $($frontend.Id))" }
else { Warn "The frontend did not answer; read the error in its window (process $($frontend.Id))." }
if (-not $NoBrowser -and -not $Hidden) { Start-Process "http://localhost:$web" }
Write-Host "`nSign in as manager / manager123 (DPR and plans) or engineer / engineer123 (My day)."
Write-Host 'Stop the app by closing its two windows.'
