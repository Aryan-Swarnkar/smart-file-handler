# Backup + restore drill (Phase 13).
#
# Proves the documented backup path actually restores: pg_dump the source,
# restore into a scratch database, compare per-table row counts, drop the
# scratch. Nothing in the source database is modified.
#
#   .\scripts\restore_drill.ps1                       # load DB -> sfh_restore_drill
#   .\scripts\restore_drill.ps1 -KeepScratch          # leave the scratch for inspection
#
# Safety rails on purpose:
#   - the source must be a *_load database (the disposable one); pointing this
#     at the dev database would be a decision, not an accident;
#   - the scratch name is fixed, so the script can never drop an arbitrary db;
#   - an existing scratch is refused rather than overwritten.

param(
  [string]$SourceDb = "smart_file_handler_load",
  [string]$ScratchDb = "sfh_restore_drill",
  [string]$Container = "fin-sm-f-postgres-1",
  [switch]$KeepScratch
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if ($SourceDb -notlike "*_load") {
  throw "refusing: source '$SourceDb' is not a *_load database"
}
if ($ScratchDb -ne "sfh_restore_drill") {
  throw "refusing: scratch must be named sfh_restore_drill (got '$ScratchDb')"
}
if ($SourceDb -eq $ScratchDb) { throw "source and scratch must differ" }

function Sql([string]$Db, [string]$Query) {
  $out = docker exec $Container psql -U postgres -d $Db -tAc $Query
  if ($LASTEXITCODE -ne 0) { throw "psql failed: $Query" }
  return $out
}

$exists = Sql "postgres" "SELECT 1 FROM pg_database WHERE datname = '$ScratchDb'"
if ($exists -eq "1") { throw "scratch database '$ScratchDb' already exists - drop it first" }

$dumpInContainer = "/tmp/restore_drill.dump"
Write-Host "dumping $SourceDb ..."
docker exec $Container sh -c "pg_dump -U postgres -Fc -d $SourceDb -f $dumpInContainer"
if ($LASTEXITCODE -ne 0) { throw "pg_dump failed" }

New-Item -ItemType Directory -Force -Path (Join-Path $root "backups") | Out-Null
$localDump = Join-Path $root "backups/restore_drill.dump"
docker cp "${Container}:$dumpInContainer" $localDump
if ($LASTEXITCODE -ne 0) { throw "docker cp failed" }
$sizeMb = [math]::Round((Get-Item $localDump).Length / 1MB, 2)
Write-Host "dump written: backups/restore_drill.dump ($sizeMb MB)"

Write-Host "creating $ScratchDb and restoring ..."
docker exec $Container createdb -U postgres $ScratchDb
if ($LASTEXITCODE -ne 0) { throw "createdb failed" }
docker exec $Container pg_restore -U postgres -d $ScratchDb --no-owner $dumpInContainer
if ($LASTEXITCODE -ne 0) { throw "pg_restore reported errors (see above)" }

$tables = (Sql $SourceDb "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1") -split "`n" |
  Where-Object { $_.Trim() -ne "" } | ForEach-Object { $_.Trim() }

$mismatches = @()
$rows = foreach ($t in $tables) {
  $src = [int64](Sql $SourceDb "SELECT count(*) FROM `"$t`"")
  $dst = [int64](Sql $ScratchDb "SELECT count(*) FROM `"$t`"")
  if ($src -ne $dst) { $mismatches += $t }
  [pscustomobject]@{ Table = $t; Source = $src; Restored = $dst; Match = ($src -eq $dst) }
}

$rows | Format-Table -AutoSize | Out-String | Write-Host
$total = ($rows | Measure-Object -Property Source -Sum).Sum
Write-Host "tables=$($tables.Count) rows=$total mismatches=$($mismatches.Count)"

$failed = $mismatches.Count -gt 0
if ($failed) {
  Write-Host "MISMATCH in: $($mismatches -join ', ')" -ForegroundColor Red
}

if ($KeepScratch) {
  Write-Host "scratch '$ScratchDb' kept (-KeepScratch)"
} else {
  # Only ever this one, script-created database.
  docker exec $Container dropdb -U postgres $ScratchDb
  if ($LASTEXITCODE -ne 0) { throw "dropdb failed" }
  Write-Host "scratch '$ScratchDb' dropped"
}
docker exec $Container rm -f $dumpInContainer | Out-Null

if ($failed) { exit 1 }
Write-Host "RESTORE DRILL PASSED" -ForegroundColor Green
