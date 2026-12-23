"""
Postgres + pgvector backend for Company Brain.
Uses psycopg2 (sync) so the rest of the codebase needs zero async changes.
"""
import datetime
import json
import re
import sys
import time
import uuid
import threading

# ---------------------------------------------------------------------------
# Connection pool — reuse connections instead of cold-opening one per request
# ---------------------------------------------------------------------------

_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        import psycopg2.pool
        import psycopg2.extras
        import os
        url = os.getenv("DATABASE_URL", "postgresql://brain:brain_local@localhost:5432/brain")
        # On serverless every invocation is its own process, so a warm pool is a
        # cost with no payoff: minconn connections are opened before the first
        # query and thrown away when the process is frozen. Open one lazily
        # there and keep the warm pool for long-lived hosts.
        _serverless = bool(os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"))
        _pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=0 if _serverless else 2,
            maxconn=int(os.getenv("BRAIN_PG_MAXCONN", "3" if _serverless else "10")),
            dsn=url,
            cursor_factory=psycopg2.extras.RealDictCursor,
            connect_timeout=int(os.getenv("BRAIN_PG_CONNECT_TIMEOUT", "10")),
        )
    return _pool


class _PooledConn:
    """
    Thin proxy around a psycopg2 connection that returns it to the pool
    on close() instead of actually closing it.

    psycopg2's connection.close is a read-only C attribute so we can't
    monkey-patch it directly; this wrapper intercepts it at the Python level.
    """
    __slots__ = ("_conn", "_pool", "_real_close")

    def __init__(self, conn, pool):
        object.__setattr__(self, "_conn",       conn)
        object.__setattr__(self, "_pool",       pool)
        object.__setattr__(self, "_real_close", conn.close)

    # ── intercept close() ──────────────────────────────────────────────────────
    def close(self):
        conn = object.__getattribute__(self, "_conn")
        pool = object.__getattribute__(self, "_pool")
        real = object.__getattribute__(self, "_real_close")
        try:
            if not conn.closed:
                conn.rollback()
            pool.putconn(conn)
        except Exception:
            try:
                real()
            except Exception:
                pass

    # ── forward everything else to the real connection ─────────────────────────
    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_conn"), name)

    def __setattr__(self, name, value):
        if name in ("_conn", "_pool", "_real_close"):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_conn"), name, value)


def _getconn_waiting(pool, wait_s: float = None):
    """pool.getconn(), but wait briefly for a free slot instead of failing at once.

    ThreadedConnectionPool raises "connection pool exhausted" the instant all
    slots are taken. On Vercel the pool has 3 slots and a background sync can hold
    them for a while, which turned every other request into a 500. Requests that
    only need a connection for milliseconds can simply wait their turn."""
    import os
    import time
    import psycopg2.pool
    if wait_s is None:
        wait_s = float(os.getenv("BRAIN_PG_POOL_WAIT", "8"))
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return pool.getconn()
        except psycopg2.pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def connect():
    """Get a connection from the pool. conn.close() returns it to the pool.

    A pooled connection can be dead on arrival (closed out-of-band, or dropped
    server-side), so validate before handing it out and discard bad ones.
    """
    import psycopg2
    pool = _get_pool()
    last_err = None
    for _ in range(3):
        raw = _getconn_waiting(pool)
        try:
            if raw.closed:
                raise psycopg2.InterfaceError("connection already closed")
            raw.autocommit = False
            # Clear any statement timeout the pooler may have left, and prove the
            # socket is actually usable before returning the connection.
            cur = raw.cursor()
            cur.execute("SET statement_timeout = 0")
            # A session that dies or stalls while holding a lock must not freeze
            # everyone behind it: waiting longer than this is an error, not a hang,
            # and a transaction left open and idle is closed by the server.
            cur.execute("SET lock_timeout = '30s'")
            cur.execute("SET idle_in_transaction_session_timeout = '15min'")
            raw.commit()
            cur.close()
            return _PooledConn(raw, pool)
        except psycopg2.Error as _e:
            last_err = _e
            # Drop it from the pool entirely — putconn() would recycle the corpse.
            try:
                pool.putconn(raw, close=True)
            except Exception:
                pass
    raise last_err or psycopg2.InterfaceError("could not obtain a live connection")


# Guard so migrate() runs once per process, not once per request
_migrated = False
_migrate_blocked_until = 0.0     # set when an update had to give up because of a lock


def _schema_version() -> str:
    """Fingerprint of the migration code: it changes whenever the migration does,
    so a new deploy re-runs it without anyone remembering to bump a number."""
    import hashlib
    import inspect
    return hashlib.sha256(inspect.getsource(_apply_schema).encode()).hexdigest()[:16]


def _schema_is_current(conn, version: str) -> bool:
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM schema_meta WHERE version = %s", (version,))
        return cur.fetchone() is not None
    except Exception:              # no schema_meta yet: a fresh or older database
        conn.rollback()
        return False
    finally:
        cur.close()


def migrate(conn):
    """Bring the schema up to date. Runs once per process, and does nothing at all
    when this database already has this version of it.

    The full migration is ~100 statements, which took 27 seconds against a remote
    database. A serverless host starts a new process for each cold start, so users
    paid that on their first request."""
    global _migrated
    if _migrated:
        return
    global _migrate_blocked_until
    if time.time() < _migrate_blocked_until:
        return
    version = _schema_version()
    if _schema_is_current(conn, version):
        _migrated = True
        return
    try:
        _apply_schema(conn)
    except Exception as exc:
        conn.rollback()
        if type(exc).__name__ != "LockNotAvailable":
            raise
        # Another session holds a lock this update needs. Carry on with the schema
        # as it is, and try again shortly, rather than make every request wait.
        _migrate_blocked_until = time.time() + 60
        print("[migrate] skipped: the database is busy; will retry in a minute", file=sys.stderr)
        return
    cur = conn.cursor()
    cur.execute("INSERT INTO schema_meta (version) VALUES (%s) ON CONFLICT DO NOTHING", (version,))
    conn.commit()
    cur.close()
    _migrated = True


