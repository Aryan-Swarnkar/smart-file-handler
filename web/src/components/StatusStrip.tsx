/** Live dependency health: polls the PUBLIC /readyz every 15s and renders one
 * lamp per check (redis/db/s3) plus the stamped overall state. Zero auth — it
 * is the ops surface of the API. */

import { useEffect, useState } from "react";
import type { ReadyBody } from "../types";

const CHECKS = ["redis", "db", "s3"] as const;
const POLL_MS = 15000;

export function StatusStrip(): React.JSX.Element {
  const [body, setBody] = useState<ReadyBody | null>(null);
  const [unreachable, setUnreachable] = useState(false);

  useEffect(() => {
    let alive = true;
    async function poll(): Promise<void> {
      try {
        const resp = await fetch("http://localhost:8000/readyz");
        const data = (await resp.json()) as ReadyBody;
        if (alive) {
          setBody(data);
          setUnreachable(false);
        }
      } catch {
        if (alive) setUnreachable(true);
      }
    }
    void poll();
    const timer = window.setInterval(poll, POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, []);

  const allUp =
    body?.status === "ready" && CHECKS.every((c) => body.checks[c] === "up");
  const label = unreachable
    ? "unreachable"
    : body
      ? allUp
        ? "all up"
        : "degraded"
      : "checking";
  const stampClass = unreachable
    ? "stamp bad"
    : body && !allUp
      ? "stamp warn"
      : allUp
        ? "stamp verified"
        : "stamp stored";

  return (
    <div className="stack" role="status" aria-live="polite">
      <span className="lamps">
        {unreachable ? (
          <span className="lamp" aria-label="API unreachable">
            <span className="dot bad" />
          </span>
        ) : (
          CHECKS.map((c) => {
            const state = body?.checks[c] ?? "…";
            return (
              <span
                key={c}
                className="lamp"
                aria-label={`${c}: ${state}`}
                title={`${c}: ${state}`}
              >
                <span
                  className={`dot ${state === "up" ? "ok" : state === "down" ? "bad" : "unknown"}`}
                />
                <span className="lamp-label">{c}</span>
              </span>
            );
          })
        )}
      </span>
      <span className={stampClass}>{label}</span>
    </div>
  );
}
