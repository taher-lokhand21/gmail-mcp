import email
import email.policy
import http.client

import httplib2
import pytest
from conftest import ME, message, part
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

from gmail_mcp import mail
from gmail_mcp.mail import MailError

ANA, BO, CY = "ana@example.invalid", "bo@example.invalid", "cy@example.invalid"


def new(to=ANA, subject="Hi", body="Text", **more):
    return mail.draft(None, ME, to, subject, body, **more)


def reply(message_id="m1", to="", body="Text", **more):
    return mail.draft(None, ME, to, "", body, reply_to_message=message_id, **more)


def built(gmail):
    return email.message_from_bytes(gmail.raw[-1], policy=email.policy.default)


def addresses(gmail, name):
    header = built(gmail)[name]
    return [a.addr_spec for a in header.addresses] if header else []


# Building


def test_a_draft_has_plain_and_html_versions(gmail):
    new(body="Hello <Ana>\nhttps://x.invalid", cc=BO, bcc=CY)
    made = built(gmail)
    assert made.get_content_type() == "multipart/alternative"
    plain, rich = made.iter_parts()
    assert plain.get_content().replace("\r", "") == "Hello <Ana>\nhttps://x.invalid\n"
    assert 'Hello &lt;Ana&gt;<br>\n<a href="https://x.invalid">' in rich.get_content().replace("\r", "")
    assert [addresses(gmail, n) for n in ("From", "To", "Cc", "Bcc")] == [[ME], [ANA], [BO], [CY]]
    assert built(gmail)["From"].addresses[0].display_name == "Mé, Myself"


@pytest.mark.parametrize(
    "name", ["Zoë Ångström", "Doe, Jane", "Döe, Jane", "شيخ مصطفى", 'The "Boss"', "山田" * 30, "é, x " * 30, "a.b (c)"]
)
def test_names_survive(gmail, name):
    quoted = name.replace("\\", "\\\\").replace('"', '\\"')
    new(to=f'"{quoted}" <{ANA}>, {BO}')
    found = built(gmail)["To"].addresses
    assert [a.addr_spec for a in found] == [ANA, BO]
    assert "".join(found[0].display_name.split()) == "".join(name.split())


@pytest.mark.parametrize("subject", ["Héllo… ✓", "日本語の件名" * 20, "word " * 60 + "end", ""])
def test_subjects_survive(gmail, subject):
    new(subject=subject)
    assert (built(gmail)["Subject"] or "") == subject


def test_attachments(gmail):
    given = [
        ("résumé.pdf", b"%PDF\0\xff"),
        ("n.txt", b"plain\r\n"),
        ("old.eml", b"From: x\r\n\r\nhi"),
        ("a.tar.gz", b"\x1f\x8b"),
    ]
    new(files=given)
    found = list(built(gmail).iter_attachments())
    assert [(a.get_filename(), a.get_payload(decode=True)) for a in found] == given
    assert [a.get_content_type() for a in found[:2]] == ["application/pdf", "text/plain"]


def test_attachments_have_a_total_limit(gmail, monkeypatch):
    monkeypatch.setattr(mail, "MAX_FILES", 5)
    with pytest.raises(MailError, match="25 MB"):
        new(files=[("a", b"123"), ("b", b"123")])


@pytest.mark.parametrize(
    "bad", ["x\r\nBcc: evil@example.invalid", "x\ny", "x\ry", "x\0y", "x\u2028y", "x\x0by", "x\x85y"]
)
@pytest.mark.parametrize("field", ["to", "subject", "cc", "bcc", "files"])
def test_line_breaks_in_headers_are_refused(gmail, field, bad):
    value = [(bad, b"")] if field == "files" else bad if field == "subject" else f"{ANA}, {bad}"
    with pytest.raises(MailError, match="line breaks"):
        new(**{field: value})
    assert not gmail.calls


@pytest.mark.parametrize(
    ("to", "bad"),
    [
        ("ana", "ana"),
        (f"{ANA}, bob", "bob"),
        (f"Doe, Jane <{ANA}>", "Doe"),
        (f"{ANA}; {BO}", ";"),
        (f"{ANA} {BO}", BO),
        ("a@b@c.invalid", "a@b@c"),
        ("Ana <>", "Ana"),
        (f"<{ANA}> <{BO}>", BO),
        ("ana@", "ana@"),
        ("@example.invalid", "@example"),
        ("аna@example.invalid", "аna"),  # the first letter is Cyrillic
        ("", "nobody"),
        (" , ", "nobody"),
    ],
)
def test_bad_recipients_are_named(gmail, to, bad):
    with pytest.raises(MailError) as caught:
        new(to=to)
    assert bad in str(caught.value)
    assert not gmail.raw


