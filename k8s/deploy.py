"""Update an existing Agent Org deployment using the repository's working tree."""

import argparse
import base64
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path, PurePosixPath
from uuid import uuid4

KUBECTL = ("kubectl", "-n", "agent-org")
DEPLOYMENT = "deployment/agent-org"
APP = Path("/app")
MANIFEST = ".agent-org-source.json"
TRANSACTION = ".agent-org-deploy"
SOURCE_PREFIXES = ("src/agent_org/", "schemas/", "org-skills/", "roles/", "runner/adapters/")
SOURCE_FILES = {"pyproject.toml", "uv.lock", "runner/providers.yaml"}
SOURCE_SUFFIXES = {
    ".css", ".html", ".js", ".json", ".md", ".py", ".sql", ".svg", ".txt", ".woff2",
    ".yaml", ".yml",
}


def deployable(name):
    path = PurePosixPath(name)
    return name in SOURCE_FILES or (
        name.startswith(SOURCE_PREFIXES)
        and all(not part.startswith(".") for part in name.split("/"))
        and "\\" not in name
        and path.suffix in SOURCE_SUFFIXES
    )


def source_payload(root):
    def listed(*flags):
        raw = subprocess.check_output(("git", "ls-files", "-z", *flags), cwd=root)
        return {name for name in raw.decode("utf-8").split("\0") if deployable(name)}

    tracked = listed("--cached")
    if new := listed("--others", "--exclude-standard") - tracked:
        raise ValueError("Stage new deployment source files first: " + ", ".join(sorted(new)))
    files = {}
    for name in sorted(tracked):
        path = root / name
        if path.resolve() != path:
            raise ValueError("Deployment source is a symbolic link: " + name)
        if path.is_file():
            data = path.read_bytes()
            if path.suffix != ".woff2":
                data = data.replace(b"\r\n", b"\n")
            files[name] = base64.b64encode(data).decode("ascii")
    if not SOURCE_FILES <= files.keys() or "src/agent_org/cli.py" not in files:
        raise ValueError("The deployment source set is incomplete.")
    return files


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def app_file(name):
    path = APP / name
    if not deployable(name) or path.resolve() != APP.resolve() / name:
        raise ValueError("Unexpected deployment destination: " + name)
    return path


def manifest_path():
    path = APP / MANIFEST
    if path.is_symlink():
        raise ValueError("Unexpected deployment manifest link.")
    return path


def plan(payload):
    contents = {name: base64.b64decode(value, validate=True) for name, value in payload.items()}
    expected = {name: checksum(data) for name, data in contents.items()}
    active_manifest = manifest_path()
    previous = json.loads(active_manifest.read_text(encoding="utf-8")) if active_manifest.is_file() else {}
    changes = {}
    for name in sorted(expected.keys() | previous.keys()):
        path = app_file(name)
        current = checksum(path.read_bytes()) if path.exists() else None
        if current == expected.get(name):
            continue
        if name in previous and current not in (None, previous[name]):
            raise ValueError("Source has changed on the server since the last deployment: " + name)
        changes[name] = current is not None
    return contents, expected, changes


def active_work():
    from agent_org.config import load_config

    config = load_config(APP / "runner/config.yaml")
    with closing(sqlite3.connect(config.board_path.as_uri() + "?mode=ro", uri=True)) as db:
        cards = db.execute("""SELECT count(*) FROM runs JOIN cards
            ON cards.run_id = runs.run_id OR cards.run_id = runs.review_of
            WHERE cards.state IN ('claimed', 'in_review') AND runs.recorded_at IS NULL""").fetchone()[0]
        chats = db.execute("SELECT count(*) FROM chat_messages WHERE status = 'running'").fetchone()[0]
    return {"card_runs": cards, "chat_turns": chats}


def check_health():
    connection = HTTPConnection("127.0.0.1", 8766, timeout=5)
    try:
        connection.request("GET", "/healthz")
        with connection.getresponse() as response:
            if response.status != 200 or json.load(response).get("ok") is not True:
                raise ValueError("The new application did not pass its health check.")
    finally:
        connection.close()


def apply_source(stage, release, payload):
    contents, expected, changes = plan(payload)
    if changes and any(active_work().values()):
        raise ValueError("Work started before the update. Retry when Agent Org is idle.")
    stage.mkdir(mode=0o700)
    (stage / "release").write_text(release, encoding="ascii")
    try:
        if manifest_path().is_file():
            shutil.copy2(manifest_path(), stage / "previous-manifest")
        for name, existed in changes.items():
            if existed:
                backup = stage / "previous" / name
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(app_file(name), backup)
            if name in contents:
                candidate = stage / "next" / name
                candidate.parent.mkdir(parents=True, exist_ok=True)
                candidate.write_bytes(contents[name])
        (stage / "plan.json").write_text(json.dumps({"expected": expected, "changes": changes}))
    except BaseException:
        shutil.rmtree(stage)
        raise
    for name in changes:
        target = app_file(name)
        if name in contents:
            target.parent.mkdir(parents=True, exist_ok=True)
            (stage / "next" / name).replace(target)
        else:
            target.unlink()
    return {"changed": len(changes)}


