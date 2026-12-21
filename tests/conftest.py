"""No test touches the network, the real keychain, ~/Downloads or ~/.gmail-mcp."""

import base64
import email
import email.policy
import json
import re
import socket
from urllib.parse import parse_qs, urlsplit

import httplib2
import keyring
import pytest
from googleapiclient.discovery import build
from keyring.backend import KeyringBackend
from keyring.errors import PasswordDeleteError

from gmail_mcp import accounts, files, mail

ME = "me@example.invalid"


class FakeKeychain(KeyringBackend):
    priority = 1

    def __init__(self):
        self.entries = {}

    def get_password(self, service, username):
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self.entries[service, username] = password

    def delete_password(self, service, username):
        if (service, username) not in self.entries:
            raise PasswordDeleteError(username)
        del self.entries[service, username]


@pytest.fixture(autouse=True)
def keychain(monkeypatch):
    fake, before = FakeKeychain(), keyring.core._keyring_backend
    keyring.set_keyring(fake)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    yield fake
    keyring.core._keyring_backend = before


@pytest.fixture(autouse=True)
def folders(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("INBOX", "OUTBOX", "STATE"):
        monkeypatch.setattr(files, name, tmp_path / name.lower())
    return tmp_path


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_):
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr(mail.time, "sleep", slept.append)
    return slept


def pack(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def part(kind: str, content="", filename="", headers=(), **more) -> dict:
    data = content if isinstance(content, bytes) else content.encode()
    listed = [{"name": name, "value": value} for name, value in dict(headers).items()]
    body = {"size": len(data), "data": pack(data)}
    return {"mimeType": kind, "filename": filename, "headers": listed, "body": body} | more


def message(id="m1", body=None, labels=("INBOX",), thread="t1", **headers) -> dict:
    payload = body if isinstance(body, dict) else part("text/plain", body or "Hello")
    named = [{"name": name.replace("_", "-"), "value": value} for name, value in headers.items()]
    payload = payload | {"headers": payload["headers"] + named}
    return {"id": id, "threadId": thread, "labelIds": list(labels), "snippet": "Hel&#39;lo", "payload": payload}


def payload_of(raw: bytes) -> dict:
    """What Gmail's API would show for an email we uploaded."""

    def convert(item, number):
        result = {
            "mimeType": item.get_content_type(),
            "filename": item.get_filename() or "",
            "headers": [{"name": name, "value": str(value)} for name, value in item.items()],
        }
        if item.is_multipart():
            return result | {"parts": [convert(child, f"{number}.{i}") for i, child in enumerate(item.iter_parts())]}
        data = item.get_payload(decode=True)
        body = {"size": len(data)} | ({"attachmentId": number} if result["filename"] else {"data": pack(data)})
        return result | {"body": body}

    return convert(email.message_from_bytes(raw, policy=email.policy.default), "a")


class FakeGmail:
    """Stands in for httplib2.Http, so the real Google client library builds every request."""

    def __init__(self):
        self.messages, self.drafts, self.calls, self.raw = {}, {}, [], []
        self.replies = {}  # path -> fixed reply
        self.failures = []  # (part of a path, status), used up one by one
        self.send_http = None

    def service(self, creds, http=None):
        self.send_http = http or self.send_http
        return build("gmail", "v1", http=self, static_discovery=True, cache_discovery=False)

    def add(self, *found):
        self.messages.update({m["id"]: m for m in found})

    def request(self, uri, method="GET", body=None, headers=None, **_):
        if uri.endswith("/batch") or "/batch/" in uri:
            return self._batch(body, headers)
        status, reply = self._answer(uri, method, body)
        return httplib2.Response({"status": status, "content-type": "application/json"}), json.dumps(reply).encode()

    def _answer(self, uri, method, body):
        path = urlsplit(uri).path.split("/users/me/")[1]
        self.calls.append((method, path, parse_qs(urlsplit(uri).query), json.loads(body) if body else None))
        for failure in self.failures:
            if failure[0] in path:
                self.failures.remove(failure)
                return failure[1], {"error": {"message": "Nope", "code": failure[1]}}
        if path in self.replies:
            return 200, self.replies[path]
        if path == "settings/sendAs":
            return 200, {"sendAs": [{"sendAsEmail": ME.upper(), "displayName": "Mé, Myself"}]}
        if (method, path) == ("GET", "messages"):
            return 200, {"messages": [{"id": id} for id in self.messages]}
        if (method, path) == ("GET", "drafts"):
            return 200, {"drafts": [{"id": id, "message": {"id": m["id"]}} for id, m in self.drafts.items()]}
        if (method, path) == ("POST", "drafts"):
            return 200, self._save(json.loads(body)["message"])
        if (method, path) == ("POST", "drafts/send"):
            sent = self.drafts.pop(json.loads(body)["id"])
            return 200, {"id": sent["id"], "threadId": sent["threadId"]}
        kind, id = path.split("/")[:2]
        if kind == "drafts" and id in self.drafts:
            return 200, {} if method == "DELETE" else {"id": id, "message": self.drafts[id]}
        if kind == "messages" and id in self.messages:
            return 200, self.messages[id]
        return 404, {"error": {"message": "Requested entity was not found.", "code": 404}}

    def _save(self, given):
        raw = base64.urlsafe_b64decode(given["raw"])
        self.raw.append(raw)
        id = f"r{len(self.raw)}"
        saved = {"id": f"dm-{id}", "threadId": given.get("threadId", "new"), "labelIds": ["DRAFT"], "snippet": ""}
        self.drafts[id] = saved | {"payload": payload_of(raw)}
        self.messages[f"dm-{id}"] = self.drafts[id]
        return {"id": id, "message": {"id": f"dm-{id}"}}

    def _batch(self, body, headers):
        kind = headers["content-type"]
        whole = email.message_from_string(f"Content-Type: {kind}\n\n{body}")
        answers = []
        for item in whole.get_payload():
            method, uri = re.match(r"(\S+) (\S+)", item.get_payload()).groups()
            status, reply = self._answer(uri, method, None)
            answers.append(
                f"--x\r\nContent-Type: application/http\r\nContent-ID: <response-{item['Content-ID'][1:]}\r\n\r\n"
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n\r\n{json.dumps(reply)}\r\n"
            )
        found = httplib2.Response({"status": 200, "content-type": "multipart/mixed; boundary=x"})
        return found, ("".join(answers) + "--x--").encode()


@pytest.fixture
def gmail(monkeypatch):
    fake = FakeGmail()
    monkeypatch.setattr(mail, "_service", fake.service)
    monkeypatch.setattr(accounts, "credentials", lambda email: None)
    return fake