def test_a_big_draft_is_uploaded(gmail, monkeypatch):
    seen = {}

    def request(uri, method="GET", body=None, headers=None, **_):
        seen[method] = (uri, body.read() if hasattr(body, "read") else body)
        extra = {"location": "https://gmail.googleapis.com/next"} if method == "POST" else {}
        return httplib2.Response({"status": 200} | extra), b'{"id": "r9", "message": {"id": "x"}}'

    monkeypatch.setattr(gmail, "request", request)
    saved = mail._save_draft(gmail.service(None), b"x" * 3_000_001, "t1")
    assert saved["id"] == "r9"
    assert "/upload/" in seen["POST"][0] and "t1" in seen["POST"][1]
    assert len(seen["PUT"][1]) == 3_000_001


# Replies


def test_reply_goes_to_the_sender_in_the_same_thread(gmail):
    chain = [f"<{n}{'x' * 90}@example.invalid>" for n in range(12)]
    gmail.add(
        message(From=f"Ana <{ANA}>", To=ME, Subject="Plans", message_id=chain[-1], REFERENCES="\r\n ".join(chain[:-1]))
    )
    saved = reply()
    made = built(gmail)
    assert (saved["recipients"], saved["subject"]) == ([ANA], "Re: Plans")
    assert made["In-Reply-To"].strip() == chain[-1]
    assert made["References"].split() == chain
    assert gmail.calls[-1][3]["message"]["threadId"] == "t1"


@pytest.mark.parametrize(
    ("before", "after"), [("Re: A", "Re: A"), ("RE : A", "RE : A"), ("Report", "Re: Report"), ("Fwd: A", "Re: Fwd: A")]
)
def test_re_is_added_once(gmail, before, after):
    gmail.add(message(From=ANA, Subject=before))
    assert reply()["subject"] == after


def test_references_fall_back_to_in_reply_to(gmail):
    gmail.add(message(From=ANA, In_Reply_To="<a@x>", Message_ID="<b@x>"), message("m2", From=ANA))
    reply()
    assert built(gmail)["References"].split() == ["<a@x>", "<b@x>"]
    reply("m2")
    assert built(gmail)["References"] is None


@pytest.mark.parametrize(
    ("headers", "options", "to", "cc"),
    [
        ({"From": ANA, "To": ME, "Cc": BO}, {}, [ANA], []),
        ({"From": ANA, "Reply-To": f"{BO}, {CY}", "To": ME}, {}, [BO, CY], []),
        (
            {"From": ANA, "To": f"{ME.upper()}, {BO}", "Cc": f"{CY}, {ANA.upper()}"},
            {"reply_all": True},
            [ANA, BO],
            [CY],
        ),
        ({"From": ANA, "Reply-To": BO, "To": ME, "Cc": BO}, {"reply_all": True}, [BO], []),
        ({"From": ME.upper(), "To": ANA, "Cc": f"{BO}, {ME}"}, {}, [ANA], [BO]),
        ({"From": ME, "Reply-To": CY, "To": f"{ANA}, {BO}"}, {"reply_all": True}, [ANA, BO], []),
        ({"From": ME, "To": ME}, {}, [ME], []),
        ({"From": ANA, "To": ME, "Cc": BO}, {"to": CY}, [CY], []),
        ({"From": ANA, "To": ME, "Cc": BO}, {"cc": CY}, [ANA], [CY]),
        ({"From": ANA, "To": "undisclosed-recipients:;"}, {"reply_all": True}, [ANA], []),
        ({"FROM": f"=?utf-8?q?{BO}=2C?= <{ANA}>"}, {}, [ANA], []),
        ({"From": f'"{BO}, x" <{ANA}> (Ana, home)'}, {}, [ANA], []),
        ({"From": f"Döe, Ana <{ANA}>"}, {}, [ANA], []),
    ],
)
def test_reply_recipients(gmail, headers, options, to, cc):
    gmail.add(message(**headers))
    reply(**options)
    assert (addresses(gmail, "To"), addresses(gmail, "Cc")) == (to, cc)


