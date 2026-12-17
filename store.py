import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import sqlite3
import unicodedata

from tpu_schedule import GROUP as TPU_GROUP

POST_EXPIRY = """CASE
    WHEN grp = ? AND kind = 'homework' AND json_extract(data, '$.code') IS NOT NULL THEN
        CASE json_extract(data, '$.spec')
            WHEN 'next_class' THEN date(created, '+14 days') || ' 23:59'
            ELSE substr(until, 1, 10) || ' 23:59'
        END
    ELSE until
END"""

DEFAULT_DB = pathlib.Path(__file__).parent / "db" / "ishka.sqlite"
ROLES = ("student", "starosta")
KINDS = ("announcement", "homework")
ITERATIONS = 600_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    login TEXT NOT NULL UNIQUE,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'student' CHECK (role IN ('student', 'starosta')),
    name TEXT,
    grp TEXT NOT NULL,
    subgroup INTEGER,
    english_teacher TEXT,
    adaptation INTEGER NOT NULL DEFAULT 0,
    brief_date TEXT,
    tg_chat_id INTEGER,
    tg_since TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    fire_at TEXT,
    subject TEXT,
    class_at TEXT,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_account ON notes (account_id);
CREATE TABLE IF NOT EXISTS group_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
    grp TEXT NOT NULL,
    subgroup INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('announcement', 'homework')),
    data TEXT NOT NULL,
    until TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS group_posts_grp ON group_posts (grp, until);