def _apply_schema(conn):
    """Idempotent schema setup: extensions, tables, indexes, RLS."""
    global _migrated
    cur = conn.cursor()

    # Extensions
    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")

    # Teams
    cur.execute("""
        CREATE TABLE IF NOT EXISTS teams (
            id            TEXT NOT NULL,
            workspace_id  TEXT NOT NULL,
            name          TEXT NOT NULL,
            description   TEXT DEFAULT '',
            created_at    TIMESTAMPTZ DEFAULT now(),
            PRIMARY KEY (id, workspace_id)
        );
    """)
    # What the team is trying to achieve, in prose. Injected into synthesis as
    # goal context so answers are framed around the team's objective rather
    # than merely retrieved.
    cur.execute("ALTER TABLE teams ADD COLUMN IF NOT EXISTS mission TEXT DEFAULT ''")

    # Measurable targets behind the mission. Scoped by workspace_id to match
    # teams and every other tenant table — the RLS policy keys on
    # brain.workspace_id, so account_id scoping would sit outside the isolation
    # model already enforced everywhere else.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS team_kpis (
            id            TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            workspace_id  TEXT NOT NULL,
            team_id       TEXT NOT NULL,
            name          TEXT NOT NULL,
            target        TEXT,
            current       TEXT,
            unit          TEXT DEFAULT '',
            period        TEXT DEFAULT '',
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS team_kpis_team
            ON team_kpis(workspace_id, team_id);
    """)

    # Every value a KPI has had, so the screen can show whether it is moving.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS kpi_history (
            id            BIGSERIAL PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            kpi_id        TEXT NOT NULL,
            value         TEXT NOT NULL,
            recorded_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS kpi_history_kpi
            ON kpi_history(workspace_id, kpi_id, recorded_at);
    """)

    # Episodes
    cur.execute("""
        CREATE TABLE IF NOT EXISTS episodes (
            id            TEXT PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            source        TEXT,
            external_id   TEXT,
            title         TEXT,
            body          TEXT,
            author        TEXT,
            url           TEXT,
            occurred_at   TIMESTAMPTZ,
            content_hash  TEXT,
            acl           TEXT DEFAULT 'everyone',
            team_id       TEXT DEFAULT 'shared',
            extracted     INTEGER DEFAULT 0
        );
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS episodes_ws_hash
            ON episodes (workspace_id, content_hash);
    """)

    # Facts
    cur.execute("""
        CREATE TABLE IF NOT EXISTS facts (
            id            TEXT PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            subject       TEXT,
            predicate     TEXT,
            object        TEXT,
            summary       TEXT,
            episode_id    TEXT REFERENCES episodes(id) ON DELETE SET NULL,
            acl           TEXT DEFAULT 'everyone',
            confidence    REAL,
            introduced_at TIMESTAMPTZ DEFAULT now(),
            invalidated_at TIMESTAMPTZ,
            source_kind   TEXT DEFAULT 'llm',
            team_id       TEXT DEFAULT 'shared',
            visibility    TEXT DEFAULT 'team',
            fact_vec_768  vector(768),
            fts_vec       tsvector GENERATED ALWAYS AS (
                              to_tsvector('english',
                                  coalesce(summary,'') || ' ' ||
                                  coalesce(subject,'') || ' ' ||
                                  coalesce(object,''))
                          ) STORED
        );
    """)
    # Ensure 768-dim column exists on existing DBs (idempotent upgrade).
    conn.commit()
    cur.execute("""
        ALTER TABLE facts
        ADD COLUMN IF NOT EXISTS fact_vec_768 vector(768)
    """)
    # owner_id records who a private fact belongs to. Connector data is personal
    # — one person's mailbox is not their team's — so it is scoped to the user
    # who connected the account rather than shared with everyone.
    cur.execute("""
        ALTER TABLE facts
        ADD COLUMN IF NOT EXISTS owner_id TEXT
    """)
    # Episodes carry the same pair so extraction can inherit ownership rather
    # than re-deriving it from the connector.
    cur.execute("""
        ALTER TABLE episodes
        ADD COLUMN IF NOT EXISTS owner_id TEXT
    """)
    cur.execute("""
        ALTER TABLE episodes
        ADD COLUMN IF NOT EXISTS visibility TEXT DEFAULT 'team'
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS facts_owner_idx
            ON facts(workspace_id, owner_id)
            WHERE owner_id IS NOT NULL
    """)
    # Latest sync run per person and app: what came back, whether the fetch reached
    # the end, what failed. The coverage report is built from this plus what is stored.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_coverage (
            workspace_id TEXT NOT NULL,
            user_id      TEXT NOT NULL,
            app          TEXT NOT NULL,
            last_run_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            fetched      INTEGER NOT NULL DEFAULT 0,
            kept         INTEGER NOT NULL DEFAULT 0,
            new_items    INTEGER NOT NULL DEFAULT 0,
            pages        INTEGER NOT NULL DEFAULT 0,
            exhausted    BOOLEAN,
            errors       TEXT,
            PRIMARY KEY (workspace_id, user_id, app)
        )
    """)
    # Full-text index on the source text, so a fact can be found by words the
    # extraction left out of its one-line summary (see search_episode_facts).
    cur.execute("SAVEPOINT _ep_fts")
    try:
        cur.execute("""
            CREATE INDEX IF NOT EXISTS episodes_fts_idx ON episodes
                USING gin (to_tsvector('english',
                           coalesce(title,'') || ' ' || coalesce(body,'')))
        """)
        cur.execute("RELEASE SAVEPOINT _ep_fts")
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT _ep_fts")
        cur.execute("RELEASE SAVEPOINT _ep_fts")
    # NOTE: The HNSW index (facts_vec_768_idx) is NOT created here — building it
    # on app startup blocks all requests. Run scripts/db/rebuild_index.py once after
    # reembed_gemini.py finishes to create it. Search still works without the index
    # (falls back to sequential scan) until then.
    # GIN index for full-text
    cur.execute("""
        CREATE INDEX IF NOT EXISTS facts_fts_gin
            ON facts USING gin (fts_vec);
    """)
    # workspace lookup
    cur.execute("""
        CREATE INDEX IF NOT EXISTS facts_ws_idx ON facts (workspace_id);
    """)

    # Fact edges
    cur.execute("""
        CREATE TABLE IF NOT EXISTS fact_edges (
            id            BIGSERIAL PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            src_fact      TEXT,
            dst_fact      TEXT,
            type          TEXT
        );
    """)

    # fact_edges predates the FK convention used elsewhere, so deleting a fact
    # left its edges pointing at rows that no longer exist. Orphaned edges are
    # invisible to the conflict-surfacing join (it inner-joins facts), so they
    # accumulate silently. Clean up any strays, then add cascading FKs.
    cur.execute("SAVEPOINT _fe_fk")
    try:
        cur.execute("""
            DELETE FROM fact_edges fe
             WHERE NOT EXISTS (SELECT 1 FROM facts f WHERE f.id = fe.src_fact)
                OR NOT EXISTS (SELECT 1 FROM facts f WHERE f.id = fe.dst_fact)
        """)
        cur.execute("""
            DO $do$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                               WHERE conname = 'fact_edges_src_fk') THEN
                    ALTER TABLE fact_edges
                        ADD CONSTRAINT fact_edges_src_fk
                        FOREIGN KEY (src_fact) REFERENCES facts(id) ON DELETE CASCADE;
                END IF;
                IF NOT EXISTS (SELECT 1 FROM pg_constraint
                               WHERE conname = 'fact_edges_dst_fk') THEN
                    ALTER TABLE fact_edges
                        ADD CONSTRAINT fact_edges_dst_fk
                        FOREIGN KEY (dst_fact) REFERENCES facts(id) ON DELETE CASCADE;
                END IF;
            END $do$;
        """)
        cur.execute("RELEASE SAVEPOINT _fe_fk")
    except Exception as _e:
        cur.execute("ROLLBACK TO SAVEPOINT _fe_fk")
        cur.execute("RELEASE SAVEPOINT _fe_fk")
        print(f"[migrate] fact_edges FK: {_e}", file=sys.stderr)

    # Ledger
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ledger (
            id            BIGSERIAL PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            user_id       TEXT,
            ts            TIMESTAMPTZ DEFAULT now(),
            query         TEXT,
            surface       TEXT,
            fact_ids      TEXT,
            context_sent  TEXT,
            team_id       TEXT
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ledger_ws ON ledger(workspace_id, id DESC);")
    cur.execute("CREATE INDEX IF NOT EXISTS ledger_team ON ledger(workspace_id, team_id, id DESC);")

    # ── Auth / account tables ──────────────────────────────────────────────────

    # accounts — one row per workspace (individual or company)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id           TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            type         TEXT NOT NULL CHECK (type IN ('individual','company')),
            name         TEXT NOT NULL,
            domain       TEXT,
            created_at   TIMESTAMPTZ DEFAULT now()
        );
    """)
    # Each account owns one workspace. It used to be implied by a deployment-wide
    # default, which put every new sign-up into the same workspace (in production,
    # the public demo's). Rows created before this column existed get theirs
    # lazily, on first request, by workspace_for_user().
    cur.execute("ALTER TABLE accounts ADD COLUMN IF NOT EXISTS workspace_id TEXT")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS accounts_workspace_uniq "
        "ON accounts(workspace_id) WHERE workspace_id IS NOT NULL"
    )

    # memberships — links Supabase users to accounts + role + department
    cur.execute("""
        CREATE TABLE IF NOT EXISTS memberships (
            id         TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            user_id    TEXT NOT NULL,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            role       TEXT NOT NULL DEFAULT 'employee'
                           CHECK (role IN ('owner','admin','employee')),
            team_id    TEXT,
            status     TEXT NOT NULL DEFAULT 'active'
                           CHECK (status IN ('invited','active','disabled')),
            created_at TIMESTAMPTZ DEFAULT now(),
            UNIQUE (user_id, account_id, team_id)
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS memberships_user ON memberships(user_id);")
    cur.execute("CREATE INDEX IF NOT EXISTS memberships_acct ON memberships(account_id);")

    # invitations — tokenized invite links sent by admins
    cur.execute("""
        CREATE TABLE IF NOT EXISTS invitations (
            id          TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            email       TEXT NOT NULL,
            team_ids    TEXT NOT NULL DEFAULT '[]',
            role        TEXT NOT NULL DEFAULT 'employee',
            token       TEXT NOT NULL UNIQUE,
            invited_by  TEXT NOT NULL,
            expires_at  TIMESTAMPTZ NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending','accepted','expired')),
            created_at  TIMESTAMPTZ DEFAULT now()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS invitations_token ON invitations(token);")
    cur.execute("CREATE INDEX IF NOT EXISTS invitations_email ON invitations(email);")

    # conversations — per-user chat threads (strictly private)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id         TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            user_id    TEXT NOT NULL,
            account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            team_id    TEXT,
            title      TEXT NOT NULL DEFAULT 'New conversation',
            created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ DEFAULT now()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS conv_user ON conversations(user_id, account_id);")

    # messages — individual Q/A turns inside a conversation
    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id              TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            role            TEXT NOT NULL CHECK (role IN ('user','assistant')),
            content         TEXT NOT NULL,
            cited_fact_ids  JSONB DEFAULT '[]',
            created_at      TIMESTAMPTZ DEFAULT now()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS msg_conv ON messages(conversation_id);")

    # usage_events — metadata only, NEVER stores query/answer content
    cur.execute("""
        CREATE TABLE IF NOT EXISTS usage_events (
            id                BIGSERIAL PRIMARY KEY,
            account_id        TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            user_id           TEXT NOT NULL,
            team_id           TEXT,
            task              TEXT,
            model             TEXT,
            prompt_tokens     INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            cost_usd          NUMERIC(10,6) DEFAULT 0,
            ts                TIMESTAMPTZ DEFAULT now()
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS usage_acct ON usage_events(account_id, ts);")

    # Add customer_borne column idempotently (Phase 2 BYO-key flag)
    cur.execute("""
        ALTER TABLE usage_events
            ADD COLUMN IF NOT EXISTS customer_borne BOOLEAN DEFAULT FALSE;
    """)

    # integration_usage — COGS tracker for connector API calls (never exposes vendor name to users)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS integration_usage (
            id                  BIGSERIAL PRIMARY KEY,
            account_id          TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            provider            TEXT NOT NULL,
            connected_accounts  INTEGER DEFAULT 0,
            api_calls           INTEGER DEFAULT 0,
            backfill_items      INTEGER DEFAULT 0,
            period              DATE NOT NULL DEFAULT CURRENT_DATE,
            UNIQUE (account_id, provider, period)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS intusage_acct
            ON integration_usage(account_id, period);
    """)

    # ── Phase 2: plans, subscriptions, BYO-key ────────────────────────────────

    # plans — product tiers seeded at startup; never written by customer-facing code
    cur.execute("""
        CREATE TABLE IF NOT EXISTS plans (
            id              TEXT PRIMARY KEY,
            name            TEXT NOT NULL UNIQUE,
            monthly_credits INTEGER NOT NULL DEFAULT 500,
            max_seats       INTEGER NOT NULL DEFAULT 1,
            max_connectors  INTEGER NOT NULL DEFAULT 0,
            max_backfill    INTEGER NOT NULL DEFAULT 500,
            price_usd_month NUMERIC(8,2) NOT NULL DEFAULT 0
        );
    """)
    # Seed default tiers idempotently
    cur.execute("""
        INSERT INTO plans (id, name, monthly_credits, max_seats, max_connectors, max_backfill, price_usd_month)
        VALUES
            ('plan_free',     'free',     500,   5,  0,    500,  0.00),
            ('plan_team',     'team',     5000,  20, 5,    10000, 49.00),
            ('plan_business', 'business', 50000, 100, 20,  100000, 299.00)
        ON CONFLICT (id) DO UPDATE SET
            monthly_credits = EXCLUDED.monthly_credits, max_seats = EXCLUDED.max_seats,
            max_connectors = EXCLUDED.max_connectors, max_backfill = EXCLUDED.max_backfill,
            price_usd_month = EXCLUDED.price_usd_month;
    """)

    # subscriptions — one active row per account
    cur.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id          TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            account_id  TEXT NOT NULL UNIQUE REFERENCES accounts(id) ON DELETE CASCADE,
            plan_id     TEXT NOT NULL REFERENCES plans(id),
            status      TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active','past_due','cancelled')),
            started_at  TIMESTAMPTZ DEFAULT now(),
            renews_at   TIMESTAMPTZ,
            cancelled_at TIMESTAMPTZ
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS subs_acct ON subscriptions(account_id);")

    # workspace_llm_keys — BYO customer LLM keys. api_key holds Fernet ciphertext
    # (see _encrypt_secret); the master key lives in BRAIN_KEY_ENCRYPTION_KEY and
    # is never stored in this database.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS workspace_llm_keys (
            id          TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            account_id  TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            provider    TEXT NOT NULL,
            api_key     TEXT NOT NULL,
            created_at  TIMESTAMPTZ DEFAULT now(),
            created_by  TEXT NOT NULL,
            UNIQUE (account_id, provider)
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS wlk_acct ON workspace_llm_keys(account_id);")

    # ── Phase 3: idempotent constraint additions ──────────────────────────────
    # Use DO blocks with EXISTS checks — ADD CONSTRAINT IF NOT EXISTS is not
    # valid Postgres syntax. Savepoints ensure a failed check doesn't roll
    # back the entire migration transaction.
    # Allowed value lists must match what the code actually writes:
    #   visibility — extract.py/api.py/cli.py emit only 'team' or 'shared'
    #   surface    — every call site that reaches db.log(), plus 'test' for the suite
    _constraints = [
        ("facts", "facts_confidence_range",
         "CHECK (confidence >= 0.0 AND confidence <= 1.0)"),
        # 'integration' is written by connector-sourced facts. Omitting it made
        # this constraint fail to apply on every startup, so source_kind was
        # silently unvalidated — the failure was logged and swallowed.
        ("facts", "facts_source_kind_check",
         "CHECK (source_kind IN ('llm', 'human', 'agent', 'ai-tool', 'integration'))"),
        # 'private' scopes a fact to owner_id alone: connector data belongs to
        # the person who connected the account, not to their team.
        ("facts", "facts_visibility_check",
         "CHECK (visibility IN ('private', 'team', 'shared'))"),
        ("ledger", "ledger_surface_check",
         "CHECK (surface IS NULL OR surface IN "
         "('mcp', 'web', 'api', 'slack', 'eval', 'test', "
         "'history', 'hook-inject', 'hook-harvest'))"),
    ]
    _stderr = sys.stderr
    for _tbl, _cname, _cdef in _constraints:
        # Drop first, then re-add: a DB migrated by an older build may carry an
        # outdated definition, and ADD-if-missing would silently keep the stale one.
        cur.execute("SAVEPOINT _add_constraint")
        try:
            cur.execute(f"ALTER TABLE {_tbl} DROP CONSTRAINT IF EXISTS {_cname}")
            cur.execute(f"ALTER TABLE {_tbl} ADD CONSTRAINT {_cname} {_cdef}")
            cur.execute("RELEASE SAVEPOINT _add_constraint")
        except Exception as _e:
            cur.execute("ROLLBACK TO SAVEPOINT _add_constraint")
            cur.execute("RELEASE SAVEPOINT _add_constraint")
            print(f"[migrate] {_cname} constraint: {_e}", file=_stderr)

    # episodes.source — ensure NOT NULL with default for any rows that have NULL source
    cur.execute("SAVEPOINT _src_default")
    try:
        cur.execute("UPDATE episodes SET source = 'unknown' WHERE source IS NULL")
        cur.execute("ALTER TABLE episodes ALTER COLUMN source SET DEFAULT 'unknown'")
        cur.execute("RELEASE SAVEPOINT _src_default")
    except Exception as _e:
        cur.execute("ROLLBACK TO SAVEPOINT _src_default")
        cur.execute("RELEASE SAVEPOINT _src_default")
        print(f"[migrate] episodes.source default: {_e}", file=sys.stderr)

    # Row-Level Security — defense in depth, workspace isolation
    for table in ("episodes", "facts", "fact_edges", "ledger", "teams", "team_kpis", "kpi_history"):
        cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        cur.execute(f"DROP POLICY IF EXISTS ws_isolation ON {table};")
        cur.execute(f"""
            CREATE POLICY ws_isolation ON {table}
                USING (workspace_id = current_setting('brain.workspace_id', true));
        """)

    # Private facts are readable only by their owner — enforced here rather than
    # only in application code, so a handler that forgets to filter cannot leak
    # one person's connector data to their teammates or to an admin.
    cur.execute("DROP POLICY IF EXISTS private_owner_only ON facts;")
    cur.execute("""
        CREATE POLICY private_owner_only ON facts
            USING (
                visibility IS DISTINCT FROM 'private'
                OR owner_id = current_setting('brain.user_id', true)
            );
    """)

    # RLS on conversations + messages: strictly user-scoped, NO admin override
    # FORCE RLS ensures even the table owner (postgres) cannot bypass policies
    for table in ("conversations", "messages"):
        cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        cur.execute(f"DROP POLICY IF EXISTS user_isolation ON {table};")

    cur.execute("""
        CREATE POLICY user_isolation ON conversations
            USING (user_id = current_setting('brain.user_id', true));
    """)
    cur.execute("""
        CREATE POLICY user_isolation ON messages
            USING (
                conversation_id IN (
                    SELECT id FROM conversations
                    WHERE user_id = current_setting('brain.user_id', true)
                )
            );
    """)

    # Supabase ships an 'authenticated' role; plain Postgres (CI, local) does not.
    # Create it when missing so SET LOCAL ROLE actually sheds BYPASSRLS — without
    # it queries keep running as the owner and FORCE RLS is silently ineffective.
    cur.execute("SAVEPOINT _mk_authenticated")
    try:
        cur.execute("""
            DO $do$ BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated')
                THEN CREATE ROLE authenticated NOLOGIN NOBYPASSRLS;
                END IF;
            END $do$;
        """)
        cur.execute("RELEASE SAVEPOINT _mk_authenticated")
    except Exception as _e:
        cur.execute("ROLLBACK TO SAVEPOINT _mk_authenticated")
        cur.execute("RELEASE SAVEPOINT _mk_authenticated")
        # insufficient privilege to create roles — RLS still enforced for app roles
        print(f"[migrate] authenticated role: {_e}", file=sys.stderr)

    # Grant DML to Supabase's non-bypassrls roles so SET LOCAL ROLE authenticated works.
    # Write access stays confined to the caller's own chat tables; the lookup tables
    # below are read-only, since request handlers must resolve the caller's account
    # after dropping to this role.
    _grants = [
        ("conversations", "SELECT, INSERT, UPDATE, DELETE"),
        ("messages",      "SELECT, INSERT, UPDATE, DELETE"),
        ("memberships",   "SELECT"),
        ("accounts",      "SELECT"),
        ("teams",         "SELECT"),
    ]
    for _i, (table, privs) in enumerate(_grants):
        cur.execute(f"SAVEPOINT _grant_{_i}")
        try:
            cur.execute(f"GRANT {privs} ON {table} TO authenticated;")
            cur.execute(f"RELEASE SAVEPOINT _grant_{_i}")
        except Exception:
            cur.execute(f"ROLLBACK TO SAVEPOINT _grant_{_i}")
            cur.execute(f"RELEASE SAVEPOINT _grant_{_i}")
            # role may not exist on local Postgres installs — non-fatal

    # Dead-letter queue — poison jobs that exhausted all retries land here
    cur.execute("""
        CREATE TABLE IF NOT EXISTS dead_letter_jobs (
            id          BIGSERIAL PRIMARY KEY,
            job_name    TEXT NOT NULL,
            kwargs      JSONB NOT NULL DEFAULT '{}',
            error       TEXT NOT NULL,
            attempts    INTEGER NOT NULL DEFAULT 0,
            failed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            replayed_at TIMESTAMPTZ,
            status      TEXT NOT NULL DEFAULT 'failed'
                            CHECK (status IN ('failed', 'replayed', 'discarded'))
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS dlq_status ON dead_letter_jobs(status, failed_at DESC);
    """)

    # ── Phase 1: Slack OAuth + channel mapping tables ─────────────────────────

    # Slack OAuth per workspace
    cur.execute("""
        CREATE TABLE IF NOT EXISTS slack_workspace_integrations (
            id              TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            account_id      TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            slack_team_id   TEXT NOT NULL UNIQUE,
            slack_team_name TEXT NOT NULL,
            bot_token       TEXT NOT NULL,
            bot_user_id     TEXT NOT NULL,
            installed_by    TEXT NOT NULL,
            created_at      TIMESTAMPTZ DEFAULT now()
        );
    """)

    # Maps Slack user ID -> our user_id
    cur.execute("""
        CREATE TABLE IF NOT EXISTS slack_user_links (
            id              TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            user_id         TEXT NOT NULL,
            account_id      TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            slack_user_id   TEXT NOT NULL,
            slack_team_id   TEXT NOT NULL,
            slack_email     TEXT,
            linked_at       TIMESTAMPTZ DEFAULT now(),
            UNIQUE (slack_user_id, slack_team_id)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS slack_links_user
            ON slack_user_links(user_id);
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS slack_links_slack_user
            ON slack_user_links(slack_user_id, slack_team_id);
    """)

    # Channel -> department mapping (optional, admin-configured)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS slack_channel_mappings (
            id              TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            account_id      TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            slack_team_id   TEXT NOT NULL,
            channel_id      TEXT NOT NULL,
            channel_name    TEXT NOT NULL,
            team_id         TEXT NOT NULL,
            sync_members    BOOLEAN NOT NULL DEFAULT FALSE,
            created_at      TIMESTAMPTZ DEFAULT now(),
            UNIQUE (account_id, channel_id)
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS slack_channel_map_acct
            ON slack_channel_mappings(account_id, slack_team_id);
    """)

    # reconcile_shadow_log: what the reconcile step WOULD have done while running
    # in BRAIN_RECONCILE_MODE=shadow. Used to audit supersession decisions on real
    # data before the step is allowed to retire facts. Holds fact text, so it is
    # for offline review by an administrator, not for serving to end users.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reconcile_shadow_log (
            id            BIGSERIAL PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            team_id       TEXT,
            owner_id      TEXT,
            new_summary   TEXT,
            decision      JSONB NOT NULL,
            candidates    JSONB NOT NULL DEFAULT '[]',
            ts            TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS reconcile_shadow_ws
            ON reconcile_shadow_log(workspace_id, ts DESC);
    """)

    # ── Connector sync state (polling watermarks + state machine) ────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS connector_sync_state (
            workspace_id        TEXT NOT NULL,
            source              TEXT NOT NULL,
            last_synced_at      TIMESTAMPTZ NOT NULL DEFAULT '1970-01-01T00:00:00Z',
            last_count          INTEGER NOT NULL DEFAULT 0,
            status              TEXT NOT NULL DEFAULT 'idle'
                                    CHECK (status IN ('idle', 'running', 'failed')),
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error          TEXT,
            locked_until        TIMESTAMPTZ,
            last_run_job_id     TEXT,
            last_run_started_at TIMESTAMPTZ,
            PRIMARY KEY (workspace_id, source)
        );
    """)
    # Migrate existing rows: add new columns if the table already existed
    for col, defn in [
        ("status",               "TEXT NOT NULL DEFAULT 'idle'"),
        ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
        ("last_error",           "TEXT"),
        ("locked_until",         "TIMESTAMPTZ"),
        ("last_run_job_id",      "TEXT"),
        ("last_run_started_at",  "TIMESTAMPTZ"),
    ]:
        cur.execute("SAVEPOINT _css_col")
        try:
            cur.execute(f"ALTER TABLE connector_sync_state ADD COLUMN IF NOT EXISTS {col} {defn}")
            cur.execute("RELEASE SAVEPOINT _css_col")
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT _css_col")
            cur.execute("RELEASE SAVEPOINT _css_col")
    # Index must be created after columns exist (for existing DBs being migrated)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS css_status_idx
            ON connector_sync_state(status, locked_until);
    """)

    # ── External-id supersession on episodes ──────────────────────────────────
    cur.execute("""
        ALTER TABLE episodes
            ADD COLUMN IF NOT EXISTS supersedes_episode_id TEXT REFERENCES episodes(id)
                ON DELETE SET NULL;
    """)
    cur.execute("""
        ALTER TABLE episodes
            ADD COLUMN IF NOT EXISTS ingest_trigger TEXT DEFAULT 'poll'
                CHECK (ingest_trigger IN ('webhook','poll','backfill','reconcile','manual'));
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS episodes_ext_id
            ON episodes(workspace_id, external_id)
            WHERE external_id IS NOT NULL;
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS episodes_supersedes
            ON episodes(supersedes_episode_id)
            WHERE supersedes_episode_id IS NOT NULL;
    """)

    # ── Webhook routing: entity_id -> workspace ───────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS connector_webhook_routes (
            entity_id     TEXT PRIMARY KEY,
            workspace_id  TEXT NOT NULL,
            account_id    TEXT NOT NULL,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS webhook_subscriptions (
            id                   TEXT PRIMARY KEY DEFAULT gen_random_uuid()::TEXT,
            workspace_id         TEXT NOT NULL,
            source               TEXT NOT NULL,
            app_slug             TEXT NOT NULL,
            composio_trigger_id  TEXT,
            webhook_url          TEXT NOT NULL,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
            active               BOOLEAN NOT NULL DEFAULT TRUE
        );
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS ws_sub_workspace
            ON webhook_subscriptions(workspace_id, source, active);
    """)

    # Which versions of this function have run (see migrate). RLS with no policy
    # keeps it closed to Supabase's public API; the owner still reads and writes it.
    cur.execute("CREATE TABLE IF NOT EXISTS schema_meta "
                "(version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ DEFAULT now());")
    cur.execute("ALTER TABLE schema_meta ENABLE ROW LEVEL SECURITY;")

    conn.commit()
    cur.close()

    # Warn if HNSW vector index is missing — searches degrade to sequential scan
    try:
        chk = conn.cursor()
        chk.execute("""
            SELECT 1 FROM pg_indexes
            WHERE tablename='facts' AND indexname='facts_vec_768_idx'
        """)
        if not chk.fetchone():
            print(
                "[thread] WARNING: HNSW vector index not found on facts.fact_vec_768. "
                "Vector search will use a slow sequential scan. "
                "Run: python scripts/db/rebuild_index.py",
                file=sys.stderr,
            )
        chk.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Connector sync state helpers
# ---------------------------------------------------------------------------

def get_sync_state(conn, workspace_id: str, source: str) -> dict:
    """Return full sync state for a workspace+source."""
    cur = conn.cursor()
    cur.execute(
        """SELECT last_synced_at, last_count, status, consecutive_failures,
                  last_error, locked_until, last_run_job_id, last_run_started_at
           FROM connector_sync_state
           WHERE workspace_id=%s AND source=%s""",
        (workspace_id, source),
    )
    row = cur.fetchone()
    cur.close()
    if row:
        return dict(row)
    return {
        "last_synced_at": None, "last_count": 0, "status": "idle",
        "consecutive_failures": 0, "last_error": None,
        "locked_until": None, "last_run_job_id": None, "last_run_started_at": None,
    }


def set_sync_state(conn, workspace_id: str, source: str, last_count: int = 0):
    """Mark a sync successful: update watermark to now(), reset failure counters."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO connector_sync_state
            (workspace_id, source, last_synced_at, last_count, status,
             consecutive_failures, last_error, locked_until)
        VALUES (%s, %s, now(), %s, 'idle', 0, NULL, NULL)
        ON CONFLICT (workspace_id, source) DO UPDATE SET
            last_synced_at       = now(),
            last_count           = EXCLUDED.last_count,
            status               = 'idle',
            consecutive_failures = 0,
            last_error           = NULL,
            locked_until         = NULL
        """,
        (workspace_id, source, last_count),
    )
    conn.commit()
    cur.close()


def set_sync_state_running(conn, workspace_id: str, source: str, job_id: str = ""):
    """Mark a sync as in-flight."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO connector_sync_state
            (workspace_id, source, status, last_run_job_id, last_run_started_at)
        VALUES (%s, %s, 'running', %s, now())
        ON CONFLICT (workspace_id, source) DO UPDATE SET
            status               = 'running',
            last_run_job_id      = EXCLUDED.last_run_job_id,
            last_run_started_at  = now()
        """,
        (workspace_id, source, job_id),
    )
    conn.commit()
    cur.close()


def set_sync_state_failed(conn, workspace_id: str, source: str, error: str = ""):
    """Mark a sync failed and compute exponential backoff for locked_until."""
    import datetime
    cur = conn.cursor()
    # Read current failure count
    cur.execute(
        "SELECT consecutive_failures FROM connector_sync_state "
        "WHERE workspace_id=%s AND source=%s",
        (workspace_id, source),
    )
    row = cur.fetchone()
    failures = (row["consecutive_failures"] if row else 0) + 1
    backoff_s = min(2 ** failures * 60, 3600)
    locked_until = datetime.datetime.utcnow() + datetime.timedelta(seconds=backoff_s)
    cur.execute(
        """
        INSERT INTO connector_sync_state
            (workspace_id, source, status, consecutive_failures, last_error, locked_until)
        VALUES (%s, %s, 'failed', %s, %s, %s)
        ON CONFLICT (workspace_id, source) DO UPDATE SET
            status               = 'failed',
            consecutive_failures = EXCLUDED.consecutive_failures,
            last_error           = EXCLUDED.last_error,
            locked_until         = EXCLUDED.locked_until
        """,
        (workspace_id, source, failures, error[:2000], locked_until),
    )
    conn.commit()
    cur.close()


def reset_stuck_sync(conn, workspace_id: str, source: str):
    """Reset a sync stuck in 'running' state back to idle."""
    cur = conn.cursor()
    cur.execute(
        """UPDATE connector_sync_state SET status='idle', last_run_job_id=NULL
           WHERE workspace_id=%s AND source=%s AND status='running'""",
        (workspace_id, source),
    )
    conn.commit()
    cur.close()


def lookup_webhook_route(conn, entity_id: str) -> dict:
    """Resolve entity_id -> {workspace_id, account_id}. Returns None if not found."""
    cur = conn.cursor()
    cur.execute(
        "SELECT workspace_id, account_id FROM connector_webhook_routes WHERE entity_id=%s",
        (entity_id,),
    )
    row = cur.fetchone()
    cur.close()
    return dict(row) if row else None


def upsert_webhook_route(conn, entity_id: str, workspace_id: str, account_id: str):
    """Register or update the entity_id -> workspace mapping for webhook routing."""
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO connector_webhook_routes (entity_id, workspace_id, account_id)
        VALUES (%s, %s, %s)
        ON CONFLICT (entity_id) DO UPDATE SET
            workspace_id = EXCLUDED.workspace_id,
            account_id   = EXCLUDED.account_id
        """,
        (entity_id, workspace_id, account_id),
    )
    conn.commit()
    cur.close()