def test_an_email_sent_from_an_alias_counts_as_mine(gmail):
    gmail.add(message(labels=["SENT"], From="alias@example.invalid", To=ANA))
    assert reply()["recipients"] == [ANA]


def test_reply_problems(gmail):
    gmail.add(message(From="nobody"), message("m2", From="a@b@c"), message("m3", From=ANA))
    for args, says in [(("m1",), "nobody to send"), (("m2",), "^An address in that email can't be read"), (("m3", BO), "not both")]:
        with pytest.raises(MailError, match=says):
            reply(*args, reply_all=True)
    assert not gmail.raw


def test_quoting_the_original(gmail):
    when = "Mon, 5 Jan 2026 15:04:00 -0800"
    gmail.add(
        message(body="One\n\n> Two", From=f"Ana Diaz <{ANA}>", Date=when), message("m2", body="x", From=ANA, Date="?")
    )
    quoted = "Text\n\nOn Mon, Jan 5, 2026 at 15:04, Ana Diaz wrote:\n> One\n>\n> > Two"
    assert reply(include_original=True)["text"] == quoted
    assert built(gmail).get_body(["plain"]).get_content().replace("\r", "").strip() == quoted
    assert reply("m2", include_original=True)["text"] == f"Text\n\n{ANA} wrote:\n> x"


# Sending


@pytest.fixture
def ready(gmail):
    return new(to=f"Ana <{ANA}>", subject="Lunch  plan", body="See you\nat noon", cc=BO, bcc=CY)["draft_id"]


def test_send_with_everything_right(gmail, ready):
    sent = mail.send(None, ready, f"{CY}, {ANA.upper()}, Bob <{BO}>", "Lunch plan", " See you at   noon\n")
    assert sent["recipients"] == [ANA, BO, CY]
    assert gmail.calls[-1][:2] == ("POST", "drafts/send") and gmail.calls[-1][3] == {"id": ready}
    assert isinstance(gmail.send_http, mail._SendOnce)


@pytest.mark.parametrize(
    ("to", "subject", "body", "says"),
    [
        (f"{ANA}, {BO}", "Lunch plan", "See you at noon", f"also goes to {CY}"),
        (ANA, "Lunch plan", "See you at noon", f"also goes to {BO}, {CY}"),
        (f"{ANA}, {BO}, {CY}, d@example.invalid", "Lunch plan", "See you at noon", "does not go to d@example.invalid"),
        (f"{ANA}, {BO}, {CY}", "Lunch", "See you at noon", "subject is 'Lunch plan'"),
        (f"{ANA}, {BO}, {CY}", "Lunch plan", "See you at one", "text is different"),
        (f"{ANA}, {BO}, {CY}", "Lunch plan", "See youat noon", "text is different"),
        ("", "Lunch plan", "See you at noon", "also goes to"),
        ("ana", "Lunch plan", "See you at noon", "not an email address"),
    ],
)
def test_send_refuses_what_does_not_match(gmail, ready, to, subject, body, says):
    with pytest.raises(MailError, match=says):
        mail.send(None, ready, to, subject, body)
    assert not any(call[1] == "drafts/send" for call in gmail.calls)


def test_send_sees_every_recipient_header(gmail):
    draft = message(To=ANA, Subject="S")
    draft["payload"]["headers"] += [{"name": "BCC", "value": BO}, {"name": "to", "value": CY}]
    gmail.drafts["r1"] = draft
    with pytest.raises(MailError, match=f"also goes to {BO}, {CY}"):
        mail.send(None, "r1", ANA, "S", "Hello")
    gmail.drafts["r2"] = message(Subject="S")
    with pytest.raises(MailError, match="no recipients"):
        mail.send(None, "r2", "", "S", "Hello")


def test_send_notices_text_nobody_can_see(gmail):
    gmail.drafts["r1"] = message(body="Hi\U000e0041\u200b", To=ANA, Subject="S")
    with pytest.raises(MailError, match="text is different"):
        mail.send(None, "r1", ANA, "S", "Hi")


def both(plain, rich):
    body = part("multipart/alternative") | {"parts": [part("text/plain", plain), part("text/html", rich)]}
    return message(body=body, To=ANA, Subject="S")


def test_send_checks_the_formatted_version_too(gmail):
    gmail.drafts["r1"] = both("Pay Ana 10", "<p>Pay Ana <b>9000</b></p>")
    with pytest.raises(MailError, match="text is different"):
        mail.send(None, "r1", ANA, "S", "Pay Ana 10")
    gmail.drafts["r2"] = both("*Pay* Ana\n- 10 (https://x.invalid)", "<p><b>Pay</b> Ana<ul><li><a href='https://x.invalid'>10</a></ul>")
    assert mail.send(None, "r2", ANA, "S", "*Pay* Ana - 10 (https://x.invalid)")["recipients"] == [ANA]


