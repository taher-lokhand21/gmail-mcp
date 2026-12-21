"""The two folders files may move through, and the audit log."""

import fcntl
import json
import os
import re
import stat
import sys
import unicodedata
from collections import deque
from datetime import datetime
from pathlib import Path

INBOX = Path(os.environ.get("GMAIL_MCP_INBOX") or "~/Downloads/gmail-mcp").expanduser()
OUTBOX = Path(os.environ.get("GMAIL_MCP_OUTBOX") or "~/Downloads/gmail-mcp-uploads").expanduser()
STATE = Path.home() / ".gmail-mcp"
MAX_BYTES = 25 * 1024 * 1024
MAX_NAME = 150


class FileError(Exception):
    """A file can't be saved or sent, in words the person can act on."""


def save(name: str, data: bytes) -> Path:
    """Write data to a new file in INBOX. Never replaces a file or follows a link."""
    stem, ext = os.path.splitext(safe_name(name))
    folder = _open_folder(INBOX)
    try:
        for number in range(1000):
            new = _fit(stem, f" ({number}){ext}" if number else ext)
            try:
                # O_EXCL also refuses a link that is already there, even a broken one.
                fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
            except FileExistsError:
                continue
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
            except OSError:
                os.unlink(new, dir_fd=folder)
                raise
            return INBOX / new
    finally:
        os.close(folder)
    raise FileError(f"There are too many files called {stem}{ext} in {INBOX}.")


def safe_name(name: str) -> str:
    """A plain file name: no folders, control characters or leading dots."""
    name = re.split(r"[/\\]", name)[-1]
    name = "".join(" " if unicodedata.category(c) == "Zs" else c for c in name)
    name = "".join(c for c in name if c.isprintable()).lstrip(". ").rstrip()
    stem, ext = os.path.splitext(name or "file")
    if len(ext) > 20:
        stem, ext = stem + ext, ""
    return _fit(stem, ext)


def _fit(stem: str, end: str) -> str:
    stem = stem[:MAX_NAME]
    # Disks count bytes (255 at most), and one character can take four of them.
    while len(stem) > 1 and (len(stem + end) > MAX_NAME or len((stem + end).encode()) > 240):
        stem = stem[:-1]
    return stem + end


def load(path: str, *, inbox: bool = False) -> tuple[str, bytes]:
    """Read a file that is about to leave this computer, and return its name and contents.

    Only ordinary files inside OUTBOX are allowed, and inside INBOX when inbox is true.
    """
    allowed = [OUTBOX, INBOX] if inbox else [OUTBOX]
    places = [_folder_path(folder) for folder in allowed]
    rule = f"Only files inside {' or '.join(str(f) for f in allowed)} can be sent. Copy the file there first."
    try:
        # Joining keeps an absolute path as it is. O_NONBLOCK: opening a pipe would otherwise hang.
        wanted = OUTBOX / Path(path.strip()).expanduser()
        file = open(wanted, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK))
    except (OSError, ValueError, RuntimeError):
        raise FileError(f"Can't open {path!r}. {rule}") from None
    with file:
        info = os.fstat(file.fileno())
        # Where the opened file really is, whatever links or swaps led to it.
        place = _true_path(file.fileno())
        inside = any(folder in place.parents for folder in places)
        # A second hard link means the same file also lives somewhere else.
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not inside:
            raise FileError(f"{path!r} is not an ordinary file in the right folder. {rule}")
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise FileError(f"{place.name!r} is larger than 25 MB, the most Gmail accepts.")
    return place.name, data


def _open_folder(folder: Path) -> int:
    """Open INBOX or OUTBOX itself. Whatever can write next to it could swap it for a link to a private folder."""
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        return os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise FileError(f"{folder} has to be an ordinary folder, not a link or a file.") from None


def _folder_path(folder: Path) -> Path:
    fd = _open_folder(folder)
    try:
        return _true_path(fd)
    finally:
        os.close(fd)


def _true_path(fd: int) -> Path:
    if sys.platform == "darwin":
        found = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        return Path(os.fsdecode(found.split(b"\0", 1)[0]))
    return Path(os.readlink(f"/proc/self/fd/{fd}"))


def log(action: str, account: str, **details: object) -> None:
    """Add one line to the audit log. Callers never pass the text of an email."""
    entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "action": action, "account": account}
    line = json.dumps(entry | details, ensure_ascii=False, default=str) + "\n"
    try:
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(STATE / "audit.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            os.fchmod(fd, 0o600)
            out.write(line.encode("utf-8", "replace"))
    except OSError as error:
        # The action already happened. Failing here would invite a second try, such as a second send.
        print(f"gmail-mcp: could not write the audit log: {error.strerror}", file=sys.stderr)


def recent(n: int = 25) -> list[dict]:
    """The last n entries of the audit log, oldest first."""
    try:
        with open(STATE / "audit.log", encoding="utf-8", errors="replace") as file:
            lines = deque(file, maxlen=max(1, n))
    except FileNotFoundError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries
