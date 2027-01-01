-- The schema of version 1, frozen: never edit it. A change to the models needs a
-- step in steps.py. Boot brings a version 0 database up to this.

CREATE TABLE finished_sessions (
    thread_key VARCHAR NOT NULL,
    squad_key VARCHAR NOT NULL,
    squad_name VARCHAR NOT NULL,
    leader VARCHAR NOT NULL,
    finished_at FLOAT NOT NULL,
    PRIMARY KEY (thread_key)
);

CREATE TABLE messages (
    id INTEGER NOT NULL,
    thread_key VARCHAR NOT NULL,
    message JSON NOT NULL,
    only_for VARCHAR,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_messages_model_view ON messages (thread_key) WHERE messages.only_for IS NOT 'page';

CREATE INDEX ix_messages_thread_key ON messages (thread_key);

CREATE TABLE monitors (
    id INTEGER NOT NULL,
    description VARCHAR NOT NULL,
    watch_channel VARCHAR NOT NULL,
    wake_channel VARCHAR NOT NULL,
    wake_thread VARCHAR NOT NULL,
    predicate JSON NOT NULL,
    enabled BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE open_cards (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    thread_key VARCHAR NOT NULL,
    call VARCHAR NOT NULL,
    held BOOLEAN NOT NULL,
    answer VARCHAR
);

CREATE TABLE peer_messages (
    id VARCHAR NOT NULL,
    sender VARCHAR NOT NULL,
    recipient VARCHAR NOT NULL,
    text VARCHAR NOT NULL,
    reply_to VARCHAR,
    sender_label VARCHAR NOT NULL,
    created_at FLOAT NOT NULL,
    delivered_at FLOAT,
    squad_key VARCHAR,
    tell_on_stop BOOLEAN,
    wake BOOLEAN,
    PRIMARY KEY (id)
);

CREATE INDEX ix_peer_messages_recipient ON peer_messages (recipient);

CREATE TABLE schedules (
    id INTEGER NOT NULL,
    description VARCHAR NOT NULL,
    spec VARCHAR NOT NULL,
    wake_channel VARCHAR NOT NULL,
    wake_thread VARCHAR NOT NULL,
    prompt VARCHAR NOT NULL,
    command VARCHAR,
    enabled BOOLEAN NOT NULL,
    fresh BOOLEAN,
    made_by VARCHAR,
    kept BOOLEAN,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE sessions (
    thread_key VARCHAR NOT NULL,
    channel VARCHAR NOT NULL,
    stream_policy JSON,
    idle_compact_s INTEGER,
    last_turn_at DATETIME,
    idle_compacted BOOLEAN,
    proxy VARCHAR,
    shielded BOOLEAN,
    made_by VARCHAR,
    owner_typed BOOLEAN,
    error VARCHAR,
    verified BOOLEAN,
    read_to DATETIME,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (thread_key)
);

CREATE TABLE sidebar_places (
    "key" VARCHAR NOT NULL,
    place INTEGER NOT NULL,
    PRIMARY KEY ("key")
);

CREATE TABLE spend (
    id INTEGER NOT NULL,
    thread_key VARCHAR NOT NULL,
    cost FLOAT NOT NULL,
    squad VARCHAR,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE squad_direct_log (
    id INTEGER NOT NULL,
    message_id VARCHAR NOT NULL,
    sender VARCHAR NOT NULL,
    recipients JSON NOT NULL,
    text VARCHAR NOT NULL,
    created_at FLOAT NOT NULL,
    squad_key VARCHAR NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_squad_direct_log_sender ON squad_direct_log (sender);

CREATE INDEX ix_squad_direct_log_squad_key ON squad_direct_log (squad_key);

CREATE TABLE squad_members (
    thread_key VARCHAR NOT NULL,
    squad_id INTEGER NOT NULL,
    made BOOLEAN NOT NULL,
    "temporary" BOOLEAN,
    place INTEGER,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (thread_key)
);

CREATE INDEX ix_squad_members_squad_id ON squad_members (squad_id);

CREATE TABLE squad_posts (
    id INTEGER NOT NULL,
    "key" VARCHAR NOT NULL,
    squad_id INTEGER NOT NULL,
    author VARCHAR,
    label VARCHAR NOT NULL,
    text VARCHAR NOT NULL,
    created_at FLOAT NOT NULL,
    PRIMARY KEY (id),
    UNIQUE ("key")
);

CREATE INDEX ix_squad_posts_squad_id ON squad_posts (squad_id);

CREATE TABLE squad_readers (
    thread_key VARCHAR NOT NULL,
    squad_id INTEGER NOT NULL,
    read INTEGER NOT NULL,
    PRIMARY KEY (thread_key)
);

CREATE INDEX ix_squad_readers_squad_id ON squad_readers (squad_id);

CREATE TABLE squad_tasks (
    squad_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    name VARCHAR NOT NULL,
    description VARCHAR NOT NULL,
    status VARCHAR NOT NULL,
    result VARCHAR NOT NULL,
    depends_on JSON NOT NULL,
    assignees JSON NOT NULL,
    reminded BOOLEAN NOT NULL,
    branches JSON,
    notes JSON,
    PRIMARY KEY (squad_id, number)
);

CREATE TABLE squad_wakes (
    post_id INTEGER NOT NULL,
    thread_key VARCHAR NOT NULL,
    label VARCHAR NOT NULL,
    read_at FLOAT,
    PRIMARY KEY (post_id, thread_key)
);

CREATE INDEX ix_squad_wakes_thread_key ON squad_wakes (thread_key);

CREATE TABLE squad_worktrees (
    squad_key VARCHAR NOT NULL,
    thread_key VARCHAR NOT NULL,
    leader VARCHAR NOT NULL,
    repo VARCHAR NOT NULL,
    path VARCHAR NOT NULL,
    branch VARCHAR NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (squad_key, thread_key)
);

CREATE TABLE squads (
    id INTEGER NOT NULL,
    name VARCHAR NOT NULL,
    leader VARCHAR NOT NULL,
    leader_made BOOLEAN NOT NULL,
    stopped BOOLEAN,
    repo VARCHAR,
    landing VARCHAR,
    limit_usd FLOAT,
    origin VARCHAR,
    members_talk BOOLEAN,
    permission_groups JSON,
    owner_read INTEGER,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (name),
    UNIQUE (leader)
);

CREATE TABLE strangers (
    id INTEGER NOT NULL,
    channel VARCHAR NOT NULL,
    sender VARCHAR NOT NULL,
    thread_key VARCHAR NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);
