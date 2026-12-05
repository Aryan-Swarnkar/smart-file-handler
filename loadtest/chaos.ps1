# Live failure injection against the disposable load stack (Phase 13).
#
# The unit tests already cover the state machine, relay claims and sweeper with
# fakes. This script kills real containers while real uploads are in flight and
# then checks the things only a live stack can show: nothing is lost, nothing
# stays stuck, /readyz tells the truth, and the API recovers without a restart.
#
#   .\loadtest\chaos.ps1 -Scenario relay
#   .\loadtest\chaos.ps1 -Scenario worker
#   .\loadtest\chaos.ps1 -Scenario db
#   .\loadtest\chaos.ps1 -Scenario redis
#   .\loadtest\chaos.ps1 -Scenario s3
#   .\loadtest\chaos.ps1 -Scenario sigterm
#   .\loadtest\chaos.ps1 -Scenario all
#
# The load stack shares PostgreSQL/Redis/SeaweedFS with the dev stack (separate
# database / Redis db / bucket), so db/redis/s3 scenarios briefly disturb the
# dev API too. Sessions survive: tokens live in the database, not in a process.

param(
  [ValidateSet("worker", "relay", "db", "redis", "s3", "sigterm", "all")]
  [string]$Scenario = "all",
  [ValidateSet("s", "m", "l")]
  [string]$Preset = "s",
  [int]$Files = 15
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$ApiPort = 8010
$Api = "http://127.0.0.1:$ApiPort"
$Pg = "fin-sm-f-postgres-1"
$Redis = "fin-sm-f-redis-1"
$S3 = "fin-sm-f-s3-1"
$LoadDb = "smart_file_handler_load"
$Results = Join-Path $root "loadtest/results"
$Manifest = Join-Path $root "loadtest/.seed-$Preset.json"
if (-not (Test-Path $Manifest)) {
  throw "missing $Manifest - run: .\loadtest\run.ps1 seed -Preset $Preset"
}
# worker_throughput.py and the logins below must use the same accounts that
# are actually in the database right now.
$env:LOADTEST_MANIFEST = $Manifest
$Seed = Get-Content $Manifest -Raw | ConvertFrom-Json
New-Item -ItemType Directory -Force -Path $Results | Out-Null

$script:Failures = @()
$script:Bench = $null

function Write-Step([string]$Text) {
  Write-Host ""
  Write-Host "== $Text" -ForegroundColor Cyan
}

function Q([string]$Sql) {
  $out = docker exec $Pg psql -U postgres -d $LoadDb -tAc $Sql
  if ($LASTEXITCODE -ne 0) { throw "psql failed: $Sql" }
  return ($out -join "`n").Trim()
}

function ApiCode([string]$Path = "/healthz", [int]$TimeoutSec = 15) {
  try {
    return [int](Invoke-WebRequest -Uri "$Api$Path" -TimeoutSec $TimeoutSec -UseBasicParsing).StatusCode
  } catch {
    if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
    return 0
  }
}

function Wait-Until([scriptblock]$Condition, [int]$Seconds, [string]$What) {
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    if (& $Condition) { return $true }
    Start-Sleep -Seconds 1
  }
  Write-Host "TIMEOUT waiting for $What (${Seconds}s)" -ForegroundColor Red
  return $false
}

function Start-Bench([int]$Count, [int]$SizeKb = 8) {
  $log = Join-Path $Results ("chaos-bench-" + [guid]::NewGuid().ToString("N").Substring(0, 6) + ".log")
  $cmd = "uv run python loadtest/worker_throughput.py --files $Count --workers 1 --size $SizeKb --timeout 900 *> '$log'"
  $script:Bench = Start-Process pwsh -ArgumentList "-NoProfile", "-Command", $cmd -PassThru -WindowStyle Hidden
  Write-Host "bench started: $Count files x ${SizeKb}KiB (log: $log)"
  return $log
}

function Wait-Bench([int]$Seconds = 600) {
  if (-not $script:Bench) { return }
  if (-not $script:Bench.WaitForExit($Seconds * 1000)) {
    $script:Failures += "bench did not finish in ${Seconds}s"
    Write-Host "BENCH TIMEOUT" -ForegroundColor Red
    return
  }
  $script:Bench = $null
}

function Last-BenchLine {
  $f = Get-ChildItem $Results -Filter "chaos-bench-*.log" | Sort-Object LastWriteTime -Descending |
    Select-Object -First 1
  if ($f) { return (Get-Content $f.FullName -Tail 1) }
  return ""
}

function Check([bool]$Ok, [string]$What) {
  if ($Ok) {
    Write-Host "PASS  $What" -ForegroundColor Green
  } else {
    Write-Host "FAIL  $What" -ForegroundColor Red
    $script:Failures += $What
  }
}

function Stack-Healthy {
  $h = (ApiCode "/healthz") -eq 200
  $r = (ApiCode "/readyz") -eq 200
  return ($h -and $r)
}

