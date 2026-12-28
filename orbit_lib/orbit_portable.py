"""Portable Orbit directory metadata. No runtime state or CLI files are copied."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import errno
import importlib.util
import sys
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Any


def sibling(name):
    module = sys.modules.get(name) or sys.modules.get(f"orbit_lib.{name}")
    if module is not None:
        sys.modules.setdefault(name, module)
        return module
    here = Path(__file__).resolve().parent
    for path in (here / f"{name}.py", here.parent / f"{name}.py"):
        if path.is_file():
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            alias = f"orbit_lib.{name}" if path.parent.name == "orbit_lib" else None
            if alias:
                sys.modules.setdefault(alias, module)
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                if alias and sys.modules.get(alias) is module:
                    sys.modules.pop(alias, None)
                raise
            return module
    raise FileNotFoundError(f"Orbit module not found: {name}")


store = sibling("orbit_db")
batch = sibling("orbit_batch")
SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 8 * 1024 * 1024
EXCLUDED_PREF_KEYS = ("agy_path", "terminal_path", "browser_path", "chrome_path")

# Only these columns may cross the file boundary, even if a local table grows.
_FIELDS = {
    "accounts": ("id", "label", "email", "kind", "tier", "plan_end", "plan_renew", "event",
                 "product", "source", "session_end", "last_seen", "quota_at", "quota_source",
                 "quota_json", "chrome_profile", "manual_reset", "program", "in_terminal", "notes"),
    "projects": ("id", "name", "root_path", "default_harness", "notes", "created_at", "archived"),
    "groups": ("id", "project_id", "name", "coordinator_session_id", "use_worktrees",
               "status", "created_at"),
    "sessions": ("id", "project_id", "group_id", "role", "harness", "mode", "external_id",
                 "account_id", "title", "cwd", "worktree_path", "state", "created_at", "updated_at"),
    "events": ("id", "group_id", "session_id", "kind", "summary", "created_at"),
    "conversations": ("account_id", "conversation_id", "title", "project_dir", "updated_at"),
}
_TABLES = {"groups": "chat_groups", "events": "group_events"}
_ACCOUNT_INTS = ("session_end", "last_seen", "quota_at", "manual_reset", "in_terminal")
_PRIVATE_PREF = re.compile(
    r"token|oauth|secret|password|passwd|private.?key|api.?key|authorization|cookie|mnemonic|seed"
    r"|credential|pairing|transcript|^approved$", re.I,
)


def _prefixes(remaps):
    if not isinstance(remaps, Sequence) or isinstance(remaps, (str, bytes, bytearray)):
        raise ValueError("Expected a sequence of path remaps.")
    pairs = []
    for pair in remaps:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or not all(isinstance(p, str) and p and "\x00" not in p for p in pair)):
            raise ValueError("Expected two non-empty paths per remap.")
        pairs.append(tuple(p.rstrip("/") or "/" for p in pair))
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _remap(path, prefixes):
    if not isinstance(path, str) or "\x00" in path:
        raise ValueError("Expected a path without NUL bytes.")
    if path:
        path = path.rstrip("/") or "/"
    for old, new in prefixes:
        if path == old:
            return new
        if path.startswith(old.rstrip("/") + "/"):
            return new.rstrip("/") + "/" + path[len(old):].lstrip("/")
    return path


def remap_path(path: str, remaps: Sequence[tuple[str, str]]) -> str:
    """Apply one longest component-boundary match, without resolving local paths."""
    return _remap(path, _prefixes(remaps))


@contextmanager
def _savepoint(db):
    # The caller may already own a transaction. Never commit it via 'with db'.
    db.execute("SAVEPOINT orbit_portable")
    try:
        yield
        db.execute("RELEASE orbit_portable")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO orbit_portable")
            db.execute("RELEASE orbit_portable")
        raise


def _account_fields(db):
    # The standard accounts table has no notes column.
    available = {row[1] for row in db.execute("PRAGMA table_info(accounts)")}
    return tuple(field for field in _FIELDS["accounts"] if field in available)


def _preferences(db, include_host_paths):
    prefs = {}
    # Check names before fetching values. 'approved' remembers local login consent.
    for (name,) in db.execute("SELECT name FROM preferences ORDER BY name"):
        if not name or _PRIVATE_PREF.search(name) or (not include_host_paths and name in EXCLUDED_PREF_KEYS):
            continue
        prefs[name] = db.execute("SELECT value FROM preferences WHERE name=?", (name,)).fetchone()[0]
    return prefs


def export_bundle(
    db, *, include_events: bool = True, include_sessions: bool = True,
    include_conversations: bool = False, include_host_paths: bool = False,
) -> dict[str, Any]:
    """Take one consistent snapshot, including archived projects and all board events."""
    enabled = {"sessions": include_sessions, "events": include_events,
               "conversations": include_conversations}
    for flag in (*enabled.values(), include_host_paths):
        store._validate_bool(flag, "export option")
    bundle = {"schema": SCHEMA_VERSION, "exported_at": int(time.time()), "orbit_version": "0.16.1"}
    with _savepoint(db):
        bundle["preferences"] = _preferences(db, include_host_paths)
        for section, fields in _FIELDS.items():
            bundle[section] = []
            if not enabled.get(section, True):
                continue
            if section == "accounts":
                fields = _account_fields(db)
            columns = ", ".join(fields)
            order = "id"
            if section == "conversations":
                columns = "account, conversation_id, title, project_dir, updated_at"
                order = "account, conversation_id"
            table = _TABLES.get(section, section)
            for values in db.execute(f"SELECT {columns} FROM {table} ORDER BY {order}"):
                row = dict(zip(fields, values))
                if not include_sessions:
                    if section == "groups":
                        row["coordinator_session_id"] = None
                    elif section == "events":
                        row["session_id"] = None
                bundle[section].append(row)
    return validate_bundle(bundle)


def _encode(bundle):
    try:
        data = json.dumps(bundle, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("Bundle must contain valid UTF-8 JSON.") from None
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError("Bundle exceeds the size limit.")
    return data


def _check_links(bundle):
    """Resolve references exclusively within the bundle, before touching local IDs."""
    by_id = {}
    for section in ("accounts", "projects", "groups", "sessions", "events"):
        rows = by_id[section] = {}
        for row in bundle[section]:
            key = store._validate_int_id(row.get("id"), "id")
            if key in rows:
                raise ValueError(f"Duplicate ID in {section}.")
            rows[key] = row

    def ref(section, key):
        if store._validate_int_id(key, "reference") not in by_id[section]:
            raise ValueError(f"Missing reference to {section}.")
        return by_id[section][key]

    for group in bundle["groups"]:
        project = ref("projects", group.get("project_id"))
        if group.get("coordinator_session_id") is not None:
            if ref("sessions", group["coordinator_session_id"]).get("project_id") != project["id"]:
                raise ValueError("Coordinator belongs to another project.")
    for session in bundle["sessions"]:
        project = ref("projects", session.get("project_id"))
        if session.get("group_id") is not None:
            if ref("groups", session["group_id"])["project_id"] != project["id"]:
                raise ValueError("Session group belongs to another project.")
        if session.get("account_id") is not None:
            ref("accounts", session["account_id"])
    for event in bundle["events"]:
        group = ref("groups", event.get("group_id"))
        if event.get("session_id") is not None:
            if ref("sessions", event["session_id"])["project_id"] != group["project_id"]:
                raise ValueError("Event session belongs to another project.")
    for header in bundle["conversations"]:
        ref("accounts", header.get("account_id"))


def _text(value, limit, field, **options):
    # Masking a short value can expand otherwise valid text beyond the DB limit.
    text = store._clean_text(value, limit, field, **options)
    return batch.redact_summary(text)[:limit].rstrip()


def _clean_row(section, source):
    if not isinstance(source, dict):
        raise ValueError(f"Expected an object in {section}.")
    row = {key: source[key] for key in _FIELDS[section] if key in source}
    if any(type(v) is int and not -(2**63) <= v < 2**63 for v in row.values()):
        raise ValueError(f"Integer out of range in {section}.")
    for key in ("created_at", "updated_at"):
        if key in _FIELDS[section] and (type(row.get(key)) is not int or row[key] < 0):
            raise ValueError(f"Invalid {key}.")
    if section == "accounts":
        row["email"] = store._clean_text(row.get("email"), 254, "email")
        for key, value in row.items():
            if value is None or key == "id":
                continue
            if key in _ACCOUNT_INTS:
                if type(value) is not int:
                    raise ValueError("Invalid numeric account field.")
            elif not isinstance(value, str) or "\x00" in value:
                raise ValueError("Invalid account text field.")
            else:
                row[key] = batch.redact_summary(value)
    if section in ("projects", "groups"):
        row["name"] = _text(row.get("name"), store.MAX_NAME_LEN, "name")
        flag = "archived" if section == "projects" else "use_worktrees"
        if type(row.get(flag, False)) not in (int, bool) or row.get(flag, False) not in (0, 1):
            raise ValueError(f"Invalid {flag}.")
        row[flag] = bool(row.get(flag))
    if section == "projects":
        store._validate_choice(row.get("default_harness"), store.HARNESSES, "default_harness")
        row["root_path"] = store._validate_abs_path(row.get("root_path"), "root_path")
        row["notes"] = _text(row.get("notes", ""), store.MAX_NOTES_LEN, "notes",
                             allow_empty=True, multiline=True)
    elif section == "groups":
        store._validate_choice(row.get("status"), store.GROUP_STATUSES, "status")
    elif section == "sessions":
        store._validate_choice(row.get("role"), store.SESSION_ROLES, "role")
        store._validate_choice(row.get("harness"), store.HARNESSES, "harness")
        store._validate_choice(row.get("mode"), store.SESSION_MODES, "mode")
        row["external_id"] = store._validate_external_id(row.get("external_id"))
        row["cwd"] = store._validate_abs_path(row.get("cwd"), "cwd")
        if row.get("worktree_path") is not None:
            row["worktree_path"] = store._validate_abs_path(row["worktree_path"], "worktree_path")
        row["title"] = _text(row.get("title", ""), store.MAX_TITLE_LEN, "title", allow_empty=True)
        row["state"] = "exited"
    elif section == "events":
        row["summary"] = _text(row.get("summary"), store.MAX_SUMMARY_LEN, "summary", multiline=True)
        store._validate_choice(row.get("kind"), store.EVENT_KINDS, "kind")
    elif section == "conversations":
        if not store._validate_external_id(row.get("conversation_id")):
            raise ValueError("Invalid conversation ID.")
        row["title"] = _text(row.get("title"), store.MAX_TITLE_LEN, "title", allow_empty=True)
        if row.get("project_dir") is not None:
            store._validate_abs_path(row["project_dir"], "project_dir")
    return row


def validate_bundle(bundle: Any) -> dict[str, Any]:
    """Return a detached, redacted schema-1 bundle without unknown local columns."""
    if (not isinstance(bundle, Mapping) or type(bundle.get("schema")) is not int
            or bundle["schema"] != SCHEMA_VERSION):
        raise ValueError("Unsupported bundle schema.")
    _encode(dict(bundle))
    if "exported_at" in bundle and (type(bundle["exported_at"]) is not int or bundle["exported_at"] < 0):
        raise ValueError("Invalid export timestamp.")
    if "orbit_version" in bundle and not isinstance(bundle["orbit_version"], str):
        raise ValueError("Invalid Orbit version.")
    result = {key: bundle[key] for key in ("schema", "exported_at", "orbit_version") if key in bundle}
    if not isinstance(bundle.get("preferences"), dict):
        raise ValueError("Expected a preferences object.")
    prefs = result["preferences"] = {}
    for name, value in bundle["preferences"].items():
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError("Invalid preference name.")
        if _PRIVATE_PREF.search(name):
            continue
        if value is not None and (not isinstance(value, str) or "\x00" in value):
            raise ValueError("Invalid preference value.")
        prefs[name] = batch.redact_summary(value) if value else value
    for section in _FIELDS:
        if not isinstance(bundle.get(section), list):
            raise ValueError(f"Expected a list for {section}.")
        result[section] = [_clean_row(section, row) for row in bundle[section]]
    _check_links(result)
    _encode(result)  # Defaults and redaction can increase the encoded size.
    return result


def _restore_accounts(db, rows, counts, merge, dry_run):
    fields = _account_fields(db)
    existing = {}
    kinds = {}
    for row in rows:
        kinds.setdefault(row["email"].casefold(), set()).add(row.get("kind"))
    if merge and rows:
        for values in db.execute(f"SELECT {', '.join(fields)} FROM accounts ORDER BY id"):
            account = dict(zip(fields, values))
            if account["email"]:
                existing.setdefault(account["email"].casefold(), []).append(account)

    ids = {None: None}
    for row in rows:
        email = row["email"].casefold()
        matches = existing.get(email, [])
        if len(matches) > 1 or len(kinds[email]) > 1:
            # Preserve distinct identities if either directory has multiple kinds.
            matches = [match for match in matches if match.get("kind") == row.get("kind")]
            if len(matches) > 1:
                raise ValueError("Ambiguous account email in destination.")
        values = {key: row[key] for key in fields if key != "id" and key in row}
        if not matches:
            local_id = -row["id"]
            if not dry_run:
                columns = ", ".join(values)
                params = ", ".join("?" for _ in values)
                local_id = db.execute(f"INSERT INTO accounts({columns}) VALUES({params})",
                                      tuple(values.values())).lastrowid
            if merge:
                existing.setdefault(email, []).append(dict(values, id=local_id))
            counts["added"] += 1
        else:
            match = matches[0]
            local_id = match["id"]
            changes = {k: v for k, v in values.items() if k != "email" and match.get(k) != v}
            if changes:
                if not dry_run:
                    sets = ", ".join(f"{key}=?" for key in changes)
                    db.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*changes.values(), local_id))
                match.update(changes)
                counts["updated"] += 1
            else:
                counts["skipped"] += 1
        ids[row["id"]] = local_id
    return ids


def _restore(db, bundle, merge, dry_run):
    counts = {
        "accounts": {"added": 0, "updated": 0, "skipped": 0},
        "preferences": {"set": len(bundle["preferences"])},
        "projects": {"added": 0, "matched": 0},
        "groups": {"added": 0, "matched": 0},
        "sessions": {"added": 0, "skipped": 0},
        "events": {"added": 0, "skipped": 0},
        "conversations": {"added": 0, "skipped": 0},
    }

    if not merge:
        # Replace must restore every row, including when previewing uniqueness constraints.
        identities = [(r["email"].casefold(), r["kind"]) for r in bundle["accounts"]
                      if r.get("kind") is not None]
        if len(set(identities)) != len(identities):
            raise ValueError("Duplicate accounts cannot be restored in replace mode.")
        headers = {(r["account_id"], r["conversation_id"]) for r in bundle["conversations"]}
        if len(headers) != len(bundle["conversations"]):
            raise ValueError("Duplicate conversations cannot be restored in replace mode.")
    if not dry_run:
        if not merge:
            for table in ("group_events", "sessions", "chat_groups", "projects", "conversations",
                          "accounts", "preferences"):
                db.execute(f"DELETE FROM {table}")
        db.executemany("INSERT INTO preferences(name, value) VALUES(?, ?) "
                       "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                       bundle["preferences"].items())

    accounts = _restore_accounts(db, bundle["accounts"], counts["accounts"], merge, dry_run)

    def index(section, sql):
        # Keep the first local match and include additions in subsequent lookups.
        keys = {}
        if merge and bundle[section]:
            for local_id, *key in db.execute(sql):
                keys.setdefault(tuple(key), local_id)
        return keys

    def insert(section, keys, key, sql, values):
        counts[section]["added"] += 1
        # Negative IDs model new rows only in memory. SQLite assigns real IDs on apply.
        local_id = -counts[section]["added"] if dry_run else db.execute(sql, values).lastrowid
        if merge:
            keys[key] = local_id
        return local_id

    projects = {}
    keys = index("projects", "SELECT id, name, root_path FROM projects ORDER BY id")
    for row in bundle["projects"]:
        key = row["name"], row["root_path"]
        metadata = row["default_harness"], row["notes"], row["archived"]
        if key in keys:
            pid = keys[key]
            counts["projects"]["matched"] += 1
            if not dry_run:
                db.execute("UPDATE projects SET default_harness=?, notes=?, archived=? WHERE id=?",
                           (*metadata, pid))
        else:
            pid = insert("projects", keys, key,
                         "INSERT INTO projects(name,root_path,default_harness,notes,archived,created_at)"
                         " VALUES(?,?,?,?,?,?)", (*key, *metadata, row["created_at"]))
        projects[row["id"]] = pid

    groups = {None: None}
    keys = index("groups", "SELECT id, project_id, name FROM chat_groups ORDER BY id")
    for row in bundle["groups"]:
        key = projects[row["project_id"]], row["name"]
        metadata = row["use_worktrees"], row["status"]
        if key in keys:
            gid = keys[key]
            counts["groups"]["matched"] += 1
            if not dry_run:
                db.execute("UPDATE chat_groups SET use_worktrees=?, status=? WHERE id=?",
                           (*metadata, gid))
        else:
            gid = insert("groups", keys, key,
                         "INSERT INTO chat_groups(project_id,name,use_worktrees,status,created_at)"
                         " VALUES(?,?,?,?,?)", (*key, *metadata, row["created_at"]))
        groups[row["id"]] = gid

    sessions = {None: None}
    keys = index("sessions", "SELECT id, project_id, group_id, role, harness, title, created_at "
                 "FROM sessions ORDER BY id")
    for row in bundle["sessions"]:
        key = (projects[row["project_id"]], groups[row.get("group_id")], row["role"],
               row["harness"], row["title"], row["created_at"])
        if key in keys:
            sid = keys[key]
            counts["sessions"]["skipped"] += 1
        else:
            sid = insert("sessions", keys, key,
                         "INSERT INTO sessions(project_id,group_id,role,harness,title,created_at,"
                         "mode,external_id,account_id,cwd,worktree_path,updated_at,state)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'exited')",
                         (*key, row["mode"], row["external_id"], accounts[row.get("account_id")],
                          row["cwd"], row.get("worktree_path"), row["updated_at"]))
        sessions[row["id"]] = sid

    # Resolve the group/session cycle only after both ID maps are complete.
    if not dry_run:
        for row in bundle["groups"]:
            if row.get("coordinator_session_id") is not None:
                db.execute("UPDATE chat_groups SET coordinator_session_id=? WHERE id=?",
                           (sessions[row["coordinator_session_id"]], groups[row["id"]]))

    # A small import need not retain the entire local board history in memory.
    keys = {}
    if merge:
        wanted = {(groups[r["group_id"]], r["created_at"], r["kind"], r["summary"])
                  for r in bundle["events"]}
        for gid in {key[0] for key in wanted}:
            for eid, ts, kind, summary in db.execute(
                "SELECT id, created_at, kind, summary FROM group_events WHERE group_id=?", (gid,),
            ):
                if (gid, ts, kind, summary) in wanted:
                    keys[gid, ts, kind, summary] = eid
    for row in bundle["events"]:
        key = groups[row["group_id"]], row["created_at"], row["kind"], row["summary"]
        if key in keys:
            counts["events"]["skipped"] += 1
        else:
            insert("events", keys, key,
                   "INSERT INTO group_events(group_id,created_at,kind,summary,session_id)"
                   " VALUES(?,?,?,?,?)", (*key, sessions[row.get("session_id")]))

    keys = index("conversations", "SELECT rowid, account, conversation_id FROM conversations")
    for row in bundle["conversations"]:
        key = accounts[row["account_id"]], row["conversation_id"]
        if key in keys:
            counts["conversations"]["skipped"] += 1
        else:
            insert("conversations", keys, key,
                   "INSERT INTO conversations(account,conversation_id,title,project_dir,updated_at)"
                   " VALUES(?,?,?,?,?)", (*key, row["title"], row.get("project_dir"), row["updated_at"]))
    return counts


def import_bundle(
    db, bundle: Mapping[str, Any], *, mode: str = "merge",
    remaps: Sequence[tuple[str, str]] = (), dry_run: bool = True,
) -> dict[str, Any]:
    """Preview or apply the same import plan, preserving any caller transaction."""
    store._validate_choice(mode, ("merge", "replace"), "mode")
    store._validate_bool(dry_run, "dry_run")
    data = validate_bundle(bundle)
    prefixes = _prefixes(remaps)
    warnings = []
    for section, fields in (("projects", ("root_path",)), ("sessions", ("cwd", "worktree_path"))):
        for row in data[section]:
            for field in fields:
                if row.get(field) is not None:
                    row[field] = store._validate_abs_path(_remap(row[field], prefixes), field)
            if section == "projects" and not os.path.isdir(row["root_path"]):
                warnings.append("Project directory does not exist locally: " +
                                batch.redact_summary(row["root_path"]))
    with _savepoint(db):
        counts = _restore(db, data, mode == "merge", dry_run)
    return {"ok": True, "dry_run": dry_run, "mode": mode, "counts": counts, "warnings": warnings}


def write_bundle_file(path: str | Path, bundle: Mapping[str, Any]) -> Path:
    """Publish a complete private file by renaming a sibling temporary file."""
    target = Path(path)
    data = _encode(validate_bundle(bundle))
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("Expected a regular bundle target without symlinks.")
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".orbit-export-")
    try:
        with os.fdopen(fd, "wb") as output:
            os.fchmod(fd, 0o600)
            output.write(data)
            output.flush()
            os.fsync(fd)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return target


def read_bundle_file(path: str | Path) -> dict[str, Any]:
    """Read a bounded regular file without following links or waiting on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError("Bundle files cannot be symlinks.") from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BUNDLE_BYTES:
            raise ValueError("Expected a regular bundle file within the size limit.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(MAX_BUNDLE_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BUNDLE_BYTES:
        raise ValueError("Bundle exceeds the size limit.")
    try:
        bundle = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("Invalid bundle JSON.") from None
    return validate_bundle(bundle)
