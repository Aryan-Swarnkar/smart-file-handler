"""Locust personas for the Phase 12 load test.

Traffic mix mirrors the product's own read/write ratio:

    Browser   80%  login once, then folders / file list / open / search / shared
    Uploader  15%  init -> presigned PUT -> complete -> poll to a terminal state
    Sharer     5%  grant + revoke, link create + anonymous access + revoke

Every virtual user logs in as a DIFFERENT seeded account (the manifest has
1 200), so per-user keyset pagination and per-user access checks are exercised
the way they are in production - not as one hot account.

Run (host is the load API, never the dev stack):

    uv run locust -f loadtest/locustfile.py --headless -u 50 -r 10 -t 30s \
        --host http://127.0.0.1:8010

Environment:
    LOADTEST_MANIFEST   default loadtest/.seed-s.json (written by seed.py)
    LOADTEST_SHAPE      "", "stress" or "spike" (selects a LoadTestShape)

Uploads use fresh random bytes per request so the sha256 integrity check keeps
its real cost and dedup never fires (dedup-by-reuse is CUT in v3).
"""

from __future__ import annotations

import itertools
import json
import os
import random
import time
import uuid
from pathlib import Path
from typing import Any

import requests
from locust import HttpUser, LoadTestShape, between, events, task

MANIFEST_PATH = Path(
    os.environ.get(
        "LOADTEST_MANIFEST",
        Path(__file__).resolve().parent / ".seed-s.json",
    )
)

# Stable, unique index per spawned virtual user (memory addresses can collide
# after a greenlet is recycled).
_user_counter = itertools.count()


def _load_manifest() -> dict[str, Any]:
    if not MANIFEST_PATH.exists():
        raise SystemExit(
            f"manifest not found: {MANIFEST_PATH}\n"
            "run `uv run python loadtest/seed.py --preset s --reset` first"
        )
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


@events.test_start.add_listener
def _announce(environment: Any, **_kwargs: Any) -> None:
    manifest = _load_manifest()
    print(
        f"loadtest: preset={manifest['preset']} users_in_manifest="
        f"{len(manifest['users'])} files={manifest['counts'].get('files', 0):,} "
        f"manifest={MANIFEST_PATH.name}"
    )


class _SeededUser(HttpUser):
    """Shared login/lookup plumbing. Never instantiated directly."""

    abstract = True
    wait_time = between(0.5, 2.5)

    def on_start(self) -> None:
        manifest = _load_manifest()
        # One account per virtual user, chosen by this instance's ordinal so a
        # re-spawned user does not drift onto someone else's data.
        idx = next(_user_counter) % len(manifest["users"])
        entry = manifest["users"][idx]
        self.email = entry["email"]
        self.root: str = entry["root"]
        self.folders: list[str] = entry["folders"]
        self.file_ids: list[str] = entry["files"]
        self.other_email = manifest["users"][(idx + 1) % len(manifest["users"])][
            "email"
        ]
        self.link_tokens: list[str] = [link["token"] for link in manifest["links"]]
        self.password: str = manifest["password"]
        self._refresh_token = ""
        self._token_deadline = 0.0
        self._login()

    def _apply_tokens(self, payload: dict[str, Any]) -> None:
        self.client.headers["Authorization"] = f"Bearer {payload['access_token']}"
        self._refresh_token = payload["refresh_token"]
        # Refresh a minute before expiry: a 24-minute run (and a 2-hour soak)
        # outlives the 15-minute access token, and the first version of this
        # file logged in exactly once - 55k requests died on 401 after minute
        # 15. Renewal is part of the workload now, as it is in a real client.
        self._token_deadline = time.time() + max(30, int(payload["expires_in"]) - 60)

    def _login(self) -> bool:
        for attempt in range(4):
            with self.client.post(
                "/auth/login",
                json={"email": self.email, "password": self.password},
                name="POST /auth/login",
                catch_response=True,
            ) as resp:
                if resp.status_code == 200:
                    self._apply_tokens(resp.json())
                    return True
                if resp.status_code == 429 and attempt < 3:
                    # The limiter is working; not an API failure. The load
                    # stack raises the per-IP auth knob because every virtual
                    # user shares one address, but a stray bucket is waited out.
                    resp.success()
                    time.sleep(float(resp.headers.get("Retry-After", "2")))
                    continue
                resp.failure(f"login {resp.status_code}: {resp.text[:200]}")
                return False
        return False

    def _ensure_token(self) -> bool:
        """Refresh before expiry (rotating the refresh token), else re-login."""
        if time.time() < self._token_deadline:
            return True
        if not self._refresh_token:
            # on_start's login failed (e.g. the API was shedding): there is
            # nothing to refresh, so try a full login again instead of sending
            # an empty token and recording a 422 as an API error.
            return self._login()
        with self.client.post(
            "/auth/refresh",
            json={"refresh_token": self._refresh_token},
            name="POST /auth/refresh",
            catch_response=True,
        ) as resp:
            if resp.status_code == 200:
                self._apply_tokens(resp.json())
                return True
            resp.failure(f"refresh {resp.status_code}: {resp.text[:200]}")
        return self._login()

    def pick_folder(self) -> str:
        return random.choice([self.root, *self.folders])

    def pick_file(self) -> str:
        return random.choice(self.file_ids)


