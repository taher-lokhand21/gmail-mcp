"""Everything that talks to Gmail, plus building and reading email."""

import base64
import html
import mimetypes
import re
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from email.errors import MessageError
from email.header import decode_header, make_header
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.policy import SMTP
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from io import BytesIO

import httplib2
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

CUT = 20_000
MAX_FILES = 25 * 1024 * 1024
RETRY = {429, 500, 502, 503, 504}
WAITS = (0.5, 1, 2, 4)
_PART = "filename,mimeType,body/attachmentId"
_LISTING = f"id,threadId,labelIds,snippet,payload(headers,{_PART},parts({_PART},parts({_PART},parts({_PART}))))"


class MailError(Exception):
    """A mail problem, in words the person can act on."""


class SendUnconfirmed(MailError):
    """The email may or may not have gone out."""


# Talking to Gmail


class _SendOnce(httplib2.Http):
    """httplib2 quietly repeats a request when the connection drops unanswered, which could send an email twice."""

    def _conn_request(self, conn, *request):
        if conn.sock is None:
            conn.connect()
        conn.connect = _dropped
        return super()._conn_request(conn, *request)


def _dropped() -> None:
    raise ConnectionResetError("the connection dropped before Google answered")


def _service(creds: Credentials, http: httplib2.Http | None = None):
    http = AuthorizedHttp(creds, http=http or httplib2.Http(timeout=60))
    return build("gmail", "v1", http=http, static_discovery=True, cache_discovery=False)


def _get(request):
    """Run a request that only reads, trying again when Gmail is busy."""
    for wait in WAITS:
        try:
            return request.execute()
        except HttpError as error:
            if error.status_code not in RETRY:
                raise
        time.sleep(wait)
    return request.execute()


def _fetch(service, ids: list[str]) -> list[dict]:
    """Headers and attachment names for many messages, in the order given. Messages deleted meanwhile are left out."""
    found: dict[str, dict] = {}
    busy: list[str] = []

    def keep(message_id: str, reply: dict, error: HttpError | None) -> None:
        if error is None:
            found[message_id] = reply
        elif error.status_code in RETRY:
            busy.append(message_id)
        elif error.status_code != 404:
            raise error

    left = ids
    for wait in (*WAITS, None):
        busy.clear()
        for start in range(0, len(left), 25):
            batch = service.new_batch_http_request(callback=keep)
            for message_id in left[start : start + 25]:
                request = service.users().messages().get(userId="me", id=message_id, format="full", fields=_LISTING)
                batch.add(request, request_id=message_id)
            _get(batch)
        if not busy:
            return [found[message_id] for message_id in ids if message_id in found]
        left = list(busy)
        if wait:
            time.sleep(wait)
    raise MailError("Gmail is too busy right now. Try again in a minute.")


def search(creds: Credentials, query: str, limit: int = 10) -> list[dict]:
    service = _service(creds)
    listing = service.users().messages().list(userId="me", q=query, maxResults=max(1, min(limit, 100)))
    return [_summary(m) for m in _fetch(service, [m["id"] for m in _get(listing).get("messages", [])])]


def read(creds: Credentials, message_id: str, full: bool = False) -> dict:
    service = _service(creds)
    message = _get(service.users().messages().get(userId="me", id=message_id, format="full"))
    return _readable(service, message, full)


def thread(creds: Credentials, thread_id: str, full: bool = False) -> list[dict]:
    service = _service(creds)
    found = _get(service.users().threads().get(userId="me", id=thread_id, format="full"))
    return [_readable(service, message, full) for message in found.get("messages", [])]


def attachment(creds: Credentials, message_id: str, attachment_id: str) -> bytes:
    return _download(_service(creds), message_id, attachment_id)


def drafts(creds: Credentials, limit: int = 10) -> list[dict]:
    service = _service(creds)
    found = _get(service.users().drafts().list(userId="me", maxResults=max(1, min(limit, 100)))).get("drafts", [])
    draft_ids = {draft["message"]["id"]: draft["id"] for draft in found}
    return [_summary(m) | {"draft_id": draft_ids[m["id"]]} for m in _fetch(service, list(draft_ids))]


def draft_text(creds: Credentials, draft_id: str) -> str:
    service = _service(creds)
    found = _get(service.users().drafts().get(userId="me", id=draft_id, format="full"))
    return _tidy(_text(service, found["message"]))


