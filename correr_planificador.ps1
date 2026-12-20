# Corre el planificador de viajes en este PC (Google no bloquea esta conexión como a GitHub)
# y sube trip_prices.json al repo. Lo lanza la tarea programada "FlightMonitor-Planificador".
param([switch]$ForceSummary)

$ErrorActionPreference = "Continue"
$repo = $PSScriptRoot
Set-Location $repo
New-Item -ItemType Directory -Force (Join-Path $repo "logs") | Out-Null
$log = Join-Path $repo ("logs\planificador_{0}.log" -f (Get-Date -Format "yyyy-MM-dd"))
function Write-Log($msg) { "$(Get-Date -Format 'HH:mm:ss') $msg" | Out-File -Append -Encoding utf8 $log }

# evitar dos corridas a la vez (una corrida larga puede pasar de la hora)
$lock = Join-Path $repo ".planificador.lock"
if (Test-Path $lock) {
    $age = (Get-Date) - (Get-Item $lock).LastWriteTime
    if ($age.TotalMinutes -lt 180) { Write-Log "Ya hay una corrida en curso, se omite."; exit 0 }
}
Set-Content $lock (Get-Date)

try {
    # credenciales de Telegram
    foreach ($line in Get-Content (Join-Path $repo "local.env")) {
        if ($line -match '^\s*([A-Z_]+)\s*=\s*(.+?)\s*$') { Set-Item "env:$($Matches[1])" $Matches[2] }
    }
    if (-not $env:TELEGRAM_BOT_TOKEN -or -not $env:TELEGRAM_CHAT_ID) {
        Write-Log "Faltan TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID en local.env"; exit 1
    }

    $token = (gh auth token --user Steven2128) 2>$null
    $remote = "https://x-access-token:$token@github.com/Steven2128/flight-monitor.git"
    git pull -q --rebase --autostash $remote master 2>&1 | Out-File -Append -Encoding utf8 $log

    $env:PYTHONIOENCODING = "utf-8"
    $env:PYTHONUNBUFFERED = "1"   # log en vivo
    $env:QUERIES_PER_RUN  = "400"
    $env:WORKERS          = "3"
    $env:BROWSER_FALLBACK = "0"
    $env:FORCE_SUMMARY    = $(if ($ForceSummary) { "1" } else { "0" })
    Write-Log "Inicio planificador"
    python planificador.py 2>&1 | Out-File -Append -Encoding utf8 $log
    Write-Log "Fin planificador (código $LASTEXITCODE)"

    git add trip_prices.json
    git diff --staged --quiet
    if ($LASTEXITCODE -ne 0) {
        git commit -q -m "chore: update trip prices (PC) [skip ci]"
        git pull -q --rebase --autostash $remote master 2>&1 | Out-File -Append -Encoding utf8 $log
        git push -q $remote HEAD:master 2>&1 | Out-File -Append -Encoding utf8 $log
    }
} finally {
    Remove-Item $lock -ErrorAction SilentlyContinue
}
