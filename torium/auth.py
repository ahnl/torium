"""
Tori.fi authentication.

Three-step flow (fully scriptable, no browser after initial setup):
  1. POST https://login.vend.fi/oauth/token       — exchange refresh token for access token
  2. POST https://login.vend.fi/api/2/oauth/exchange — get one-time spidCode
  3. POST https://apps-gw-poc.svc.tori.fi/public/login — exchange spidCode for tori Bearer

Credentials are stored in ~/.config/torium/credentials.json.
Override with env var TORI_REFRESH_TOKEN.

For first-time setup (browser OAuth flow), run: python auth_setup.py
"""

import json
import os
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional, Tuple

import requests

from .signing import gw_key

CLIENT_ID = "6079834b9b0b741812e7e91f"
SPID_SERVER_CLIENT_ID = "650421cf50eeae31ecd2a2d3"
REDIRECT_URI = f"fi.tori.www.{CLIENT_ID}://login"
CREDENTIALS_PATH = os.path.expanduser("~/.config/torium/credentials.json")

# A refresh makes three requests, so waiting for the lock must outlast all three.
_REQUEST_TIMEOUT = 30
_LOCK_TIMEOUT = 120


def load_credentials() -> dict:
    env = os.environ.get("TORI_REFRESH_TOKEN")
    if env:
        return {"refresh_token": env}
    if os.path.exists(CREDENTIALS_PATH):
        with open(CREDENTIALS_PATH) as f:
            return json.load(f)
    raise RuntimeError(
        "No credentials found. Run 'torium auth setup' or set TORI_REFRESH_TOKEN."
    )


def save_credentials(refresh_token: str, user_id: Optional[int] = None) -> None:
    os.makedirs(os.path.dirname(CREDENTIALS_PATH), exist_ok=True)
    data: dict = {"refresh_token": refresh_token}
    if user_id is not None:
        data["user_id"] = user_id
    with open(CREDENTIALS_PATH, "w") as f:
        json.dump(data, f, indent=2)


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


@contextmanager
def _credentials_lock() -> Iterator[None]:
    """
    Allow one process at a time to rotate the token in the credentials file.

    The OS drops the lock when the file is closed or the process dies, so a
    leftover .lock file never blocks anyone.
    """
    os.makedirs(os.path.dirname(CREDENTIALS_PATH), exist_ok=True)
    fd = os.open(CREDENTIALS_PATH + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "Another torium process has been refreshing the login for too long."
                )
            time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def get_tori_token(
    refresh_token: str,
    on_rotated: Optional[Callable[[str], None]] = None,
) -> Tuple[str, str, int]:
    """
    Exchange a Schibsted refresh token for a tori Bearer token.

    Returns:
        (bearer_token, new_refresh_token, user_id)

    The refresh token rotates on each call — save the new one. on_rotated gets it
    as soon as it exists, so it is not lost if a later step fails.
    Bearer is valid ~1h; refresh token is valid ~1 year.
    """
    # Step 1: Schibsted token refresh
    r1 = requests.post(
        "https://login.vend.fi/oauth/token",
        headers={"X-OIDC": "v1"},
        data={
            "client_id": CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=_REQUEST_TIMEOUT,
    )
    r1.raise_for_status()
    access_token = r1.json()["access_token"]
    new_refresh = r1.json()["refresh_token"]
    if on_rotated is not None:
        on_rotated(new_refresh)

    # Step 2: exchange access token for one-time spidCode
    r2 = requests.post(
        "https://login.vend.fi/api/2/oauth/exchange",
        headers={"Authorization": f"Bearer {access_token}"},
        data={"clientId": SPID_SERVER_CLIENT_ID, "type": "code"},
        timeout=_REQUEST_TIMEOUT,
    )
    r2.raise_for_status()
    spid_code = r2.json()["data"]["code"]

    # Step 3: exchange spidCode for tori Bearer
    body = json.dumps({"spidCode": spid_code, "deviceId": CLIENT_ID}).encode()
    r3 = requests.post(
        "https://apps-gw-poc.svc.tori.fi/public/login",
        headers={
            "finn-gw-key": gw_key("POST", "/public/login", "LOGIN-SERVER-AUTH", body),
            "finn-gw-service": "LOGIN-SERVER-AUTH",
            "content-type": "application/json",
            "user-agent": "ToriApp_iOS/26.16.0-26903",
        },
        data=body,
        timeout=_REQUEST_TIMEOUT,
    )
    r3.raise_for_status()
    data = r3.json()
    return data["token"]["value"], new_refresh, data["userId"]


class ToriAuth:
    """
    Manages a tori Bearer token. Refreshes lazily on first use.

    Usage:
        auth = ToriAuth()                        # load from ~/.config/torium/credentials.json
        auth = ToriAuth(refresh_token="eyJ...")  # explicit
        bearer = auth.get_bearer()
        auth.user_id  # available after first get_bearer() call
    """

    def __init__(
        self,
        refresh_token: Optional[str] = None,
        save_on_refresh: bool = True,
        on_refresh: Optional[Callable[[str, int], None]] = None,
    ):
        # Other processes rotate the token in the file too; an env token is ours alone.
        self._shares_file = refresh_token is None and not os.environ.get("TORI_REFRESH_TOKEN")
        if refresh_token is None:
            creds = load_credentials()
            refresh_token = creds["refresh_token"]
            self.user_id: Optional[int] = creds.get("user_id")
        else:
            self.user_id = None
        self._refresh_token = refresh_token
        self._bearer: Optional[str] = None
        self._lock = threading.Lock()
        self._save_on_refresh = save_on_refresh
        self._on_refresh = on_refresh

    def get_bearer(self) -> str:
        if self._bearer is None:
            with self._lock:
                if self._bearer is None:  # double-checked locking
                    self._do_refresh()
        return self._bearer  # type: ignore[return-value]

    def refresh(self) -> str:
        """Force-refresh the Bearer token (call after a 401/403)."""
        with self._lock:
            self._do_refresh()
        return self._bearer  # type: ignore[return-value]

    def _do_refresh(self) -> None:
        if self._shares_file:
            with _credentials_lock():
                self._refresh_token = load_credentials()["refresh_token"]
                self._rotate()
        else:
            self._rotate()

    def _rotate(self) -> None:
        bearer, new_refresh, user_id = get_tori_token(self._refresh_token, self._keep_rotated)
        self._bearer = bearer
        self.user_id = user_id
        if self._save_on_refresh:
            save_credentials(new_refresh, user_id)
        if self._on_refresh is not None:
            self._on_refresh(new_refresh, user_id)

    def _keep_rotated(self, new_refresh: str) -> None:
        self._refresh_token = new_refresh
        if self._save_on_refresh:
            save_credentials(new_refresh, self.user_id)
