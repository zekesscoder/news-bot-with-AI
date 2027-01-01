import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id  INTEGER,
    ts         INTEGER NOT NULL,
    sender     TEXT NOT NULL,
    text       TEXT NOT NULL,
    photo_file_id TEXT,
    importance INTEGER NOT NULL DEFAULT 0,
    reply_to_id INTEGER,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, ts);
CREATE TABLE IF NOT EXISTS topics (
    chat_id   INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    name      TEXT NOT NULL,
    PRIMARY KEY (chat_id, thread_id)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS user_notes (
    username TEXT PRIMARY KEY,
    note     TEXT NOT NULL
);
"""


class Storage:
    def __init__(self, path: str = "messages.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        cols = [r["name"] for r in self.db.execute("PRAGMA table_info(messages)")]
        if "importance" not in cols:
            self.db.execute("ALTER TABLE messages ADD COLUMN importance INTEGER NOT NULL DEFAULT 0")
        if "reply_to_id" not in cols:
            self.db.execute("ALTER TABLE messages ADD COLUMN reply_to_id INTEGER")

    def save_message(self, chat_id, message_id, thread_id, ts, sender, text, photo_file_id=None, importance=0, reply_to_id=None):
        # General в forum-группах приходит как thread_id=1 или без него
        if thread_id == 1:
            thread_id = None
        self.db.execute(
            """INSERT INTO messages (chat_id, message_id, thread_id, ts, sender, text, photo_file_id, importance, reply_to_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id, message_id) DO UPDATE SET
                   thread_id = excluded.thread_id,
                   ts = excluded.ts,
                   sender = excluded.sender,
                   text = excluded.text,
                   photo_file_id = excluded.photo_file_id,
                   importance = excluded.importance,
                   reply_to_id = excluded.reply_to_id""",
            (chat_id, message_id, thread_id, ts, sender, text, photo_file_id, importance, reply_to_id),
        )
        self.db.commit()

    def set_importance(self, chat_id, levels: dict):
        self.db.executemany(
            "UPDATE messages SET importance = ? WHERE chat_id = ? AND message_id = ?",
            [(int(v), chat_id, int(k)) for k, v in levels.items()],
        )
        self.db.commit()

    def set_user_note(self, username, note):
        self.db.execute(
            "INSERT INTO user_notes (username, note) VALUES (?, ?) ON CONFLICT(username) DO UPDATE SET note = excluded.note",
            (username, note),
        )
        self.db.commit()

    def get_user_note(self, username):
        row = self.db.execute("SELECT note FROM user_notes WHERE username = ?", (username,)).fetchone()
        return row["note"] if row else None

    def get_meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key, value):
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
        self.db.commit()

    def set_topic_name(self, chat_id, thread_id, name):
        self.db.execute(
            """INSERT INTO topics (chat_id, thread_id, name) VALUES (?, ?, ?)
               ON CONFLICT(chat_id, thread_id) DO UPDATE SET name = excluded.name""",
            (chat_id, thread_id, name),
        )
        self.db.commit()

    def topic_name(self, chat_id, thread_id):
        row = self.db.execute(
            "SELECT name FROM topics WHERE chat_id = ? AND thread_id = ?",
            (chat_id, thread_id),
        ).fetchone()
        return row["name"] if row else None

    def topics(self, chat_id):
        rows = self.db.execute(
            "SELECT thread_id, name FROM topics WHERE chat_id = ?",
            (chat_id,),
        ).fetchall()
        return [(r["thread_id"], r["name"]) for r in rows]

    def messages_between(self, chat_id, start_ts, end_ts):
        rows = self.db.execute(
            """SELECT message_id, thread_id, ts, sender, text, photo_file_id, reply_to_id FROM messages
               WHERE chat_id = ? AND ts >= ? AND ts < ?
               ORDER BY (thread_id IS NOT NULL), thread_id, ts""",
            (chat_id, start_ts, end_ts),
        ).fetchall()
        return [dict(r) for r in rows]

    def subscribe(self, user_id):
        self.db.execute("INSERT OR IGNORE INTO subscriptions (user_id) VALUES (?)", (user_id,))
        self.db.commit()

    def unsubscribe(self, user_id):
        self.db.execute("DELETE FROM subscriptions WHERE user_id = ?", (user_id,))
        self.db.commit()

    def is_subscribed(self, user_id):
        row = self.db.execute("SELECT 1 FROM subscriptions WHERE user_id = ?", (user_id,)).fetchone()
        return row is not None

    def subscriber_ids(self):
        rows = self.db.execute("SELECT user_id FROM subscriptions ORDER BY user_id").fetchall()
        return [r["user_id"] for r in rows]

    def cleanup(self, before_ts):
        self.db.execute("DELETE FROM messages WHERE ts < ?", (before_ts,))
        self.db.commit()

    def close(self):
        self.db.close()