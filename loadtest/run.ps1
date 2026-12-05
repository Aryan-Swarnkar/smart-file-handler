# Load-test driver for Phase 12 (Windows host; `make` is not installed here).
#
#   .\loadtest\run.ps1 seed      [-Preset s|m|l]   drop/recreate the *_load DB, migrate, COPY
#   .\loadtest\run.ps1 up            [-Workers 1|2|4]  start load api + workers + relay + beat
#   .\loadtest\run.ps1 down                        remove the load containers
#   .\loadtest\run.ps1 smoke                      20 users, 45 s     (wiring check)
#   .\loadtest\run.ps1 load                       1000 users, 24 min (ramp 5/s, 20 min hold)
#   .\loadtest\run.ps1 stress                     step +200 users/2 min to 1200 (knee)
#   .\loadtest\run.ps1 spike                      20 -> 1000 -> 20, 2.5 min
#   .\loadtest\run.ps1 soak                       200 users, 2 h
#   .\loadtest\run.ps1 depth                      access-check latency at depth 1/5/10/20
#   .\loadtest\run.ps1 workers -Workers 1|2|4     pipeline throughput with N workers
#
# The load stack is a SEPARATE database (smart_file_handler_load), Redis db 1
# and S3 bucket (smart-file-handler-load) on the SAME postgres/redis/s3/clamav
# containers, so the dev stack and your logged-in browser session are untouched.

param(
  [Parameter(Position = 0)]
  [ValidateSet("help", "seed", "up", "down", "restart-api", "smoke", "load", "stress", "spike", "soak", "depth", "sweep", "workers", "authbench")]
  [string]$Action = "help",

  [ValidateSet("s", "m", "l")]
  [string]$Preset = "s",

  [ValidateSet(1, 2, 4)]
  [int]$Workers = 1,

  [int]$Users = 0,
  [string]$Duration = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$ApiPort = 8010
$Host_ = "http://127.0.0.1:$ApiPort"
$LoadDb = "smart_file_handler_load"
$LoadBucket = "smart-file-handler-load"
$Results = Join-Path $root "loadtest/results"
New-Item -ItemType Directory -Force -Path $Results | Out-Null

# Container-internal hostnames: these run inside the compose network.
$EnvArgs = @(
  "-e", "ENV=development",
  "-e", "DATABASE_URL=postgresql+asyncpg://postgres:postgres@postgres:5432/$LoadDb",
  "-e", "REDIS_URL=redis://redis:6379/1",
  "-e", "S3_BUCKET=$LoadBucket",
  "-e", "S3_ENDPOINT_URL=http://s3:8333",
  "-e", "S3_PUBLIC_ENDPOINT_URL=http://127.0.0.1:9000",
  # Every virtual user shares one source IP. The per-(email,IP) login bucket
  # stays at its real 10/min, but the coarse per-IP bucket would cap logins at
  # 2/s and the run would measure the limiter instead of the API.
  "-e", "AUTH_IP_RATELIMIT_PER_MINUTE=100000",
  "-e", "ML_STUB=1",
  "-e", "OTEL_ENABLED=0",
  "-e", "CLAMAV_HOST=clamav"
)

function Wait-Ready {
  param([int]$Seconds = 90)
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try {
      $resp = Invoke-WebRequest -UseBasicParsing -Uri "$Host_/healthz" -TimeoutSec 2
      if ($resp.StatusCode -eq 200) { Write-Host "load api ready at $Host_"; return }
    } catch { Start-Sleep -Milliseconds 750 }
  }
  throw "load api did not become healthy within $Seconds s (docker logs sfh-load-api)"
}

function Start-Worker {
  param([int]$Index)
  docker compose run -d --name "sfh-load-worker-$Index" @EnvArgs worker | Out-Null
}

function Start-Beat {
  # The sweeper (stuck rows, expired pending uploads, idempotency keys) must
  # run in the load stack too, otherwise a soak measures a system that never
  # reclaims anything. Separate container, same failure domain rule as prod.
  docker compose run -d --name sfh-load-beat @EnvArgs beat | Out-Null
}

