import json
import sys
import webbrowser
from datetime import datetime, timedelta

import pytest
from conftest import ME
from google.auth.exceptions import RefreshError, TransportError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from oauthlib.oauth2 import AccessDeniedError

from gmail_mcp import accounts, files
from gmail_mcp.accounts import AccountError

CLIENT_ID = "1.apps.googleusercontent.com"
SOON = datetime(2999, 1, 1)


@pytest.fixture(autouse=True)
def client():
    accounts.save_client(CLIENT_ID, "shh")


@pytest.fixture
def google(monkeypatch):
    """Google's answer to a sign-in. Change it to make things go wrong."""
    answer = {"who": ME, "scopes": accounts.SCOPES, "refresh": "refresh-1", "error": None, "asked": {}}

    def run(flow, **asked):
        answer["asked"] = asked
        if answer["error"]:
            raise answer["error"]
        return Credentials("access-1", refresh_token=answer["refresh"], granted_scopes=answer["scopes"], expiry=SOON)

    monkeypatch.setattr(InstalledAppFlow, "run_local_server", run)
    monkeypatch.setattr(accounts, "_signed_in_as", lambda creds: answer["who"])
    return answer


def test_client_comes_from_the_environment_or_the_keychain(monkeypatch, keychain):
    assert accounts.client() == {"client_id": CLIENT_ID, "client_secret": "shh"}
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "env-id")
    assert accounts.client()["client_id"] == CLIENT_ID
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "env-secret")
    assert accounts.client() == {"client_id": "env-id", "client_secret": "env-secret"}
    monkeypatch.delenv("GOOGLE_CLIENT_ID")
    keychain.entries.clear()
    with pytest.raises(AccountError, match="gmail-mcp setup"):
        accounts.client()


def test_sign_in_asks_google_the_right_way(google):
    assert accounts.sign_in(" ME@Example.Invalid ") == ME
    asked = google["asked"]
    assert (asked["access_type"], asked["prompt"], asked["login_hint"]) == ("offline", "consent", ME)
    assert (asked["port"], asked["timeout_seconds"], asked["authorization_prompt_message"]) == (0, 300, None)
    assert accounts.accounts() == [ME]
    assert accounts.granted(ME.upper()) == set(accounts.SCOPES)
    accounts.sign_in(ME)
    assert accounts.accounts() == [ME]


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"who": "other@example.invalid"}, "signed in as other@example.invalid"),
        ({"who": ""}, "unknown address"),
        ({"scopes": accounts.SCOPES[:-1]}, "drive"),
        ({"scopes": " ".join(accounts.SCOPES[:2])}, "gmail.modify"),
        ({"scopes": None}, "not ticked"),
        ({"refresh": None}, "lasting"),
        ({"error": AccessDeniedError()}, "access_denied"),
        ({"error": WSGITimeoutError()}, "5 minutes"),
        ({"error": webbrowser.Error()}, "browser"),
    ],
)
def test_a_wrong_sign_in_changes_nothing(google, keychain, change, says):
    accounts.sign_in(ME)
    before = dict(keychain.entries)
    google.update({"refresh": "refresh-2"} | change)
    with pytest.raises(AccountError, match=says):
        accounts.sign_in(ME)
    assert keychain.entries == before


def test_sign_in_wants_an_address(google):
    for bad in ("", "me", "a@b@c", "a b@example.invalid"):
        with pytest.raises(AccountError, match="not an email address"):
            accounts.sign_in(bad)


def test_who_signed_in_comes_from_google(monkeypatch):
    class Reply:
        email_verified = True

        def raise_for_status(self): ...

        def json(self):
            return {"email": ME.upper(), "email_verified": self.email_verified}

    monkeypatch.setattr(accounts.AuthorizedSession, "get", lambda self, url, timeout: Reply())
    assert accounts._signed_in_as(Credentials("t")) == ME
    monkeypatch.setattr(Reply, "email_verified", False)
    assert accounts._signed_in_as(Credentials("t")) == ""


def expire(keychain):
    entry = (accounts.SERVICE, f"token:{ME}")
    past = (datetime.now() - timedelta(days=2)).isoformat()
    keychain.entries[entry] = json.dumps(json.loads(keychain.entries[entry]) | {"expiry": past})


def test_credentials_are_renewed_once_and_saved(google, keychain, monkeypatch):
    accounts.sign_in(ME)
    calls = []

    def refresh(creds, request):
        calls.append(creds.refresh_token)
        creds.token, creds.expiry = "access-2", SOON

    monkeypatch.setattr(Credentials, "refresh", refresh)
    assert accounts.credentials(ME).token == "access-1" and not calls
    expire(keychain)
    assert accounts.credentials(ME.upper()).token == "access-2"
    assert accounts.credentials(ME).token == "access-2"
    assert calls == ["refresh-1"]
    assert accounts.granted(ME) == set(accounts.SCOPES)


@pytest.mark.parametrize(
    ("error", "says"),
    [
        (RefreshError("invalid_grant: Bad", {"error": "invalid_grant", "x": "s3cret"}), "after 7 days.*Testing"),
        (RefreshError("invalid_client: s3cret", {}), "gmail-mcp setup"),
        (RefreshError("else: s3cret", {}), "Sign in again"),
        (TransportError("s3cret"), "internet"),
    ],
)
def test_a_failed_renewal_explains_itself(google, keychain, monkeypatch, error, says):
    accounts.sign_in(ME)
    expire(keychain)

    def refresh(creds, request):
        raise error

    monkeypatch.setattr(Credentials, "refresh", refresh)
    with pytest.raises(AccountError, match=says) as caught:
        accounts.credentials(ME)
    assert "s3cret" not in str(caught.value)


def test_forget(google, keychain):
    accounts.sign_in(ME)
    accounts.forget(ME.upper())
    assert accounts.accounts() == []
    assert not any("token" in name for _, name in keychain.entries)
    for call in (accounts.forget, accounts.credentials, accounts.granted):
        with pytest.raises(AccountError, match="not signed in"):
            call(ME)


def test_tokens_stay_in_the_keychain(google, folders):
    accounts.sign_in(ME)
    assert not [path for path in folders.rglob("*") if path.is_file()]


@pytest.mark.skipif(sys.platform != "darwin", reason="opens Chrome the macOS way")
def test_chrome_profile(google, monkeypatch):
    files.STATE.mkdir()
    settings = files.STATE / "chrome-profiles.json"
    settings.write_text(json.dumps({"Me@Example.invalid": "Profile 2"}))
    monkeypatch.setattr(accounts.sys, "platform", "darwin")
    accounts.sign_in(ME)
    command = webbrowser.get(google["asked"]["browser"])
    assert [command.name, *command.args] == [
        "open",
        "-na",
        "Google Chrome",
        "--args",
        "--profile-directory=Profile 2",
        "%s",
    ]
    assert accounts._browser("other@example.invalid") is None
    settings.write_text("[")
    with pytest.raises(AccountError, match="should look like"):
        accounts.sign_in(ME)
    monkeypatch.setattr(accounts.sys, "platform", "linux")
    assert accounts._browser(ME) is None
