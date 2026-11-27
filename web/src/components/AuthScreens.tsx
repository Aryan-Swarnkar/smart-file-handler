/** Login / register screen. Errors surface verbatim from our envelope
 * (429 shows a live countdown via the Toaster). The left panel states what
 * the pipeline does; on narrow screens it steps aside for the form. */

import { useState } from "react";
import { useAuth } from "../state/AuthContext";
import { ApiError, isApiError } from "../api/client";
import { toastError } from "./Toaster";
import { Icon } from "./Icon";

export function AuthScreens(): React.JSX.Element {
  const { login, register } = useAuth();
  const [tab, setTab] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  async function submit(e: React.FormEvent): Promise<void> {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (tab === "login") await login(email.trim(), password);
      else await register(email.trim(), password);
    } catch (err) {
      if (isApiError(err)) setError(err);
      else toastError(err);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth">
      <section className="auth-world">
        <div className="auth-world-inner">
          <h2 className="auth-title">A file handler that shows its work.</h2>
          <p className="lead">
            Uploads go straight to object storage. The pipeline scans, reads and
            labels every file, and this screen is the window into it.
          </p>
          <ul className="pipeline">
            <li>
              <span className="pipe-key">Intake</span>
              <span className="pipe-val">direct to object storage</span>
            </li>
            <li>
              <span className="pipe-key">Inspect</span>
              <span className="pipe-val">malware scan, text extraction</span>
            </li>
            <li>
              <span className="pipe-key">Index</span>
              <span className="pipe-val">image labels, document topics</span>
            </li>
          </ul>
        </div>
      </section>

      <section className="auth-gate">
        <form className="auth-card" onSubmit={submit}>
          <h1 className="auth-logo">
            <Icon name="mark" size={18} className="mark" />
            <span>
              smart-file<span className="wordmark-tail">-handler</span>
            </span>
          </h1>

          <div className="tabs">
            <button
              type="button"
              className={tab === "login" ? "tab active" : "tab"}
              onClick={() => {
                setTab("login");
                setError(null);
              }}
            >
              Sign in
            </button>
            <button
              type="button"
              className={tab === "register" ? "tab active" : "tab"}
              onClick={() => {
                setTab("register");
                setError(null);
              }}
            >
              Register
            </button>
          </div>

          <label>
            Email
            <input
              type="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="you@example.com"
              autoComplete="username"
            />
          </label>
          <label>
            Password
            <input
              type="password"
              required
              minLength={8}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="At least 8 characters"
              autoComplete={tab === "login" ? "current-password" : "new-password"}
            />
          </label>

          {error && (
            <div className="auth-error" role="alert">
              <p>{error.message}</p>
              <p className="auth-error-code">{error.code}</p>
            </div>
          )}

          <button className="btn primary wide" disabled={busy}>
            {busy ? "…" : tab === "login" ? "Sign in" : "Create account"}
          </button>
          <p className="auth-hint">
            Self-hosted: your files stay on this server.
          </p>
        </form>
      </section>
    </div>
  );
}