def list_active_workspaces(conn) -> list:
    """Return all workspace_ids that have at least one active fact."""
    cur = conn.cursor()
    cur.execute(
        "SELECT DISTINCT workspace_id FROM facts WHERE invalidated_at IS NULL"
    )
    rows = cur.fetchall()
    cur.close()
    return [r["workspace_id"] for r in rows]


# ---------------------------------------------------------------------------
# RLS helper - set workspace for every connection before queries
# ---------------------------------------------------------------------------

def _set_ws(conn, ws: str):
    cur = conn.cursor()
    cur.execute("SELECT set_config('brain.workspace_id', %s, false)", (ws,))
    cur.close()


def _set_user_id(conn, uid: str):
    """Set brain.user_id session var so RLS policies can read it.
    Also drops to 'authenticated' role so BYPASSRLS privilege is shed.
    Falls back gracefully if 'authenticated' role doesn't exist (local PG).
    """
    cur = conn.cursor()
    try:
        cur.execute("SET LOCAL ROLE authenticated")
    except Exception:
        conn.rollback()
    cur.execute("SELECT set_config('brain.user_id', %s, false)", (uid,))
    cur.close()


# ---------------------------------------------------------------------------
# High-level interface (identical signatures to db.py)
# ---------------------------------------------------------------------------

