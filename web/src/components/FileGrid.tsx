/** File browser: files grouped into FOLDERS by kind (Images / PDFs /
 * Documents / Text / Other — the organization is visible at a glance, no
 * filter fiddling), over the REAL keyset pagination (cursor + Load more).
 * Per-file actions: view (presigned URL), download (attachment disposition),
 * rename, hard delete. Kind/status/topic filters stay for power use.
 *
 * The View action opens its tab SYNCHRONOUSLY in the click handler: browsers
 * only honor window.open while transient user activation is alive, and any
 * await before the open (or a busy main thread) can let it expire → the
 * popup is blocked SILENTLY, which reads as "the View button does nothing".
 * The blank tab is navigated once the presigned URL arrives; a hard-blocked
 * popup falls back to an anchor click, so View can never fail silently.
 */

import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { deleteFile, getFile, getFileUrl, listFiles, renameFile } from "../api/files";
import { ApiError } from "../api/client";
import type { FileKind, FileOut, FileStatus } from "../types";
import { fmtBytes, fmtDate } from "../types";
import { Icon, type IconName } from "./Icon";
import { toastError } from "./Toaster";

const KIND_GLYPH: Record<FileKind, IconName> = {
  image: "image",
  pdf: "pdf",
  other: "other",
};

/** Folder sections, in display order. `null` kind (init rows that never
 * completed — transient, swept server-side) groups under "other". */
const FOLDERS: { key: FileKind; label: string }[] = [
  { key: "image", label: "Images" },
  { key: "pdf", label: "PDFs" },
  { key: "other", label: "Other" },
];

/** Only these three exist before the pipeline settles; they are worth
 * polling, and they have no presigned url yet. */
const TRANSIENT: ReadonlySet<FileStatus> = new Set(["pending_upload", "uploaded", "processing"]);
/** Cadence for the per-file status poll while the pipeline is working. */
const POLL_MS = 3000;

const STATUS_STAMP: Record<FileStatus, { label: string; className: string }> = {
  pending_upload: { label: "pending", className: "stamp stored" },
  uploaded: { label: "stored", className: "stamp stored" },
  processing: { label: "processing", className: "stamp processing" },
  done: { label: "ready", className: "stamp verified" },
  failed: { label: "failed", className: "stamp failed" },
  quarantined: { label: "quarantined", className: "stamp quarantined" },
};

const PAGE = 20;
/** Debounce for refreshSignal (one bump per completed upload): a 2000-file
 * drop used to trigger 2000 page-1 refetches; coalesce them. */
const REFRESH_DEBOUNCE_MS = 400;

interface Filters {
  kind: string;
  status: string;
  topic: string;
}

const EMPTY_FILTERS: Filters = { kind: "", status: "", topic: "" };

interface Props {
  /** Bump to refetch page 1 (parent bumps it after uploads complete). */
  refreshSignal: number;
}

interface FolderGroup {
  key: FileKind;
  label: string;
  files: FileOut[];
}