def test_send_names_every_attachment(gmail):
    draft_id = new(to=ANA, subject="S", body="Hi", files=[("lease.pdf", b"x")])["draft_id"]
    for given in ((), ("other.pdf",), ("lease.pdf", "other.pdf")):
        with pytest.raises(MailError, match="attachments are: lease.pdf"):
            mail.send(None, draft_id, ANA, "S", "Hi", given)
    assert mail.send(None, draft_id, ANA, "S", "Hi", ["lease.pdf"])["files"] == ["lease.pdf"]


@pytest.mark.parametrize(("status", "error"), [(503, mail.SendUnconfirmed), (429, HttpError)])
def test_a_send_is_never_retried(gmail, ready, waits, status, error):
    gmail.failures = [("drafts/send", status)] * 5
    with pytest.raises(error):
        mail.send(None, ready, f"{ANA}, {BO}, {CY}", "Lunch plan", "See you at noon")
    assert len(gmail.failures) == 4 and not waits


def test_the_real_service_signs_requests_and_works_offline(monkeypatch):
    seen = []

    def request(self, uri, method="GET", body=None, headers=None, **_):
        seen.append((type(self), uri, headers["authorization"]))
        return httplib2.Response({"status": 200}), b'{"labels": [{"id": "INBOX"}]}'

    monkeypatch.setattr(httplib2.Http, "request", request)
    creds = Credentials("access-1")
    assert mail.labels(creds) == [{"id": "INBOX"}]
    mail._service(creds, mail._SendOnce()).users().drafts().send(userId="me", body={"id": "r1"}).execute()
    assert [(kind, auth) for kind, _, auth in seen] == [
        (httplib2.Http, "Bearer access-1"),
        (mail._SendOnce, "Bearer access-1"),
    ]
    assert seen[1][1].startswith("https://gmail.googleapis.com/gmail/v1/users/me/drafts/send")


def test_a_dropped_connection_does_not_send_twice():
    class Dropping:
        sock, posts = None, 0

        def __init__(self, *_, **__): ...

        def set_debuglevel(self, _): ...

        def connect(self):
            self.sock = object()

        def close(self):
            self.sock = None

        def request(self, *_):
            Dropping.posts += 1

        def getresponse(self):
            raise http.client.RemoteDisconnected("gone")

    def post(client):
        Dropping.posts = 0
        with pytest.raises(OSError):
            client.request("https://example.invalid/", "POST", body="x", connection_type=Dropping)
        return Dropping.posts

    assert post(httplib2.Http()) == 2  # what httplib2 does on its own
    assert post(mail._SendOnce()) == 1


# Reading


def test_prefers_plain_text_and_lists_attachments(gmail):
    both = part("multipart/alternative", parts=[part("text/plain", "Plain"), part("text/html", "<p>Rich</p>")])
    pdf = part("application/pdf", b"x" * 9, "a\nb.pdf") | {"body": {"attachmentId": "att", "size": 9}}
    gmail.add(message(body=part("multipart/mixed", parts=[both, pdf, part("text/plain", "Footer")]), SUBJECT="Hé"))
    found = mail.read(None, "m1")
    assert (found["text"], found["subject"], found["snippet"]) == ("Plain\n\nFooter", "Hé", "Hel'lo")
    assert found["attachments"] == [{"id": "att", "name": "a b.pdf", "type": "application/pdf", "size": 9}]
    gmail.replies["messages/m1/attachments/att"] = {"data": "_-8"}
    assert mail.attachment(None, "m1", "att") == b"\xff\xef"


@pytest.mark.parametrize("plain", ["", " \n", "Please view this email in your browser."])
def test_uses_html_when_the_plain_part_is_a_stub(gmail, plain):
    rich = part("multipart/related", parts=[part("text/html", "<p>" + "Real words here. " * 20)])
    gmail.add(message(body=part("multipart/alternative", parts=[part("text/plain", plain), rich])))
    assert mail.read(None, "m1")["text"].startswith("Real words here.")