switch ($Action) {
  "help" {
    Get-Content $PSCommandPath | Select-Object -First 22
    break
  }

  "seed" {
    # Destructive by design: --reset refuses any database not ending in _load.
    uv run python loadtest/seed.py --preset $Preset --reset
    break
  }

  "up" {
    docker compose run -d --name sfh-load-api -p "127.0.0.1:${ApiPort}:8000" @EnvArgs api | Out-Null
    for ($i = 1; $i -le $Workers; $i++) { Start-Worker -Index $i }
    docker compose run -d --name sfh-load-relay @EnvArgs relay | Out-Null
    Start-Beat
    Wait-Ready
    docker ps --filter "name=sfh-load-" --format "{{.Names}}  {{.Status}}"
    break
  }

  "down" {
    foreach ($name in @("sfh-load-api", "sfh-load-relay", "sfh-load-beat", "sfh-load-worker-1", "sfh-load-worker-2", "sfh-load-worker-3", "sfh-load-worker-4")) {
      docker rm -f $name 2>$null | Out-Null
    }
    Write-Host "load containers removed"
    break
  }

  "restart-api" {
    # Only the API: after a rebuild the worker/relay keep their queue state.
    docker rm -f sfh-load-api 2>$null | Out-Null
    docker compose run -d --name sfh-load-api -p "127.0.0.1:${ApiPort}:8000" @EnvArgs api | Out-Null
    Wait-Ready
    break
  }

  { $_ -in "smoke", "load", "stress", "spike", "soak" } {
    $manifest = "loadtest/.seed-$Preset.json"
    if (-not (Test-Path $manifest)) { throw "missing $manifest - run: .\loadtest\run.ps1 seed -Preset $Preset" }
    $env:LOADTEST_MANIFEST = $manifest
    $tag = "loadtest/results/$Action-$Preset"
    $env:LOADTEST_SHAPE = ""
    $locustArgs = @()
    switch ($Action) {
      "smoke"  { $locustArgs = @("-u", "20", "-r", "5", "-t", "45s") }
      "load"   { $locustArgs = @("-u", "1000", "-r", "5", "-t", "24m") }
      "stress" { $env:LOADTEST_SHAPE = "stress"; $locustArgs = @("-t", "24m") }
      "spike"  { $env:LOADTEST_SHAPE = "spike";  $locustArgs = @("-t", "2m30s") }
      "soak"   { $locustArgs = @("-u", "200", "-r", "5", "-t", "2h") }
    }
    # Manual overrides (either one replaces the scripted -u/-t pair).
    if ($Users -gt 0 -or $Duration) {
      $u = if ($Users -gt 0) { $Users } else { 1000 }
      $t = if ($Duration) { $Duration } else { "20m" }
      $env:LOADTEST_SHAPE = ""
      $locustArgs = @("-u", "$u", "-r", "5", "-t", $t)
    }

    uv run locust -f loadtest/locustfile.py --headless --host $Host_ `
      --only-summary --csv $tag --html "$tag.html" @locustArgs
    $code = $LASTEXITCODE
    Write-Host "locust exit=$code  results: $tag.csv / $tag.html"
    break
  }

  "depth" {
    if (-not (Test-Path "loadtest/.seed-$Preset.json")) { throw "seed preset $Preset first" }
    $env:LOADTEST_MANIFEST = "loadtest/.seed-$Preset.json"
    uv run python loadtest/access_depth.py --host $Host_ --requests 300
    break
  }

  "sweep" {
    # Run once per preset (seed -Preset s|m|l first); the label is the preset.
    if (-not (Test-Path "loadtest/.seed-$Preset.json")) { throw "seed preset $Preset first" }
    $env:LOADTEST_MANIFEST = "loadtest/.seed-$Preset.json"
    uv run python loadtest/size_sweep.py --host $Host_ --label $Preset.ToUpper() --requests 80
    break
  }

  "authbench" {
    if (-not (Test-Path "loadtest/.seed-$Preset.json")) { throw "seed preset $Preset first" }
    $env:LOADTEST_MANIFEST = "loadtest/.seed-$Preset.json"
    uv run python loadtest/auth_bench.py --host $Host_ --users 200 --concurrency 50
    break
  }

  "workers" {
    if (-not (Test-Path "loadtest/.seed-$Preset.json")) { throw "seed preset $Preset first" }
    $env:LOADTEST_MANIFEST = "loadtest/.seed-$Preset.json"
    for ($i = 2; $i -le $Workers; $i++) { Start-Worker -Index $i }
    if ($Workers -eq 1) {
      foreach ($name in @("sfh-load-worker-2", "sfh-load-worker-3", "sfh-load-worker-4")) {
        docker rm -f $name 2>$null | Out-Null
      }
    }
    Start-Sleep -Seconds 5
    uv run python loadtest/worker_throughput.py --host $Host_ --files 200 --workers $Workers
    break
  }
}
