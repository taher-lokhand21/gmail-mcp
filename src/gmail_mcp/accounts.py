"""Google sign-in. The client settings and every token live in the operating system's keychain."""

import json
import os
import shlex
import sys
import webbrowser
from collections.abc import Callable
from datetime import datetime

import keyring
import requests
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from keyring.errors import KeyringError
from oauthlib.oauth2 import OAuth2Error

from gmail_mcp import files

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/drive",
]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
WHO_URI = "https://openidconnect.googleapis.com/v1/userinfo"
SIGN_IN_SECONDS = 300

SERVICE = "gmail-mcp accounts"
CLIENT = "google-client"
NAMES = "account-names"


class AccountError(Exception):
    """A sign-in problem, in words the person can act on."""


def _keychain(action: Callable, entry: str, *value: str) -> str | None:
    try:
        return action(SERVICE, entry, *value)
    except KeyringError as error:
        name = type(error).__name__
        raise AccountError(f"This computer's keychain refused ({name}). Unlock it and try again.") from None


def _key(email: str) -> str:
    return email.strip().lower()


def save_client(client_id: str, client_secret: str) -> None:
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id.endswith(".apps.googleusercontent.com") or not client_secret:
        raise AccountError("The client ID must end in .apps.googleusercontent.com, and the secret can't be empty.")
    _keychain(keyring.set_password, CLIENT, json.dumps({"client_id": client_id, "client_secret": client_secret}))


def client() -> dict:
    """The Google client: {"client_id": ..., "client_secret": ...}."""
    client_id, secret = os.environ.get("GOOGLE_CLIENT_ID"), os.environ.get("GOOGLE_CLIENT_SECRET")
    if client_id and secret:
        return {"client_id": client_id, "client_secret": secret}
    saved = _keychain(keyring.get_password, CLIENT)
    if not saved:
        raise AccountError("Google isn't set up yet. Run `gmail-mcp setup` in a terminal first.")
    return json.loads(saved)


def accounts() -> list[str]:
    return json.loads(_keychain(keyring.get_password, NAMES) or "[]")


def _token(email: str) -> dict:
    saved = _keychain(keyring.get_password, f"token:{_key(email)}")
    if not saved:
        known = ", ".join(accounts()) or "none yet"
        raise AccountError(f"{_key(email) or 'That account'} is not signed in. Signed-in accounts: {known}.")
    return json.loads(saved)


def _save_token(email: str, creds: Credentials, scopes: set[str]) -> None:
    token = {
        "refresh_token": creds.refresh_token,
        "access_token": creds.token,
        "expiry": creds.expiry.isoformat() if creds.expiry else None,
        "scopes": sorted(scopes),
    }
    _keychain(keyring.set_password, f"token:{_key(email)}", json.dumps(token))


def granted(email: str) -> set[str]:
    """What the person allowed when they signed in."""
    return set(_token(email)["scopes"])


def credentials(email: str) -> Credentials:
    """Working credentials for an account, renewed first if they ran out."""
    token = _token(email)
    creds = Credentials(
        token["access_token"],
        refresh_token=token["refresh_token"],
        token_uri=TOKEN_URI,
        scopes=token["scopes"],
        expiry=datetime.fromisoformat(token["expiry"]) if token["expiry"] else None,
        **client(),
    )
    if not creds.valid:
        try:
            creds.refresh(Request())
        except GoogleAuthError as error:
            raise auth_problem(error, email) from None
        _save_token(email, creds, set(token["scopes"]))
    return creds


