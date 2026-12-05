# loadtest — Phase 12 (load) + Phase 13 (battle test)

Load-test harness for smart-file-handler. Everything here runs against a
**dedicated disposable database**; the dev stack and your browser session are
not touched.

## What lives here

| File | Purpose |
|---|---|
| `seed.py` | Bulk COPY a realistic dataset (users, folder trees, files, labels, grants, public links). Presets `S` 1k/10k, `M` 10k/100k, `L` 50k/1M. Prints table/index sizes. |
| `locustfile.py` | Personas: Browser 80 %, Uploader 15 %, Sharer 5 %. Optional `stress`/`spike` shapes. |
| `access_depth.py` | Access-check latency for an inherited grant at folder depth 1/5/10/20 (decides for/against a closure table). |
| `size_sweep.py` | `/files`, `/search`, `/shared-with-me` latency at each seed preset (S/M/L). |
| `auth_bench.py` | Login throughput at concurrency C plus a `/healthz` probe: shows argon2 event-loop blocking and the fix. |
| `worker_throughput.py` | Upload → `done` pipeline rate for 1 / 2 / 4 worker containers (stub ML). |
| `chaos.ps1` | Live failure injection: kills relay/worker/db/redis/s3 or SIGTERMs the API while uploads are in flight, then checks the database. |
| `sampler.py` | One CSV row per minute during a run: shedding, pool timeouts, interval p95 from the Prometheus histogram, outbox/broker backlog, container memory. |
| `summarize.py` | Turns a sampler CSV into the markdown table used in `REPORT.md` / `docs/BATTLE_TEST.md`. |
| `run.ps1` | Driver for this Windows host (`make` is not installed). |
| `Makefile` | Same targets for Linux/CI. |
| `REPORT.md` | Measured results, bottleneck evidence, optimisation log, capacity statement. |

## Isolation model

| Resource | Dev | Load |
|---|---|---|
| PostgreSQL database | `smart_file_handler` | `smart_file_handler_load` |
| Redis database | `0` | `1` |
| S3 bucket | `smart-file-handler` | `smart-file-handler-load` |
| API | `:8000` (compose `api`) | `:8010` (`docker compose run` with env overrides) |
| Worker / relay / beat | `worker`, `relay`, `beat` | `sfh-load-worker-N`, `sfh-load-relay`, `sfh-load-beat` |

`docker compose run` joins the existing compose network, so Postgres, Redis,
SeaweedFS and ClamAV are shared processes but isolated by database / Redis db /
bucket. That keeps the extra footprint to ~1.4 GB (API, two workers, relay
and beat measured 163 + 440 + 454 + 99 + 224 MB) on a 16 GB host that is
already running the dev stack.

## Typical run

```powershell
.\loadtest\run.ps1 seed -Preset s     # ~1 min, drops/recreates *_load only
.\loadtest\run.ps1 up                 # api :8010 + 1 worker + relay + beat
.\loadtest\run.ps1 smoke              # 20 users / 45 s: wiring check
.\loadtest\run.ps1 load               # 1 000 users, 5/s ramp, 20 min hold
.\loadtest\run.ps1 stress             # +200 users every 2 min until the knee
.\loadtest\run.ps1 depth              # recursive-CTE latency by depth
.\loadtest\run.ps1 sweep              # endpoint latency at the current preset
.\loadtest\run.ps1 authbench          # 200 logins @50 + /healthz probe
.\loadtest\run.ps1 workers -Workers 4 # pipeline throughput matrix
.\loadtest\run.ps1 restart-api        # recreate only the API after a rebuild
.\loadtest\run.ps1 down
```

Failure injection and the server-side sampler (Phase 13 battle test):

```powershell
.\loadtest\chaos.ps1 -Scenario all -Preset s          # relay/db/redis/s3/sigterm/worker
uv run python loadtest/sampler.py --minutes 125 --out loadtest/results/soak.csv
uv run python loadtest/summarize.py loadtest/results/soak.csv --bucket 600
```

`stress` steps +200 users every 2 min to 1 200 and stops: one API process serves
~49 req/s and a virtual user generates ~0.5 req/s, so the knee is near 200-400
users and everything above it is a shedding plateau. A single Locust process is
also CPU-bound at ~1 000 users on this host, so a 2 000-user run would measure
the generator.

Data-size sweep: seed `m` and `l`, run `sweep` after each, and re-seed `s` for
the load/soak runs (`sweep` prints one markdown row per preset).

Results land in `loadtest/results/` (CSV + HTML), both gitignored: the report
quotes the numbers, the raw files are regenerable.

The locust personas refresh the access token every 13 minutes (rotation
included): a 24-minute run or a 2-hour soak otherwise dies on 401 after the
15-minute token lifetime. The load stack raises `AUTH_IP_RATELIMIT_PER_MINUTE`
because every virtual user shares one source IP; the per-(email, IP) login
bucket keeps its real 10/min value.

## Rules

- Never point locust at the dev stack or anything shared: the Uploader persona
  writes real objects.
- `ML_STUB=1` for every scripted run (AGENTS.md). The spec's real-model
  comparison is a single gated run with the dev stack stopped, reported
  separately — mixing it with locust on 16 GB invalidates both numbers.
- `seed.py --reset` refuses to drop any database whose name does not end in
  `_load`.