def save_episode(conn, ws, ep_dict, content_hash=None) -> str:
    _set_ws(conn, ws)
    ep_id = ep_dict.get("id") or str(uuid.uuid4())
    ch = content_hash or ep_dict.get("content_hash")
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO episodes
            (id, workspace_id, source, external_id, title, body, author, url,
             occurred_at, content_hash, acl, team_id, extracted)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (workspace_id, content_hash) DO NOTHING
    """, (
        ep_id, ws,
        ep_dict.get("source"), ep_dict.get("external_id"),
        ep_dict.get("title"), ep_dict.get("body"),
        ep_dict.get("author"), ep_dict.get("url"),
        ep_dict.get("occurred_at"), ch,
        ep_dict.get("acl", "everyone"),
        ep_dict.get("team_id", "shared"),
        ep_dict.get("extracted", 0),
    ))
    conn.commit()
    cur.execute(
        "SELECT id FROM episodes WHERE workspace_id=%s AND content_hash=%s LIMIT 1",
        (ws, ch)
    )
    row = cur.fetchone()
    cur.close()
    return row["id"] if row else ep_id


def save_fact(conn, ws, fact_dict, embedding: list) -> str:
    _set_ws(conn, ws)
    fact_id = fact_dict.get("id") or str(uuid.uuid4())
    emb_str = "[" + ",".join(f"{v:.8f}" for v in embedding) + "]" if embedding else None
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO facts
            (id, workspace_id, subject, predicate, object, summary,
             episode_id, acl, confidence, introduced_at, invalidated_at,
             source_kind, team_id, visibility, fact_vec_768, owner_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (id) DO UPDATE SET
            subject=EXCLUDED.subject, predicate=EXCLUDED.predicate,
            object=EXCLUDED.object, summary=EXCLUDED.summary,
            confidence=EXCLUDED.confidence, fact_vec_768=EXCLUDED.fact_vec_768,
            invalidated_at=EXCLUDED.invalidated_at, visibility=EXCLUDED.visibility,
            owner_id=EXCLUDED.owner_id
    """, (
        fact_id, ws,
        fact_dict.get("subject"), fact_dict.get("predicate"),
        fact_dict.get("object"), fact_dict.get("summary"),
        fact_dict.get("episode_id"), fact_dict.get("acl", "everyone"),
        fact_dict.get("confidence"),
        fact_dict.get("introduced_at", datetime.datetime.utcnow().isoformat()),
        fact_dict.get("invalidated_at"),
        fact_dict.get("source_kind", "llm"),
        fact_dict.get("team_id", "shared"),
        fact_dict.get("visibility", "team"),
        emb_str,
        fact_dict.get("owner_id"),
    ))
    conn.commit()
    cur.close()
    return fact_id