def auth_problem(error: GoogleAuthError, email: str) -> AccountError:
    """Turn a failed renewal into advice. Google's own text is left out, since it can quote the reply it got."""
    if not isinstance(error, RefreshError):
        return AccountError("Can't reach Google to renew the sign-in. Check the internet connection and try again.")
    if "invalid_client" in str(error):
        return AccountError("Google doesn't accept the client ID and secret. Run `gmail-mcp setup` again.")
    again = f"Sign in again with `gmail-mcp add {_key(email)}`."
    if "invalid_grant" in str(error):
        return AccountError(
            f"Google has ended the sign-in for {_key(email)}. {again} "
            'Google ends sign-ins after 7 days while the app\'s publishing status is "Testing"; '
            "publishing the app in the Google Cloud console stops that."
        )
    return AccountError(f"Google would not renew the sign-in for {_key(email)}. {again}")


def sign_in(email: str) -> str:
    """Open Google's sign-in page and wait for the person. Nothing is saved unless every check passes."""
    email = _key(email)
    if email.count("@") != 1 or any(c.isspace() for c in email):
        raise AccountError(f"{email!r} is not an email address.")
    config = {"installed": client() | {"auth_uri": AUTH_URI, "token_uri": TOKEN_URI}}
    # Without this oauthlib fails with a raw warning when a permission is unticked. The check is below.
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    try:
        creds = InstalledAppFlow.from_client_config(config, SCOPES).run_local_server(
            port=0,
            timeout_seconds=SIGN_IN_SECONDS,
            browser=_browser(email),
            authorization_prompt_message=None,  # it would be printed to stdout, which belongs to the MCP protocol
            success_message="Google has answered. You can close this tab and go back to your assistant.",
            access_type="offline",
            prompt="consent",
            login_hint=email,
        )
        who = _signed_in_as(creds)
    except WSGITimeoutError:
        raise AccountError("Nobody finished the Google sign-in within 5 minutes. Try again.") from None
    except webbrowser.Error:
        raise AccountError("Can't open a web browser on this computer.") from None
    except OAuth2Error as error:
        raise AccountError(f"Google did not complete the sign-in ({error.error}).") from None
    except (requests.RequestException, GoogleAuthError, OSError) as error:
        raise AccountError(f"The sign-in failed before it finished ({type(error).__name__}). Try again.") from None
    if who != email:
        raise AccountError(f"You asked for {email} but signed in as {who or 'an unknown address'}. Nothing was saved.")
    allowed = creds.granted_scopes or []
    allowed = set(allowed.split() if isinstance(allowed, str) else allowed)
    missing = [scope.rsplit("/", 1)[-1] for scope in SCOPES if scope not in allowed]
    if missing:
        raise AccountError(f"Some permissions were not ticked ({', '.join(missing)}). Try again and tick every box.")
    if not creds.refresh_token:
        raise AccountError("Google did not send a lasting sign-in. Try again.")
    _save_token(email, creds, allowed)
    if email not in accounts():
        _keychain(keyring.set_password, NAMES, json.dumps(sorted([*accounts(), email])))
    return email


def _signed_in_as(creds: Credentials) -> str:
    reply = AuthorizedSession(creds).get(WHO_URI, timeout=30)
    reply.raise_for_status()
    who = reply.json()
    return _key(who.get("email", "")) if who.get("email_verified", True) else ""


def _browser(email: str) -> str | None:
    """The command that opens this account's own Chrome profile, or None for the usual browser."""
    path = files.STATE / "chrome-profiles.json"
    if sys.platform != "darwin" or not path.exists():
        return None
    try:
        profiles = {_key(name): str(profile) for name, profile in json.loads(path.read_text("utf-8")).items()}
    except (ValueError, AttributeError):
        raise AccountError(f'{path} should look like {{"you@example.com": "Profile 2"}}.') from None
    if email not in profiles:
        return None
    # webbrowser runs a command that contains %s, with the address in its place.
    return f"open -na 'Google Chrome' --args {shlex.quote('--profile-directory=' + profiles[email])} %s"


def forget(email: str) -> None:
    """Remove an account from this computer."""
    _token(email)
    _keychain(keyring.set_password, NAMES, json.dumps([name for name in accounts() if name != _key(email)]))
    _keychain(keyring.delete_password, f"token:{_key(email)}")
