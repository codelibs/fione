import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Ordered, append-only: later tasks add their own migration and never edit earlier ones.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('admin', 'editor', 'viewer')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE api_tokens (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        token_sha256 TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        revoked_at TEXT
    );
    CREATE TABLE projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        owner_id INTEGER NOT NULL REFERENCES users(id),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE project_members (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        access TEXT NOT NULL CHECK (access IN ('editor', 'viewer')),
        PRIMARY KEY (project_id, user_id)
    );
    """,
    """
    CREATE TABLE datasets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        type TEXT NOT NULL CHECK (type IN ('train', 'test', 'predict')),
        n_rows INTEGER NOT NULL,
        n_cols INTEGER NOT NULL,
        schema_json TEXT NOT NULL,
        storage_key TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX datasets_project_id ON datasets(project_id);
    """,
    """
    CREATE TABLE jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
        owner_id INTEGER NOT NULL REFERENCES users(id),
        status TEXT NOT NULL
            CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        payload_json TEXT NOT NULL,
        result_json TEXT,
        message TEXT,
        created_at REAL NOT NULL,
        started_at REAL,
        finished_at REAL,
        pid INTEGER,
        run_token TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX jobs_status_created_at ON jobs(status, created_at);
    CREATE INDEX jobs_project_id ON jobs(project_id);
    CREATE TABLE job_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        ts REAL NOT NULL,
        type TEXT NOT NULL,
        data_json TEXT NOT NULL
    );
    CREATE INDEX job_events_job_id ON job_events(job_id, id);
    """,
    """
    CREATE TABLE models (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
        job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
        name TEXT NOT NULL,
        task TEXT NOT NULL,
        target TEXT NOT NULL,
        best_model TEXT NOT NULL,
        stop_reason TEXT NOT NULL,
        storage_prefix TEXT NOT NULL,
        trusted INTEGER NOT NULL DEFAULT 1,
        config_json TEXT NOT NULL,
        leaderboard_json TEXT NOT NULL,
        trials_json TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        importance_json TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE INDEX models_project_id_created_at ON models(project_id, created_at);
    """,
    """
    CREATE TABLE modules (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        params_json TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_at REAL NOT NULL
    );
    CREATE TABLE module_models (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        module_id TEXT NOT NULL,
        name TEXT NOT NULL,
        state_key TEXT NOT NULL,
        source_dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
        created_at REAL NOT NULL
    );
    CREATE INDEX module_models_project_id ON module_models(project_id);
    """,
    """
    ALTER TABLE models ADD COLUMN diagnostics_json TEXT;
    """,
    """
    CREATE TABLE model_explanations (
        model_id INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
        job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
        dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX conversations_project_user ON conversations(project_id, user_id);
    CREATE INDEX conversations_user ON conversations(user_id);
    CREATE TABLE chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
        content TEXT NOT NULL DEFAULT '',
        tool_calls_json TEXT,
        tool_call_id TEXT,
        tool_name TEXT,
        state TEXT NOT NULL DEFAULT 'done'
            CHECK (state IN ('queued', 'running', 'done', 'failed', 'cancelled')),
        error_code TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    CREATE INDEX chat_messages_conversation ON chat_messages(conversation_id, id);
    CREATE TABLE chat_proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        message_id INTEGER NOT NULL UNIQUE REFERENCES chat_messages(id) ON DELETE CASCADE,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
        config_json TEXT NOT NULL,
        details_json TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK (state IN ('pending', 'confirmed', 'dismissed')),
        job_id INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
        decided_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        decided_at TEXT
    );
    CREATE INDEX chat_proposals_conversation ON chat_proposals(conversation_id);
    CREATE TABLE llm_sample_optins (
        base_url TEXT PRIMARY KEY,
        enabled_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        enabled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );
    """,
    """
    CREATE TABLE llm_consents (
        host TEXT PRIMARY KEY,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        consented_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        consented_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """,
    """
    DROP TABLE llm_sample_optins;
    """,
    """
    ALTER TABLE conversations ADD COLUMN kind TEXT NOT NULL DEFAULT 'chat'
        CHECK (kind IN ('chat', 'note'));
    CREATE TABLE assistant_notes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        language TEXT NOT NULL,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (project_id, kind, subject_id, language)
    );
    CREATE INDEX assistant_notes_conversation ON assistant_notes(conversation_id);
    """,
    """
    ALTER TABLE chat_proposals ADD COLUMN kind TEXT NOT NULL DEFAULT 'train'
        CHECK (kind IN ('train', 'join'));
    """,
    """
    CREATE TABLE upload_tokens (
        id INTEGER PRIMARY KEY,
        token_sha256 TEXT NOT NULL UNIQUE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        type TEXT NOT NULL CHECK (type IN ('train', 'test', 'predict')),
        expires_at REAL NOT NULL,
        claimed_at REAL,
        used_at REAL
    );
    """,
    """
    CREATE TABLE switches (
        name TEXT PRIMARY KEY CHECK (name IN ('mcp', 'mcp_write')),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        changed_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        changed_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE run_tokens (
        id INTEGER PRIMARY KEY,
        token_sha256 TEXT NOT NULL UNIQUE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        spec TEXT NOT NULL,
        report TEXT,
        sent INTEGER NOT NULL DEFAULT 0 CHECK (sent IN (0, 1)),
        train_job_id INTEGER,
        predicting INTEGER NOT NULL DEFAULT 0 CHECK (predicting IN (0, 1)),
        predict_job_id INTEGER,
        expires_at REAL NOT NULL
    );
    """,
    """
    ALTER TABLE api_tokens ADD COLUMN scopes TEXT NOT NULL DEFAULT 'read write train';
    ALTER TABLE api_tokens ADD COLUMN expires_at TEXT;
    ALTER TABLE api_tokens ADD COLUMN last_used_at TEXT;
    """,
    """
    CREATE TABLE oauth_clients (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        redirect_uris TEXT NOT NULL,
        approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1)),
        created_at REAL NOT NULL
    );
    CREATE TABLE oauth_grants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client_id TEXT NOT NULL REFERENCES oauth_clients(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        resource TEXT NOT NULL,
        scopes TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        code_sha256 TEXT NOT NULL UNIQUE,
        code_challenge TEXT NOT NULL,
        code_expires_at REAL NOT NULL,
        code_used INTEGER NOT NULL DEFAULT 0 CHECK (code_used IN (0, 1)),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        last_used_at TEXT
    );
    CREATE INDEX oauth_grants_user_id ON oauth_grants(user_id);
    CREATE TABLE oauth_tokens (
        token_sha256 TEXT PRIMARY KEY,
        grant_id INTEGER NOT NULL REFERENCES oauth_grants(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
        expires_at REAL NOT NULL,
        used INTEGER NOT NULL DEFAULT 0 CHECK (used IN (0, 1))
    );
    CREATE INDEX oauth_tokens_grant_id ON oauth_tokens(grant_id);
    """,
    """
    ALTER TABLE models ADD COLUMN description TEXT NOT NULL DEFAULT '';
    CREATE TABLE model_aliases (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
        previous_model_id INTEGER REFERENCES models(id) ON DELETE SET NULL,
        updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (project_id, name)
    );
    CREATE INDEX model_aliases_model_id ON model_aliases(model_id);
    """,
    """
    ALTER TABLE models ADD COLUMN parent_model_id INTEGER
        REFERENCES models(id) ON DELETE SET NULL;
    """,
    """
    CREATE TABLE operation_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        username TEXT NOT NULL,
        via TEXT NOT NULL CHECK (via IN ('api', 'web', 'mcp')),
        action TEXT NOT NULL,
        project_id TEXT,
        detail TEXT NOT NULL,
        outcome TEXT NOT NULL
    );
    CREATE INDEX operation_history_ts ON operation_history(ts);
    """,
    """
    CREATE TABLE database_connections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        settings_json TEXT NOT NULL,
        password BLOB NOT NULL
    );
    """,
    """
    ALTER TABLE models ADD COLUMN extra_dataset_ids_json TEXT;
    """,
    """
    ALTER TABLE datasets ADD COLUMN digest TEXT;
    ALTER TABLE datasets ADD COLUMN source_json TEXT;
    ALTER TABLE models ADD COLUMN dataset_digest TEXT;
    """,
]


def connect(path: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the metadata database.

    Create one connection per thread/request rather than sharing one across FastAPI worker
    threads. ``check_same_thread=False`` is only for a connection used by one request at a
    time that FastAPI may hand from thread to thread (a dependency and its endpoint can run
    in different threadpool threads).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """A ``BEGIN IMMEDIATE`` transaction: committed on exit, rolled back on any exception.

    The write lock is taken up front, so a check and the write it guards cannot interleave
    with another connection's.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending MIGRATIONS in order and return the schema version.

    The version is kept in ``PRAGMA user_version``; each migration and its version
    bump commit together or not at all.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for number, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        try:
            body = sql.strip().rstrip(";")
            conn.executescript(f"BEGIN;\n{body};\nPRAGMA user_version={number};\nCOMMIT;")
        except sqlite3.Error:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    return len(MIGRATIONS)