def discard(creds: Credentials, draft_id: str) -> None:
    _service(creds).users().drafts().delete(userId="me", id=draft_id).execute()


def labels(creds: Credentials) -> list[dict]:
    return _get(_service(creds).users().labels().list(userId="me")).get("labels", [])


def change_labels(creds: Credentials, message_id: str, add: Sequence[str] = (), remove: Sequence[str] = ()) -> None:
    change = {"addLabelIds": list(add), "removeLabelIds": list(remove)}
    _service(creds).users().messages().modify(userId="me", id=message_id, body=change).execute()


def trash(creds: Credentials, message_id: str) -> None:
    _service(creds).users().messages().trash(userId="me", id=message_id).execute()


# Reading a message


def _raw_header(message: dict, name: str) -> str:
    headers = message.get("payload", {}).get("headers") or []
    return ", ".join(h.get("value", "") for h in headers if h.get("name", "").lower() == name.lower())


def _header(message: dict, name: str) -> str:
    return _one_line(_decode_words(_raw_header(message, name)))


def _decode_words(text: str) -> str:
    """Decode =?utf-8?...?= if any is left."""
    if "=?" not in text:
        return text
    try:
        return str(make_header(decode_header(text)))
    except (MessageError, ValueError, LookupError):
        return text


def _summary(message: dict) -> dict:
    names = ("From", "To", "Cc", "Bcc", "Reply-To", "Subject", "Date")
    return {name.lower(): _header(message, name) for name in names} | {
        "id": message["id"],
        "thread": message.get("threadId", ""),
        "labels": message.get("labelIds", []),
        "snippet": _one_line(html.unescape(message.get("snippet", ""))),
        "has_attachments": bool(_attachments(message)),
    }


def _readable(service, message: dict, full: bool) -> dict:
    text = _tidy(_text(service, message))
    cut = not full and len(text) > CUT
    return _summary(message) | {
        "attachments": _attachments(message),
        "text": text[:CUT] if cut else text,
        "note": f"Cut at {CUT:,} of {len(text):,} characters. Read it with full=True for the rest." if cut else "",
    }


def _parts(part: dict) -> Iterator[dict]:
    yield part
    for child in part.get("parts") or []:
        yield from _parts(child)


def _kind(part: dict) -> str:
    return (part.get("mimeType") or "text/plain").lower()


def _is_file(part: dict) -> bool:
    if part.get("filename") or _kind(part) == "message/rfc822":
        return True
    return bool((part.get("body") or {}).get("attachmentId")) and not _kind(part).startswith("text/")


def _attachments(message: dict) -> list[dict]:
    return [
        {
            "id": (part.get("body") or {}).get("attachmentId", ""),
            "name": _one_line(_decode_words(part.get("filename") or "unnamed")),
            "type": _kind(part),
            "size": (part.get("body") or {}).get("size", 0),
        }
        for part in _parts(message.get("payload") or {})
        if _is_file(part)
    ]


def _text(service, message: dict, version: str = "") -> str:
    """The readable text. version picks "plain" or "rich" where an email carries both; by default the more useful one."""

    def render(part: dict) -> str:
        if _is_file(part):
            return ""
        children = part.get("parts") or []
        if _kind(part) == "multipart/alternative":
            plain = "\n\n".join(render(c) for c in children if _kind(c) == "text/plain")
            # The last version is the sender's preferred one.
            rich = next((t for c in reversed(children) if _kind(c) != "text/plain" and (t := render(c))), "")
            if version:
                return (plain or rich) if version == "plain" else (rich or plain)
            # A plain part such as "Please view this email in a browser" is only a stub.
            words = len(plain.split())
            return rich if words < 40 and len(rich.split()) > 3 * words else plain
        if children:
            return "\n\n".join(filter(None, map(render, children)))
        if _kind(part) not in ("text/plain", "text/html"):
            return ""
        body = part.get("body") or {}
        if body.get("attachmentId") and not body.get("data"):  # Gmail keeps very long texts apart
            data = _download(service, message["id"], body["attachmentId"])
        else:
            data = _unpack(body.get("data") or "")
        text = _decode_text(data, part)
        return html_to_text(text) if _kind(part) == "text/html" else text

    return render(message.get("payload") or {})


