# loadtest — Phase 12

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
| Worker / relay | `worker`, `relay` | `sfh-load-worker-N`, `sfh-load-relay` |

`docker compose run` joins the existing compose network, so Postgres, Redis,
SeaweedFS and ClamAV are shared processes but isolated by database / Redis db /
bucket. That keeps the extra footprint to ~1.3 GB (API 512 MB + worker 512 MB +
relay 256 MB) on a 16 GB host that is already running the dev stack.

## Typical run

```powershell
.\loadtest\run.ps1 seed -Preset s     # ~1 min, drops/recreates *_load only
.\loadtest\run.ps1 up                 # api :8010 + 1 worker + relay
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
