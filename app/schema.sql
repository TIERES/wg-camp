PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS championships (
    id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    league_name TEXT,
    description TEXT NOT NULL DEFAULT '',
    arena17_url TEXT,
    start_date TEXT,
    end_date TEXT,
    is_published INTEGER NOT NULL DEFAULT 1 CHECK (is_published IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    championship_id INTEGER NOT NULL REFERENCES championships(id) ON DELETE RESTRICT,
    display_name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    stored_name TEXT NOT NULL UNIQUE,
    original_filename TEXT NOT NULL,
    file_type TEXT NOT NULL CHECK (file_type IN ('iso', 'rom', 'patch', 'update', 'other')),
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    sha256 TEXT,
    md5 TEXT,
    is_published INTEGER NOT NULL DEFAULT 1 CHECK (is_published IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archive_url TEXT,
    archive_status TEXT,
    archive_error TEXT,
    archive_updated_at TEXT,
    local_removed_at TEXT,
    content_id TEXT
);

CREATE INDEX IF NOT EXISTS files_championship_idx ON files(championship_id);

CREATE TABLE IF NOT EXISTS live_sessions (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE,
    app_name TEXT NOT NULL DEFAULT '',
    game_name TEXT NOT NULL DEFAULT '',
    owner_name TEXT NOT NULL DEFAULT '',
    player_names TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'live' CHECK (status IN ('live', 'finished')),
    stored_name TEXT NOT NULL,
    bytes_received INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_at TEXT,
    duration_seconds INTEGER,
    state_requested_at TEXT,
    -- X-Sequence of the last batch written (-1 = none yet) and how many
    -- sequences were skipped (lost on the way) - see spectate.ingest().
    last_sequence INTEGER NOT NULL DEFAULT -1,
    lost_batches INTEGER NOT NULL DEFAULT 0,
    -- A partida retomada pelo Reconectar: o session_id do replay que ela
    -- continua (X-Resume-Of do DLL, desde 2026-12-03) - ver replays.REPLAY_SQL.
    resume_of TEXT
);

CREATE INDEX IF NOT EXISTS live_sessions_game_name_idx ON live_sessions(game_name);
CREATE INDEX IF NOT EXISTS live_sessions_replay_idx ON live_sessions(status, duration_seconds);

CREATE TRIGGER IF NOT EXISTS files_one_per_championship
BEFORE INSERT ON files
WHEN EXISTS (SELECT 1 FROM files WHERE championship_id = NEW.championship_id)
BEGIN
    SELECT RAISE(ABORT, 'Cada campeonato pode ter apenas um arquivo.');
END;
