"""Sign-in with Lark, for the web pages in web.py.

Only members of one Lark organization (tenant) are let in. Nothing is stored on the server: the
OAuth state and the session live in signed cookies, so this works on serverless hosts.

The user's access token is used once, to ask Lark who the user is (`/authen/v1/user_info`), and is
then thrown away. Reads and writes in the Base keep using the app's tenant token (lark_base.py).

Configuration (environment variables, or a `.env` file):
    LARK_APP_ID, LARK_APP_SECRET  the same app as lark_base.py
    LARK_DOMAIN                   optional, default https://open.larksuite.com
    LARK_REDIRECT_URI             required, where Lark sends the browser after sign-in, e.g.
                                  https://<project>.vercel.app/oauth/callback. It must end in
                                  /oauth/callback and be listed under the app's Security Settings
                                  (redirect URLs) in the developer console.
    SESSION_SECRET                required, at least 32 characters, signs the cookies, e.g. the
                                  output of: python -c "import secrets; print(secrets.token_urlsafe(32))"
    LARK_TENANT_KEY               the organization allowed in. Until it is set nobody is let in,
                                  and the refusal page shows the tenant_key of whoever signed in,
                                  so it can be copied from there.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from .lark_base import DEFAULT_DOMAIN, ConfigError

SESSION_COOKIE = "nlu_session"
LOGIN_COOKIE = "nlu_login"
CALLBACK_PATH = "/oauth/callback"
SESSION_TTL_SECONDS = 8 * 3600
LOGIN_TTL_SECONDS = 10 * 60
MIN_SECRET_LENGTH = 32
# Pages a sign-in may return to. Anything else goes to the default, so `next` cannot be used
# to send someone to another site.
NEXT_PATHS = ("/run", "/status")
DEFAULT_NEXT = "/run"
# Lark error code: the user may not use this app (outside its availability range).
NOT_AVAILABLE_CODE = "20010"

_SESSION = "session"
_LOGIN = "login"


class AuthError(Exception):
    """Sign-in failed. `message` is safe to show to the user; `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class AuthConfig:
    app_id: str
    app_secret: str
    domain: str
    redirect_uri: str
    session_secret: str
    tenant_key: str

    @classmethod
    def from_env(cls) -> "AuthConfig":
        env = os.environ
        values = {
            "LARK_APP_ID": env.get("LARK_APP_ID", "").strip(),
            "LARK_APP_SECRET": env.get("LARK_APP_SECRET", "").strip(),
            "LARK_REDIRECT_URI": env.get("LARK_REDIRECT_URI", "").strip(),
            "SESSION_SECRET": env.get("SESSION_SECRET", "").strip(),
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise ConfigError(f"Missing environment variables: {', '.join(missing)}")
        return cls(
            app_id=values["LARK_APP_ID"],
            app_secret=values["LARK_APP_SECRET"],
            domain=env.get("LARK_DOMAIN", DEFAULT_DOMAIN).strip() or DEFAULT_DOMAIN,
            redirect_uri=values["LARK_REDIRECT_URI"],
            session_secret=values["SESSION_SECRET"],
            tenant_key=env.get("LARK_TENANT_KEY", "").strip(),
        )

    def validate(self) -> None:
        if len(self.session_secret) < MIN_SECRET_LENGTH:
            raise ConfigError(f"SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters.")
        parts = urllib.parse.urlsplit(self.redirect_uri)
        local = parts.hostname in ("localhost", "127.0.0.1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise ConfigError("LARK_REDIRECT_URI must use https (http is allowed only for localhost).")
        if not parts.netloc or parts.path != CALLBACK_PATH or parts.query or parts.fragment:
            raise ConfigError(f"LARK_REDIRECT_URI must end in {CALLBACK_PATH} with no query or fragment.")


@dataclass(frozen=True)
class Session:
    open_id: str
    name: str
    csrf: str
    expires_at: int


def accounts_domain(open_domain: str) -> str:
    """https://open.larksuite.com -> https://accounts.larksuite.com (host of the consent page)."""
    parts = urllib.parse.urlsplit(open_domain)
    host = "accounts." + parts.netloc.removeprefix("open.")
    return urllib.parse.urlunsplit((parts.scheme, host, "", "", ""))


def safe_next(target: str | None) -> str:
    """`target` if it is one of the pages sign-in may return to (with its query), else the default."""
    if not target or any(ord(c) < 32 for c in target):
        return DEFAULT_NEXT
    parts = urllib.parse.urlsplit(target)
    if parts.scheme or parts.netloc or parts.fragment or parts.path not in NEXT_PATHS:
        return DEFAULT_NEXT
    return target


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class LarkLogin:
    def __init__(self, config: AuthConfig, http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time):
        config.validate()
        self.config = config
        self._http = http or httpx.Client(timeout=30.0)
        self._now = clock

    @property
    def cookie_secure(self) -> bool:
        return self.config.redirect_uri.startswith("https://")

    # -- signed cookies --------------------------------------------------------

    def _signature(self, kind: str, body: str) -> str:
        mac = hmac.new(self.config.session_secret.encode(), f"{kind}.{body}".encode(), hashlib.sha256)
        return _b64(mac.digest())

    def _sign(self, kind: str, payload: dict[str, Any], ttl: int) -> str:
        body = _b64(json.dumps({**payload, "exp": int(self._now()) + ttl}, separators=(",", ":")).encode())
        return f"{body}.{self._signature(kind, body)}"

    def _unsign(self, kind: str, token: str | None) -> dict[str, Any] | None:
        """The payload of a cookie this app signed for `kind` that has not expired, else None."""
        if not token or token.count(".") != 1:
            return None
        body, signature = token.split(".")
        if not hmac.compare_digest(signature.encode(), self._signature(kind, body).encode()):
            return None
        try:
            payload = json.loads(_unb64(body))
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("exp"), int):
            return None
        return payload if payload["exp"] > self._now() else None

    # -- the sign-in flow ------------------------------------------------------

    def begin(self, next_path: str | None) -> tuple[str, str]:
        """(URL of Lark's sign-in page, value for the login cookie that `complete` needs)."""
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48)  # 64 characters; PKCE allows 43 to 128
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        cookie = self._sign(_LOGIN, {"state": state, "verifier": verifier, "next": safe_next(next_path)},
                            LOGIN_TTL_SECONDS)
        query = urllib.parse.urlencode({
            "client_id": self.config.app_id,
            "redirect_uri": self.config.redirect_uri,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        })
        return f"{accounts_domain(self.config.domain)}/open-apis/authen/v1/authorize?{query}", cookie

    def complete(self, code: str, state: str, login_cookie: str | None) -> tuple[Session, str, str]:
        """Finish a sign-in. Returns (session, session cookie value, page to return to).

        Raises AuthError if the attempt is not one this browser started, Lark refuses, or the
        user is not a member of the allowed organization.
        """
        saved = self._unsign(_LOGIN, login_cookie)
        if saved is None:
            raise AuthError("This sign-in attempt expired or was not started in this browser. Please try again.")
        if not code or not hmac.compare_digest(state.encode(), str(saved.get("state", "")).encode()):
            raise AuthError("This sign-in attempt does not match the one that was started. Please try again.")
        token = self._exchange_code(code, str(saved.get("verifier", "")))
        user = self._user_info(token)
        self._check_tenant(user)
        open_id = str(user.get("open_id") or "")
        if not open_id:
            raise AuthError("Lark did not say who you are.", 502)
        session = Session(open_id=open_id, name=str(user.get("name") or user.get("en_name") or "")[:100],
                          csrf=secrets.token_urlsafe(24), expires_at=int(self._now()) + SESSION_TTL_SECONDS)
        return session, self.session_cookie(session), safe_next(saved.get("next"))

    def _exchange_code(self, code: str, verifier: str) -> str:
        data = self._request("POST", "/open-apis/authen/v2/oauth/token", json={
            "grant_type": "authorization_code",
            "client_id": self.config.app_id,
            "client_secret": self.config.app_secret,
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "code_verifier": verifier,
        })
        token = data.get("access_token")
        if str(data.get("code")) != "0" or not token:
            if str(data.get("code")) == NOT_AVAILABLE_CODE:
                raise AuthError("You do not have access to this app. Ask the Lark admin to make it available to you.", 403)
            reason = data.get("error_description") or data.get("error") or "no reason given"
            raise AuthError(f"Lark refused the sign-in (code {data.get('code')}): {reason}", 502)
        return str(token)

    def _user_info(self, access_token: str) -> dict[str, Any]:
        data = self._request("GET", "/open-apis/authen/v1/user_info",
                             headers={"Authorization": f"Bearer {access_token}"})
        if data.get("code") != 0 or not isinstance(data.get("data"), dict):
            raise AuthError(f"Lark would not say who you are (code {data.get('code')}): {data.get('msg')}", 502)
        return data["data"]

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            resp = self._http.request(method, f"{self.config.domain.rstrip('/')}{path}", **kwargs)
            data = resp.json()
        except httpx.HTTPError as exc:
            raise AuthError(f"Could not reach Lark ({type(exc).__name__}).", 502) from None
        except ValueError:
            raise AuthError("Lark sent a reply that is not JSON.", 502) from None
        if not isinstance(data, dict):
            raise AuthError("Lark sent an unexpected reply.", 502)
        return data

    def _check_tenant(self, user: dict[str, Any]) -> None:
        tenant = str(user.get("tenant_key") or "")
        if not self.config.tenant_key:
            raise AuthError(
                "LARK_TENANT_KEY is not set, so nobody is let in yet. Set it to this organization's "
                f"tenant_key, {tenant or '(Lark did not return one)'}, and restart.", 403)
        if not tenant or not hmac.compare_digest(tenant.encode(), self.config.tenant_key.encode()):
            raise AuthError("This service is only for members of the organization that owns it.", 403)

    # -- sessions --------------------------------------------------------------

    def session_cookie(self, session: Session) -> str:
        return self._sign(_SESSION, {"sub": session.open_id, "name": session.name, "csrf": session.csrf},
                          max(1, session.expires_at - int(self._now())))

    def read_session(self, cookie: str | None) -> Session | None:
        payload = self._unsign(_SESSION, cookie)
        if payload is None or not payload.get("sub") or not payload.get("csrf"):
            return None
        return Session(open_id=str(payload["sub"]), name=str(payload.get("name") or ""),
                       csrf=str(payload["csrf"]), expires_at=payload["exp"])

    def check_csrf(self, session: Session, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(str(token).encode(), session.csrf.encode())

