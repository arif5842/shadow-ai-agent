@echo off
setlocal

set "SHADOW_ROOT=%~dp0"
if "%SHADOW_ROOT:~-1%"=="\" set "SHADOW_ROOT=%SHADOW_ROOT:~0,-1%"
set "PID_FILE=%SHADOW_ROOT%\database\shadow.pid"

if not exist "%PID_FILE%" (
    echo [SHADOW] database\shadow.pid nahi mila. Close SHADOW from HUD or Task Manager.
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$root = [System.IO.Path]::GetFullPath('%SHADOW_ROOT%');" ^
  "$pidFile = Join-Path $root 'database\shadow.pid';" ^
  "if (-not (Test-Path $pidFile)) { Write-Host '[SHADOW] PID file missing.'; exit 1 }" ^
  "$meta = @{};" ^
  "foreach ($line in Get-Content -Path $pidFile -Encoding UTF8) {" ^
  "  if ($line -match '^([^=]+)=(.*)$') { $meta[$matches[1].Trim()] = $matches[2].Trim() }" ^
  "}" ^
  "$pidVal = 0;" ^
  "if (-not [int]::TryParse($meta['pid'], [ref]$pidVal) -or $pidVal -le 0) {" ^
  "  Write-Host '[SHADOW] Invalid PID in database\shadow.pid. Close SHADOW from HUD or Task Manager.'; exit 1" ^
  "}" ^
  "$recExe = $meta['exe']; $recCmd = $meta['cmdline'];" ^
  "$proc = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $pidVal) -ErrorAction SilentlyContinue;" ^
  "if ($null -eq $proc) {" ^
  "  Write-Host ('[SHADOW] PID ' + $pidVal + ' stale hai (process running nahi hai). Close SHADOW from HUD or Task Manager.'); exit 1" ^
  "}" ^
  "$actualExe = if ($proc.ExecutablePath) { [System.IO.Path]::GetFullPath($proc.ExecutablePath) } else { '' };" ^
  "$expectedExe = if ($recExe) { [System.IO.Path]::GetFullPath($recExe) } else { '' };" ^
  "$actualCmd = if ($proc.CommandLine) { $proc.CommandLine.Trim() } else { '' };" ^
  "$exeMatch = ($actualExe -ne '') -and ($actualExe.Equals($expectedExe, [System.StringComparison]::OrdinalIgnoreCase));" ^
  "$cmdExact = ($actualCmd -ne '') -and ($actualCmd -eq $recCmd.Trim());" ^
  "$hasServer = $actualCmd.IndexOf('server.py', [System.StringComparison]::OrdinalIgnoreCase) -ge 0;" ^
  "$hasRoot = $actualCmd.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0;" ^
  "if (-not ($exeMatch -and $cmdExact -and $hasServer -and $hasRoot)) {" ^
  "  Write-Host ('PID ' + $pidVal + ' ka process SHADOW nahi hai. Manual check karo.'); exit 1" ^
  "}" ^
  "$port = 8765;" ^
  "$cfgPath = Join-Path $root 'config\config.json';" ^
  "if (Test-Path $cfgPath) { try { $cfg = Get-Content $cfgPath -Raw | ConvertFrom-Json; if ($cfg.app.port) { $port = [int]$cfg.app.port } } catch {} }" ^
  "$secret = '';" ^
  "$envPath = Join-Path $root '.env';" ^
  "if (Test-Path $envPath) { foreach ($l in Get-Content $envPath) { if ($l -match '^SHADOW_AUTH_SECRET=(.*)$') { $secret = $matches[1].Trim().Trim([char]34) } } }" ^
  "try {" ^
  "  $hdrs = @{}; if ($secret) { $hdrs['X-Shadow-Local-Secret'] = $secret };" ^
  "  Invoke-RestMethod -Method Post -Uri ('http://127.0.0.1:' + $port + '/api/shutdown') -Headers $hdrs -TimeoutSec 5 | Out-Null;" ^
  "} catch {}" ^
  "$deadline = (Get-Date).AddSeconds(5);" ^
  "while ((Get-Date) -lt $deadline) {" ^
  "  if (-not (Get-Process -Id $pidVal -ErrorAction SilentlyContinue)) { Write-Host '[SHADOW] Graceful shutdown complete.'; exit 0 }" ^
  "  Start-Sleep -Milliseconds 250;" ^
  "}" ^
  "Write-Host '[SHADOW] Graceful shutdown timed out; terminating verified process tree...';" ^
  "& taskkill /PID $pidVal /T /F | Out-Null;" ^
  "exit $LASTEXITCODE"

exit /b %ERRORLEVEL%
