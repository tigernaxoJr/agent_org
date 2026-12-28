"""Skills and tools that the roles of the org make for themselves.

An item is a skill (text), and also a tool if it has code. Its path says who may use it:
``roles/<role>``, ``projects/<project>`` or ``org`` for everyone. Versions are never changed;
the newest one that is not withdrawn and has its permissions is in use. A tool gets what its
role was already approved for. A person is asked only about anything beyond that.
"""

import ast
import json
import logging
import re
import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from time import time
from typing import Any, cast
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.index import _terms
from agent_org.roles_admin import append_audit
from agent_org.runner import sandbox
from agent_org.runner.prompt import Skill
from agent_org.settings import SettingsStore

LOG = logging.getLogger(__name__)
ORCHESTRATOR = "orchestrator"
STATUSES = ("ok", "needs_ai", "needs_person")
# Up to this many items a role sees all of them; beyond it, the ones that fit the task.
CATALOG_LIMIT = 12
_ID = r"[a-z0-9][a-z0-9-]{0,63}"
_PATH = re.compile(rf"(?:org|(?:roles|projects)/[A-Za-z0-9][A-Za-z0-9_-]{{0,127}})(?:/{_ID}){{0,2}}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS library (
    id TEXT PRIMARY KEY NOT NULL,
    role_id TEXT NOT NULL,
    path TEXT NOT NULL,
    requested_path TEXT,
    paused TEXT
);
CREATE TABLE IF NOT EXISTS library_versions (
    id TEXT NOT NULL REFERENCES library(id),
    version INTEGER NOT NULL,
    spec TEXT NOT NULL,
    who TEXT NOT NULL,
    created_at REAL NOT NULL,
    withdrawn INTEGER NOT NULL DEFAULT 0 CHECK (withdrawn IN (0, 1)),
    PRIMARY KEY (id, version)
);
CREATE TABLE IF NOT EXISTS library_grants (
    id TEXT NOT NULL REFERENCES library(id),
    permission TEXT NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    PRIMARY KEY (id, permission)
);
"""
_TEXT = {"type": "string", "minLength": 1}
_RESULT = {
    "type": "object", "additionalProperties": False, "required": ["status", "summary"],
    "properties": {
        "status": {"enum": list(STATUSES)}, "summary": {**_TEXT, "maxLength": 1000}, "data": {"type": "object"},
    },
}
SPEC: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["id", "title", "description", "text"],
    "properties": {
        "id": {"type": "string", "pattern": f"^{_ID}$", "description": "Reuse the id to publish a new version."},
        "title": {**_TEXT, "maxLength": 40, "description": "Short name in the language of the user."},
        "description": {**_TEXT, "maxLength": 300, "description": "What it is for and when to use it, in one line."},
        "text": {**_TEXT, "maxLength": 20_000, "description": "Markdown: the steps, and when not to use it."},
        "path": {
            "type": "string", "maxLength": 200,
            "description": "Who may use it: roles/<role>, projects/<project> or org, plus optional folders.",
        },
        "role_id": {**_TEXT, "description": "The role that maintains it. Only orchestrator may name another."},
        "tool": {
            "type": "object", "additionalProperties": False, "required": ["code", "cases"],
            "properties": {
                "code": {**_TEXT, "maxLength": 60_000},
                "board": {"type": "boolean"},
                "web": {"type": "array", "maxItems": 5, "uniqueItems": True, "items": {**_TEXT, "maxLength": 500}},
                "input": {"type": "object"},
                "cases": {
                    "type": "array", "minItems": 3, "maxItems": 20,
                    "items": {
                        "type": "object", "additionalProperties": False, "required": ["given", "expect"],
                        "properties": {"given": {"type": "object"}, "expect": _RESULT},
                    },
                },
            },
        },
    },
}
# get_skill returns the guide under this name, so that prompts need not carry it.
GUIDE_NAME = "making-skills"
GUIDE = """Save steps that you repeat, so that nobody has to work them out again.
spec is {"id":"lowercase-name","title":"short name in the language of the user",
"description":"one line: what it is for and when to use it","text":"Markdown: the steps, and
when not to use it","tool":{...}}. Leave out "tool" for a skill that is only text. With it, a
schedule runs the code by itself and uses no AI unless the tool asks for it, and roles that
may use it can call run_tool(id, input) while they work.
tool.code is one Python 3.12 program using only the standard library. It reads one JSON
object from stdin and prints one: {"status":"ok|needs_ai|needs_person","summary":"one line
for a person","data":{}}. ok: nothing more to do. needs_ai: the normal task card is opened with
the data. needs_person: a schedule opens a
card for a person. The code has no files, network or programs.
stdin holds "input" (tool.input with the defaults, replaced by what the caller gives; explain
the fields in "text"), "now" (ISO time), "previous" (its last result in this
schedule, else null), with "board":true
"board":{"cards":[{"id","title","kind","state","role_id","lane_id","labels","history":[
{"from_state","to_state","reason","occurred_at"}]}]}, and with "web":["https://..."]
"web":{"<url>":"<text>"}. Use needs_ai whenever the rules do not clearly apply.
tool.cases are at least 3 tests with "given" (all of stdin) and the exact "expect" output, at
least one of them not ok. Everything is tested before it is accepted.
It is usable at once under roles/<your role>. Give another "path" to share it: the
orchestrator decides on that. If you run a scheduled card, the tool is used for that schedule."""


def tool_names(role_id: str, tools: dict[str, Any]) -> list[str]:
    """The board tools that need no entry in role.yaml, though it may deny them."""
    names = [
        "submit_result", "get_skill", "search_skills", "run_tool", "propose_skill",
        *(["assign_skill"] if role_id == ORCHESTRATOR else []),
    ]
    return [name for name in names if name not in tools["deny"]]


class LibraryError(ValueError):
    """What is wrong with a request, for the role or person who made it."""


def _check(schema: dict[str, Any], value: object, name: str) -> None:
    if error := next(Draft202012Validator(schema).iter_errors(value), None):
        field = error.json_path.removeprefix("$").removeprefix(".")
        raise LibraryError(f"{name}{'.' if field else ''}{field}：{error.message[:300]}")


def result(value: object) -> dict[str, Any]:
    _check(_RESULT, value, "工具的輸出")
    return {"data": {}, **cast(dict[str, Any], value)}


def permissions(spec: dict[str, Any]) -> list[str]:
    tool = spec.get("tool") or {}
    return [*(["board"] if tool.get("board") else []), *(f"web:{url}" for url in tool.get("web", []))]


def _held(permission: str, tools: dict[str, Any]) -> bool:
    access = set(tools["allow"]) - set(tools["deny"])
    return bool(access & ({"list_cards", "get_card"} if permission == "board" else {"web"}))


def _tested(spec: dict[str, Any]) -> None:
    tool = spec["tool"]
    for url in tool.get("web", []):
        try:
            parts = urlsplit(url)
            valid = parts.scheme == "https" and parts.hostname and not parts.username and parts.port in (None, 443)
        except ValueError:
            valid = False
        if not valid or not url.isascii() or any(char.isspace() for char in url):
            raise LibraryError(f"只能讀取 https 網址：{url[:200]}")
    try:
        ast.parse(tool["code"])
    except (SyntaxError, ValueError) as error:
        raise LibraryError(f"程式有語法錯誤：{error}") from error
    if all(case["expect"]["status"] == "ok" for case in tool["cases"]):
        raise LibraryError("至少要有一個案例的結果是 needs_ai 或 needs_person。")
    if not sandbox.supported():
        raise LibraryError("這個環境沒有工具需要的隔離功能，只能儲存技能文字。")
    for index, case in enumerate(tool["cases"], 1):
        expected = result(case["expect"])
        for _ in range(2):  # The same input must give the same answer.
            try:
                actual = result(sandbox.run(tool["code"], case["given"]))
            except ValueError as error:
                raise LibraryError(f"案例 {index} 沒有通過：{error}") from error
            if actual != expected:
                raise LibraryError(
                    f"案例 {index} 的結果不符：{json.dumps(actual, ensure_ascii=False)[:500]}"
                )


class Library:
    def __init__(self, root: Path, config_path: Path | None = None) -> None:
        self.root = root
        self.config_path = config_path or root / "runner" / "config.yaml"
        self.store = SettingsStore.for_config(self.config_path)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self.store._write() as db:
            for statement in _SCHEMA.split(";"):
                db.execute(statement)
            yield db

    def _rows(self) -> list[dict[str, Any]]:
        with self.store._read() as db:
            if db is None or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'library_grants'"
            ).fetchone():
                return []
            db.execute("BEGIN")
            items = [dict(row) for row in db.execute("SELECT * FROM library ORDER BY path, id")]
            versions = [
                {**dict(row), "spec": json.loads(row["spec"])}
                for row in db.execute("SELECT * FROM library_versions ORDER BY version DESC")
            ]
            grants = db.execute("SELECT * FROM library_grants").fetchall()
            db.execute("COMMIT")
        for item in items:
            item["versions"] = [row for row in versions if row["id"] == item["id"]]
            item["grants"] = {row["permission"]: bool(row["allowed"]) for row in grants if row["id"] == item["id"]}
        return items

    def items(self) -> list[dict[str, Any]]:
        """Every item, with the version in use (or None) and the permissions it still lacks."""
        rows = self._rows()
        tools = {}
        for entry in api.roles(self.root, self.config_path) if rows else ():
            try:
                tools[entry["id"]] = api.role_definition(self.root, entry, config_path=self.config_path)[1]["tools"]
            except (OSError, TypeError, ValueError, ValidationError, YAMLError) as error:
                LOG.warning("Could not read what role %s may do: %s", entry["id"], error)
        result = []
        for item in rows:
            held = tools.get(item["role_id"], {"allow": [], "deny": []})
            current = asked = None
            for version in (row for row in item["versions"] if not row["withdrawn"]):
                missing = [
                    name for name in permissions(version["spec"])
                    if not item["grants"].get(name, _held(name, held))
                ]
                if not missing:
                    current = version
                    break
                if asked is None:
                    asked = [name for name in missing if name not in item["grants"]]
            result.append({**item, "current": current, "asked": asked or []})
        return result

    def get(self, id: str) -> dict[str, Any] | None:
        return next((item for item in self.items() if item["id"] == id), None)

    def visible(self, role_id: str, project: str | None) -> list[dict[str, Any]]:
        """What a role may use, optionally while it works in a project."""
        folders = ("org", f"roles/{role_id}", *((f"projects/{project}",) if project else ()))
        return [
            item for item in self.items()
            if item["current"] and not item["paused"] and (
                (role_id == ORCHESTRATOR and project is None)
                or any(f"{item['path']}/".startswith(f"{folder}/") for folder in folders)
            )
        ]

    def skill(self, role_id: str, project: str | None, id: str) -> Skill | None:
        item = next((item for item in self.visible(role_id, project) if item["id"] == id), None)
        if item is None:
            return None
        spec = item["current"]["spec"]
        return Skill(
            path=f"library/{item['path']}/{id}", name=id, description=spec["description"],
            text=spec["text"], version=str(item["current"]["version"]), preload=False,
        )

    def search(self, role_id: str, project: str | None, query: str, limit: int = 8) -> list[dict[str, Any]]:
        return _rank(self.visible(role_id, project), query)[:limit]

    def catalog(
        self, role_id: str, project: str | None, task: str, *, inline: bool = False, can_run: bool = True,
    ) -> str:
        """The part of a prompt that names the items. It varies, so it stays out of the prefix.

        With inline, for a CLI that cannot call get_skill, the closest skills come in full.
        """
        items = self.visible(role_id, project)
        if not items:
            return ""
        shown = items if len(items) <= CATALOG_LIMIT else _rank(items, task)[:8]
        lines = "\n".join(describe(item) for item in shown)
        more = "" if len(shown) == len(items) else (
            f"\n\nThese are the {len(shown)} of {len(items)} that fit this task best. "
            "Use search_skills to find others, if you have it."
        )
        run = " run_tool runs a tool and returns its result." if can_run and not inline and any(
            item["current"]["spec"].get("tool") for item in shown
        ) else ""
        text = (
            "## Skills and tools made in this org\n\nCheck these before working out the steps "
            f"yourself. get_skill returns the instructions.{run}\n\n{lines or '(no close match)'}{more}\n\n"
        )
        if inline:
            for item in _rank(items, task)[:3]:
                spec = item["current"]["spec"]
                text += f"### Skill {item['id']}\n\n{spec['text'][:6000].rstrip()}\n\n"
        return text

    # ---------- changes ----------

    def propose(self, spec: dict[str, Any], *, who: str, runtime_root: Path) -> dict[str, Any]:
        """Test and publish a version. Returns where it is and what a person has to allow."""
        _check(SPEC, spec, "spec")
        spec = dict(spec)
        wanted, role_id = spec.pop("path", None), spec.pop("role_id", None)
        leads = who in (ORCHESTRATOR, "human-cli")
        if wanted is not None:
            wanted = self._valid_path(wanted)

        def place(existing: Mapping[str, Any] | None) -> tuple[str, str, str | None]:
            """Its role, path and requested path, if this role may publish it."""
            owner = existing["role_id"] if existing else who
            if role_id and role_id != owner:
                if not leads:
                    raise LibraryError("只有執行長可以指定負責的職位。")
                owner = role_id
            if existing and not leads and who != owner:
                raise LibraryError(f"「{spec['id']}」由其他職位負責。請換一個 id，或請執行長更新。")
            if not any(role["id"] == owner for role in api.roles(self.root, self.config_path)):
                raise LibraryError(f"找不到職位 {owner}。")
            own = f"roles/{owner}"
            path = existing["path"] if existing else own
            requested = existing["requested_path"] if existing else None
            if wanted is not None:
                if leads or f"{wanted}/".startswith(f"{own}/"):
                    path, requested = wanted, None
                elif wanted != path:
                    requested = wanted
            return owner, path, requested

        place(self.get(spec["id"]))
        if spec.get("tool"):
            _tested(spec)
        body = json.dumps(spec, ensure_ascii=False, sort_keys=True)
        with self._write() as db:
            # The tests take a while, and somebody may have changed the item since.
            owner, path, requested = place(
                db.execute("SELECT * FROM library WHERE id = ?", (spec["id"],)).fetchone()
            )
            db.execute(
                """INSERT INTO library (id, role_id, path, requested_path) VALUES (?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET role_id = excluded.role_id, path = excluded.path,
                   requested_path = excluded.requested_path""",
                (spec["id"], owner, path, requested),
            )
            last = db.execute(
                "SELECT version, spec, withdrawn FROM library_versions WHERE id = ? ORDER BY version DESC LIMIT 1",
                (spec["id"],),
            ).fetchone()
            version = last["version"] if last else 0
            if last is None or last["spec"] != body or last["withdrawn"]:
                version += 1
                db.execute(
                    "INSERT INTO library_versions (id, version, spec, who, created_at) VALUES (?, ?, ?, ?, ?)",
                    (spec["id"], version, body, who, time()),
                )
                # Only a pause after failures ends with a new version. A person's stays.
                db.execute("UPDATE library SET paused = NULL WHERE id = ? AND paused = 'failures'", (spec["id"],))
        append_audit(runtime_root, who, "propose_skill", f"skill:{spec['id']}", version=version)
        item = cast(dict[str, Any], self.get(spec["id"]))
        return {
            "ok": True, "id": spec["id"], "version": version, "path": path, "requested_path": requested,
            "in_use": bool(item["current"] and item["current"]["version"] == version and not item["paused"]),
            "waiting_for_permission": item["asked"],
        }

    def _valid_path(self, path: object) -> str:
        if not isinstance(path, str) or not _PATH.fullmatch(path):
            raise LibraryError("路徑須為 org、roles/<職位> 或 projects/<專案>，後面最多再加兩層資料夾。")
        kind, _, rest = path.partition("/")
        if kind == "roles" and not any(
            role["id"] == rest.split("/")[0] for role in api.roles(self.root, self.config_path)
        ):
            raise LibraryError("路徑裡的職位不存在。")
        return path

    def _change(self, id: str, sql: str, *values: object) -> None:
        with self._write() as db:
            if db.execute("SELECT 1 FROM library WHERE id = ?", (id,)).fetchone() is None:
                raise KeyError("找不到這個技能或工具。")
            db.execute(sql, (*values, id))

    def move(self, id: str, path: object) -> None:
        self._change(id, "UPDATE library SET path = ?, requested_path = NULL WHERE id = ?", self._valid_path(path))

    def decline_move(self, id: str) -> None:
        self._change(id, "UPDATE library SET requested_path = NULL WHERE id = ?")

    def pause(self, id: str, reason: str | None) -> None:
        self._change(id, "UPDATE library SET paused = ? WHERE id = ?", reason)

    def withdraw(self, id: str, version: int) -> None:
        """Return to the version before this one."""
        item = self.get(id)
        if item is None:
            raise KeyError("找不到這個技能或工具。")
        usable = [row["version"] for row in item["versions"] if not row["withdrawn"]]
        if not usable or usable[0] != version or len(usable) < 2:
            raise LibraryError("沒有更早的版本可以還原。")
        with self._write() as db:
            db.execute("UPDATE library_versions SET withdrawn = 1 WHERE id = ? AND version = ?", (id, version))

    def answer(self, id: str, names: Collection[object], allowed: bool) -> None:
        """Record a person's answer about permissions that some version of the item uses."""
        item = self.get(id)
        if item is None:
            raise KeyError("找不到這個技能或工具。")
        known = {name for row in item["versions"] for name in permissions(row["spec"])}
        if not names or not set(names) <= known:
            raise LibraryError("這項權限已經變更，請重新整理後再決定。")
        with self._write() as db:
            db.executemany(
                """INSERT INTO library_grants (id, permission, allowed) VALUES (?, ?, ?)
                   ON CONFLICT (id, permission) DO UPDATE SET allowed = excluded.allowed""",
                [(id, name, int(allowed)) for name in names],
            )


def describe(item: dict[str, Any]) -> str:
    spec = item["current"]["spec"]
    kind = "tool" if spec.get("tool") else "skill"
    return f"- {item['id']} ({kind}, {item['path']}): {' '.join(spec['description'].split())}"


def _rank(items: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """The items that match, best first. The same full-text search as for lessons."""
    query = " ".join(query.split())
    if not query or not items:
        return []
    long, short = _terms(query)
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE VIRTUAL TABLE terms USING fts5(body, tokenize='trigram')")
        texts = []
        for index, item in enumerate(items):
            spec = item["current"]["spec"]
            texts.append(f"{item['id']}\n{spec['title']}\n{spec['description']}\n{item['path']}".casefold())
            db.execute("INSERT INTO terms (rowid, body) VALUES (?, ?)", (index, texts[-1]))
        scores = dict(db.execute(
            "SELECT rowid, bm25(terms) FROM terms WHERE terms MATCH ?",
            (" OR ".join('"' + term.replace('"', '""') + '"' for term in long),),
        ).fetchall()) if long else {}
    partial = {index: sum(term in text for term in short) for index, text in enumerate(texts)}
    order = sorted(range(len(items)), key=lambda index: (scores.get(index, 0), -partial[index]))
    return [items[index] for index in order if index in scores or partial[index]]
