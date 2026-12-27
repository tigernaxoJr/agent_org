"""One account directory for a deployment. Work data stays in each user's own board."""

import hmac
import re
import secrets
import sqlite3
from contextlib import closing
from hashlib import scrypt
from pathlib import Path
from typing import Any

CAPABILITIES = ("cortex", "agent_api")
MODES = ("off", "optional", "default")
ENTERPRISE = 1000


def _hash(password: str, salt: bytes) -> bytes:
    return scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 << 20)


def _password(value: object) -> str:
    if not isinstance(value, str) or not 12 <= len(value) <= 256:
        raise ValueError("密碼請使用 12 到 256 個字元。")
    return value


class Accounts:
    def __init__(self, path: Path, admin: str) -> None:
        self.path = path
        self.admin = admin
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
                    salt BLOB NOT NULL, digest BLOB NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1, awake INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS admins (name TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS oidc_identities (
                    id INTEGER PRIMARY KEY, issuer TEXT NOT NULL, subject TEXT NOT NULL,
                    email TEXT NOT NULL, account TEXT UNIQUE, UNIQUE(issuer, subject)
                );
                CREATE TABLE IF NOT EXISTS capabilities (
                    account TEXT NOT NULL, key TEXT NOT NULL, mode TEXT NOT NULL,
                    enabled INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY(account,key)
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    hash TEXT PRIMARY KEY, account TEXT NOT NULL, name TEXT NOT NULL,
                    revision INTEGER NOT NULL, UNIQUE(account, name)
                );
            """)
            # The empty account holds the defaults for future accounts.
            with db:
                db.executemany(
                    "INSERT OR IGNORE INTO capabilities(account,key,mode,enabled) VALUES('',?,'off',0)",
                    [(key,) for key in CAPABILITIES],
                )
                if db.execute(
                    "SELECT 1 FROM accounts WHERE name=?", (admin,)
                ).fetchone():
                    raise ValueError("管理員名稱與使用者重複。")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def identify(self, issuer: str, subject: str, email: str) -> str | None:
        """Pending identities have no account, password, capabilities or worker."""
        with closing(self.connect()) as db, db:
            row = db.execute(
                """INSERT INTO oidc_identities(issuer,subject,email) VALUES(?,?,?)
                   ON CONFLICT(issuer,subject) DO UPDATE SET email=excluded.email RETURNING account""",
                (issuer, subject, email),
            ).fetchone()
            name: str | None = row["account"]
            if (
                name
                and not db.execute(
                    "SELECT 1 FROM accounts WHERE name=? AND active", (name,)
                ).fetchone()
            ):
                raise PermissionError
            return name

    def verify(self, name: str, password: str) -> bool:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT salt,digest,active FROM accounts WHERE name=?", (name,)
            ).fetchone()
        digest = _hash(password, row["salt"] if row else bytes(16))
        return bool(
            row
            and row["active"]
            and row["digest"]
            and hmac.compare_digest(digest, row["digest"])
        )

    @staticmethod
    def _capabilities(db: sqlite3.Connection, name: str) -> dict[str, Any]:
        return {
            r["key"]: dict(r)
            for r in db.execute(
                "SELECT key,mode,enabled,revision FROM capabilities WHERE account=?",
                (name,),
            )
        }

    def lookup(self, name: str) -> dict[str, Any]:
        if name == self.admin:
            return {
                "uid": ENTERPRISE,
                "name": name,
                "active": True,
                "capabilities": {
                    key: {"mode": "default", "enabled": True, "revision": 1}
                    for key in CAPABILITIES
                },
            }
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT id+20000 AS uid,name,active,length(digest)=0 AS oidc, name IN (SELECT name FROM admins) AS is_admin FROM accounts WHERE name=?",
                (name,),
            ).fetchone()
            if not row:
                raise ValueError("找不到帳號。")
            return {**row, "capabilities": self._capabilities(db, name)}

    def listing(self, *, approvals_only: bool = False) -> dict[str, Any]:
        with closing(self.connect()) as db:
            pending = [
                dict(r)
                for r in db.execute(
                    "SELECT id,issuer,subject,email FROM oidc_identities WHERE account IS NULL ORDER BY id"
                )
            ]
            if approvals_only:
                return {"pending": pending}
            return {
                "defaults": self._capabilities(db, ""),
                "pending": pending,
                "accounts": [
                    {**r, "capabilities": self._capabilities(db, r["name"])}
                    for r in db.execute(
                        "SELECT name,active,issuer,subject,email,name IN (SELECT name FROM admins) AS is_admin FROM accounts LEFT JOIN oidc_identities ON account=name ORDER BY name"
                    )
                ],
            }

    def manage(self, data: dict[str, Any]) -> None:
        action, name, mode = data.get("action"), data.get("name"), data.get("mode")
        key = data.get("key")
        if action in ("default", "policy") and (
            mode not in MODES or key not in CAPABILITIES
        ):
            raise ValueError("請選擇有效的能力設定。")
        with closing(self.connect()) as db, db:
            if action == "default":
                db.execute(
                    "UPDATE capabilities SET mode=?,enabled=?='default' WHERE account='' AND key=?",
                    (mode, mode, key),
                )
                return
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_.@-]{0,63}", name)
                or name == self.admin.lower()
            ):
                raise ValueError(
                    "請使用小寫英文或數字開頭的帳號，最多 64 個字元，不能與管理員同名。"
                )
            if action in ("create", "approve"):
                if action == "approve":
                    pending = data.get("id")
                    if (
                        type(pending) is not int
                        or not db.execute(
                            "UPDATE oidc_identities SET account=? WHERE id=? AND account IS NULL AND NOT EXISTS (SELECT 1 FROM accounts WHERE name=?)",
                            (name, pending, name),
                        ).rowcount
                    ):
                        raise ValueError(
                            "請確認申請仍在待核准清單，並使用新的帳號名稱。"
                        )
                    salt = digest = b""
                else:
                    salt = secrets.token_bytes(16)
                    digest = _hash(_password(data.get("password")), salt)
                try:
                    db.execute(
                        """INSERT INTO accounts (name,salt,digest) VALUES(?,?,?)""",
                        (name, salt, digest),
                    )
                    db.execute(
                        """INSERT INTO capabilities(account,key,mode,enabled)
                       SELECT ?,key,mode,enabled FROM capabilities WHERE account=''""",
                        (name,),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("帳號已存在。") from None
                return
            if action == "admin" and type(data.get("enabled")) is bool:
                db.execute(
                    "INSERT OR IGNORE INTO admins(name) VALUES(?)"
                    if data["enabled"]
                    else "DELETE FROM admins WHERE name=?",
                    (name,),
                )
            elif action == "policy":
                db.execute(
                    """UPDATE capabilities SET mode=?, enabled=?='default', revision=revision+1
                              WHERE account=? AND key=? AND mode!=?""",
                    (mode, mode, name, key, mode),
                )
            elif action == "active" and type(data.get("active")) is bool:
                changed = db.execute(
                    """UPDATE accounts SET active=?
                              WHERE name=? AND active!=?""",
                    (data["active"], name, data["active"]),
                )
                if changed.rowcount:
                    db.execute(
                        "UPDATE capabilities SET revision=revision+1 WHERE account=?",
                        (name,),
                    )
            else:
                raise ValueError("無效的帳號操作。")
            if not db.execute(
                "SELECT 1 FROM accounts WHERE name=?", (name,)
            ).fetchone():
                raise ValueError("找不到帳號。")

    def choose(self, name: str, key: object, enabled: object) -> None:
        if type(enabled) is not bool or key not in CAPABILITIES:
            raise ValueError("請指定是否啟用。")
        with closing(self.connect()) as db, db:
            if not db.execute(
                """UPDATE capabilities SET revision=revision+(enabled!=?),enabled=?
                                 WHERE account=? AND key=? AND mode!='off' AND account IN (SELECT name FROM accounts WHERE active)""",
                (enabled, enabled, name, key),
            ).rowcount:
                raise PermissionError("此帳號未開放這項能力。")

    def change_password(self, name: str, data: dict[str, Any]) -> None:
        old = data.get("old")
        if not isinstance(old, str) or not self.verify(name, old):
            raise ValueError("目前密碼不正確。")
        salt = secrets.token_bytes(16)
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE accounts SET salt=?,digest=? WHERE name=?",
                (salt, _hash(_password(data.get("password")), salt), name),
            )
