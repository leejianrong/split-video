"""`ProjectStore` on Postgres (hosted mode; see docs/hosted/storage-backends.md).

One table, `sv_projects`, holds every project as the same JSON document the local store keeps in a sidecar file
(`project_documents.py`), in a `jsonb` column, so the public formats are unchanged and a project moves between a file
and a row without conversion. The `revision` column is the concurrency check: every write runs in one transaction that
first takes a per-project advisory lock, reads the revision, compares it with the caller's `base_revision` (stale =>
`RevisionConflictError`, the same 409 as everywhere), and writes the next one. The lock makes read-check-write atomic
across threads, processes and server replicas, and also covers a project that has no row yet. Readers do not lock:
Postgres hands them a committed row.

Rows are scoped by `tenant`: a hosted deployment builds one store per user (or tenant) and a row of another tenant
is simply not there, so ownership is enforced here and not in the routes.

The undo log (`history.py`) is the row's `history` column, written in the same transaction as the project.

psycopg is the optional `hosted` extra and is imported when a store is built, not when this module is.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from split_video import history, linked_tracks, timeline
from split_video.project_documents import (
    DocumentKind,
    ProjectDocument,
    normalise_video_id,
    parse_split,
    read_timeline,
    revision_of,
    split_document,
    timeline_document,
    usable_log,
)
from split_video.store import (
    CONFLICT_KINDS,
    HistoryKind,
    RevisionChange,
    SavedSegment,
    Versioned,
    announce_revision,
    announcing_write,
    check_base_revision,
)
from split_video.timeline import Project, ProjectExistsError, ProjectNotFoundError

log = logging.getLogger(__name__)

# The durable job queue (postgres_jobs.py), in the same schema and version sequence as the projects.
JOBS_MIGRATION = """
CREATE TABLE sv_jobs (
    id               text PRIMARY KEY,
    tenant           text NOT NULL,
    kind             text NOT NULL,
    handler          text NOT NULL,
    payload          jsonb NOT NULL,
    label            text,
    owner            text,
    group_id         text,
    state            text NOT NULL CHECK (state IN ('queued', 'running', 'done', 'error', 'cancelled')),
    completed        double precision NOT NULL DEFAULT 0,
    total            double precision NOT NULL DEFAULT 0,
    message          text,
    result           jsonb,
    error            text,
    error_code       text,
    error_info       jsonb,
    created_at       double precision NOT NULL,
    started_at       double precision,
    finished_at      double precision,
    updated_at       double precision NOT NULL,
    cancel_requested boolean NOT NULL DEFAULT false,
    attempts         integer NOT NULL DEFAULT 0,
    max_attempts     integer NOT NULL DEFAULT 3,
    run_after        double precision NOT NULL DEFAULT 0,
    lease_until      double precision,
    worker           text
);
CREATE INDEX sv_jobs_claim ON sv_jobs (state, run_after, created_at);
CREATE INDEX sv_jobs_tenant ON sv_jobs (tenant, created_at DESC);
CREATE INDEX sv_jobs_updated ON sv_jobs (updated_at);
"""

# Accounts and browser sessions (postgres_identity.py). `id` is the tenant everywhere else; a session holds the SHA-256
# of its cookie token, never the token.
IDENTITY_MIGRATION = """
CREATE TABLE sv_accounts (
    id          text PRIMARY KEY,
    issuer      text NOT NULL,
    subject     text NOT NULL,
    email       text,
    name        text,
    disabled    boolean NOT NULL DEFAULT false,
    created_at  double precision NOT NULL,
    UNIQUE (issuer, subject)
);
CREATE TABLE sv_sessions (
    token_hash  text PRIMARY KEY,
    account_id  text NOT NULL REFERENCES sv_accounts (id) ON DELETE CASCADE,
    csrf_token  text NOT NULL,
    created_at  double precision NOT NULL,
    expires_at  double precision NOT NULL
);
CREATE INDEX sv_sessions_account ON sv_sessions (account_id);
CREATE INDEX sv_sessions_expiry ON sv_sessions (expires_at);
"""

# API keys and device authorizations (postgres_identity.py). Only hashes of secrets are stored.
KEYS_MIGRATION = """
CREATE TABLE sv_api_keys (
    id            text PRIMARY KEY,
    account_id    text NOT NULL REFERENCES sv_accounts (id) ON DELETE CASCADE,
    name          text NOT NULL,
    prefix        text NOT NULL,
    key_hash      text NOT NULL UNIQUE,
    scopes        text[] NOT NULL,
    created_at    double precision NOT NULL,
    expires_at    double precision NOT NULL,
    last_used_at  double precision,
    revoked_at    double precision
);
CREATE INDEX sv_api_keys_account ON sv_api_keys (account_id, created_at DESC);
CREATE TABLE sv_device_grants (
    device_hash   text PRIMARY KEY,
    user_code     text NOT NULL,
    name          text NOT NULL,
    scopes        text[] NOT NULL,
    status        text NOT NULL CHECK (status IN ('pending', 'approved', 'denied', 'consumed')),
    account_id    text REFERENCES sv_accounts (id) ON DELETE CASCADE,
    created_at    double precision NOT NULL,
    expires_at    double precision NOT NULL,
    interval      integer NOT NULL,
    last_poll_at  double precision
);
CREATE INDEX sv_device_grants_code ON sv_device_grants (user_code, expires_at);
"""

# Rate-limit buckets and per-key usage (postgres_limits.py).
LIMITS_MIGRATION = """
CREATE TABLE sv_rate_buckets (
    bucket      text PRIMARY KEY,
    tokens      double precision NOT NULL,
    updated_at  double precision NOT NULL
);
CREATE INDEX sv_rate_buckets_updated ON sv_rate_buckets (updated_at);
CREATE TABLE sv_key_usage (
    key_id          text NOT NULL REFERENCES sv_api_keys (id) ON DELETE CASCADE,
    day             text NOT NULL,
    account_id      text NOT NULL REFERENCES sv_accounts (id) ON DELETE CASCADE,
    requests        bigint NOT NULL DEFAULT 0,
    bytes_uploaded  bigint NOT NULL DEFAULT 0,
    render_seconds  double precision NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, day)
);
CREATE INDEX sv_key_usage_account ON sv_key_usage (account_id, day);
CREATE TABLE sv_usage_events (
    event       text PRIMARY KEY,
    created_at  double precision NOT NULL
);
CREATE TABLE sv_job_keys (
    job_id      text PRIMARY KEY,
    key_id      text NOT NULL,
    account_id  text NOT NULL,
    created_at  double precision NOT NULL
);
"""

# The invite gate (SPL-241, SPL-242): the admin flag, single-use invites (only the token's hash is stored) and the
# append-only audit log of admin actions. The trigger makes the log append-only for every database client.
GATE_MIGRATION = """
ALTER TABLE sv_accounts ADD COLUMN admin boolean NOT NULL DEFAULT false;
CREATE TABLE sv_invites (
    id          text PRIMARY KEY,
    token_hash  text NOT NULL UNIQUE,
    prefix      text NOT NULL,
    email       text,
    note        text NOT NULL DEFAULT '',
    created_by  text NOT NULL,
    created_at  double precision NOT NULL,
    expires_at  double precision NOT NULL,
    used_at     double precision,
    used_by     text,
    revoked_at  double precision
);
CREATE INDEX sv_invites_created ON sv_invites (created_at DESC);
CREATE TABLE sv_audit_log (
    id        bigserial PRIMARY KEY,
    at        double precision NOT NULL,
    actor     text NOT NULL,
    action    text NOT NULL,
    target    text NOT NULL,
    details   jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX sv_audit_log_at ON sv_audit_log (at DESC);
CREATE FUNCTION sv_audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'sv_audit_log is append-only';
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER sv_audit_log_append_only BEFORE UPDATE OR DELETE ON sv_audit_log
    FOR EACH ROW EXECUTE FUNCTION sv_audit_log_append_only();
"""

# Data lifecycle (SPL-215, SPL-242): account closure (data is deleted 30 days later) and the takedown blocklist.
LIFECYCLE_MIGRATION = """
ALTER TABLE sv_accounts ADD COLUMN closed_at double precision;
CREATE TABLE sv_blocked_hashes (
    sha256      text PRIMARY KEY,
    blocked_by  text NOT NULL,
    blocked_at  double precision NOT NULL,
    reason      text NOT NULL DEFAULT ''
);
"""

# Content safety (SPL-233): abuse reports and uploads held back by a failed scan.
SAFETY_MIGRATION = """
CREATE TABLE sv_reports (
    id           text PRIMARY KEY,
    reporter     text NOT NULL,
    reason       text NOT NULL,
    details      text NOT NULL DEFAULT '',
    sha256       text,
    media_id     text,
    created_at   double precision NOT NULL,
    status       text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'resolved', 'dismissed')),
    resolution   text NOT NULL DEFAULT '',
    resolved_by  text,
    resolved_at  double precision,
    note         text NOT NULL DEFAULT ''
);
CREATE INDEX sv_reports_status ON sv_reports (status, created_at DESC);
CREATE INDEX sv_reports_reporter ON sv_reports (reporter, created_at DESC);
CREATE TABLE sv_quarantine (
    id          text PRIMARY KEY,
    tenant      text NOT NULL,
    name        text NOT NULL,
    held_id     text NOT NULL,
    sha256      text NOT NULL,
    size        bigint NOT NULL,
    scanner     text NOT NULL,
    detail      text NOT NULL DEFAULT '',
    created_at  double precision NOT NULL,
    status      text NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'deleted'))
);
CREATE INDEX sv_quarantine_status ON sv_quarantine (status, created_at DESC);
"""

# Trash and undo (SPL-244): deleted projects and assets wait here for 7 days.
TRASH_MIGRATION = """
CREATE TABLE sv_trash (
    id          text PRIMARY KEY,
    tenant      text NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('project', 'asset')),
    name        text NOT NULL,
    deleted_at  double precision NOT NULL,
    size        bigint NOT NULL DEFAULT 0,
    payload     jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX sv_trash_tenant ON sv_trash (tenant, deleted_at DESC);
