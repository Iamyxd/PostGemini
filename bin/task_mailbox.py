"""File-backed task inbox for OAuth-authenticated MCP clients."""

import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


MAX_FILE_BYTES = 5 * 1024 * 1024
TASK_ID = re.compile(r"[0-9]{8}T[0-9]{12}Z-[0-9a-f]{16}")
STATUSES = ("pending", "claimed", "done", "cancelled")
HANDOFF = "HANDOFF.md"


def _tool(name, description, required, optional=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {field: {"type": "string"} for field in (*required, *optional)},
            "required": list(required),
            "additionalProperties": False,
        },
    }


TASK_TOOLS = {
    tool["name"]: tool for tool in (
        _tool("publish_task", "Publish a task with a single-line title and Markdown content. "
              "Returns its ID and pending status.", ("title", "content"), ("from",)),
        _tool("list_tasks", "List pending and claimed tasks by default. Filter by "
              "pending, claimed, done, or cancelled with status.", (), ("status",)),
        _tool("claim_task", "Claim a pending task using your display name in by. "
              "Returns the task instructions. Use this OAuth client to submit results.",
              ("task_id", "by")),
        _tool("ask_question", "Append a question or clarification to a task. "
              "Use by for your display name. The task status stays the same.",
              ("task_id", "question", "by")),
        _tool("submit_result", "Deliver a UTF-8 text file (max 5 MB) for a task "
              "claimed by this OAuth client. Use a new basename per file. "
              "HANDOFF.md is generated from optional notes. The first file marks the task done.",
              ("task_id", "filename", "content"), ("note",)),
        _tool("get_result", "Read task instructions, status, questions, delivered files "
              "and the complete audit history.", ("task_id",)),
    )
}


class TaskMailboxError(ValueError):
    """A safe error message suitable for an MCP tool response."""


def _timestamp(now=None):
    return (now or datetime.now(timezone.utc)).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _label(value, field):
    value = value.strip()
    if not value or any(char in value for char in "\r\n\0"):
        raise TaskMailboxError(f"{field} must be a non-empty single line.")
    return value


def _filename(name):
    if (name in ("", ".", "..") or any(char in name for char in "/\\:")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or len(name.encode("utf-8")) > 255):
        raise TaskMailboxError("filename must be a single safe filename without a directory or absolute path.")
    return name


def _bounded(content, label):
    if len(content.encode("utf-8")) > MAX_FILE_BYTES:
        raise TaskMailboxError(f"{label} exceeds the 5 MB limit (5,242,880 UTF-8 bytes).")
    return content


def _event(action, client, when=None):
    return {
        "time": when or _timestamp(),
        "action": action,
        "operator": f"OAuth client {client[:12]}",
        "client": client[:12],
    }