@pytest.mark.parametrize(
    ("data", "charset", "text"),
    [
        ("é€".encode(), "utf-8", "é€"),
        ("é".encode("latin-1"), "iso-8859-1", "é"),
        ("“q”".encode("cp1252"), "no-such-charset", "“q”"),
        ("“q”".encode("cp1252"), "", "“q”"),
        ("é".encode(), "iso-8859-1", "é"),  # already converted, old label
        ("日本".encode("iso-2022-jp"), "iso-2022-jp", "日本"),
        ("hé".encode("utf-16"), "utf-16", "hé"),
        (b"\x81\x8d", "utf-8", ""),
        (b"abc", "hex", "abc"),
    ],
)
def test_charsets(gmail, data, charset, text):
    kind = f'text/plain; charset="{charset}"' if charset else "text/plain"
    gmail.add(message(body=part("text/plain", data, headers={"CONTENT-type": kind})))
    assert mail.read(None, "m1")["text"] == text


def test_messages_with_almost_nothing_in_them(gmail):
    gmail.add({"id": "m1"}, {"id": "m2", "payload": {"body": {}, "parts": None}})
    for name in ("m1", "m2"):
        found = mail.read(None, name)
        assert (found["text"], found["from"], found["attachments"]) == ("", "", [])


def test_long_text_kept_apart_by_gmail(gmail):
    body = part("text/plain") | {"body": {"attachmentId": "big", "size": 3}}
    gmail.add(message(body=body))
    gmail.replies["messages/m1/attachments/big"] = {"data": "YWJj"}
    found = mail.read(None, "m1")
    assert (found["text"], found["attachments"]) == ("abc", [])


def test_cuts_long_text_unless_full(gmail):
    gmail.add(message(body="x" * 20_001))
    gmail.replies["threads/t1"] = {"messages": [gmail.messages["m1"]]}
    for found in (mail.read(None, "m1"), mail.thread(None, "t1")[0]):
        assert len(found["text"]) == 20_000 and "20,000 of 20,001" in found["note"]
    for found in (mail.read(None, "m1", full=True), mail.thread(None, "t1", full=True)[0]):
        assert len(found["text"]) == 20_001 and not found["note"]


def test_unseen_characters_are_removed(gmail):
    gmail.add(message(body="a\u200bb\u202ec\U000e0041\r\nd   \n\n\n\ne", Subject="x\u202ey\nz"))
    found = mail.read(None, "m1")
    assert (found["text"], found["subject"]) == ("abc\nd\n\ne", "xy z")


def test_search_uses_a_batch_and_keeps_the_order(gmail, waits):
    named = part("multipart/mixed", parts=[part("image/png", b"", "a.png")])
    gmail.add(*(message(f"m{n}", From=ANA, body=named if n == 3 else "x") for n in range(60)))
    gmail.failures = [("messages/m7", 429), ("messages/m8", 503), ("messages/m9", 404), ("messages/m7", 429)]
    found = mail.search(None, "from:ana", 500)
    assert [m["id"] for m in found] == [f"m{n}" for n in range(60) if n != 9]
    assert [m["id"] for m in found if m["has_attachments"]] == ["m3"]
    assert gmail.calls[0][2] == {"q": ["from:ana"], "maxResults": ["100"], "alt": ["json"]}
    assert waits == [0.5, 1]


def test_reads_are_retried_with_growing_waits(gmail, waits):
    gmail.add(message())
    gmail.failures = [("messages/m1", status) for status in (429, 500, 502, 503)]
    assert mail.read(None, "m1")["text"] == "Hello"
    assert waits == sorted(waits) and len(waits) == 4
    gmail.failures = [("messages/m1", 403)]
    with pytest.raises(HttpError):
        mail.read(None, "m1")
    assert len(waits) == 4


def test_drafts_and_labels(gmail, ready):
    [found] = mail.drafts(None)
    assert (found["draft_id"], found["to"], found["bcc"]) == (ready, f"Ana <{ANA}>", CY)
    assert mail.draft_text(None, ready) == "See you\nat noon"
    mail.discard(None, ready)
    assert gmail.calls[-1][:2] == ("DELETE", f"drafts/{ready}")
    gmail.add(message())
    mail.change_labels(None, "m1", add=["A"], remove=["B"])
    assert gmail.calls[-1][1:] == (
        "messages/m1/modify",
        {"alt": ["json"]},
        {"addLabelIds": ["A"], "removeLabelIds": ["B"]},
    )
    mail.trash(None, "m1")
    assert gmail.calls[-1][1] == "messages/m1/trash"
