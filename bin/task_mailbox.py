"""File-backed task inbox for OAuth-authenticated MCP clients."""

import asyncio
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
OWNER = "owner"
NUMBERS = {"offset": (0, 100000000), "limit": (1, 262144), "after": (0, 2**53-1),
           "timeout": (0, 30), "version": (1, 1000000), "attachment_count": (0, 100),
           "percent": (0, 100)}


def _property(field):
    if field in NUMBERS:
        minimum, maximum = NUMBERS[field]
        return {"type": "integer", "minimum": minimum, "maximum": maximum}
    return {"type": "boolean" if field == "final" else "string"}



def _tool(name, description, required, optional=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {field: _property(field) for field in (*required, *optional)},
            "required": list(required),
            "additionalProperties": False,
        },
    }


TASK_TOOLS = {
    tool["name"]: tool for tool in (
        _tool("publish_task", "Publish a task with a single-line title and Markdown content. "
              "For multiple input files set attachment_count before uploading them. "
              "Claiming is blocked until all have arrived.", ("title", "content"), ("from", "attachment_count")),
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
              "Use final=false for intermediate files, final=true on the last one (default true). "
              "HANDOFF.md is generated from optional notes.",
              ("task_id", "filename", "content"), ("note", "final")),
        _tool("upload_attachment", "Publisher uploads one UTF-8 input file before claim. Max 5 MiB.",
              ("task_id", "filename", "content")),
        _tool("list_attachments", "List task inputs and check readiness.", ("task_id",)),
        _tool("read_attachment", "Read an input file. Offset and limit count Unicode characters.",
              ("task_id", "filename"), ("offset", "limit")),
        _tool("update_progress", "Claimant records progress with optional percent (0–100).",
              ("task_id", "progress"), ("percent",)),
        _tool("answer_question", "Publisher answers an open question by its question_id.",
              ("task_id", "question_id", "answer")),
        _tool("release_task", "Claimant or publisher releases a task back to the queue.",
              ("task_id",), ("reason",)),
        _tool("cancel_task", "Publisher cancels a pending or claimed task.", ("task_id",), ("reason",)),
        _tool("request_revision", "Publisher requests a new delivery on a done task. Prior files are archived.",
              ("task_id", "feedback")),
        _tool("get_task_status", "Read status, progress, unanswered IDs and event cursor without file contents.",
              ("task_id",)),
        _tool("list_result_files", "List available versions and files, optionally for an earlier version.",
              ("task_id",), ("version",)),
        _tool("read_result_file", "Read a result in Unicode characters. Pass version and etag to pin subsequent chunks.",
              ("task_id", "filename"), ("offset", "limit", "version", "etag")),
        _tool("wait_for_task", "Wait 0–30 seconds for changes. Resume with after=cursor from the last response.",
              ("task_id",), ("after", "timeout")) ,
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
    data = {key: meta[key] for key in ("id", "title", "status", "published_at", "claimed_by", "updated_at", "from")}
    count = meta.get("attachments", 0)
    required = meta.get("attachment_count", 0)
    return dict(data, task_id=meta["id"], phase=meta.get("phase") or meta["status"],
                progress=meta.get("progress", ""), percent=meta.get("percent"),
                open_questions=meta.get("open_questions", []), version=meta.get("version", 1),
                attachments=count, attachment_count=required, ready=count >= required,
                cursor=meta.get("cursor", 0), claimed_at=meta.get("claimed_at"), done_at=meta.get("done_at"))


def _files(directory):
    if not directory.exists():
        return []
    if directory.is_symlink() or not directory.is_dir():
        raise OSError("Invalid task directory")
    return [{"filename": p.name, "bytes": p.stat().st_size}
            for p in sorted(directory.iterdir()) if not p.is_symlink() and p.is_file()]


def _directory(task, meta, version):
    current = meta.get("version", 1)
    if not 1 <= version <= current:
        raise TaskMailboxError("Unknown delivery version.")
    return task / ("result" if version == current else f"version-{version}")


def _file(directory, filename):
    path = directory / _filename(filename)
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        raise TaskMailboxError("File not found.")
    return _read(path)


def _short(value):
    if not value.strip() or len(value) > 2000:
        raise TaskMailboxError("Enter 1–2000 characters.")
    return value.strip()


def _publisher(meta, client):
    if client != OWNER and meta.get("publisher_client") != client:
        raise TaskMailboxError("Requires the publisher or owner. For older tasks use the owner dashboard.")


def _claimant(meta, client):
    if meta["status"] != "claimed" or (client != OWNER and meta["claimed_client"] != client):
        raise TaskMailboxError("An active claim by the same OAuth client is required.")


def _change(task, meta, event, writes=None, archive=None):
    meta["updated_at"] = event["time"]
    meta["cursor"] = meta.get("cursor", 0) + 1
    event.update(status=meta["status"], cursor=meta["cursor"], phase=meta.get("phase"))
    _commit(task, event, {**(writes or {}), "meta.json": _json_line(meta)}, archive)
    return _summary(meta)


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
    # Rename the old directory once. Recovery also handles a crash between
    # rename and mkdir without touching an already archived delivery.
    if transaction.get("archive"):
        destination = task / f"version-{int(transaction['archive'])}"
        if not destination.exists():
            os.rename(task / "result", destination)
        (task / "result").mkdir(mode=0o700, exist_ok=True)
        _sync_directory(task)
    for relative, content in transaction["writes"].items():
        if relative in ("meta.json", "questions.md"):
            target = task / relative
        elif relative.startswith("attachments/"):
            directory = task / "attachments"
            directory.mkdir(mode=0o700, exist_ok=True)
            if directory.is_symlink():
                raise OSError("Invalid attachment directory")
            target = directory / _filename(relative[len("attachments/"):])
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


def _commit(task, event, writes=None, archive=None):
    """Stage the complete change before touching the task's visible files."""
    transaction = {
        "writes": writes or {},
        "archive": archive,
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
            if result.is_symlink() or (task / "attachments").is_symlink():
                raise OSError("Invalid task directory")
            _recover(task)
            if not result.is_dir():
                raise OSError("Task result directory is invalid")
            yield task
        finally:
            os.close(fd)

    def _validate(self, name, arguments):
        schema = TASK_TOOLS[name]["inputSchema"]
        if arguments.keys() - schema["properties"].keys():
            raise TaskMailboxError("Unexpected argument.")
        for required in schema["required"]:
            if required not in arguments:
                raise TaskMailboxError(f"{required} is required.")
        for field, value in arguments.items():
            if field in NUMBERS:
                low, high = NUMBERS[field]
                if type(value) is not int or not low <= value <= high:
                    raise TaskMailboxError(f"{field} must be an integer between {low} and {high}.")
                continue
            if field == "final" and type(value) is bool:
                continue
            if field == "final" or not isinstance(value, str):
                raise TaskMailboxError(f"Invalid type for {field}.")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise TaskMailboxError(f"{field} must be valid UTF-8 text.") from None

    def call(self, name, arguments, client_id, *, owner=False):
        self._validate(name, arguments)
        client = OWNER if owner else hashlib.sha256(client_id.encode("utf-8")).hexdigest()
        if name == "publish_task":
            return self._publish_task(arguments, client)
        if name == "list_tasks":
            return self._list_tasks(arguments.get("status"), client)

        with self._lock_task(arguments["task_id"]) as task:
            meta = json.loads(_read(task / "meta.json"))
            event = _event(name, client)
            event["status"] = meta["status"]
            if owner:
                event["operator"] = "Owner"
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
        if len(title) > 300 or len(publisher) > 120:
            raise TaskMailboxError("Title or publisher too long.")
        event["cursor"] = 1
        with tempfile.TemporaryDirectory(dir=self.root, prefix=".publish-") as directory:
            task = Path(directory)
            (task / "result").mkdir(mode=0o700)
            (task / "attachments").mkdir(mode=0o700)
            _write(task / "task.md", task_md, task)
            _write(task / "history.log", _json_line(event), task)
            while True:
                task_id = now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + secrets.token_hex(8)
                meta = {
                    "id": task_id,
                    "publisher_client": client,
                    "attachment_count": args.get("attachment_count", 0),
                    "cursor": 1,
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
        return _summary(meta)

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
        if not _summary(meta)["ready"]:
            raise TaskMailboxError("Publisher is still uploading attachments.")
        if len(by) > 120:
            raise TaskMailboxError("Claimant name is too long.")
        task_md = _read(task / "task.md")
        meta.update(status="claimed", claimed_by=by, claimed_client=client,
                    claimed_at=event["time"], updated_at=event["time"])
        event.update(previous_status=event["status"], status=meta["status"])
        meta["phase"] = "waiting_input" if meta.get("open_questions") else "working"
        return dict(_change(task, meta, event), task=task_md, inputs=_files(task / "attachments"),
                    feedback=meta.get("feedback", ""))

    def _ask_question(self, task, meta, args, client, event):
        event["operator"] = by = _label(args["by"], "by")
        if not args["question"].strip():
            raise TaskMailboxError("question must not be empty.")
        if meta["status"] == "cancelled":
            raise TaskMailboxError("Task cancelled.")
        question_id = secrets.token_hex(6)
        event["question_id"] = question_id
        meta.setdefault("open_questions", []).append(question_id)
        if meta["status"] == "claimed":
            meta["phase"] = "waiting_input"
        entry = f"## {event['time']} — {by} [{question_id}]\n\n{args['question']}\n\n"
        questions = _bounded(_read_optional(task / "questions.md") + entry, "questions.md")
        return dict(_change(task, meta, event, {"questions.md": questions}),
                    question_id=question_id, recorded=True)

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
        if meta["status"] == "claimed" and args.get("final", True):
            event["previous_status"] = "claimed"
            meta.update(status="done", phase="done", done_at=event["time"], percent=100)
        return dict(_change(task, meta, event, writes), filename=filename)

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
            "version": meta.get("version", 1),
            "feedback": meta.get("feedback", ""),
            "questions": questions or None,
            "files": files,
            "history": _read(task / "history.log"),
        }

    def _upload_attachment(self, task, meta, args, client, event):
        _publisher(meta, client)
        if meta["status"] != "pending":
            raise TaskMailboxError("Inputs can only be uploaded before claiming.")
        filename = _filename(args["filename"])
        if os.path.lexists(task / "attachments" / filename):
            raise TaskMailboxError("Attachment already exists.")
        count = meta.get("attachments", 0)
        if count >= (meta.get("attachment_count") or 100):
            raise TaskMailboxError("Attachment limit reached.")
        meta["attachments"] = count + 1
        event["filename"] = filename
        return _change(task, meta, event, {"attachments/" + filename: _bounded(args["content"], "Attachment")})

    def _list_attachments(self, task, meta, args, client, event):
        _commit(task, event)
        return dict(_summary(meta), files=_files(task / "attachments"))

    def _list_result_files(self, task, meta, args, client, event):
        version = args.get("version", meta.get("version", 1))
        files = _files(_directory(task, meta, version))
        _commit(task, event)
        return {"files": files, "version": version, "latest_version": meta.get("version", 1)}

    def _read_result_file(self, task, meta, args, client, event):
        version = args.get("version", meta.get("version", 1))
        directory = task / "attachments" if event["action"] == "read_attachment" else _directory(task, meta, version)
        content = _file(directory, args["filename"])
        etag = hashlib.sha256(content.encode()).hexdigest()
        if args.get("etag", etag) != etag:
            raise TaskMailboxError("File changed. Refresh the file list.")
        offset = args.get("offset", 0)
        if offset > len(content):
            raise TaskMailboxError("Offset exceeds the file length.")
        end = min(len(content), offset + args.get("limit", 32768))
        event["filename"] = args["filename"]
        _commit(task, event)
        return {"filename": args["filename"], "content": content[offset:end], "etag": etag,
                "version": version, "characters": len(content), "offset": offset,
                "next_offset": end if end < len(content) else None}

    _read_attachment = _read_result_file

    def _get_task_status(self, task, meta, args, client, event):
        _commit(task, event)
        return _summary(meta)

    def _update_progress(self, task, meta, args, client, event):
        _claimant(meta, client)
        meta["progress"] = _short(args["progress"])
        if "percent" in args:
            meta["percent"] = args["percent"]
        if not meta.get("open_questions"):
            meta["phase"] = "working"
        return _change(task, meta, event)

    def _answer_question(self, task, meta, args, client, event):
        _publisher(meta, client)
        qid = args["question_id"]
        if meta["status"] == "cancelled" or qid not in meta.get("open_questions", []):
            raise TaskMailboxError("Question is not open.")
        event["question_id"] = qid
        if not args["answer"].strip():
            raise TaskMailboxError("Answer required.")
        entry = f"## {event['time']} — Reply [{qid}]\n\n{args['answer']}\n\n"
        text = _bounded(_read_optional(task / "questions.md") + entry, "questions.md")
        meta["open_questions"].remove(qid)
        if not meta["open_questions"] and meta["status"] == "claimed":
            meta["phase"] = "working"
        return _change(task, meta, event, {"questions.md": text})

    def _release_task(self, task, meta, args, client, event):
        if meta.get("publisher_client") != client:
            _claimant(meta, client)
        if meta["status"] != "claimed":
            raise TaskMailboxError("Only claimed tasks may be released.")
        if args.get("reason"):
            event["reason"] = _short(args["reason"])
        meta.update(status="pending", phase="pending", claimed_at=None, claimed_client=None,
                    claimed_by=None, progress="", percent=None)
        archive = None
        if _files(task / "result"):
            archive = meta.get("version", 1)
            meta["version"] = archive + 1
        return _change(task, meta, event, archive=archive)

    def _cancel_task(self, task, meta, args, client, event):
        _publisher(meta, client)
        if meta["status"] not in ("pending", "claimed"):
            raise TaskMailboxError("Only pending or claimed tasks may be cancelled.")
        if args.get("reason"):
            event["reason"] = _short(args["reason"])
        meta.update(status="cancelled", phase="cancelled", cancelled_at=event["time"])
        return _change(task, meta, event)

    def _request_revision(self, task, meta, args, client, event):
        _publisher(meta, client)
        if meta["status"] != "done":
            raise TaskMailboxError("Only completed tasks can be revised.")
        version = meta.get("version", 1)
        event["feedback"] = _short(args["feedback"])
        meta.update(status="claimed", phase="revision", feedback=event["feedback"], version=version + 1,
                    progress="", percent=0, done_at=None, revisions=meta.get("revisions", 0) + 1)
        return _change(task, meta, event, archive=version)

    def assign(self, task_id, identity, label, role):
        with self._lock_task(task_id) as task:
            meta = json.loads(_read(task / "meta.json"))
            event = _event("assign_" + role, OWNER)
            event.update(operator="Owner", target=identity[:12])
            if role == "publisher":
                meta["publisher_client"] = identity
            elif role == "claimant" and meta["status"] in ("pending", "claimed") and _summary(meta)["ready"]:
                meta.update(claimed_client=identity, claimed_by=label, claimed_at=event["time"],
                            status="claimed", phase="waiting_input" if meta.get("open_questions") else "working")
            else:
                raise TaskMailboxError("Task cannot be reassigned in its current state.")
            return _change(task, meta, event)

    def _poll(self, task_id, after, finish, client):
        with self._lock_task(task_id) as task:
            meta = json.loads(_read(task / "meta.json"))
            cursor = meta.get("cursor", 0)
            if after is None:
                after = cursor
            if after > cursor:
                raise TaskMailboxError("Cursor ahead of task history.")
            if cursor == after and not finish:
                return after, None
            events = []
            if after < cursor:
                with (task / "history.log").open(encoding="utf-8") as history:
                    for line in history:
                        item = json.loads(line)
                        if item.get("cursor", 0) > after:
                            events.append({k: item.get(k) for k in ("cursor", "time", "action", "status", "phase", "question_id")})
                            if len(events) == 100:
                                break
            _commit(task, _event("wait_for_task", client))
            response = dict(_summary(meta), events=events, timed_out=not events)
            if events:
                response["cursor"] = events[-1]["cursor"]
            return after, response

    async def wait(self, args, client_id):
        self._validate("wait_for_task", args)
        identity = hashlib.sha256(client_id.encode()).hexdigest()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + args.get("timeout", 20)
        after = args.get("after")
        while True:
            after, response = await asyncio.to_thread(self._poll, args["task_id"], after,
                                                      loop.time() >= deadline, identity)
            if response is not None:
                return response
            await asyncio.sleep(min(0.5, max(0, deadline - loop.time())))

    def inspect(self, task_id, detail=False):
        with self._lock_task(task_id) as task:
            meta = json.loads(_read(task / "meta.json"))
            current = meta.get("version", 1)
            result = dict(_summary(meta), revisions=meta.get("revisions", 0),
                          files=_files(task / "result"), feedback=meta.get("feedback", ""),
                          publisher_id=(meta.get("publisher_client") or "")[:12],
                          claimant_id=(meta.get("claimed_client") or "")[:12])
            if detail:
                result.update(task=_read(task / "task.md"), questions=_read_optional(task / "questions.md"),
                              inputs=_files(task / "attachments"),
                              versions={str(i): _files(_directory(task, meta, i)) for i in range(1, current+1)})
                history = []
                with (task / "history.log").open() as source:
                    for line in source:
                        item = json.loads(line)
                        if item.get("outcome") or item["action"].startswith(("get_", "list_", "wait_", "read_")):
                            continue
                        history.append({k: item.get(k) for k in ("time", "action", "operator", "filename", "feedback", "reason")})
                result["history"] = history[-100:]
            return result

    def overview(self):
        return [self.inspect(p.name) for p in sorted(self.root.iterdir(), reverse=True) if TASK_ID.fullmatch(p.name)]
