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
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, ts);
CREATE TABLE IF NOT EXISTS topics (
    chat_id   INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    name      TEXT NOT NULL,
    PRIMARY KEY (chat_id, thread_id)
);
"""


class Storage:
    def __init__(self, path: str = "messages.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def save_message(self, chat_id, message_id, thread_id, ts, sender, text, photo_file_id=None):
        # General в forum-группах приходит как thread_id=1 или без него
        if thread_id == 1:
            thread_id = None
        self.db.execute(
            """INSERT INTO messages (chat_id, message_id, thread_id, ts, sender, text, photo_file_id)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id, message_id) DO UPDATE SET
                   thread_id = excluded.thread_id,
                   ts = excluded.ts,
                   sender = excluded.sender,
                   text = excluded.text,
                   photo_file_id = excluded.photo_file_id""",
            (chat_id, message_id, thread_id, ts, sender, text, photo_file_id),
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

    def messages_between(self, chat_id, start_ts, end_ts):
        rows = self.db.execute(
            """SELECT message_id, thread_id, ts, sender, text, photo_file_id FROM messages
               WHERE chat_id = ? AND ts >= ? AND ts < ?
               ORDER BY (thread_id IS NOT NULL), thread_id, ts""",
            (chat_id, start_ts, end_ts),
        ).fetchall()
        return [dict(r) for r in rows]

    def cleanup(self, before_ts):
        self.db.execute("DELETE FROM messages WHERE ts < ?", (before_ts,))
        self.db.commit()

    def close(self):
        self.db.close()