"""

POST_SENT = """
CREATE TABLE IF NOT EXISTS post_sent (
    post_id INTEGER NOT NULL REFERENCES group_posts(id) ON DELETE CASCADE,
    account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (post_id, account_id)
);
"""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, salt, h = stored.split("$")
        if algo != "pbkdf2_sha256" or int(n) <= 0:
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(n))
    except ValueError:
        return False
    return hmac.compare_digest(got.hex(), h)


_DUMMY = hash_password(secrets.token_hex(8))


def login_key(login) -> str:

    return unicodedata.normalize("NFC", str(login or "")).strip().lower()


def group_key(group) -> str:

    g = unicodedata.normalize("NFC", str(group or "")).strip().upper()
    return g.translate(str.maketrans("ABCEHKMOPTX", "АВСЕНКМОРТХ"))


def _subgroup(subgroup):
    if subgroup is not None and subgroup not in (1, 2, 3):
        raise ValueError("подгруппа должна быть 1, 2 или 3")
    return subgroup


def new_password(n=10) -> str:

    abc = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(abc) for _ in range(n))


GUEST_NOTICE = (
    "⚠️ Ты не вошёл в аккаунт, поэтому Ишка не знает твою группу и преподавателей: расписание покажет "
    "сразу для всех подгрупп и без твоего преподавателя английского, объявлений старосты не будет. "
    "Заметки и напоминания пропадут, когда закроешь чат."
)


def guest():

    st = Store(":memory:", check_same_thread=False)
    acc = st.account(account_id=st.add_account("гость", None, "гость"))
    acc.pop("pw_hash")
    return st, acc | {"guest": True}


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


class Store:
    def __init__(self, path=None, check_same_thread=True):

        path = str(path or os.environ.get("ISHKA_DB") or DEFAULT_DB)
        if path != ":memory:":
            pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=check_same_thread)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self._migrate()
        self._telegram_columns()
        self._normalize()

    def _migrate(self):

        tables = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(accounts)")}
        sql = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'group_posts'"
        ).fetchone()[0]
        if "user_data" not in tables and "brief_date" in cols and "'announcement'" in sql:
            return
        self.db.execute("PRAGMA foreign_keys = OFF")
        try:
            self.db.execute("BEGIN")
            if "brief_date" not in cols:
                self.db.execute("ALTER TABLE accounts ADD COLUMN brief_date TEXT")
            if "'announcement'" not in sql:
                old = self.db.execute("SELECT * FROM group_posts").fetchall()
                self.db.execute("DROP TABLE group_posts")
                table = SCHEMA[
                    SCHEMA.index("CREATE TABLE IF NOT EXISTS group_posts") : SCHEMA.index(
                        "CREATE INDEX IF NOT EXISTS group_posts"
                    )
                ]
                self.db.execute(table)
                self.db.execute(
                    "CREATE INDEX IF NOT EXISTS group_posts_grp ON group_posts (grp, until)"
                )
                for r in old:
                    kind, data = r["kind"], json.loads(r["data"])
                    if kind == "event":
                        kind, data = (
                            "announcement",
                            {
                                "text": data["title"]
                                + (f", {data['place']}" if data.get("place") else ""),
                                "at": data["date"]
                                + (f" {data['time']}" if data.get("time") else ""),
                            },
                        )
                    elif kind == "reminder":
                        kind, data = "announcement", {"text": data["text"], "at": data["fire_at"]}
                    self.db.execute(
                        "INSERT INTO group_posts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            r["id"],
                            r["author_id"],
                            r["grp"],
                            r["subgroup"],
                            kind,
                            json.dumps(data, ensure_ascii=False),
                            r["until"],
                            r["created"],
                        ),
                    )
            if "user_data" in tables:
                for r in self.db.execute(
                    "SELECT account_id, data, updated FROM user_data"
                ).fetchall():
                    data = json.loads(r["data"])
                    for t in data.get("notes") or []:
                        self.db.execute(
                            "INSERT INTO notes (account_id, text, created) VALUES (?, ?, ?)",
                            (r["account_id"], str(t), r["updated"]),
                        )
                    for x in data.get("reminders") or []:
                        self.db.execute(
                            "INSERT INTO notes (account_id, text, fire_at, created) VALUES (?, ?, ?, ?)",
                            (
                                r["account_id"],
                                str(x.get("text") or ""),
                                x.get("fire_at"),
                                r["updated"],
                            ),
                        )
                self.db.execute("DROP TABLE user_data")
            self.db.execute("COMMIT")
        except sqlite3.OperationalError as e:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            if "readonly" not in str(e) and "locked" not in str(e):
                raise

        except Exception:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        finally:
            self.db.execute("PRAGMA foreign_keys = ON")

    def _telegram_columns(self):

        cols = {r[1] for r in self.db.execute("PRAGMA table_info(accounts)")}
        tables = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        indexes = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        }
        self.telegram = {"tg_chat_id", "tg_since"} <= cols
        if self.telegram and "post_sent" in tables and "accounts_tg" in indexes:
            return
        try:
            for c, t in (("tg_chat_id", "INTEGER"), ("tg_since", "TEXT")):
                if c not in cols:
                    self.db.execute(f"ALTER TABLE accounts ADD COLUMN {c} {t}")
            self.db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS accounts_tg ON accounts (tg_chat_id)"
            )
            self.db.execute(POST_SENT)
            self.db.commit()
            self.telegram = True
        except sqlite3.OperationalError as e:
            self.db.rollback()
            if "readonly" not in str(e) and "locked" not in str(e):
                raise

    def _normalize(self):

        for r in self.db.execute("SELECT id, login, grp FROM accounts").fetchall():
            if (r["login"], r["grp"]) != (login_key(r["login"]), group_key(r["grp"])):
                try:
                    self.db.execute(
                        "UPDATE accounts SET login = ?, grp = ? WHERE id = ?",
                        (login_key(r["login"]), group_key(r["grp"]), r["id"]),
                    )
                except sqlite3.IntegrityError:
                    self.db.execute(
                        "UPDATE accounts SET grp = ? WHERE id = ?", (group_key(r["grp"]), r["id"])
                    )
        for r in self.db.execute("SELECT DISTINCT grp FROM group_posts").fetchall():
            if r["grp"] != group_key(r["grp"]):
                self.db.execute(
                    "UPDATE group_posts SET grp = ? WHERE grp = ?", (group_key(r["grp"]), r["grp"])
                )
        self.db.commit()

    def add_account(
        self,
        login,
        password,
        group,
        role="student",
        name=None,
        subgroup=None,
        english_teacher=None,
        adaptation=False,
    ):

        if role not in ROLES:
            raise ValueError(f"роль должна быть одной из {ROLES}")
        if not login_key(login):
            raise ValueError("пустой логин")
        if not group_key(group):
            raise ValueError("не указана группа")
        cur = self.db.execute(
            "INSERT INTO accounts (login, pw_hash, role, name, grp, subgroup, english_teacher, adaptation, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                login_key(login),
                hash_password(password) if password else "!",
                role,
                name,
                group_key(group),
                _subgroup(subgroup),
                english_teacher,
                int(bool(adaptation)),
                _now(),
            ),
        )
        self.db.commit()
        return cur.lastrowid

    def account(self, login=None, account_id=None):
        row = self.db.execute(
            "SELECT * FROM accounts WHERE " + ("id = ?" if account_id is not None else "login = ?"),
            (account_id if account_id is not None else login_key(login),),
        ).fetchone()
        return dict(row) if row else None

    def check_login(self, login, password):

        acc = self.account(login=login)
        ok = verify_password(
            password or "", acc["pw_hash"] if acc and acc["pw_hash"] != "!" else _DUMMY
        )
        if not acc or acc["pw_hash"] == "!" or not ok:
            return None
        acc.pop("pw_hash")
        return acc

    def accounts(self):
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT id, login, role, name, grp, subgroup, english_teacher, adaptation, pw_hash != '!' AS can_login, "
                f"{'tg_chat_id IS NOT NULL' if self.telegram else '0'} AS telegram "
                "FROM accounts ORDER BY grp, role = 'starosta' DESC, login"
            )
        ]

    def update_account(self, login, **fields):
        allowed = {"role", "name", "grp", "subgroup", "english_teacher", "adaptation"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"нельзя менять: {', '.join(sorted(bad))}")
        if "role" in fields and fields["role"] not in ROLES:
            raise ValueError(f"роль должна быть одной из {ROLES}")
        if not fields:
            return False
        if "grp" in fields:
            fields["grp"] = group_key(fields["grp"])
            if not fields["grp"]:
                raise ValueError("не указана группа")
        if "subgroup" in fields:
            _subgroup(fields["subgroup"])
        if "adaptation" in fields:
            fields["adaptation"] = int(bool(fields["adaptation"]))
        cur = self.db.execute(
            f"UPDATE accounts SET {', '.join(f'{k} = ?' for k in fields)} WHERE login = ?",
            (*fields.values(), login_key(login)),
        )
        self.db.commit()
        return cur.rowcount > 0

    def set_password(self, login, password):

        tg = ", tg_chat_id = NULL, tg_since = NULL" if self.telegram else ""
        cur = self.db.execute(
            f"UPDATE accounts SET pw_hash = ?{tg} WHERE login = ?",
            (hash_password(password) if password else "!", login_key(login)),
        )
        self.db.commit()
        return cur.rowcount > 0

    def remove_account(self, login):
        cur = self.db.execute("DELETE FROM accounts WHERE login = ?", (login_key(login),))
        self.db.commit()
        return cur.rowcount > 0

    def profile(self, acc):

        p = {"group": acc["grp"], "role": acc["role"]} | (
            {"guest": True} if acc.get("guest") else {}
        )
        if acc.get("subgroup"):
            p["subgroup"] = acc["subgroup"]
        if acc.get("english_teacher"):
            p["english_teacher"] = acc["english_teacher"]
        if acc.get("adaptation"):
            p["adaptation"] = True
        return p

    def members(self, group, subgroup=None, exclude=None):

        q, args = "SELECT COUNT(*) FROM accounts WHERE grp = ?", [group_key(group)]
        if subgroup:
            q += " AND (subgroup = ? OR subgroup IS NULL)"
            args.append(subgroup)
        if exclude is not None:
            q += " AND id != ?"
            args.append(exclude)
        return self.db.execute(q, args).fetchone()[0]

    def add_post(self, author_id, group, kind, data, until, subgroup=None, created=None):
        if kind not in KINDS:
            raise ValueError(kind)
        cur = self.db.execute(
            "INSERT INTO group_posts (author_id, grp, subgroup, kind, data, until, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                author_id,
                group_key(group),
                _subgroup(subgroup),
                kind,
                json.dumps(data, ensure_ascii=False),
                until,
                created or _now(),
            ),
        )
        self.db.commit()
        return cur.lastrowid

    def purge_posts(self, now):

        n = self.db.execute(
            f"DELETE FROM group_posts WHERE {POST_EXPIRY} < ?", (TPU_GROUP, now)
        ).rowcount
        self.db.commit()
        return n

    def delete_posts(self, group, ids):

        ids = [int(i) for i in ids]
        if not ids:
            return 0
        n = self.db.execute(
            f"DELETE FROM group_posts WHERE grp = ? AND id IN ({', '.join('?' * len(ids))})",
            (group_key(group), *ids),
        ).rowcount
        self.db.commit()
        return n

    def posts(self, group, subgroup=None, after=None, kind=None):

        q, args = "SELECT * FROM group_posts WHERE grp = ?", [group_key(group)]
        if after:
            q += f" AND {POST_EXPIRY} >= ?"
            args.extend((TPU_GROUP, after))
        if subgroup:
            q += " AND (subgroup IS NULL OR subgroup = ?)"
            args.append(subgroup)
        if kind:
            q += " AND kind = ?"
            args.append(kind)
        out = []
        for r in self.db.execute(q + " ORDER BY until, id", args):
            out.append(
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "subgroup": r["subgroup"],
                    "author_id": r["author_id"],
                    "created": r["created"],
                    **json.loads(r["data"]),
                }
            )
        return out

    def add_note(self, account_id, text, fire_at=None, subject=None, class_at=None, created=None):
        cur = self.db.execute(
            "INSERT INTO notes (account_id, text, fire_at, subject, class_at, created) VALUES (?, ?, ?, ?, ?, ?)",
            (account_id, text, fire_at, subject, class_at, created or _now()),
        )
        self.db.commit()
        return cur.lastrowid

    def notes(self, account_id):
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM notes WHERE account_id = ? ORDER BY id", (account_id,)
            )
        ]

    def delete_notes(self, account_id, ids):

        ids = [int(i) for i in ids]
        if not ids:
            return 0
        n = self.db.execute(
            f"DELETE FROM notes WHERE account_id = ? AND id IN ({', '.join('?' * len(ids))})",
            (account_id, *ids),
        ).rowcount
        self.db.commit()
        return n

    def purge_notes(self, now):

        n = self.db.execute(
            """DELETE FROM notes WHERE fire_at < ? AND (
                subject IS NULL OR date(created, '+15 days') < date(?)
                OR account_id NOT IN (SELECT id FROM accounts WHERE grp = ?)
            )""",
            (now, now, TPU_GROUP),
        ).rowcount
        self.db.commit()
        return n

    def link_telegram(self, account_id, chat_id, now):

        self.db.execute(
            "UPDATE accounts SET tg_chat_id = NULL, tg_since = NULL WHERE tg_chat_id = ?",
            (chat_id,),
        )
        self.db.execute(
            "UPDATE accounts SET tg_chat_id = ?, tg_since = ? WHERE id = ?",
            (chat_id, now, account_id),
        )
        self.db.commit()

    def unlink_telegram(self, chat_id):

        row = self.db.execute(
            "SELECT login FROM accounts WHERE tg_chat_id = ?", (chat_id,)
        ).fetchone()
        self.db.execute(
            "UPDATE accounts SET tg_chat_id = NULL, tg_since = NULL WHERE tg_chat_id = ?",
            (chat_id,),
        )
        self.db.commit()
        return row["login"] if row else None

    def telegram_accounts(self):
        rows = self.db.execute(
            "SELECT * FROM accounts WHERE tg_chat_id IS NOT NULL ORDER BY id"
        ).fetchall()
        return [{k: r[k] for k in r.keys() if k != "pw_hash"} for r in rows]

    def sent_posts(self, account_id):
        return {
            r[0]
            for r in self.db.execute(
                "SELECT post_id FROM post_sent WHERE account_id = ?", (account_id,)
            )
        }

    def mark_post_sent(self, post_id, account_id, now):
        self.db.execute(
            "INSERT OR IGNORE INTO post_sent (post_id, account_id, sent_at) VALUES (?, ?, ?)",
            (post_id, account_id, now),
        )
        self.db.commit()

    def set_brief_date(self, account_id, day):
        self.db.execute("UPDATE accounts SET brief_date = ? WHERE id = ?", (day, account_id))
        self.db.commit()