def _download(service, message_id: str, attachment_id: str) -> bytes:
    request = service.users().messages().attachments().get(userId="me", messageId=message_id, id=attachment_id)
    return _unpack(_get(request).get("data", ""))


def _unpack(data: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except ValueError:
        raise MailError("Gmail sent something that can't be decoded.") from None


def _decode_text(data: bytes, part: dict) -> str:
    holder = Message()
    holder["Content-Type"] = " ".join(_raw_header({"payload": part}, "Content-Type").split()) or "text/plain"
    named = holder.get_content_charset() or "utf-8"
    # Text that is valid UTF-8 almost never is anything else, whatever the label says. The exceptions are
    # encodings such as ISO-2022-JP and UTF-16, and those contain escape or zero bytes.
    order = [named, "utf-8"] if b"\x1b" in data or b"\0" in data else ["utf-8", named, "cp1252"]
    for charset in order:
        try:
            return data.decode(charset)
        except (LookupError, ValueError):
            continue
    return data.decode("latin-1")


# Characters nobody sees, some of which can carry text only a machine reads.
_UNSEEN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u034f\u200b\u2060-\u2064\u202a-\u202e\u2066-\u2069\ufeff"
    "\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
)


def _tidy(text: str) -> str:
    text = re.sub("\r\n?|[\u2028\u2029]", "\n", text)
    text = _UNSEEN.sub("", text).replace("\xa0", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n")


def _one_line(text: str) -> str:
    return " ".join(_UNSEEN.sub("", " ".join(text.split())).split())


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_DROPPED = {"script", "style", "title", "template"}
_SPACED = {"h1", "h2", "h3", "h4", "h5", "h6", "ol", "p", "pre", "ul"}  # these get an empty line around them
_BLOCKS = _SPACED | {
    *("article", "aside", "blockquote", "center", "div", "dl", "dt", "dd", "footer", "form", "header", "hr", "li"),
    *("main", "section", "table", "tr"),
}
# Tags people leave open, by the tag that closes them.
_CLOSES = {"li": {"li", "p"}, "tr": {"tr", "td", "th", "p"}, "td": {"td", "th", "p"}, "th": {"td", "th", "p"}}
_HIDDEN = re.compile(r"(^|;)(display:none|visibility:hidden|opacity:0(\.0*)?(;|!|$))")
_NO_HEIGHT = re.compile(r"(^|;)(max-)?height:0(px|em|%)?(;|!|$)")
_CELL = "\x1f"


class _HtmlReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.out: list[str] = []
        self.open: list[tuple[str, bool, str, int]] = []  # tag, hidden, link address, where its text starts
        self.count: Counter[str] = Counter()  # open tags by name, and how many of them are "hidden"
        self.lists: list[int] = []  # one per open list: the next number, or 0 for bullets
        self.newlines = 0  # line breaks owed before the next text
        self.glued = False  # just after a bullet or a cell edge, where a line break would look wrong

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = {name: value or "" for name, value in attrs}
        if tag == "a":
            self.handle_endtag("a")
        while self.open and self.open[-1][0] in _CLOSES.get(tag, {"p"} if tag in _BLOCKS else ()):
            self._close()
        if tag not in _VOID:
            hidden = tag in _DROPPED or _is_hidden(given)
            self.open.append((tag, hidden, given.get("href", "").strip(), len(self.out)))
            self.count.update([tag, "hidden"] if hidden else [tag])
        if self.count["hidden"]:
            return
        if tag in ("li", "tr", "table"):
            self.glued = False
        self._break(tag)
        if tag == "br":
            self.newlines = min(self.newlines + 1, 2)
        elif tag == "img":
            self.handle_data(given.get("alt", ""))
        elif tag in ("ul", "ol"):
            self.lists.append(int(tag == "ol"))
        elif tag in ("td", "th"):
            self._write(_CELL, glued=True)
        elif tag == "li":
            number = self.lists[-1] if self.lists else 0
            if number:
                self.lists[-1] += 1
            self._write("  " * min(len(self.lists) - 1, 8) + (f"{number}. " if number else "- "), glued=True)

    def handle_endtag(self, tag: str) -> None:
        if self.count[tag]:
            while self._close() != tag:
                pass

    def handle_data(self, data: str) -> None:
        if self.count["hidden"]:
            return
        data = data.replace(_CELL, "")
        if not self.count["pre"]:
            data = re.sub(r"[ \t\r\n\f]+", " ", data)
            if self.newlines or self.glued or not self.out or self.out[-1][-1:] in (" ", "\n"):
                data = data.lstrip(" ")
        if data:
            self._write(data)

    def _close(self) -> str:
        tag, hidden, href, start = self.open.pop()
        was_hidden = self.count["hidden"]
        self.count.subtract([tag, "hidden"] if hidden else [tag])
        if was_hidden:
            return tag
        if tag == "a" and re.match(r"(https?://|mailto:|tel:)", href, re.I):
            shown = "".join(self.out[start:]).strip()
            if shown and _bare(shown) != _bare(href):
                self.out.append(f" ({href})")
        elif tag in ("td", "th"):
            self.newlines, self.glued = 0, False
        elif tag in ("ul", "ol") and self.lists:
            self.lists.pop()
        self._break(tag)
        return tag

    def _break(self, tag: str) -> None:
        if not self.glued and tag in _BLOCKS:
            inner_list = tag in ("ul", "ol") and self.count["li"]
            self.newlines = max(self.newlines, 2 if tag in _SPACED and not inner_list else 1)

    def _write(self, text: str, glued: bool = False) -> None:
        if self.newlines and self.out:
            self.out.append("\n" * self.newlines)
        self.out.append(text)
        self.newlines, self.glued = 0, glued


def _is_hidden(attributes: dict[str, str]) -> bool:
    style = "".join(attributes.get("style", "").split()).lower()
    collapsed = _NO_HEIGHT.search(style) and "overflow:hidden" in style
    return "hidden" in attributes or bool(_HIDDEN.search(style) or collapsed)


def _bare(address: str) -> str:
    return re.sub(r"^(https?://|mailto:|tel:)", "", address, flags=re.I).rstrip("/")


def html_to_text(source: str) -> str:
    reader = _HtmlReader()
    reader.feed(source)
    reader.close()
    while reader.open:
        reader._close()
    lines = []
    for line in "".join(reader.out).split("\n"):
        cells = [cell.strip() for cell in line.split(_CELL)]
        lines.append(" | ".join(filter(None, cells)) if len(cells) > 1 else line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip("\n")


# Addresses

_PIECES = re.compile(r'(?:"(?:\\.|[^"\\])*"|<[^<>]*>|\([^()]*\)|[^,])+')
_ENTRY = re.compile(r'(?P<name>"(?:\\.|[^"\\])*"\s*|[^<>]*)<(?P<angled>[^<>]*)>|(?P<bare>[^<>]+)')
_ADDRESS = re.compile(r'[^\s@<>()\[\],;:"\\]+@[^\s@<>()\[\],;:"\\]+', re.ASCII)


def _people(text: str, *, typed: bool = True) -> list[Address]:
    """Parse a list of addresses. In a received header (typed=False), pieces without an @ are ignored."""
    people = []
    for piece in filter(None, map(str.strip, _PIECES.findall(" ".join(text.split())))):
        found = _ENTRY.fullmatch(re.sub(r" ?\([^()]*\)$", "", piece))
        address = (found["angled"] or found["bare"] or "").strip() if found else ""
        name = (found["name"] or "").strip() if found else ""
        if len(name) > 1 and name[0] == name[-1] == '"':
            name = re.sub(r"\\(.)", r"\1", name[1:-1])
        try:
            if not address.isascii() or not _ADDRESS.fullmatch(address):
                raise ValueError
            people.append(Address(_one_line(_decode_words(name)), addr_spec=address))
        except (ValueError, MessageError):
            if typed:
                raise MailError(f"{piece!r} is not an email address. Separate several addresses with commas.") from None
            if "@" in piece:  # not quoted: the sender chose this text, and errors aren't marked as untrusted
                raise MailError("An address in that email can't be read. Open the email and give the recipients yourself.") from None
    return people


def _plain(people: Sequence[Address]) -> set[str]:
    return {person.addr_spec.lower() for person in people}


# Writing a message


def draft(
    creds: Credentials,
    account: str,
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    files: Sequence[tuple[str, bytes]] = (),
    reply_to_message: str | None = None,
    reply_all: bool = False,
    include_original: bool = False,
) -> dict:
    """Save a draft. In a reply, an empty `to` or `subject` is filled in from the message being answered."""
    names = "".join(name for name, _ in files)
    for what, value in (("addresses", to + cc + bcc), ("subject", subject), ("file names", names)):
        if re.search("[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]", value):
            raise MailError(f"The {what} can't contain line breaks or control characters.")
    if sum(len(data) for _, data in files) > MAX_FILES:
        raise MailError("The attachments add up to more than 25 MB, the most Gmail accepts.")
    if to.strip() and reply_all:
        raise MailError("Give either the recipients or reply_all, not both.")
    groups = [_people(to), _people(cc), _people(bcc)]
    service = _service(creds)
    thread_id, parents = "", []
    if reply_to_message:
        original = _get(service.users().messages().get(userId="me", id=reply_to_message, format="full"))
        thread_id, parents = original.get("threadId", ""), _reply_chain(original)
        if not groups[0]:
            groups[0], others = _reply_people(original, account, reply_all)
            groups[1] = others + groups[1]
        earlier = _header(original, "Subject")
        subject = subject or (earlier if re.match(r"re\s*:", earlier, re.I) else f"Re: {earlier}")
        if include_original:
            body = f"{body.rstrip()}\n\n{_quote(original, _tidy(_text(service, original)))}"
    groups = _without_repeats(groups)
    if not any(groups):
        raise MailError("There is nobody to send this to. Give at least one recipient.")
    people = dict(zip(("To", "Cc", "Bcc"), groups, strict=True))
    raw = _build({"From": _sender(service, account), **people, "Subject": subject}, body, files, parents)
    saved = _save_draft(service, raw, thread_id)
    return {name.lower(): [str(person) for person in group] for name, group in people.items()} | {
        "draft_id": saved["id"],
        "recipients": sorted(set().union(*map(_plain, groups))),
        "subject": subject,
        "text": body,
        "files": [name for name, _ in files],
    }


def _sender(service, account: str) -> Address:
    """The account with the display name set in Gmail, so the reader sees a name and not only an address."""
    name = ""
    try:
        for alias in _get(service.users().settings().sendAs().list(userId="me")).get("sendAs", []):
            if alias.get("sendAsEmail", "").lower() == account.strip().lower():
                name = _one_line(alias.get("displayName", ""))
    except HttpError:
        pass  # a draft without the name beats no draft
    return Address(name, addr_spec=account.strip().lower())


def _save_draft(service, raw: bytes, thread_id: str) -> dict:
    message = {"threadId": thread_id} if thread_id else {}
    if len(raw) < 3_000_000:
        message["raw"] = base64.urlsafe_b64encode(raw).decode()
        return service.users().drafts().create(userId="me", body={"message": message}).execute()
    # Google's limit for an ordinary request is lower than its limit for an email, so big ones are uploaded.
    upload = MediaIoBaseUpload(BytesIO(raw), "message/rfc822", resumable=True)
    return service.users().drafts().create(userId="me", body={"message": message}, media_body=upload).execute()


def _reply_people(original: dict, account: str, reply_all: bool) -> tuple[list[Address], list[Address]]:
    def people(name: str) -> list[Address]:
        return _people(_raw_header(original, name), typed=False)

    me = account.strip().lower()
    if "SENT" in original.get("labelIds", []) or me in _plain(people("From")):
        to, cc = people("To"), people("Cc")  # following up on your own email
    else:
        to, cc = people("Reply-To") or people("From"), []
        if reply_all:
            to, cc = to + people("To"), people("Cc")
    others = [[person for person in group if person.addr_spec.lower() != me] for group in (to, cc)]
    return (others[0], others[1]) if any(others) else (to, cc)  # a note to yourself is answered to yourself


def _without_repeats(groups: list[list[Address]]) -> list[list[Address]]:
    seen: set[str] = set()
    kept: list[list[Address]] = []
    for group in groups:
        kept.append([])
        for person in group:
            if person.addr_spec.lower() not in seen:
                seen.add(person.addr_spec.lower())
                kept[-1].append(person)
    return kept


def _reply_chain(original: dict) -> list[str]:
    """Message IDs for References, oldest first, ending with the message being answered."""

    def ids(name: str) -> list[str]:
        return re.findall(r"<[!-;=?-~]+>", _raw_header(original, name))

    own = ids("Message-ID")[:1]
    if not own:
        return []
    return [i for i in dict.fromkeys(ids("References") or ids("In-Reply-To")) if i != own[0]] + own


def _quote(original: dict, text: str) -> str:
    try:
        sent = parsedate_to_datetime(_header(original, "Date"))
        when = f"On {sent:%a, %b} {sent.day}, {sent.year} at {sent:%H:%M}, "
    except (ValueError, TypeError):
        when = ""
    try:
        writer = _people(_raw_header(original, "From"), typed=False)[0]
        name = writer.display_name or writer.addr_spec
    except (MailError, IndexError):
        name = "someone"
    return f"{when}{name} wrote:\n" + "\n".join(f"> {line}".rstrip() for line in text.split("\n"))


def _build(headers: dict, body: str, files: Sequence[tuple[str, bytes]], parents: list[str]) -> bytes:
    message = EmailMessage(policy=SMTP)
    for name, value in headers.items():
        if value:
            message[name] = value
    message.set_content(body)
    message.add_alternative(_to_html(body), subtype="html")
    for name, data in files:
        kind, packed = mimetypes.guess_type(name)
        main, sub = (kind or "application/octet-stream").split("/", 1)
        if packed or main in ("message", "multipart"):
            main, sub = "application", "octet-stream"
        message.add_attachment(data, maintype=main, subtype=sub, filename=name)
    threading = ""
    if parents:
        # Written by hand because EmailMessage garbles message IDs longer than a line, which breaks the thread.
        chain = "\r\n ".join(parents)
        threading = f"In-Reply-To: {parents[-1]}\r\nReferences: {chain}\r\n"
    return threading.encode("ascii") + message.as_bytes()


_WORD = re.compile(r"\w+")
# A link ends in a balanced (...) or in something other than punctuation.
_LINK = re.compile(r"""(https?://[^\s<>"]*(?:\([^\s<>"()]*\)|[^\s<>"'.,;:!?()\[\]]))""")


def _to_html(text: str) -> str:
    pieces = map(html.escape, _LINK.split(text))  # every second piece is a link
    linked = "".join(f'<a href="{piece}">{piece}</a>' if i % 2 else piece for i, piece in enumerate(pieces))
    return "<div>" + "<br>\n".join(linked.replace("  ", "&nbsp; ").splitlines()) + "</div>\n"


def send(creds: Credentials, draft_id: str, to: str, subject: str, body: str, attachments: Sequence[str] = ()) -> dict:
    """Send a draft, but only if it is the one described. Whoever approves the call sees these values, not the draft."""
    service = _service(creds)
    message = _get(service.users().drafts().get(userId="me", id=draft_id, format="full"))["message"]
    real = _plain([p for name in ("To", "Cc", "Bcc") for p in _people(_raw_header(message, name), typed=False)])
    given, real_subject = _plain(_people(to)), " ".join(_decode_words(_raw_header(message, "Subject")).split())
    problems = []
    if real - given:
        problems.append(f"the draft also goes to {', '.join(sorted(real - given))}")
    if given - real:
        problems.append(f"the draft does not go to {', '.join(sorted(given - real))}")
    if " ".join(subject.split()) != real_subject:
        problems.append(f"the draft's subject is {real_subject!r}")
    # Readers usually see the formatted version, so both have to say what was approved. Its layout may differ.
    plain, rich = (_text(service, message, version) for version in ("plain", "rich"))
    if body.split() != plain.split() or _WORD.findall(body) != _WORD.findall(rich):
        problems.append("the draft's text is different from the body given")
    attached = sorted(file["name"] for file in _attachments(message))
    if sorted(attachments) != attached:
        problems.append(f"the draft's attachments are: {', '.join(attached) or 'none'}")
    if problems or not real:
        raise MailError(f"Not sent: {'; '.join(problems) or 'the draft has no recipients'}.")
    request = _service(creds, _SendOnce(timeout=60)).users().drafts().send(userId="me", body={"id": draft_id})
    try:
        sent = request.execute()
    except (HttpError, httplib2.HttpLib2Error, HTTPException, OSError) as error:
        if isinstance(error, HttpError) and error.status_code < 500:
            raise
        raise SendUnconfirmed("Google didn't confirm the send. Look in the Sent folder before trying again.") from None
    return {
        "id": sent.get("id", ""),
        "thread": sent.get("threadId", ""),
        "recipients": sorted(real),
        "subject": real_subject,
        "files": attached,
    }