def _summary(meta):
    return {key: meta[key] for key in ("id", "title", "status", "published_at", "claimed_by")}


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, text, temp_dir):
    """Durably replace a file using a temporary file on the same filesystem."""
    with tempfile.NamedTemporaryFile(dir=temp_dir, prefix=".write-", delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(text.encode("utf-8"))
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(temp_path, path)
            _sync_directory(path.parent)
        finally:
            temp_path.unlink(missing_ok=True)


def _json_line(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")) + "\n"


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        return source.read().decode("utf-8")


def _read_optional(path):
    try:
        return _read(path)
    except FileNotFoundError:
        return ""


def _recover(task):
    pending = task / ".pending.json"
    try:
        transaction = json.loads(_read(pending))
    except FileNotFoundError:
        return
    for relative, content in transaction["writes"].items():
        if relative in ("meta.json", "questions.md"):
            target = task / relative
        elif relative.startswith("result/"):
            target = task / "result" / _filename(relative[len("result/"):])
        else:
            raise OSError("Unrecognized transaction target")
        _write(target, content, task)

    # Replay can finish a short append after a crash. It never rewrites a byte
    # in history.log or appends the same event twice.
    line = transaction["line"].encode("ascii")
    offset = transaction["history_offset"]
    fd = os.open(task / "history.log", os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, "r+b") as history:
        if history.seek(0, os.SEEK_END) < offset:
            raise OSError("Task audit history was shortened")
        history.seek(offset)
        prefix = history.read(len(line) + 1)
        if not line.startswith(prefix):
            raise OSError("Task audit history conflicts with pending event")
        history.write(line[len(prefix):])
        history.flush()
        os.fsync(history.fileno())
    pending.unlink()
    _sync_directory(task)


def _commit(task, event, writes=None):
    """Stage the complete change before touching the task's visible files."""
    transaction = {
        "writes": writes or {},
        "line": _json_line(event),
        "history_offset": (task / "history.log").stat().st_size,
    }
    _write(task / ".pending.json", json.dumps(transaction, ensure_ascii=False), task)
    _recover(task)


class TaskMailbox:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir():
            raise OSError("Task storage root must be a directory")

    @contextmanager
    def _lock_task(self, task_id):
        if not TASK_ID.fullmatch(task_id):
            raise TaskMailboxError("Invalid task_id.")
        task = self.root / task_id
        try:
            fd = os.open(task, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except (FileNotFoundError, NotADirectoryError):
            raise TaskMailboxError("Task does not exist.") from None
        try:
            # A directory's inode remains stable when meta.json is replaced.
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = task / "result"
            if result.is_symlink() or not result.is_dir():
                raise OSError("Task result directory is invalid")
            _recover(task)
            yield task
        finally:
            os.close(fd)

    def call(self, name, arguments, client_id):
        schema = TASK_TOOLS[name]["inputSchema"]
        if arguments.keys() - schema["properties"].keys():
            raise TaskMailboxError("Unexpected argument.")
        for required in schema["required"]:
            if required not in arguments:
                raise TaskMailboxError(f"{required} is required.")
        for field, value in arguments.items():
            if not isinstance(value, str):
                raise TaskMailboxError(f"{field} must be a string.")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise TaskMailboxError(f"{field} must be valid UTF-8 text.") from None

        client = hashlib.sha256(client_id.encode("utf-8")).hexdigest()
        if name == "publish_task":
            return self._publish_task(arguments, client)
        if name == "list_tasks":
            return self._list_tasks(arguments.get("status"), client)

        with self._lock_task(arguments["task_id"]) as task:
            meta = json.loads(_read(task / "meta.json"))
            event = _event(name, client)
            event["status"] = meta["status"]
            handler = getattr(self, "_" + name)
            try:
                return handler(task, meta, arguments, client, event)
            except TaskMailboxError:
                _commit(task, {**event, "outcome": "rejected"})
                raise

    def _publish_task(self, args, client):
        now = datetime.now(timezone.utc)
        timestamp = _timestamp(now)
        event = _event("publish_task", client, timestamp)
        title = _label(args["title"], "title")
        publisher = _label(args.get("from", event["operator"]), "from")
        task_md = _bounded(
            f"# {title}\n\nPublished by: {publisher}\nPublished at: {timestamp}\n\n{args['content']}\n",
            "task.md",
        )
        event.update(operator=publisher, status="pending")

        # Publish a complete directory in one rename. Hidden staging
        # directories are never considered tasks by list_tasks.
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".publish-") as directory:
            task = Path(directory)
            (task / "result").mkdir(mode=0o700)
            _write(task / "task.md", task_md, task)
            _write(task / "history.log", _json_line(event), task)
            while True:
                task_id = now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + secrets.token_hex(8)
                meta = {
                    "id": task_id,
                    "title": title,
                    "from": publisher,
                    "status": "pending",
                    "claimed_by": None,
                    "claimed_at": None,
                    "claimed_client": None,
                    "published_at": timestamp,
                    "updated_at": timestamp,
                    "done_at": None,
                    "cancelled_at": None,
                }
                _write(task / "meta.json", _json_line(meta), task)
                try:
                    os.rename(task, self.root / task_id)
                except OSError as error:
                    if error.errno in (errno.EEXIST, errno.ENOTEMPTY):
                        continue
                    raise
                break
            _sync_directory(self.root)
        return {"task_id": task_id, "status": "pending"}

    def _list_tasks(self, status, client):
        if status is not None and status not in STATUSES:
            raise TaskMailboxError("status must be pending, claimed, done, or cancelled.")
        statuses = (status,) if status is not None else ("pending", "claimed")
        tasks = []
        for path in sorted(self.root.iterdir(), reverse=True):
            if not TASK_ID.fullmatch(path.name):
                continue
            with self._lock_task(path.name) as task:
                meta = json.loads(_read(task / "meta.json"))
                if meta["status"] in statuses:
                    event = _event("list_tasks", client)
                    _commit(task, {**event, "status": meta["status"]})
                    tasks.append(_summary(meta))
        return {"tasks": tasks}

    def _claim_task(self, task, meta, args, client, event):
        event["operator"] = by = _label(args["by"], "by")
        if meta["status"] == "claimed":
            raise TaskMailboxError(f"Task is already claimed by {meta['claimed_by']}.")
        if meta["status"] != "pending":
            raise TaskMailboxError(f"Cannot claim a task in status {meta['status']}.")
        task_md = _read(task / "task.md")
        meta.update(status="claimed", claimed_by=by, claimed_client=client,
                    claimed_at=event["time"], updated_at=event["time"])
        event.update(previous_status=event["status"], status=meta["status"])
        _commit(task, event, {"meta.json": _json_line(meta)})
        return {"task_id": task.name, "status": meta["status"], "claimed_by": by, "task": task_md}

    def _ask_question(self, task, meta, args, client, event):
        event["operator"] = by = _label(args["by"], "by")
        if not args["question"].strip():
            raise TaskMailboxError("question must not be empty.")
        entry = f"## {event['time']} — {by}\n\n{args['question']}\n\n"
        questions = _bounded(_read_optional(task / "questions.md") + entry, "questions.md")
        meta["updated_at"] = event["time"]
        _commit(task, event, {"questions.md": questions, "meta.json": _json_line(meta)})
        return {"task_id": task.name, "status": meta["status"], "recorded": True}

    def _submit_result(self, task, meta, args, client, event):
        if meta["status"] not in ("claimed", "done"):
            raise TaskMailboxError(f"Cannot submit a result for a task in status {meta['status']}.")
        if meta["claimed_client"] != client:
            raise TaskMailboxError(f"Only the claimant ({meta['claimed_by']}) can submit results for this task.")
        event["operator"] = meta["claimed_by"]
        filename = _filename(args["filename"])
        if filename == HANDOFF:
            raise TaskMailboxError("HANDOFF.md is generated from note. Choose a different filename.")
        result_file = task / "result" / filename
        if os.path.lexists(result_file):
            raise TaskMailboxError("A result with this filename already exists. Choose a different filename.")
        writes = {f"result/{filename}": _bounded(args["content"], "Result file")}
        event["filename"] = filename
        if note := args.get("note"):
            handoff = _read_optional(task / "result" / HANDOFF)
            handoff += f"## {event['time']} — {event['operator']}\n\n{note}\n\n"
            writes[f"result/{HANDOFF}"] = _bounded(handoff, HANDOFF)
            event["note"] = note
        if meta["status"] == "claimed":
            event["previous_status"] = meta["status"]
            meta.update(status="done", done_at=event["time"])
        meta["updated_at"] = event["time"]
        event["status"] = meta["status"]
        writes["meta.json"] = _json_line(meta)
        _commit(task, event, writes)
        return {"task_id": task.name, "status": meta["status"], "filename": filename}

    def _get_result(self, task, meta, args, client, event):
        files = [{"filename": path.name, "content": _read(path)}
                 for path in sorted((task / "result").iterdir())
                 if not path.is_symlink() and path.is_file()]
        task_md = _read(task / "task.md")
        questions = _read_optional(task / "questions.md")
        _commit(task, event)
        return {
            "task_id": task.name,
            "status": meta["status"],
            "claimed_by": meta["claimed_by"],
            "task": task_md,
            "questions": questions or None,
            "files": files,
            "history": _read(task / "history.log"),
        }