CREATE INDEX sv_trash_deleted ON sv_trash (deleted_at);
"""

SHARES_MIGRATION = """
CREATE TABLE sv_shares (
    id          text PRIMARY KEY,
    token_hash  text NOT NULL UNIQUE,
    prefix      text NOT NULL,
    owner       text NOT NULL,
    project     text NOT NULL,
    role        text NOT NULL CHECK (role IN ('view', 'edit')),
    created_at  double precision NOT NULL,
    expires_at  double precision NOT NULL,
    revoked_at  double precision
);
CREATE INDEX sv_shares_project ON sv_shares (owner, project, created_at DESC);
"""

# Schema migrations, applied in order and recorded in `sv_schema`. Append; never edit one that has shipped.
MIGRATIONS = [
    """
    CREATE TABLE sv_projects (
        tenant      text        NOT NULL,
        kind        text        NOT NULL CHECK (kind IN ('split', 'video', 'timeline')),
        project_id  text        NOT NULL,
        revision    integer     NOT NULL CHECK (revision >= 0),
        document    jsonb       NOT NULL,
        history     jsonb,
        updated_at  timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant, kind, project_id)
    )
    """,
    JOBS_MIGRATION,
    IDENTITY_MIGRATION,
    KEYS_MIGRATION,
    LIMITS_MIGRATION,
    GATE_MIGRATION,
    LIFECYCLE_MIGRATION,
    SAFETY_MIGRATION,
    TRASH_MIGRATION,
    SHARES_MIGRATION,
]


def _require_psycopg() -> None:
    try:
        import psycopg_pool  # noqa: F401
    except ImportError:
        raise RuntimeError("the Postgres store needs the hosted extra: pip install 'split-video[hosted]'") from None


def make_pool(dsn: str, *, max_size: int = 10) -> Any:
    """A connection pool for `dsn`. `dsn` can carry a password: never log or print it."""
    _require_psycopg()
    from psycopg_pool import ConnectionPool

    pool = ConnectionPool(dsn, min_size=1, max_size=max_size, open=False, timeout=30)
    pool.open(wait=True, timeout=30)
    return pool


def pool_from_env(env: dict[str, str] | None = None) -> Any:
    import os

    env = dict(os.environ) if env is None else env
    dsn = env.get("SPLIT_VIDEO_DATABASE_URL")
    if not dsn:
        raise RuntimeError("SPLIT_VIDEO_DATABASE_URL is not set")
    return make_pool(dsn, max_size=int(env.get("SPLIT_VIDEO_DATABASE_POOL_SIZE", "10")))


def migrate(pool: Any) -> int:
    """Bring the schema up to date; returns the version now in place. Safe to run from several replicas at once."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('split-video-schema', 0))")
        conn.execute("CREATE TABLE IF NOT EXISTS sv_schema (version integer NOT NULL)")
        row = conn.execute("SELECT max(version) FROM sv_schema").fetchone()
        have = row[0] or 0
        for number, sql in enumerate(MIGRATIONS[have:], start=have + 1):
            conn.execute(sql)  # type: ignore[arg-type]
            conn.execute("INSERT INTO sv_schema (version) VALUES (%s)", (number,))
        return len(MIGRATIONS)