def pod_operation(action, release):
    stage = APP / TRANSACTION
    if stage.is_symlink():
        raise ValueError("Unexpected deployment transaction link.")
    if action == "status":
        if stage.exists():
            raise ValueError("A previous deployment is pending. Use --recover if it was interrupted.")
        return active_work()
    if action == "check":
        _, _, changes = plan(json.load(sys.stdin))
        return {"files": list(changes)}
    if action == "apply":
        if stage.exists():
            raise ValueError("Another deployment is already in progress.")
        return apply_source(stage, release, json.load(sys.stdin))
    if action == "recover":
        return {"release": (stage / "release").read_text(encoding="ascii") if stage.exists() else None}
    if not stage.exists() or (stage / "release").read_text(encoding="ascii") != release:
        if action == "rollback":
            return {"changed": 0}
        raise ValueError("Deployment transaction no longer matches this release.")
    data = json.loads((stage / "plan.json").read_text(encoding="utf-8"))
    expected, changes = data["expected"], data["changes"]
    if action == "finish":
        check_health()
        for name, digest in expected.items():
            if checksum(app_file(name).read_bytes()) != digest:
                raise ValueError("Deployed file checksum does not match: " + name)
        for name in changes.keys() - expected.keys():
            if app_file(name).exists():
                raise ValueError("A removed source file is still present: " + name)
        candidate = stage / "source-manifest"
        candidate.write_text(json.dumps(expected, sort_keys=True), encoding="utf-8")
        candidate.replace(manifest_path())
    elif action == "rollback":
        for name, existed in changes.items():
            target = app_file(name)
            if existed:
                target.parent.mkdir(parents=True, exist_ok=True)
                candidate = stage / "restore"
                shutil.copy2(stage / "previous" / name, candidate)
                candidate.replace(target)
            else:
                target.unlink(missing_ok=True)
        prior = stage / "previous-manifest"
        if prior.exists():
            prior.replace(manifest_path())
        else:
            manifest_path().unlink(missing_ok=True)
    else:
        raise ValueError("Unknown deployment operation.")
    shutil.rmtree(stage)
    return {"changed": len(changes), "checked": len(expected)}


def pod(action, release="", payload=None):
    runner = (
        "import io,json,sys; bundle=json.load(sys.stdin); "
        "sys.argv=['deploy.py','--pod',*bundle['args']]; "
        "sys.stdin=io.StringIO(json.dumps(bundle['payload'])); "
        "exec(compile(bundle['source'],'deploy.py','exec'))"
    )
    command = (*KUBECTL, "--request-timeout=30s", "exec", "-i", DEPLOYMENT, "-c", "agent-org", "--",
               "/app/.venv/bin/python", "-c", runner)
    request = json.dumps({
        "source": Path(__file__).read_text(encoding="utf-8"),
        "args": [action, release],
        "payload": payload,
    }).encode("utf-8")
    return json.loads(subprocess.check_output(command, input=request))


def rollout(timeout):
    subprocess.run((*KUBECTL, "rollout", "restart", DEPLOYMENT), check=True)
    subprocess.run((*KUBECTL, "rollout", "status", DEPLOYMENT, f"--timeout={timeout}s"), check=True)


def wait_idle(timeout):
    deadline = time.monotonic() + timeout
    for attempt in range(timeout + 1):
        work = pod("status")
        if not any(work.values()):
            return
        if time.monotonic() >= deadline:
            break
        if attempt == 0:
            print("Waiting for running cards and chats to finish.", flush=True)
        time.sleep(3)
    raise ValueError("Agent Org is still working. Deployment has not started.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, default=120, help="seconds to wait for idle and rollout")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="show what would change without deploying")
    mode.add_argument("--recover", action="store_true", help="roll back an interrupted deployment")
    options = parser.parse_args()
    if options.timeout < 1:
        parser.error("--timeout must be positive")
    if options.recover:
        release = pod("recover")["release"]
        if release and pod("rollback", release)["changed"]:
            rollout(options.timeout)
        print("No deployment is pending.")
        return
    root = Path(__file__).resolve().parents[1]
    payload = source_payload(root)
    if options.check:
        files = pod("check", payload=payload)["files"]
        print(f"{len(files)} files would change.")
        for name in files:
            print(name)
        return
    wait_idle(options.timeout)
    release = uuid4().hex
    try:
        result = pod("apply", release, payload)
        changed = result["changed"]
        print(f"Updated {changed} source files.", flush=True)
        if changed:
            rollout(options.timeout)
        checked = pod("finish", release)["checked"]
    except (Exception, KeyboardInterrupt):
        try:
            if pod("rollback", release)["changed"]:
                rollout(options.timeout)
        except (OSError, ValueError, subprocess.SubprocessError):
            print("Rollback could not finish. When the Pod is reachable, run with --recover.", file=sys.stderr)
        raise
    print(f"Agent Org is healthy. Verified {checked} deployed source files.")


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--pod"]:
            print(json.dumps(pod_operation(*sys.argv[2:])))
        else:
            main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1) from None