class BrowserUser(_SeededUser):
    weight = 80
    wait_time = between(0.5, 2.5)

    def on_start(self) -> None:
        super().on_start()
        self._cursor: str | None = None

    @task(8)
    def browse_folders(self) -> None:
        if not self._ensure_token():
            return
        folder = self.pick_folder()
        with self.client.get(
            f"/folders/{folder}/children",
            params={"limit": 20},
            name="GET /folders/{id}/children",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")

    @task(10)
    def list_files(self) -> None:
        if not self._ensure_token():
            return
        params: dict[str, Any] = {"limit": 20}
        roll = random.random()
        if roll < 0.15:
            params["kind"] = random.choice(["image", "pdf", "other"])
        elif roll < 0.25 and self._cursor:
            params["cursor"] = self._cursor
        with self.client.get(
            "/files", params=params, name="GET /files", catch_response=True
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")
                return
            self._cursor = resp.json().get("next_cursor")

    @task(6)
    def open_file(self) -> None:
        if not self._ensure_token():
            return
        fid = self.pick_file()
        with self.client.get(
            f"/files/{fid}", name="GET /files/{id}", catch_response=True
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")

    @task(3)
    def file_url(self) -> None:
        if not self._ensure_token():
            return
        fid = self.pick_file()
        with self.client.get(
            f"/files/{fid}/url",
            params={"download": random.choice(["true", "false"])},
            name="GET /files/{id}/url",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")

    @task(5)
    def search(self) -> None:
        if not self._ensure_token():
            return
        # Full-text (english stemmed) and fuzzy/trigram paths are different
        # indexes; hit both.
        term = random.choice(
            ["report", "ledger", "design", "invoice", "budget", "note"]
        )
        if random.random() < 0.3:
            term = term[:-1]  # partial word -> pg_trgm path
        with self.client.get(
            "/search",
            params={"q": term, "limit": 20},
            name="GET /search",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")

    @task(2)
    def shared_with_me(self) -> None:
        if not self._ensure_token():
            return
        with self.client.get(
            "/shared-with-me",
            params={"limit": 20},
            name="GET /shared-with-me",
            catch_response=True,
        ) as resp:
            if resp.status_code != 200:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")


class UploaderUser(_SeededUser):
    weight = 15
    wait_time = between(2.0, 6.0)

    POLL_TIMEOUT = 60.0
    POLL_INTERVAL = 0.5

    @task
    def upload(self) -> None:
        if not self._ensure_token():
            return
        size = random.randint(4_096, 65_536)
        # Unique bytes every time: the integrity sha256 is real work, and no
        # two uploads may collide on content.
        body = uuid.uuid4().bytes + os.urandom(size - 16)
        name = f"load-{uuid.uuid4().hex[:12]}.bin"

        with self.client.post(
            "/files/init",
            json={
                "filename": name,
                "content_type": "application/octet-stream",
                "size": len(body),
                "folder_id": random.choice([None, *self.folders]),
            },
            name="POST /files/init",
            catch_response=True,
        ) as resp:
            if resp.status_code != 201:
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")
                return
            init = resp.json()

        # Absolute presigned URL: locust records it under its own name.
        with self.client.put(
            init["upload_url"],
            data=body,
            name="PUT presigned",
            catch_response=True,
        ) as put:
            if put.status_code not in (200, 204):
                put.failure(f"{put.status_code}: {put.text[:160]}")
                return

        with self.client.post(
            f"/files/{init['file_id']}/complete",
            name="POST /files/{id}/complete",
            catch_response=True,
        ) as done:
            if done.status_code not in (200, 202):
                done.failure(f"{done.status_code}: {done.text[:160]}")
                return

        deadline = time.time() + self.POLL_TIMEOUT
        while time.time() < deadline:
            time.sleep(self.POLL_INTERVAL)
            with self.client.get(
                f"/files/{init['file_id']}",
                name="GET /files/{id} [pipeline poll]",
                catch_response=True,
            ) as poll:
                if poll.status_code != 200:
                    poll.failure(f"{poll.status_code}: {poll.text[:160]}")
                    return
                status = poll.json().get("status")
                if status in ("done", "failed", "quarantined"):
                    if status != "done":
                        poll.failure(f"pipeline ended {status}")
                    return
        # Never reached a terminal state: the worker/relay is the bottleneck.
        self.environment.events.request.fire(
            request_type="PIPELINE",
            name="upload never reached a terminal state",
            response_time=int(self.POLL_TIMEOUT * 1000),
            response_length=0,
            exception=TimeoutError("pipeline did not finish in 60 s"),
            context={},
        )


class SharerUser(_SeededUser):
    weight = 5
    wait_time = between(3.0, 8.0)

    def on_start(self) -> None:
        super().on_start()
        # Anonymous requests must not carry the owner's bearer token.
        self.anon = requests.Session()

    @task(4)
    def grant_and_revoke(self) -> None:
        if not self._ensure_token():
            return
        folder = random.choice(self.folders)
        with self.client.post(
            f"/folders/{folder}/grants",
            json={"email": self.other_email, "role": "viewer"},
            name="POST /folders/{id}/grants",
            catch_response=True,
        ) as resp:
            if resp.status_code not in (200, 201):
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")
                return
            grantee = resp.json()["grantee_id"]
        self.client.delete(
            f"/folders/{folder}/grants/{grantee}",
            name="DELETE /folders/{id}/grants/{grantee}",
        )

    @task(3)
    def link_round_trip(self) -> None:
        if not self._ensure_token():
            return
        fid = self.pick_file()
        with self.client.post(
            f"/files/{fid}/links",
            json={"allow_download": True},
            name="POST /files/{id}/links",
            catch_response=True,
        ) as resp:
            if resp.status_code not in (200, 201):
                resp.failure(f"{resp.status_code}: {resp.text[:160]}")
                return
            link = resp.json()

        started = time.perf_counter()
        try:
            anon = self.anon.get(
                f"{self.host}/s/{link['token']}", timeout=10
            )
        except requests.RequestException as exc:
            self.environment.events.request.fire(
                request_type="GET",
                name="GET /s/{token} (anon)",
                response_time=int((time.perf_counter() - started) * 1000),
                response_length=0,
                exception=exc,
                context={},
            )
        else:
            self.environment.events.request.fire(
                request_type="GET",
                name="GET /s/{token} (anon)",
                response_time=int((time.perf_counter() - started) * 1000),
                response_length=len(anon.content),
                exception=None if anon.status_code == 200 else RuntimeError(
                    f"{anon.status_code}: {anon.text[:160]}"
                ),
                context={},
            )
        self.client.delete(
            f"/links/{link['id']}", name="DELETE /links/{id}"
        )

    @task(2)
    def browse_anonymous_link(self) -> None:
        if not self.link_tokens:
            return
        token = random.choice(self.link_tokens)
        started = time.perf_counter()
        try:
            anon = self.anon.get(f"{self.host}/s/{token}", timeout=10)
        except requests.RequestException as exc:
            self.environment.events.request.fire(
                request_type="GET",
                name="GET /s/{token} (seeded, anon)",
                response_time=int((time.perf_counter() - started) * 1000),
                response_length=0,
                exception=exc,
                context={},
            )
        else:
            self.environment.events.request.fire(
                request_type="GET",
                name="GET /s/{token} (seeded, anon)",
                response_time=int((time.perf_counter() - started) * 1000),
                response_length=len(anon.content),
                exception=None if anon.status_code == 200 else RuntimeError(
                    f"{anon.status_code}: {anon.text[:160]}"
                ),
                context={},
            )


# --- shapes ---------------------------------------------------------------
# Locust picks the single LoadTestShape subclass defined at import time, so the
# choice is made from the environment rather than by class name.

SHAPE = os.environ.get("LOADTEST_SHAPE", "").strip().lower()


if SHAPE == "stress":

    class StressShape(LoadTestShape):
        """+200 users every 2 min until 1 200. The knee is visible as the first
        step whose p95 crosses 2 s or whose error rate crosses 1%.

        Why 1 200 and not 2 000: one API process serves ~49 req/s and a user
        generates ~0.5 req/s, so the knee is near 200-400 users and everything
        above it is a shedding plateau. Phase 12 also measured that a single
        Locust process is CPU-bound at ~1 000 users on this host - a 2 000-user
        run would measure the generator, not the API."""

        step_users = 200
        step_seconds = 120
        max_users = 1_200

        def tick(self) -> tuple[int, int] | None:
            elapsed = self.get_run_time()
            steps = int(elapsed // self.step_seconds) + 1
            users = min(steps * self.step_users, self.max_users)
            full_steps = self.max_users // self.step_users
            if users >= self.max_users and elapsed > full_steps * self.step_seconds:
                return None
            return users, max(10, users // 20)


if SHAPE == "spike":

    class SpikeShape(LoadTestShape):
        """20 users -> 1 000 instantly -> hold 60 s -> back to 20."""

        def tick(self) -> tuple[int, int] | None:
            elapsed = self.get_run_time()
            if elapsed < 30:
                return 20, 20
            if elapsed < 90:
                return 20, 1000
            if elapsed < 150:
                return 1000, 1000
            return 20, 20