def add_edge(conn, ws, src: str, dst: str, etype: str) -> None:
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO fact_edges(workspace_id, src_fact, dst_fact, type) VALUES (%s,%s,%s,%s)",
        (ws, src, dst, etype)
    )
    conn.commit()
    cur.close()


def get_fact(conn, ws, fact_id: str):
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute("SELECT * FROM facts WHERE id=%s AND workspace_id=%s", (fact_id, ws))
    row = cur.fetchone()
    cur.close()
    return dict(row) if row else None


def search_vec(conn, query_embedding: list, n: int = 30, workspace_id: str = None,
               include_invalid: bool = False) -> list:
    # Superseded facts are excluded from candidates unless history was asked for:
    # filtering only after retrieval would leave them unreachable.
    valid = "" if include_invalid else "AND invalidated_at IS NULL"
    vec_str = "[" + ",".join(f"{v:.8f}" for v in query_embedding) + "]"
    cur = conn.cursor()
    if workspace_id:
        cur.execute(f"""
            SELECT id FROM facts
            WHERE fact_vec_768 IS NOT NULL
              {valid}
              AND workspace_id = %s
            ORDER BY fact_vec_768 <=> %s::vector
            LIMIT %s
        """, (workspace_id, vec_str, n))
    else:
        cur.execute(f"""
            SELECT id FROM facts
            WHERE fact_vec_768 IS NOT NULL
              {valid}
            ORDER BY fact_vec_768 <=> %s::vector
            LIMIT %s
        """, (vec_str, n))
    rows = cur.fetchall()
    cur.close()
    return [r["id"] for r in rows]


