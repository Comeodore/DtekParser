-- Times are ms since the epoch.
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at INTEGER NOT NULL,
  source TEXT NOT NULL,
  interval INTEGER,             -- minutes
  ok INTEGER NOT NULL,
  refreshed INTEGER NOT NULL,
  challenged INTEGER,
  http INTEGER,
  iinfo TEXT,
  ms INTEGER,
  fact_update TEXT,
  fact_changed INTEGER NOT NULL,
  groups TEXT,
  outage TEXT,
  notice TEXT,
  updated_ts TEXT,
  mode TEXT,
  home_age INTEGER,             -- seconds
  events INTEGER,
  queued INTEGER,
  error TEXT,
  colo TEXT,
  texts TEXT
);
CREATE INDEX IF NOT EXISTS runs_source_at ON runs (source, at);

CREATE TABLE IF NOT EXISTS home (
  source TEXT PRIMARY KEY,
  at INTEGER,                   -- the last good push: DTEK's news lease runs from it
  alive_at INTEGER,             -- the last push of any kind or power claim: the power's lease runs from it
  body TEXT                     -- JSON; holds the bot token and home's Deye token: never select it whole
);

CREATE TABLE IF NOT EXISTS edge (
  source TEXT PRIMARY KEY,
  since INTEGER,
  read TEXT,
  power TEXT,
  power_from INTEGER,
  page_at INTEGER
);

CREATE TABLE IF NOT EXISTS kv (
  name TEXT PRIMARY KEY,
  value TEXT,                   -- JSON; the deye_token row is a secret
  at INTEGER
);
