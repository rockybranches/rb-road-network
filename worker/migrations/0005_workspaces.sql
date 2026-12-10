-- Workspaces: every analysis and batch belongs to exactly one.
--
-- A workspace is one user's private set of analyses and batches. The Worker
-- creates one the first time a browser or the command-line client needs it
-- and hands back a random key (see src/rbnet/workspace.py). Only the
-- SHA-256 of the key is stored here, so reading this table does not give
-- access to anyone's workspace.
--
-- The workspace 'sample' holds the sample data. Every new workspace starts
-- with a copy of its rows; a copy remembers the row it came from in
-- `sample_id`. Nobody reaches 'sample' with an ordinary key: it has no
-- key_hash, and is opened only with the SAMPLE_WORKSPACE_KEY secret.
--
--   last_seen_at  last request from the workspace, to the day
--   changed_at    first time the workspace ran, deleted or built anything;
--                 NULL while it holds nothing but its untouched sample copy

CREATE TABLE workspaces (
  id           TEXT PRIMARY KEY,
  key_hash     TEXT UNIQUE,
  created_at   TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  changed_at   TEXT
);

INSERT INTO workspaces (id, key_hash, created_at, last_seen_at)
VALUES ('sample', NULL, strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'),
        strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));

-- The columns have no default on purpose: a row written without a
-- workspace belongs to nobody and is shown to nobody.
ALTER TABLE batches ADD COLUMN workspace_id TEXT;
ALTER TABLE batches ADD COLUMN sample_id TEXT;
ALTER TABLE analyses ADD COLUMN workspace_id TEXT;
ALTER TABLE analyses ADD COLUMN sample_id TEXT;

-- Everything stored before workspaces existed was shared by every visitor.
-- It becomes the sample data: still shown to everyone, as a private copy,
-- and no longer changed or deleted by them.
UPDATE batches SET workspace_id = 'sample';
UPDATE analyses SET workspace_id = 'sample';

CREATE INDEX analyses_by_workspace ON analyses (workspace_id, created_at);
CREATE INDEX analyses_by_sample ON analyses (workspace_id, sample_id);
CREATE INDEX batches_by_workspace ON batches (workspace_id, created_at);