_FTS_TOKEN = re.compile(r"[A-Za-z0-9]{2,}")


def fts_or_query(query: str, max_terms: int = 12) -> str:
    """Turn a natural-language question into an OR tsquery ('a | b | c').

    plainto_tsquery ANDs every word, so a question like "what decisions were made
    recently?" only matches a fact containing all of those words and the keyword
    half of hybrid search returned almost nothing (24% hit rate in the benchmark).
    With OR, a fact matching any content word is a candidate and ts_rank puts the
    ones matching more of them first. Tokens are alphanumeric only, so the string
    cannot carry tsquery operators."""
    seen, terms = set(), []
    for tok in _FTS_TOKEN.findall((query or "").lower()):
        if tok not in seen:
            seen.add(tok)
            terms.append(tok)
        if len(terms) >= max_terms:
            break
    return " | ".join(terms)


def search_fts(conn, query: str, n: int = 30, include_invalid: bool = False,
               workspace_id: str = None) -> list:
    tsq = fts_or_query(query)
    if not tsq:
        return []
    valid = "" if include_invalid else "AND invalidated_at IS NULL"
    # Scope to the caller's workspace *before* ranking. Without it the top-n were
    # chosen across every customer's facts and then discarded, so with several
    # tenants a workspace's own keyword matches were crowded out of the list.
    ws = "AND workspace_id = %s" if workspace_id else ""
    params = [tsq, tsq] + ([workspace_id] if workspace_id else []) + [n]
    cur = conn.cursor()
    cur.execute(f"""
        SELECT id, ts_rank(fts_vec, to_tsquery('english', %s)) AS rank
        FROM facts
        WHERE fts_vec @@ to_tsquery('english', %s)
          {valid}
          {ws}
        ORDER BY rank DESC
        LIMIT %s
    """, params)
    rows = cur.fetchall()
    cur.close()
    return [r["id"] for r in rows]


def record_coverage(conn, ws: str, user_id: str, app: str, stats: dict, new_items: int = 0):
    """Store the outcome of one app's fetch. Replaces the previous run's row."""
    errors = "; ".join((stats.get("errors") or [])[:5]) or None
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO sync_coverage
            (workspace_id, user_id, app, last_run_at, fetched, kept, new_items,
             pages, exhausted, errors)
        VALUES (%s,%s,%s, now(), %s,%s,%s,%s,%s,%s)
        ON CONFLICT (workspace_id, user_id, app) DO UPDATE SET
            last_run_at = now(), fetched = EXCLUDED.fetched, kept = EXCLUDED.kept,
            new_items = EXCLUDED.new_items, pages = EXCLUDED.pages,
            exhausted = EXCLUDED.exhausted, errors = EXCLUDED.errors
    """, (ws, user_id, app, stats.get("fetched", 0), stats.get("kept", 0), new_items,
          stats.get("pages", 0), stats.get("exhausted"), errors))
    conn.commit()
    cur.close()


def get_coverage(conn, ws: str, user_id: str) -> list:
    """One row per connected app for this person: what is stored, how far back it
    reaches, how much is turned into facts, and how the last fetch ended."""
    cur = conn.cursor()
    cur.execute("""
        SELECT e.source,
               count(*)                                   AS stored,
               min(e.occurred_at)                         AS oldest,
               max(e.occurred_at)                         AS newest,
               count(*) FILTER (WHERE e.extracted = 0)    AS pending,
               (SELECT count(*) FROM facts f JOIN episodes e2 ON f.episode_id = e2.id
                 WHERE e2.workspace_id = e.workspace_id AND e2.acl = e.acl
                   AND e2.source = e.source AND f.invalidated_at IS NULL) AS facts
          FROM episodes e
         WHERE e.workspace_id = %s AND e.acl = %s AND e.source LIKE 'composio:%%'
         GROUP BY e.source, e.workspace_id, e.acl
    """, (ws, user_id))
    stored = {r["source"].split(":", 1)[1]: dict(r) for r in cur.fetchall()}
    cur.execute("SELECT * FROM sync_coverage WHERE workspace_id=%s AND user_id=%s", (ws, user_id))
    runs = {r["app"]: dict(r) for r in cur.fetchall()}
    cur.close()
    out = []
    for app in sorted(set(stored) | set(runs)):
        st, run = stored.get(app, {}), runs.get(app, {})
        out.append({
            "app": app,
            "stored": st.get("stored", 0), "facts": st.get("facts", 0),
            "pending": st.get("pending", 0),
            "oldest": st.get("oldest"), "newest": st.get("newest"),
            "last_run_at": run.get("last_run_at"), "fetched": run.get("fetched"),
            "pages": run.get("pages"), "exhausted": run.get("exhausted"),
            "errors": run.get("errors"),
        })
    return out


def coverage_status(row: dict) -> str:
    """failed | partial | processing | complete | unverified — one word for the UI.

    complete means the fetch reached the end of the source and nothing is waiting
    to be turned into facts. unverified means the app gives no end-of-data signal,
    so we can say what we stored but not that it is everything."""
    if row.get("errors") and not row.get("stored"):
        return "failed"
    if row.get("errors") or row.get("exhausted") is False:
        return "partial"
    if row.get("pending"):
        return "processing"
    if row.get("exhausted") is True:
        return "complete"
    return "unverified"


_EP_TSV = ("to_tsvector('english', coalesce(e.title,'') || ' ' || coalesce(e.body,''))")


def search_episode_facts(conn, query: str, n: int = 30, include_invalid: bool = False,
                         workspace_id: str = None) -> list:
    """Fact ids whose SOURCE text matches the query, best-matching source first.

    A fact is a one-line summary of an email; the extractor can leave out a word
    the email has (the company's name, the role). Searching only summaries makes
    that word unfindable. This searches the original text and returns the facts
    drawn from the matching emails."""
    tsq = fts_or_query(query)
    if not tsq or not workspace_id:
        return []
    valid = "" if include_invalid else "AND f.invalidated_at IS NULL"
    cur = conn.cursor()
    cur.execute(f"""
        SELECT f.id, ts_rank({_EP_TSV}, to_tsquery('english', %s)) AS rank
          FROM episodes e JOIN facts f ON f.episode_id = e.id
         WHERE e.workspace_id = %s AND f.workspace_id = %s
           AND {_EP_TSV} @@ to_tsquery('english', %s)
           {valid}
         ORDER BY rank DESC
         LIMIT %s
    """, [tsq, workspace_id, workspace_id, tsq, n])
    rows = cur.fetchall()
    cur.close()
    return [r["id"] for r in rows]


def invalidate_fact(conn, ws, fact_id: str, ts: str) -> None:
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        "UPDATE facts SET invalidated_at=%s WHERE id=%s AND workspace_id=%s",
        (ts, fact_id, ws)
    )
    conn.commit()
    cur.close()


def ensure_team(conn, ws, team_id, name, description=""):
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO teams(id, workspace_id, name, description, created_at)
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (id, workspace_id) DO NOTHING
    """, (team_id, ws, name, description or "", datetime.datetime.utcnow().isoformat()))
    conn.commit()
    cur.close()


def list_teams(conn, ws):
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute("SELECT * FROM teams WHERE workspace_id=%s ORDER BY name", (ws,))
    rows = cur.fetchall()
    cur.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Team mission + KPIs
