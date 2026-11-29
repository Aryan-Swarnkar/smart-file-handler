# Phase 12 load-test entry points (Linux/CI parity; on the Windows dev host
# use loadtest/run.ps1 instead - `make` is not installed there).
#
#   make seed PRESET=s
#   make up
#   make smoke
#   make load
#   make down
#
# The load stack is a separate database (smart_file_handler_load), Redis db 1
# and S3 bucket, on the same containers as the dev stack.

SHELL := /bin/bash
PRESET ?= s
API ?= http://127.0.0.1:8010
MANIFEST := loadtest/.seed-$(PRESET).json
RESULTS := loadtest/results

ENV_ARGS := -e ENV=development \
  -e DATABASE_URL=postgresql+asyncpg://postgres:postgres@postgres:5432/smart_file_handler_load \
  -e REDIS_URL=redis://redis:6379/1 \
  -e S3_BUCKET=smart-file-handler-load \
  -e S3_ENDPOINT_URL=http://s3:8333 \
  -e S3_PUBLIC_ENDPOINT_URL=http://127.0.0.1:9000 \
  -e AUTH_IP_RATELIMIT_PER_MINUTE=100000 \
  -e ML_STUB=1 -e OTEL_ENABLED=0 -e CLAMAV_HOST=clamav

.PHONY: seed up down restart-api smoke load stress spike soak depth sweep authbench workers clean

seed:            ## drop/recreate the load DB, migrate, bulk COPY
	uv run python loadtest/seed.py --preset $(PRESET) --reset

up:              ## load api (8010) + one worker + relay
	docker compose run -d --name sfh-load-api -p 127.0.0.1:8010:8000 $(ENV_ARGS) api
	docker compose run -d --name sfh-load-worker-1 $(ENV_ARGS) worker
	docker compose run -d --name sfh-load-relay $(ENV_ARGS) relay
	@for i in $$(seq 1 60); do \
	  curl -fsS $(API)/healthz >/dev/null && { echo "ready: $(API)"; exit 0; }; sleep 1; \
	done; echo "api not healthy" >&2; exit 1

down:
	-docker rm -f sfh-load-api sfh-load-relay sfh-load-worker-1 sfh-load-worker-2 sfh-load-worker-3 sfh-load-worker-4

restart-api:
	-docker rm -f sfh-load-api
	docker compose run -d --name sfh-load-api -p 127.0.0.1:8010:8000 $(ENV_ARGS) api
	@for i in $$(seq 1 60); do \
	  curl -fsS $(API)/healthz >/dev/null && { echo "ready: $(API)"; exit 0; }; sleep 1; \
	done; echo "api not healthy" >&2; exit 1

mkdir-results:
	@mkdir -p $(RESULTS)

smoke: mkdir-results
	LOADTEST_MANIFEST=$(MANIFEST) uv run locust -f loadtest/locustfile.py --headless \
	  --host $(API) --only-summary -u 20 -r 5 -t 45s --csv $(RESULTS)/smoke --html $(RESULTS)/smoke.html

load: mkdir-results
	LOADTEST_MANIFEST=$(MANIFEST) uv run locust -f loadtest/locustfile.py --headless \
	  --host $(API) --only-summary -u 1000 -r 5 -t 24m --csv $(RESULTS)/load --html $(RESULTS)/load.html

stress: mkdir-results
	LOADTEST_MANIFEST=$(MANIFEST) LOADTEST_SHAPE=stress uv run locust -f loadtest/locustfile.py \
	  --headless --host $(API) --only-summary -t 24m --csv $(RESULTS)/stress --html $(RESULTS)/stress.html

spike: mkdir-results
	LOADTEST_MANIFEST=$(MANIFEST) LOADTEST_SHAPE=spike uv run locust -f loadtest/locustfile.py \
	  --headless --host $(API) --only-summary -t 2m30s --csv $(RESULTS)/spike --html $(RESULTS)/spike.html

soak: mkdir-results
	LOADTEST_MANIFEST=$(MANIFEST) uv run locust -f loadtest/locustfile.py --headless \
	  --host $(API) --only-summary -u 200 -r 5 -t 2h --csv $(RESULTS)/soak --html $(RESULTS)/soak.html

depth:
	LOADTEST_MANIFEST=$(MANIFEST) uv run python loadtest/access_depth.py --host $(API) --requests 300

sweep:
	LOADTEST_MANIFEST=$(MANIFEST) uv run python loadtest/size_sweep.py --host $(API) --label $(shell echo $(PRESET) | tr a-z A-Z) --requests 80

authbench:
	LOADTEST_MANIFEST=$(MANIFEST) uv run python loadtest/auth_bench.py --host $(API) --users 200 --concurrency 50

workers:         ## WORKERS=1|2|4
	for n in $$(seq 2 $(WORKERS)); do docker compose run -d --name sfh-load-worker-$$n $(ENV_ARGS) worker; done
	for n in 2 3 4; do [ $$n -gt $(WORKERS) ] && docker rm -f sfh-load-worker-$$n || true; done
	LOADTEST_MANIFEST=$(MANIFEST) uv run python loadtest/worker_throughput.py --host $(API) --files 200 --workers $(WORKERS)

clean:
	rm -f $(RESULTS)/*.csv $(RESULTS)/*.html