class PostgresProjectStore:
    """Projects in Postgres, for one tenant."""

    def __init__(self, pool: Any, tenant: str = "") -> None:
        _require_psycopg()
        self._pool = pool
        self._tenant = tenant
        self._active = threading.local()  # the transaction this thread is writing in, if any

    # --- plumbing ---------------------------------------------------------------

    @contextmanager
    def _write(self, kind: DocumentKind, project_id: str) -> Iterator[Any]:
        """A transaction holding the project's write lock; committed on exit, rolled back on an error."""
        with self._pool.connection() as conn:
            key = f"{len(self._tenant)}:{self._tenant}:{kind}:{project_id}"  # unambiguous, and text cannot hold NUL
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            self._active.conn = conn
            try:
                yield conn
            finally:
                self._active.conn = None

    @contextmanager
    def _reading(self) -> Iterator[Any]:
        """A connection to read with. Inside a write (a `change` callback may read the store) it is the write's own
        transaction, so a read never needs a second pooled connection while holding the first."""
        active = getattr(self._active, "conn", None)
        if active is not None:
            yield active
        else:
            with self._pool.connection() as conn:
                yield conn

    def _row(self, conn: Any, kind: DocumentKind, project_id: str) -> tuple[int, dict[str, Any], Any] | None:
        row = conn.execute(
            "SELECT revision, document, history FROM sv_projects WHERE tenant = %s AND kind = %s AND project_id = %s",
            (self._tenant, kind, project_id),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    def _read(self, kind: DocumentKind, project_id: str) -> tuple[int, dict[str, Any], Any] | None:
        with self._reading() as conn:
            return self._row(conn, kind, project_id)

    def _put(
        self,
        conn: Any,
        kind: DocumentKind,
        project_id: str,
        document: dict[str, Any],
        log: Any = ...,  # `...` keeps the stored undo log; None clears it
    ) -> None:
        from psycopg.types.json import Jsonb

        keep_log = log is ...
        conn.execute(
            """
            INSERT INTO sv_projects (tenant, kind, project_id, revision, document, history)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (tenant, kind, project_id) DO UPDATE SET
                revision = excluded.revision, document = excluded.document, updated_at = now(),
                history = CASE WHEN %s THEN sv_projects.history ELSE excluded.history END
            """,
            (
                self._tenant,
                kind,
                project_id,
                revision_of(document),
                Jsonb(document),
                None if keep_log else Jsonb(log) if log is not None else None,
                keep_log,
            ),
        )

    # --- split-point projects ----------------------------------------------------

    def load_split(self, project_id: str) -> list[SavedSegment] | None:
        try:
            return self.load_split_versioned(project_id).value
        except ValueError:
            return None

    def load_split_versioned(self, project_id: str) -> Versioned[list[SavedSegment] | None]:
        try:
            project_id = normalise_video_id(project_id)
        except ValueError:
            return Versioned(None, 0)
        found = self._read("split", project_id)
        return Versioned(None, 0) if found is None else Versioned(parse_split(found[1]), found[0])

    def save_split(self, project_id: str, segments: list[SavedSegment], base_revision: int | None = None) -> int:
        return self.update_split(project_id, lambda _: segments, base_revision).revision

    def update_split(
        self,
        project_id: str,
        change: Callable[[list[SavedSegment] | None], list[SavedSegment]],
        base_revision: int | None = None,
    ) -> Versioned[list[SavedSegment]]:
        project_id = normalise_video_id(project_id)
        with announcing_write("split", project_id, self), self._write("split", project_id) as conn:
            found = self._row(conn, "split", project_id)
            current = 0 if found is None else found[0]
            check_base_revision("split project", project_id, current, base_revision)
            segments = change(None if found is None else parse_split(found[1]))
            name = project_id.rsplit("/", 1)[-1]
            self._put(conn, "split", project_id, split_document(name, segments, current + 1))
        announce_revision(RevisionChange("split", project_id, current + 1, self))
        return Versioned(segments, current + 1)

    # --- a video's timeline project ------------------------------------------------

    def _video_state(self, conn: Any, project_id: str) -> tuple[Project | None, int]:
        """The video's timeline project (None if absent or unusable) and the revision writes are checked against:
        its own, or the legacy split project's while there is none."""
        found = self._row(conn, "video", project_id)
        if found is None:
            legacy = self._row(conn, "split", project_id)
            return None, 0 if legacy is None else legacy[0]
        try:
            return replace(timeline.from_dict(found[1]), revision=found[0]), found[0]
        except (KeyError, TypeError, ValueError, AttributeError):
            return None, found[0]

    def load_video_timeline(self, project_id: str) -> Versioned[Project | None]:
        try:
            project_id = normalise_video_id(project_id)
        except ValueError:
            return Versioned(None, 0)
        with self._reading() as conn:
            project, revision = self._video_state(conn, project_id)
        return Versioned(project, revision)

    def update_video_timeline(
        self,
        project_id: str,
        change: Callable[[Project | None], Project],
        base_revision: int | None = None,
        label: str = "Edit",
        initial: Callable[[], Project] | None = None,
    ) -> Versioned[Project]:
        project_id = normalise_video_id(project_id)
        with announcing_write("split", project_id, self), self._write("video", project_id) as conn:
            stored, current = self._video_state(conn, project_id)
            check_base_revision("split project", project_id, current, base_revision)
            new = linked_tracks.sync(change(stored))
            before = stored if stored is not None or initial is None else initial()
            self._put(conn, "video", project_id, timeline_document(new, current + 1))
            self._record(conn, "video", project_id, before, current, new, current + 1, label)
        announce_revision(RevisionChange("split", project_id, current + 1, self))
        return Versioned(replace(new, revision=current + 1), current + 1)

    # --- timeline projects ---------------------------------------------------------

    def list_timelines(self) -> list[str]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT project_id FROM sv_projects WHERE tenant = %s AND kind = 'timeline' ORDER BY project_id",
                (self._tenant,),
            ).fetchall()
        return sorted(r[0] for r in rows)

    def timeline_exists(self, name: str) -> bool:
        timeline.validate_name(name)
        return self._read("timeline", name) is not None

    def load_timeline(self, name: str) -> Project:
        timeline.validate_name(name)
        found = self._read("timeline", name)
        return timeline.empty_project() if found is None else read_timeline(found[1])

    def load_existing_timeline(self, name: str) -> Project:
        timeline.validate_name(name)
        found = self._read("timeline", name)
        if found is None:
            raise ProjectNotFoundError(f"no project named {name!r}")
        return read_timeline(found[1])

    def save_timeline(self, name: str, project: Project, base_revision: int | None = None, label: str = "Edit") -> int:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._write("timeline", name) as conn:
            found = self._row(conn, "timeline", name)
            current = 0 if found is None else found[0]
            check_base_revision("timeline project", name, current, base_revision)
            before = None if found is None else read_timeline(found[1])
            project = linked_tracks.sync(project)
            self._put(conn, "timeline", name, timeline_document(project, current + 1))
            self._record(conn, "timeline", name, before, current, project, current + 1, label)
        announce_revision(RevisionChange("timeline", name, current + 1, self))
        return current + 1

    def update_timeline(
        self, name: str, change: Callable[[Project], Project], base_revision: int | None = None, label: str = "Edit"
    ) -> Project:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._write("timeline", name) as conn:
            found = self._row(conn, "timeline", name)
            if found is None:
                raise ProjectNotFoundError(f"no project named {name!r}")
            stored = read_timeline(found[1])
            check_base_revision("timeline project", name, found[0], base_revision)
            new = linked_tracks.sync(change(stored))
            self._put(conn, "timeline", name, timeline_document(new, found[0] + 1))
            self._record(conn, "timeline", name, stored, found[0], new, found[0] + 1, label)
        announce_revision(RevisionChange("timeline", name, found[0] + 1, self))
        return replace(new, revision=found[0] + 1)

    def create_timeline(self, name: str) -> Project:
        timeline.validate_name(name)
        with announcing_write("timeline", name, self), self._write("timeline", name) as conn:
            if self._row(conn, "timeline", name) is not None:
                raise ProjectExistsError(f"project {name!r} already exists")
            project = timeline.empty_project()
            self._put(conn, "timeline", name, timeline_document(project, 0), log=None)
        announce_revision(RevisionChange("timeline", name, 0, self))
        return project

    # --- trash (SPL-244, `trash.py`; table `sv_trash`, migration 9) -------------------------------

    def trash_timeline(self, name: str, item: Any) -> Any:
        from psycopg.types.json import Jsonb

        timeline.validate_name(name)
        with self._write("timeline", name) as conn:
            found = self._row(conn, "timeline", name)
            if found is None:
                raise ProjectNotFoundError(f"no project named {name!r}")
            revision, document, log = found
            payload = {"revision": revision, "document": document, "history": log}
            conn.execute(
                "INSERT INTO sv_trash (id, tenant, kind, name, deleted_at, size, payload) VALUES (%s,%s,%s,%s,%s,0,%s)",
                (item.id, self._tenant, "project", name, item.deleted_at, Jsonb(payload)),
            )
            conn.execute(
                "DELETE FROM sv_projects WHERE tenant = %s AND kind = 'timeline' AND project_id = %s",
                (self._tenant, name),
            )
        announce_revision(RevisionChange("timeline", name, revision, self))
        return item

    def untrash_timeline(self, item_id: str) -> str:
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT name, payload FROM sv_trash WHERE tenant = %s AND id = %s AND kind = 'project' FOR UPDATE",
                (self._tenant, item_id),
            ).fetchone()
            if row is None:
                raise KeyError(item_id)
            name, payload = row
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"{len(self._tenant)}:{self._tenant}:timeline:{name}",),
            )
            if self._row(conn, "timeline", name) is not None:
                raise ProjectExistsError(f"project {name!r} already exists")
            conn.execute(
                "INSERT INTO sv_projects (tenant, kind, project_id, revision, document, history) "
                "VALUES (%s, 'timeline', %s, %s, %s, %s)",
                (
                    self._tenant, name, payload["revision"], Jsonb(payload["document"]),
                    None if payload.get("history") is None else Jsonb(payload["history"]),
                ),
            )  # fmt: skip
            conn.execute("DELETE FROM sv_trash WHERE tenant = %s AND id = %s", (self._tenant, item_id))
        return str(name)

    _TRASH_COLUMNS = "id, kind, name, deleted_at, size, payload"

    def trash_put(self, item: Any) -> None:
        from psycopg.types.json import Jsonb

        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sv_trash (id, tenant, kind, name, deleted_at, size, payload) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (item.id, self._tenant, item.kind, item.name, item.deleted_at, item.size, Jsonb(item.payload)),
            )

    def trash_get(self, item_id: str) -> Any:
        from split_video.trash import TrashItem

        with self._pool.connection() as conn:
            row = conn.execute(
                f"SELECT {self._TRASH_COLUMNS} FROM sv_trash WHERE tenant = %s AND id = %s", (self._tenant, item_id)
            ).fetchone()
        return TrashItem(*row) if row else None

    def trash_list(self) -> list[Any]:
        from split_video.trash import TrashItem

        with self._pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {self._TRASH_COLUMNS} FROM sv_trash WHERE tenant = %s ORDER BY deleted_at DESC",
                (self._tenant,),
            ).fetchall()
        return [TrashItem(*r) for r in rows]

    def trash_remove(self, item_id: str) -> None:
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM sv_trash WHERE tenant = %s AND id = %s", (self._tenant, item_id))

    # --- undo and redo -----------------------------------------------------------------

    def _record(
        self,
        conn: Any,
        kind: DocumentKind,
        project_id: str,
        before: Project | None,
        before_rev: int,
        after: Project,
        after_rev: int,
        label: str,
    ) -> None:
        """Add the write just made (in this transaction) to the project's undo log."""
        row = conn.execute(
            "SELECT history FROM sv_projects WHERE tenant = %s AND kind = %s AND project_id = %s",
            (self._tenant, kind, project_id),
        ).fetchone()
        new = history.record(
            usable_log(row[0] if row else None),
            None if before is None else timeline.to_dict(before),
            before_rev,
            timeline.to_dict(after),
            after_rev,
            label,
        )
        from psycopg.types.json import Jsonb

        conn.execute(
            "UPDATE sv_projects SET history = %s WHERE tenant = %s AND kind = %s AND project_id = %s",
            (Jsonb(new), self._tenant, kind, project_id),
        )

    @staticmethod
    def _kind_of(kind: HistoryKind) -> DocumentKind:
        return "timeline" if kind == "timeline" else "video"

    def _head(self, conn: Any, kind: HistoryKind, project_id: str) -> int:
        if kind == "timeline":
            found = self._row(conn, "timeline", project_id)
            if found is None:
                raise ProjectNotFoundError(f"no project named {project_id!r}")
            return found[0]
        return self._video_state(conn, normalise_video_id(project_id))[1]

    def history_state(self, kind: HistoryKind, project_id: str) -> history.HistoryState:
        with self._reading() as conn:
            head = self._head(conn, kind, project_id)
            found = self._row(conn, self._kind_of(kind), project_id)
        return history.state_of(usable_log(None if found is None else found[2]), head)

    def step_history(
        self, kind: HistoryKind, project_id: str, step: history.Step, base_revision: int | None = None
    ) -> Project:
        doc_kind = self._kind_of(kind)
        with announcing_write(kind, project_id, self), self._write(doc_kind, project_id) as conn:
            current = self._head(conn, kind, project_id)
            check_base_revision(CONFLICT_KINDS[kind], project_id, current, base_revision)
            found = self._row(conn, doc_kind, project_id)
            data, moved = history.step(usable_log(None if found is None else found[2]), step, current, current + 1)
            project = timeline.from_dict(data)
            self._put(conn, doc_kind, project_id, timeline_document(project, current + 1), log=moved)
        announce_revision(RevisionChange(kind, project_id, current + 1, self))
        return replace(project, revision=current + 1)

    # --- noticing other processes' writes ----------------------------------------------

    def peek_revisions(self, split_ids: Iterable[str] = ()) -> dict[tuple[str, str], int]:
        with self._reading() as conn:
            found: dict[tuple[str, str], int] = {
                ("timeline", name): revision
                for name, revision in conn.execute(
                    "SELECT project_id, revision FROM sv_projects WHERE tenant = %s AND kind = 'timeline'",
                    (self._tenant,),
                )
            }
            for project_id in split_ids:
                try:
                    video = normalise_video_id(project_id)
                except ValueError:
                    continue
                found[("split", project_id)] = self._video_state(conn, video)[1]
        return found

    # --- moving projects to and from another store (hosted import and export) --------------

    def export_documents(self) -> Iterator[ProjectDocument]:
        """Every project of this tenant as a document, with its undo log."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT kind, project_id, document, history FROM sv_projects WHERE tenant = %s ORDER BY kind, project_id",
                (self._tenant,),
            ).fetchall()
        for kind, project_id, document, log in rows:
            yield ProjectDocument(kind, project_id, document, usable_log(log))

    def import_documents(self, documents: Iterable[ProjectDocument], *, overwrite: bool = False) -> int:
        """Store documents as projects, in one transaction; returns how many. Nothing is written if one would replace an
        existing project (`ProjectExistsError`) and `overwrite` is false. A replaced project keeps its revision
        counting upward (never below the stored one), so a client holding a `base_revision` still conflicts."""
        docs = list(documents)
        for doc in docs:
            if doc.kind != "timeline":
                normalise_video_id(doc.project_id)
            else:
                timeline.validate_name(doc.project_id)
        with self._reading() as conn:
            clashes = [
                f"{doc.kind}:{doc.project_id}" for doc in docs if self._row(conn, doc.kind, doc.project_id) is not None
            ]
            if clashes and not overwrite:
                raise ProjectExistsError(f"already exists: {', '.join(clashes)}")
            for doc in docs:
                existing = self._row(conn, doc.kind, doc.project_id)
                data = dict(doc.data)
                if existing is not None and revision_of(data) <= existing[0]:
                    data["revision"] = existing[0] + 1
                self._put(conn, doc.kind, doc.project_id, data, log=doc.history)
        return len(docs)