#
# Goal context for a team: what it is trying to achieve and how that is
# measured. Read by any team member, written only by admins — the API layer
# enforces the role, these functions assume it has already been checked.
# ---------------------------------------------------------------------------

def get_team_goals(conn, ws: str, team_id: str) -> dict:
    """Return {"mission": str, "kpis": [...]} for one team."""
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        "SELECT mission FROM teams WHERE workspace_id=%s AND id=%s", (ws, team_id))
    row = cur.fetchone()
    mission = (row or {}).get("mission") or ""
    cur.execute(
        """SELECT id, name, target, current, unit, period, updated_at
             FROM team_kpis WHERE workspace_id=%s AND team_id=%s
            ORDER BY created_at""",
        (ws, team_id),
    )
    kpis = [dict(r) for r in cur.fetchall()]
    # The last 30 values of each KPI, oldest first, for the trend line.
    for k in kpis:
        k["history"] = []
    if kpis:
        cur.execute(
            """SELECT kpi_id, value, recorded_at FROM kpi_history
                WHERE workspace_id=%s AND kpi_id = ANY(%s)
                ORDER BY recorded_at, id""",
            (ws, [k["id"] for k in kpis]),
        )
        by_id = {k["id"]: k for k in kpis}
        for r in cur.fetchall():
            by_id[r["kpi_id"]]["history"].append(
                {"value": r["value"], "at": r["recorded_at"].isoformat()})
        for k in kpis:
            k["history"] = k["history"][-30:]
    cur.close()
    return {"mission": mission, "kpis": kpis}


def set_team_mission(conn, ws: str, team_id: str, mission: str) -> None:
    """Replace a team's mission statement. Admin-only — enforced by the caller."""
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        "UPDATE teams SET mission=%s WHERE workspace_id=%s AND id=%s",
        (mission or "", ws, team_id),
    )
    conn.commit()
    cur.close()


def upsert_team_kpi(conn, ws: str, team_id: str, kpi: dict) -> str:
    """Create or update one KPI. Returns its id. Admin-only."""
    _set_ws(conn, ws)
    kpi_id = kpi.get("id") or str(uuid.uuid4())
    cur = conn.cursor()
    # An id that already exists may only be updated from its own workspace and team.
    cur.execute(
        """INSERT INTO team_kpis (id, workspace_id, team_id, name, target,
                                  current, unit, period)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (id) DO UPDATE SET
               name=EXCLUDED.name, target=EXCLUDED.target,
               current=EXCLUDED.current, unit=EXCLUDED.unit,
               period=EXCLUDED.period, updated_at=now()
           WHERE team_kpis.workspace_id = EXCLUDED.workspace_id
             AND team_kpis.team_id = EXCLUDED.team_id""",
        (kpi_id, ws, team_id, kpi.get("name", ""), kpi.get("target"),
         kpi.get("current"), kpi.get("unit", ""), kpi.get("period", "")),
    )
    _record_kpi_value(cur, ws, kpi_id, kpi.get("current"))
    conn.commit()
    cur.close()
    return kpi_id


def _record_kpi_value(cur, ws: str, kpi_id: str, value) -> None:
    """Append `value` to the KPI's history unless it is blank or unchanged."""
    value = (value or "").strip() if isinstance(value, str) else value
    if not value:
        return
    cur.execute(
        """SELECT value FROM kpi_history WHERE workspace_id=%s AND kpi_id=%s
            ORDER BY recorded_at DESC, id DESC LIMIT 1""",
        (ws, kpi_id),
    )
    last = cur.fetchone()
    if last and last["value"] == value:
        return
    cur.execute(
        "INSERT INTO kpi_history (workspace_id, kpi_id, value) VALUES (%s,%s,%s)",
        (ws, kpi_id, value),
    )


def update_team_kpi_current(conn, ws: str, team_id: str, kpi_id: str, current: str) -> bool:
    """Set a KPI's current value and remember it. False if the KPI is not in this team."""
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        """UPDATE team_kpis SET current=%s, updated_at=now()
            WHERE workspace_id=%s AND team_id=%s AND id=%s""",
        (current, ws, team_id, kpi_id),
    )
    found = cur.rowcount > 0
    if found:
        _record_kpi_value(cur, ws, kpi_id, current)
    conn.commit()
    cur.close()
    return found


def delete_team_kpi(conn, ws: str, team_id: str, kpi_id: str) -> bool:
    """Remove one KPI. Scoped by team so an id alone cannot reach another team."""
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM team_kpis WHERE workspace_id=%s AND team_id=%s AND id=%s",
        (ws, team_id, kpi_id),
    )
    deleted = cur.rowcount > 0
    if deleted:
        cur.execute("DELETE FROM kpi_history WHERE workspace_id=%s AND kpi_id=%s", (ws, kpi_id))
    conn.commit()
    cur.close()
    return deleted


def log(conn, ws, user, query, surface, fact_ids, context_sent, team_id=None):
    _set_ws(conn, ws)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO ledger(workspace_id, user_id, ts, query, surface, fact_ids, context_sent, team_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """, (ws, user, datetime.datetime.utcnow().isoformat(), query, surface,
          json.dumps(fact_ids), context_sent, team_id))
    conn.commit()
    cur.close()


def read_ledger(conn, ws, limit, team_id=None, offset=0):
    _set_ws(conn, ws)
    cur = conn.cursor()
    # Rows from accuracy tests (surface 'eval') are kept but are not user activity.
    if team_id:
        cur.execute("""
            SELECT * FROM ledger WHERE workspace_id=%s AND team_id=%s AND surface <> 'eval'
            ORDER BY id DESC LIMIT %s OFFSET %s
        """, (ws, team_id, limit, offset))
    else:
        cur.execute("""
            SELECT * FROM ledger WHERE workspace_id=%s AND surface <> 'eval'
            ORDER BY id DESC LIMIT %s OFFSET %s
        """, (ws, limit, offset))
    rows = cur.fetchall()
    cur.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Integration usage metering (COGS tracker — internal only)
# ---------------------------------------------------------------------------

def workspace_for_user(user_id: str) -> "str | None":
    """The workspace owned by the account this user belongs to, or None if the user
    has no active membership yet.

    The workspace id is derived from the account id, so two accounts can never
    share one and a person invited into an account lands in that account's
    workspace. Accounts that predate the column get theirs assigned here; the
    value is deterministic, so concurrent first requests write the same thing.
    """
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT a.id AS account_id, a.workspace_id "
            "FROM memberships m JOIN accounts a ON a.id = m.account_id "
            "WHERE m.user_id = %s AND m.status = 'active' "
            "ORDER BY m.created_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        if not row:
            cur.close()
            return None
        ws = row["workspace_id"]
        if not ws:
            ws = "ws_" + str(row["account_id"]).replace("-", "")
            cur.execute(
                "UPDATE accounts SET workspace_id = %s WHERE id = %s AND workspace_id IS NULL",
                (ws, row["account_id"]),
            )
            conn.commit()
        cur.close()
        return ws
    finally:
        conn.close()


def membership_role_for_user(user_id: str) -> "str | None":
    """The role ('owner', 'admin' or 'employee') this user holds in their active
    account, or None if they have no active membership. Written only by the
    server (sign-up, invitations), so it is safe to authorise from."""
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT role FROM memberships WHERE user_id = %s AND status = 'active' "
            "ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        cur.close()
        return row["role"] if row else None
    finally:
        conn.close()


def get_plan_for_account(account_id: str) -> dict:
    """Return the plan row for the account's active subscription, or the free plan."""
    if not account_id:
        return {"name": "free", "monthly_credits": 500, "max_seats": 5,
                "max_connectors": 0, "max_backfill": 500}
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT p.name, p.monthly_credits, p.max_seats,
                       p.max_connectors, p.max_backfill
                FROM subscriptions s
                JOIN plans p ON p.id = s.plan_id
                WHERE s.account_id = %s AND s.status = 'active'
                LIMIT 1
            """, (account_id,))
            row = cur.fetchone()
            cur.close()
            if row:
                return dict(row)
            return {"name": "free", "monthly_credits": 500, "max_seats": 5,
                    "max_connectors": 0, "max_backfill": 500}
        finally:
            conn.close()
    except Exception:
        return {"name": "free", "monthly_credits": 500, "max_seats": 5,
                "max_connectors": 0, "max_backfill": 500}


def get_credits_used_this_month(account_id: str) -> int:
    """Return credits consumed this calendar month (1 credit = $0.001 spend)."""
    if not account_id:
        return 0
    import datetime as _dt
    from brain.config import CREDIT_USD_COST
    now = _dt.date.today()
    period_start = now.replace(day=1)
    if period_start.month == 12:
        period_end = period_start.replace(year=period_start.year + 1, month=1, day=1)
    else:
        period_end = period_start.replace(month=period_start.month + 1, day=1)
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT COALESCE(SUM(cost_usd), 0) AS total_cost
                FROM usage_events
                WHERE account_id = %s AND ts >= %s AND ts < %s
            """, (account_id, period_start.isoformat(), period_end.isoformat()))
            row = cur.fetchone() or {}
            cur.close()
            cost = float(row.get("total_cost") or 0.0)
            return int(cost / CREDIT_USD_COST) if CREDIT_USD_COST else 0
        finally:
            conn.close()
    except Exception:
        return 0