foreach ($s in @($Scenario)) {
  switch ($s) {
    "relay" {
      Write-Step "relay: stop publisher, upload, restart, expect drain"
      docker stop sfh-load-relay | Out-Null
      $log = Start-Bench $Files
      Start-Sleep -Seconds 25
      $pending = [int](Q "SELECT count(*) FROM outbox WHERE published_at IS NULL")
      Check ($pending -gt 0) "outbox accumulated while relay was down (rows=$pending)"
      $uploaded = [int](Q "SELECT count(*) FROM files WHERE status = 'uploaded'")
      Check ($uploaded -gt 0) "files waited in 'uploaded' instead of being lost (rows=$uploaded)"
      docker start sfh-load-relay | Out-Null
      Wait-Bench 600
      $drained = [int](Q "SELECT count(*) FROM outbox WHERE published_at IS NULL")
      Check ($drained -eq 0) "outbox drained after relay restart (rows=$drained)"
      Check ((Last-BenchLine) -match "stuck=0") "all uploads reached a terminal state: $(Last-BenchLine)"
    }

    "worker" {
      Write-Step "worker: SIGKILL mid-task, restart, expect broker redelivery"
      # Deterministic in-flight kill: park the second worker so only worker-1
      # can claim, upload 4 MiB files so `processing` lasts long enough to see,
      # then freeze worker-1 the instant a row is caught (a paused container
      # cannot finish the task), and SIGKILL it. Docker thaws a paused container
      # to deliver SIGKILL, verified before this script shipped.
      docker stop sfh-load-worker-2 | Out-Null
      $log = Start-Bench $Files 4096
      $deadline = (Get-Date).AddSeconds(90)
      $started = $false
      while ((Get-Date) -lt $deadline) {
        if ([int](Q "SELECT count(*) FROM files WHERE status = 'processing'") -gt 0) {
          docker pause sfh-load-worker-1 | Out-Null
          $started = $true
          break
        }
        Start-Sleep -Milliseconds 100
      }
      Check $started "a task was caught in flight and frozen"
      Start-Sleep -Seconds 2
      $inflight = [int](Q "SELECT count(*) FROM files WHERE status = 'processing'")
      Check ($inflight -gt 0) "the task is still in flight after 2 s frozen (rows=$inflight)"
      docker kill sfh-load-worker-1 | Out-Null
      docker start sfh-load-worker-1 | Out-Null
      docker start sfh-load-worker-2 | Out-Null
      # Two independent mechanisms can redeliver: reject_on_worker_lost when the
      # process dies (fast, observed ~20 s) and the 300 s broker visibility
      # timeout if the broker never sees the disconnect. Either is correct; the
      # assertion is that every file still reaches a terminal state.
      Wait-Bench 900
      Check ((Last-BenchLine) -match "stuck=0") "redelivery finished every file: $(Last-BenchLine)"
      $stuck = [int](Q "SELECT count(*) FROM files WHERE status = 'processing' AND created_at < now() - interval '5 minutes'")
      Check ($stuck -eq 0) "no file left processing for more than 5 minutes (rows=$stuck)"
    }

    "db" {
      Write-Step "db: restart PostgreSQL under the API, expect pool_pre_ping recovery"
      Check (Stack-Healthy) "stack healthy before the restart"
      $sw = [Diagnostics.Stopwatch]::StartNew()
      docker restart $Pg | Out-Null
      $ok = Wait-Until { (ApiCode "/readyz") -eq 200 } 90 "readyz after DB restart"
      $sw.Stop()
      Check $ok ("readyz green again in {0:N1}s" -f $sw.Elapsed.TotalSeconds)
      $m = $Seed
      $email = $m.users[0].email
      $pw = $m.password
      $body = @{ email = $email; password = $pw } | ConvertTo-Json
      try {
        $login = Invoke-RestMethod -Uri "$Api/auth/login" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 20
        Check ($null -ne $login.access_token) "a real login works after the restart (no stale pool connection)"
      } catch {
        Check $false "login after DB restart failed: $($_.Exception.Message)"
      }
    }

    "redis" {
      Write-Step "redis: restart the broker/limiter, expect readyz to recover and limits to re-apply"
      Check (Stack-Healthy) "stack healthy before the restart"
      docker restart $Redis | Out-Null
      $ok = Wait-Until { (ApiCode "/readyz") -eq 200 } 60 "readyz after Redis restart"
      Check $ok "readyz green again after Redis came back"
      $m = $Seed
      $body = @{ email = $m.users[0].email; password = "definitely-wrong" } | ConvertTo-Json
      $codes = @()
      for ($i = 0; $i -lt 14; $i++) {
        try {
          $codes += [int](Invoke-WebRequest -Uri "$Api/auth/login" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 10 -UseBasicParsing).StatusCode
        } catch {
          if ($_.Exception.Response) { $codes += [int]$_.Exception.Response.StatusCode } else { $codes += 0 }
        }
      }
      Check ($codes -contains 429) "token bucket is enforcing again (14 bad logins -> $(($codes | Group-Object | ForEach-Object { "$($_.Name)x$($_.Count)" }) -join ', '))"
    }

    "s3" {
      Write-Step "s3: stop object storage, expect bounded failures, then recovery"
      docker stop $S3 | Out-Null
      $readyz = ApiCode "/readyz"
      Check ($readyz -eq 503) "/readyz reports unavailable while S3 is down (code=$readyz)"
      $m = $Seed
      $login = Invoke-RestMethod -Uri "$Api/auth/login" -Method Post -Body (@{ email = $m.users[0].email; password = $m.password } | ConvertTo-Json) -ContentType "application/json" -TimeoutSec 20
      $headers = @{ Authorization = "Bearer $($login.access_token)" }
      $initBody = @{ filename = "chaos-s3.bin"; content_type = "application/octet-stream"; size = 4096 } | ConvertTo-Json
      $sw = [Diagnostics.Stopwatch]::StartNew()
      try {
        $init = Invoke-RestMethod -Uri "$Api/files/init" -Method Post -Body $initBody -ContentType "application/json" -Headers $headers -TimeoutSec 30
        # Presigning is local, so init succeeds; the PUT is the part that fails.
        $putFailed = $false
        try {
          Invoke-WebRequest -Uri $init.upload_url -Method Put -Body ([byte[]]::new(4096)) -TimeoutSec 15 -UseBasicParsing | Out-Null
        } catch {
          $putFailed = $true
        }
        $sw.Stop()
        Check $putFailed ("upload to a dead store failed instead of hanging ({0:N1}s)" -f $sw.Elapsed.TotalSeconds)
      } catch {
        $sw.Stop()
        Check ($sw.Elapsed.TotalSeconds -lt 30) ("init failed fast while the store was down ({0:N1}s)" -f $sw.Elapsed.TotalSeconds)
      }
      docker start $S3 | Out-Null
      $ok = Wait-Until { (ApiCode "/readyz") -eq 200 } 90 "readyz after S3 restart"
      Check $ok "readyz green again after S3 came back"
      $log = Start-Bench 2
      Wait-Bench 300
      Check ((Last-BenchLine) -match "stuck=0") "a normal upload completes after recovery: $(Last-BenchLine)"
    }

    "sigterm" {
      Write-Step "sigterm: SIGTERM the API, expect a clean shutdown and no torn state"
      # uvicorn closes the listening socket as soon as it gets SIGTERM, so
      # "every new request during the window succeeds" is a property of a load
      # balancer, not of one replica. What one replica must do: exit 0 (not
      # 137), finish the shutdown hook that disposes the pool, and never leave
      # a half-written row behind.
      $before = [int](Q "SELECT count(*) FROM files")
      docker stop -t 20 sfh-load-api | Out-Null
      $exit = (docker inspect --format "{{.State.ExitCode}}" sfh-load-api).Trim()
      Check ($exit -eq "0") "the API exited cleanly on SIGTERM (exit=$exit, 137 = had to be killed)"
      $logs = (docker logs sfh-load-api 2>&1) -join "`n"
      Check ($logs -match "shutdown_complete") "the lifespan shutdown hook ran (engine disposed)"
      Check ($logs -notmatch 'HTTP/1\.1" 5\d\d') "no 5xx was served before the shutdown"
      docker start sfh-load-api | Out-Null
      $up = Wait-Until { (ApiCode "/healthz") -eq 200 } 90 "API after restart"
      Check $up "API came back after SIGTERM"
      $after = [int](Q "SELECT count(*) FROM files")
      Check ($after -ge $before) "no file row was lost by the restart ($before -> $after)"
    }

    "all" {
      foreach ($inner in @("relay", "db", "redis", "s3", "sigterm", "worker")) {
        & $PSCommandPath -Scenario $inner -Preset $Preset -Files $Files
        if ($LASTEXITCODE -ne 0) { $script:Failures += "scenario $inner failed" }
      }
    }
  }
}

Write-Step "restore the stack"
# A failed scenario must not leave a container parked: the next run (and the
# dev stack) expects everything up.
docker unpause sfh-load-worker-1 2>$null | Out-Null
foreach ($c in @("sfh-load-api", "sfh-load-worker-1", "sfh-load-worker-2", "sfh-load-relay", "sfh-load-beat", $Pg, $Redis, $S3)) {
  docker start $c 2>$null | Out-Null
}
$healthy = Wait-Until { (ApiCode "/readyz") -eq 200 } 120 "readyz after the chaos run"
Check $healthy "load stack is healthy again"

Write-Step "summary"
if ($script:Failures.Count -eq 0) {
  Write-Host "CHAOS PASSED" -ForegroundColor Green
  exit 0
}
Write-Host ("CHAOS FAILED: " + ($script:Failures -join "; ")) -ForegroundColor Red
exit 1
