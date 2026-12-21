import sys
import subprocess
import json
import os
import stat

import pytest

from gmail_mcp import files


@pytest.mark.parametrize(
    ("given", "saved"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\bill.doc", "bill.doc"),
        ("..hidden", "hidden"),
        (".ssh", "ssh"),
        ("a\nb\x00c.txt", "abc.txt"),
        ("photo\u202egpj.exe", "photogpj.exe"),
        ("Shot 1.02\u202fPM.png", "Shot 1.02 PM.png"),
        ("résumé.pdf", "résumé.pdf"),
        ("", "file"),
        ("..", "file"),
        ("folder/", "file"),
    ],
)
def test_safe_name(given, saved):
    assert files.safe_name(given) == saved


def test_long_names_keep_their_extension_and_fit_on_disk():
    assert files.safe_name("a" * 400 + ".pdf") == "a" * 146 + ".pdf"
    name = files.safe_name("ص" * 400 + ".pdf")
    assert name.endswith(".pdf") and len(name.encode()) <= 240


def test_save_never_overwrites():
    paths = [files.save("a.txt", text) for text in (b"one", b"two", b"three")]
    assert [p.name for p in paths] == ["a.txt", "a (1).txt", "a (2).txt"]
    assert [p.read_bytes() for p in paths] == [b"one", b"two", b"three"]
    assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600


@pytest.mark.parametrize("exists", [True, False])
def test_save_does_not_write_through_a_link(tmp_path, exists):
    files.INBOX.mkdir()
    target = tmp_path / "target"
    if exists:
        target.write_text("mine")
    (files.INBOX / "a.txt").symlink_to(target)
    assert files.save("a.txt", b"new").name == "a (1).txt"
    assert target.exists() == exists and (not exists or target.read_text() == "mine")


@pytest.fixture
def outbox():
    files.OUTBOX.mkdir()
    (files.OUTBOX / "ok.txt").write_text("fine")
    return files.OUTBOX


def test_load_by_name_path_and_subfolder(outbox):
    (outbox / "sub").mkdir()
    (outbox / "sub" / "b.txt").write_text("b")
    assert files.load("ok.txt") == files.load(str(outbox / "ok.txt")) == ("ok.txt", b"fine")
    assert files.load("sub/b.txt") == ("b.txt", b"b")


def test_load_creates_the_folder_on_first_use():
    with pytest.raises(files.FileError, match="outbox"):
        files.load("missing.txt")
    assert files.OUTBOX.is_dir()


def test_load_refuses_everything_outside(outbox, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("key")
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "secret.txt").write_text("key")
    (tmp_path / "outbox-evil").mkdir()
    (tmp_path / "outbox-evil" / "x.txt").write_text("x")
    (outbox / "link.txt").symlink_to(secret)
    (outbox / "folder").symlink_to(tmp_path)
    os.link(secret, outbox / "hard.txt")
    os.mkfifo(outbox / "pipe")
    tries = [str(secret), "../secret.txt", "link.txt", "folder/secret.txt", "hard.txt", "pipe", ".", "", "a\0b"]
    for path in [*tries, "../outbox-evil/x.txt", "/dev/null", "~/secret.txt", "~nobody-here/x"]:
        with pytest.raises(files.FileError):
            files.load(path)


def test_load_checks_the_opened_file_not_the_path(outbox, tmp_path, monkeypatch):
    """A file swapped for a link just before it is opened is still refused."""
    secret = tmp_path / "secret.txt"
    secret.write_text("key")
    real_open = os.open

    def swap_then_open(path, *args, **kwargs):
        if str(path).endswith("ok.txt"):
            os.unlink(path)
            os.symlink(secret, path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(files.os, "open", swap_then_open)
    with pytest.raises(files.FileError):
        files.load("ok.txt")


def test_a_linked_downloads_folder_still_works(outbox, tmp_path, monkeypatch):
    """Some people keep Downloads on another disk. A link above the two folders is fine; the folders can't be links."""
    (tmp_path / "Downloads").symlink_to(outbox.parent)
    monkeypatch.setattr(files, "OUTBOX", tmp_path / "Downloads" / outbox.name)
    assert files.load("ok.txt") == ("ok.txt", b"fine")


def test_inbox_only_when_asked():
    path = files.save("got.txt", b"x")
    with pytest.raises(files.FileError):
        files.load(str(path))
    assert files.load(str(path), inbox=True) == ("got.txt", b"x")


def test_size_limit(outbox, monkeypatch):
    monkeypatch.setattr(files, "MAX_BYTES", 4)
    assert files.load("ok.txt")[1] == b"fine"
    (outbox / "big.txt").write_text("12345")
    with pytest.raises(files.FileError, match="25 MB"):
        files.load("big.txt")


def test_log_appends_private_lines_and_recent_reads_them():
    for number in range(5):
        files.log("did", "me@example.invalid", number=number, note="two\nlines")
    path = files.STATE / "audit.log"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert len(path.read_text().splitlines()) == 5
    path.write_text(path.read_text() + "not json\n")
    assert [entry["number"] for entry in files.recent(3)] == [3, 4]
    assert json.loads(path.read_text().splitlines()[0])["time"][:2] == "20"


def test_log_tightens_a_file_others_could_read():
    files.STATE.mkdir()
    (files.STATE / "audit.log").touch(0o644)
    files.log("did", "me@example.invalid")
    assert stat.S_IMODE((files.STATE / "audit.log").stat().st_mode) == 0o600


def test_log_survives_a_broken_disk(capsys):
    files.STATE.write_text("a file where the folder should be")
    files.log("did", "me@example.invalid")
    out, err = capsys.readouterr()
    assert out == "" and "audit log" in err


def test_the_folders_can_be_moved(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GMAIL_MCP_OUTBOX": "~/work/out"}
    program = "from gmail_mcp import files; print(files.INBOX, files.OUTBOX)"
    shown = subprocess.run([sys.executable, "-c", program], env=env, capture_output=True, text=True).stdout.split()
    assert shown == [str(tmp_path / "Downloads/gmail-mcp"), str(tmp_path / "work/out")]


def test_a_folder_swapped_for_a_link_is_refused(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "id_rsa").write_text("key")
    files.OUTBOX.symlink_to(private)
    files.INBOX.symlink_to(private)
    with pytest.raises(files.FileError, match="ordinary folder"):
        files.load("id_rsa")
    with pytest.raises(files.FileError, match="ordinary folder"):
        files.save("new.txt", b"x")
    assert [p.name for p in private.iterdir()] == ["id_rsa"]