def get_seat_count(account_id: str) -> int:
    """Return number of active members in this account."""
    if not account_id:
        return 0
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT COUNT(*) AS n FROM memberships WHERE account_id=%s AND status='active'",
                (account_id,)
            )
            row = cur.fetchone() or {}
            cur.close()
            return int(row.get("n") or 0)
        finally:
            conn.close()
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# BYO-key encryption at rest
#
# Customer LLM keys are encrypted with Fernet (AES-128-CBC + HMAC-SHA256)
# before they touch the database, so a dump or a read-replica leak does not
# expose usable credentials. The master key comes from BRAIN_KEY_ENCRYPTION_KEY
# in the environment and is never stored alongside the data it protects.
#
# Ciphertext is stored with an "enc:v1:" prefix. Values without that prefix are
# plaintext written before encryption existed; they are still readable and are
# transparently re-encrypted the next time they are written.
# ---------------------------------------------------------------------------

_ENC_PREFIX = "enc:v1:"
_fernet = None
_fernet_checked = False


def _get_fernet():
    """Return a Fernet instance, or None when no master key is configured."""
    global _fernet, _fernet_checked
    if _fernet_checked:
        return _fernet
    _fernet_checked = True
    import os as _os
    raw = _os.getenv("BRAIN_KEY_ENCRYPTION_KEY", "").strip()
    if not raw:
        print("[thread] WARNING: BRAIN_KEY_ENCRYPTION_KEY is not set — customer LLM "
              "keys will be stored in plaintext. Generate one with: python -c "
              "\"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"",
              file=sys.stderr)
        return None
    try:
        from cryptography.fernet import Fernet
        _fernet = Fernet(raw.encode() if isinstance(raw, str) else raw)
    except Exception as e:
        # A malformed master key must not silently downgrade to plaintext.
        raise RuntimeError(
            "BRAIN_KEY_ENCRYPTION_KEY is set but invalid — it must be a 32-byte "
            "url-safe base64 Fernet key."
        ) from e
    return _fernet


def _encrypt_secret(value: str) -> str:
    """Encrypt a secret for storage. Returns the value unchanged if no key is set."""
    if not value:
        return value
    f = _get_fernet()
    if f is None:
        return value
    return _ENC_PREFIX + f.encrypt(value.encode()).decode()


def _decrypt_secret(stored: str) -> str:
    """Decrypt a stored secret, tolerating pre-encryption plaintext rows."""
    if not stored or not stored.startswith(_ENC_PREFIX):
        return stored or ""      # legacy plaintext row
    f = _get_fernet()
    if f is None:
        # Encrypted data with no key available — fail closed rather than
        # returning ciphertext that would be sent to a provider as a credential.
        print("[thread] ERROR: stored key is encrypted but BRAIN_KEY_ENCRYPTION_KEY "
              "is not set; cannot decrypt.", file=sys.stderr)
        return ""
    try:
        return f.decrypt(stored[len(_ENC_PREFIX):].encode()).decode()
    except Exception as e:
        print(f"[thread] ERROR: failed to decrypt stored key: {e}", file=sys.stderr)
        return ""


def get_byo_key(account_id: str, provider: str) -> str:
    """Return the decrypted BYO API key for this account+provider, or '' if none."""
    if not account_id:
        return ""
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT api_key FROM workspace_llm_keys WHERE account_id=%s AND provider=%s LIMIT 1",
                (account_id, provider)
            )
            row = cur.fetchone()
            cur.close()
            return _decrypt_secret((row or {}).get("api_key", "") or "")
        finally:
            conn.close()
    except Exception:
        return ""


def get_byo_keys(account_id: str, providers: tuple) -> dict:
    """Return {provider: decrypted_key} for the providers that have one set.

    Single round-trip on one pooled connection. Callers that need several
    providers must use this rather than calling get_byo_key in a loop, which
    would take a separate connection per provider and can exhaust the pool
    while the request handler is already holding one.
    """
    if not account_id or not providers:
        return {}
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT provider, api_key FROM workspace_llm_keys "
                "WHERE account_id=%s AND provider = ANY(%s)",
                (account_id, list(providers)),
            )
            rows = cur.fetchall() or []
            cur.close()
            out = {}
            for r in rows:
                r = dict(r)
                val = _decrypt_secret(r.get("api_key") or "")
                if val:
                    out[r["provider"]] = val
            return out
        finally:
            conn.close()
    except Exception:
        return {}


def upsert_byo_key(account_id: str, provider: str, api_key: str, created_by: str):
    """Encrypt and save (or replace) the BYO key for account+provider."""
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO workspace_llm_keys (account_id, provider, api_key, created_by)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (account_id, provider) DO UPDATE SET
                api_key    = EXCLUDED.api_key,
                created_by = EXCLUDED.created_by,
                created_at = now()
        """, (account_id, provider, _encrypt_secret(api_key), created_by))
        conn.commit()
        cur.close()
    finally:
        conn.close()


def delete_byo_key(account_id: str, provider: str):
    """Remove BYO key for account+provider."""
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM workspace_llm_keys WHERE account_id=%s AND provider=%s",
            (account_id, provider)
        )
        conn.commit()
        cur.close()
    finally:
        conn.close()


def ensure_free_subscription(account_id: str):
    """Provision a starting subscription for a newly created account if none exists.

    The tier follows the account's own type, read from the DB rather than taken
    from the caller: an 'individual' gets the 1-seat free plan, while a 'company'
    gets the team plan — on the free plan its single seat is filled by the admin,
    leaving a company structurally unable to invite the members that define it.
    """
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT type FROM accounts WHERE id = %s", (account_id,))
            row = cur.fetchone() or {}
            plan_id = "plan_team" if row.get("type") == "company" else "plan_free"
            cur.execute("""
                INSERT INTO subscriptions (account_id, plan_id, status)
                VALUES (%s, %s, 'active')
                ON CONFLICT (account_id) DO NOTHING
            """, (account_id, plan_id))
            conn.commit()
            # Confirm the row landed: this function swallows errors, and a missing
            # subscription silently degrades to the 1-seat free plan downstream.
            cur.execute(
                "SELECT plan_id FROM subscriptions WHERE account_id=%s AND status='active'",
                (account_id,))
            _got = (cur.fetchone() or {}).get("plan_id")
            if _got != plan_id:
                import sys as _s
                print(f"[Thread] subscription for {account_id}: wanted {plan_id}, "
                      f"found {_got!r}", file=_s.stderr)
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        import sys
        print(f"[Thread] ensure_free_subscription failed: {e}", file=sys.stderr)


def record_integration_usage(account_id: str, provider: str,
                              api_calls: int = 0, backfill_items: int = 0,
                              connected_accounts: int = None):
    """Upsert today's row for (account_id, provider) and increment counters.
    Runs in its own connection so it never interferes with caller's transaction."""
    if not account_id:
        return
    try:
        conn = connect()
        try:
            cur = conn.cursor()
            if connected_accounts is not None:
                cur.execute("""
                    INSERT INTO integration_usage
                        (account_id, provider, connected_accounts, api_calls, backfill_items, period)
                    VALUES (%s, %s, %s, %s, %s, CURRENT_DATE)
                    ON CONFLICT (account_id, provider, period) DO UPDATE SET
                        connected_accounts = %s,
                        api_calls          = integration_usage.api_calls + EXCLUDED.api_calls,
                        backfill_items     = integration_usage.backfill_items + EXCLUDED.backfill_items
                """, (account_id, provider, connected_accounts, api_calls, backfill_items,
                      connected_accounts))
            else:
                cur.execute("""
                    INSERT INTO integration_usage
                        (account_id, provider, api_calls, backfill_items, period)
                    VALUES (%s, %s, %s, %s, CURRENT_DATE)
                    ON CONFLICT (account_id, provider, period) DO UPDATE SET
                        api_calls      = integration_usage.api_calls + EXCLUDED.api_calls,
                        backfill_items = integration_usage.backfill_items + EXCLUDED.backfill_items
                """, (account_id, provider, api_calls, backfill_items))
            conn.commit()
            cur.close()
        finally:
            conn.close()
    except Exception as e:
        import sys
        print(f"[Thread] integration_usage write failed: {e}", file=sys.stderr)