export function FileGrid({ refreshSignal }: Props): React.JSX.Element {
  const [items, setItems] = useState<FileOut[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  // Folder collapse state: absent key = open (folders start expanded).
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  // Stale-response guard: rapid filter changes leave several fetches in
  // flight; only the response of the LATEST fetch may touch state.
  const seqRef = useRef(0);

  const fetchPage = useCallback(
    async (mode: "reset" | "more") => {
      const seq = ++seqRef.current;
      setLoading(true);
      try {
        const page = await listFiles({
          limit: PAGE,
          cursor: mode === "more" ? cursor : null,
          kind: filters.kind || null,
          status: filters.status || null,
          doc_topic: filters.topic || null,
        });
        if (seq !== seqRef.current) return; // superseded — drop silently
        setItems((prev) =>
          mode === "reset" ? page.items : [...prev, ...page.items],
        );
        setCursor(page.next_cursor);
        setLoading(false);
      } catch (err) {
        if (seq !== seqRef.current) return; // superseded — the newer fetch reports errors
        toastError(err);
        setLoading(false);
      }
    },
    [cursor, filters],
  );

  // Reset on filter/refresh changes — debounced so a burst of upload
  // completions coalesces into one refetch (refreshSignal bumps per file).
  useEffect(() => {
    const handle = window.setTimeout(() => void fetchPage("reset"), REFRESH_DEBOUNCE_MS);
    return () => window.clearTimeout(handle);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters, refreshSignal]);

  // Pipeline states settle within seconds (scan → labels → done). Instead of
  // refetching the whole page (which would throw away "Load more" progress),
  // poll ONLY the rows that are still moving and patch them in place.
  const transientIds = items
    .filter((f) => TRANSIENT.has(f.status))
    .map((f) => f.id)
    .join(",");
  useEffect(() => {
    if (!transientIds) return;
    const ids = transientIds.split(",");
    let alive = true;
    const tick = async (): Promise<void> => {
      const fresh = await Promise.all(
        ids.map((id) => getFile(id).catch(() => null)),
      );
      if (!alive) return;
      const byId = new Map<string, FileOut>();
      for (const f of fresh) if (f) byId.set(f.id, f);
      if (byId.size === 0) return;
      setItems((prev) => prev.map((f) => byId.get(f.id) ?? f));
    };
    const timer = window.setInterval(() => void tick(), POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [transientIds]);

  function changeFilter(key: keyof Filters, value: string): void {
    setFilters((f) => ({ ...f, [key]: value }));
  }

  function toggleFolder(key: string): void {
    setCollapsed((prev) => ({ ...prev, [key]: !(prev[key] !== false) }));
  }

  /** View: open the tab FIRST (inside the click's user-activation window —
   * the ONLY reliable way; any await before window.open risks a silent
   * popup block), then navigate it when the presigned URL arrives. */
  function view(file: FileOut): void {
    const win = window.open("about:blank", "_blank");
    if (win) win.opener = null; // noopener semantics while still same-origin
    void getFileUrl(file.id, false)
      .then(({ url }) => {
        if (win) {
          win.location.href = url;
        } else {
          // Hard popup block: anchor fallback (no await in between, so the
          // activation is still alive) — never fail silently.
          const a = document.createElement("a");
          a.href = url;
          a.target = "_blank";
          a.rel = "noopener";
          a.click();
        }
      })
      .catch((err) => {
        try {
          win?.close();
        } catch {
          /* tab already navigated or closed */
        }
        toastError(err);
      });
  }

  /** Download: fetch the presigned bytes into a blob and hand them to the
   * browser via an object-URL anchor with the ORIGINAL filename.
   *
   * Why not a plain anchor to the presigned URL? Verified live: SeaweedFS
   * ignores the signed `response-content-disposition=attachment` override and
   * serves `inline`, so an anchor click NAVIGATES the app tab and Chrome
   * renders the file in place (PDF/text/image) instead of downloading —
   * "Download" made the whole UI vanish. A blob: anchor always downloads,
   * never navigates, and names the file correctly (the backend can only name
   * it after the storage-key uuid). Bucket CORS explicitly allows GET. */
  async function download(file: FileOut): Promise<void> {
    try {
      const { url } = await getFileUrl(file.id, true);
      const resp = await fetch(url);
      if (!resp.ok) {
        toastError(new ApiError(resp.status, "download_failed", `Storage answered HTTP ${resp.status}`));
        return;
      }
      const blob = await resp.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = file.original_name;
      a.rel = "noopener";
      a.click();
      // Revoke once the download has definitely started; leaving it around
      // for a few seconds is harmless, revoking too early can cancel it.
      window.setTimeout(() => URL.revokeObjectURL(a.href), 10_000);
    } catch (err) {
      toastError(err);
    }
  }

  async function remove(file: FileOut): Promise<void> {
    const ok = window.confirm(
      `Delete "${file.original_name}" permanently? The file and its stored object are removed.`,
    );
    if (!ok) return;
    try {
      await deleteFile(file.id);
      setItems((prev) => prev.filter((f) => f.id !== file.id));
    } catch (err) {
      toastError(err);
    }
  }

  const groups: FolderGroup[] = useMemo(() => {
    const byKind = new Map<string, FileOut[]>();
    for (const f of items) {
      const k = f.kind ?? "other";
      const arr = byKind.get(k);
      if (arr) arr.push(f);
      else byKind.set(k, [f]);
    }
    return FOLDERS.map((folder) => ({
      ...folder,
      files: byKind.get(folder.key) ?? [],
    })).filter((g) => g.files.length > 0);
  }, [items]);

  const hasFilters = Boolean(filters.kind || filters.status || filters.topic);

  return (
    <section className="catalog">
      <div className="catalog-head">
        <h2 className="catalog-title">Files</h2>
        <div className="catalog-tools">
          <label className="select">
            <span className="sr-only">Kind</span>
            <select
              value={filters.kind}
              onChange={(e) => changeFilter("kind", e.target.value)}
            >
              <option value="">All kinds</option>
              <option value="image">Images</option>
              <option value="pdf">PDFs</option>
              <option value="document">Documents</option>
              <option value="text">Text</option>
              <option value="other">Other</option>
            </select>
            <Icon name="chevron" size={11} className="select-chevron" />
          </label>
          <label className="select">
            <span className="sr-only">Status</span>
            <select
              value={filters.status}
              onChange={(e) => changeFilter("status", e.target.value)}
            >
              <option value="">All statuses</option>
              <option value="uploaded">Stored</option>
              <option value="processing">Processing</option>
              <option value="done">Ready</option>
              <option value="failed">Failed</option>
            </select>
            <Icon name="chevron" size={11} className="select-chevron" />
          </label>
          <label className="select">
            <span className="sr-only">Topic</span>
            <select
              value={filters.topic}
              onChange={(e) => changeFilter("topic", e.target.value)}
            >
              <option value="">All topics</option>
              <option value="other">Other</option>
            </select>
            <Icon name="chevron" size={11} className="select-chevron" />
          </label>
          <button className="tool-button" onClick={() => void fetchPage("reset")}>
            <Icon name="refresh" size={13} />
            Refresh
          </button>
        </div>
      </div>

      {items.length === 0 && !loading ? (
        <div className="grid-empty">
          {hasFilters
            ? "No files match these filters."
            : "No files yet. Drop something into the tray."}
        </div>
      ) : (
        groups.map((g) => {
          const open = collapsed[g.key] !== false;
          return (
            <div className="folder" key={g.key}>
              <button
                className="folder-head"
                onClick={() => toggleFolder(g.key)}
                aria-expanded={open}
                title={open ? "Collapse" : "Expand"}
              >
                <Icon
                  name="chevron"
                  size={12}
                  className={`folder-chevron${open ? "" : " closed"}`}
                />
                <span className="folder-label">{g.label}</span>
                <span className="folder-count">{g.files.length}</span>
              </button>
              {open && (
                <div className="cards">
                  {g.files.map((file) => (
                    <Card
                      key={file.id}
                      file={file}
                      onView={() => view(file)}
                      onDownload={() => void download(file)}
                      onRename={async (name) => {
                        try {
                          const updated = await renameFile(file.id, name);
                          setItems((prev) =>
                            prev.map((f) => (f.id === file.id ? updated : f)),
                          );
                        } catch (err) {
                          toastError(err);
                        }
                      }}
                      onDelete={() => void remove(file)}
                    />
                  ))}
                </div>
              )}
            </div>
          );
        })
      )}

      {loading && <div className="grid-empty">Loading…</div>}
      {cursor && !loading && (
        <div className="load-more">
          <button className="btn" onClick={() => void fetchPage("more")}>
            Load more
          </button>
        </div>
      )}
    </section>
  );
}

const Card = memo(function Card({
  file,
  onView,
  onDownload,
  onRename,
  onDelete,
}: {
  file: FileOut;
  onView(): void;
  onDownload(): void;
  onRename(name: string): Promise<void>;
  onDelete(): void;
}): React.JSX.Element {
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(file.original_name);

  const stamp = STATUS_STAMP[file.status];
  const glyph = KIND_GLYPH[file.kind ?? "other"];
  // pending_upload has no object yet; quarantined lost its object. Both 404 on
  // /files/{id}/url, so those actions must not be offered at all.
  const hasBytes = file.status !== "pending_upload" && file.status !== "quarantined";

  return (
    <article className="card">
      <div className="card-top">
        <Icon name={glyph} size={20} className="card-glyph" />
        <span className={stamp.className}>{stamp.label}</span>
      </div>

      {renaming ? (
        <form
          className="rename-form"
          onSubmit={async (e) => {
            e.preventDefault();
            if (name.trim() && name !== file.original_name) await onRename(name.trim());
            setRenaming(false);
          }}
        >
          <input
            autoFocus
            value={name}
            maxLength={255}
            onChange={(e) => setName(e.target.value)}
          />
          <button className="btn small primary">Save</button>
          <button
            type="button"
            className="btn small ghost"
            aria-label="Cancel rename"
            title="Cancel rename"
            onClick={() => {
              setName(file.original_name);
              setRenaming(false);
            }}
          >
            <Icon name="x" size={12} />
          </button>
        </form>
      ) : (
        <div
          className="card-name"
          title={`${file.original_name} — double-click to rename`}
          onDoubleClick={() => setRenaming(true)}
        >
          {file.original_name}
        </div>
      )}

      <div className="card-meta">
        <span>{fmtBytes(file.size_bytes)}</span>
        <span>{fmtDate(file.created_at)}</span>
      </div>
      {file.sha256 && (
        <div className="card-index" title={file.sha256}>
          no. {file.sha256.slice(0, 4)} {file.sha256.slice(4, 8)}
        </div>
      )}
      {file.doc_topic && (
        <div className="card-topic">
          <span className="topic-key">topic</span>
          {file.doc_topic}
        </div>
      )}
      {file.error && <p className="card-note error">{file.error}</p>}
      {file.status === "quarantined" && !file.error && (
        <p className="card-note">Failed the malware scan. The stored object was removed.</p>
      )}

      <div className="card-actions">
        {hasBytes && (
          <>
            <button className="btn small" onClick={onView}>
              View
            </button>
            <button className="btn small" onClick={onDownload}>
              Download
            </button>
          </>
        )}
        <button className="btn small" onClick={() => setRenaming(true)}>
          Rename
        </button>
        <button className="btn small danger" onClick={onDelete}>
          Delete
        </button>
      </div>
    </article>
  );
});
