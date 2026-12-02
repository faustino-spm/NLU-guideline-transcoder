import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from fakes import REDIRECT_URI, TENANT, FakeLark, make_login
from backend.lark_auth import (
    DEFAULT_NEXT,
    AuthConfig,
    AuthError,
    LarkLogin,
    Session,
    accounts_domain,
    safe_next,
)
from backend.lark_base import ConfigError


def started(login: LarkLogin, next_path: str = "/status"):
    url, cookie = login.begin(next_path)
    return url, cookie, parse_qs(urlsplit(url).query)


# -- starting a sign-in ------------------------------------------------------


def test_the_sign_in_url_asks_lark_with_state_and_pkce():
    url, _, query = started(make_login())
    assert url.startswith("https://accounts.larksuite.com/open-apis/authen/v1/authorize?")
    assert query["client_id"] == ["cli_test"]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["code_challenge_method"] == ["S256"]
    assert len(query["state"][0]) >= 24
    assert "scope" not in query and "client_secret" not in query


def test_every_sign_in_gets_a_new_state():
    login = make_login()
    assert started(login)[2]["state"] != started(login)[2]["state"]


def test_the_accounts_host_follows_the_open_platform_host():
    assert accounts_domain("https://open.larksuite.com") == "https://accounts.larksuite.com"
    assert accounts_domain("https://open.feishu.cn") == "https://accounts.feishu.cn"


# -- finishing a sign-in -----------------------------------------------------


def finish(login: LarkLogin, lark: FakeLark, next_path: str = "/status", code: str = "the-code"):
    _, cookie, query = started(login, next_path)
    return login.complete(code, query["state"][0], cookie), query


def test_a_member_is_signed_in_and_sent_back_to_where_they_were():
    lark = FakeLark()
    login = make_login(lark)
    (session, cookie, target), query = finish(login, lark, "/run?prompt=unrelated")

    assert target == "/run?prompt=unrelated"
    assert session.open_id == "ou_ann" and session.name == "Ann"
    assert login.read_session(cookie) == session

    token_request = next(r for r in lark.requests if r.url.path.endswith("/oauth/token"))
    body = json.loads(token_request.content)
    assert body["grant_type"] == "authorization_code" and body["code"] == "the-code"
    assert body["client_secret"] == "app-secret" and body["redirect_uri"] == REDIRECT_URI
    # the verifier sent to Lark is the one the challenge in the sign-in URL was made from
    digest = hashlib.sha256(body["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"][0]


def test_the_users_token_is_used_once_and_not_kept():
    lark = FakeLark()
    login = make_login(lark)
    (_, cookie, _), _ = finish(login, lark)
    assert "u-token" not in cookie
    assert "u-token" not in base64.urlsafe_b64decode(cookie.split(".")[0] + "==").decode()


def test_someone_from_another_organization_is_refused():
    lark = FakeLark(tenant_key="someone-else")
    with pytest.raises(AuthError) as err:
        finish(make_login(lark), lark)
    assert err.value.status == 403
    assert "someone-else" not in err.value.message


def test_a_user_without_a_tenant_key_is_refused():
    lark = FakeLark(tenant_key=None)
    with pytest.raises(AuthError) as err:
        finish(make_login(lark), lark)
    assert err.value.status == 403


def test_until_the_tenant_key_is_set_nobody_is_let_in_and_the_key_is_shown():
    lark = FakeLark(tenant_key="tenant-xyz")
    with pytest.raises(AuthError) as err:
        finish(make_login(lark, tenant_key=""), lark)
    assert err.value.status == 403
    assert "tenant-xyz" in err.value.message and "LARK_TENANT_KEY" in err.value.message


def test_a_state_that_does_not_match_is_refused_and_lark_is_not_called():
    lark = FakeLark()
    login = make_login(lark)
    _, cookie, _ = started(login)
    with pytest.raises(AuthError):
        login.complete("the-code", "forged-state", cookie)
    assert lark.requests == []


@pytest.mark.parametrize("cookie", [None, "", "garbage", "a.b", "a.b.c"])
def test_a_callback_without_a_valid_login_cookie_is_refused(cookie):
    lark = FakeLark()
    login = make_login(lark)
    _, _, query = started(login)
    with pytest.raises(AuthError):
        login.complete("the-code", query["state"][0], cookie)
    assert lark.requests == []


def test_a_login_cookie_that_was_changed_is_refused():
    lark = FakeLark()
    login = make_login(lark)
    _, cookie, query = started(login)
    body, signature = cookie.split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=="))
    payload["next"] = "/status"
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    with pytest.raises(AuthError):
        login.complete("the-code", query["state"][0], f"{forged}.{signature}")


def test_a_login_cookie_signed_with_another_secret_is_refused():
    other = make_login(session_secret="o" * 40)
    _, cookie, query = started(other)
    with pytest.raises(AuthError):
        make_login().complete("the-code", query["state"][0], cookie)


def test_a_sign_in_cannot_be_finished_after_ten_minutes():
    now = [1_000_000.0]
    lark = FakeLark()
    login = make_login(lark, clock=lambda: now[0])
    _, cookie, query = started(login)
    now[0] += 601
    with pytest.raises(AuthError):
        login.complete("the-code", query["state"][0], cookie)


def test_a_missing_code_is_refused():
    login = make_login()
    _, cookie, query = started(login)
    with pytest.raises(AuthError):
        login.complete("", query["state"][0], cookie)


def test_a_session_cookie_is_not_accepted_as_a_login_cookie():
    login = make_login()
    session = Session("ou_ann", "Ann", "csrf", 2_000_000_000)
    with pytest.raises(AuthError):
        login.complete("the-code", "x", login.session_cookie(session))


@pytest.mark.parametrize("reply, status", [
    ({"code": "20010", "error": "access_denied", "error_description": "no permission"}, 403),
    ({"code": "20002", "error": "invalid_client", "error_description": "bad secret"}, 502),
    ({"code": "0"}, 502),  # success without a token
])
def test_lark_refusing_the_code_is_reported(reply, status):
    lark = FakeLark(token_reply=reply)
    with pytest.raises(AuthError) as err:
        finish(make_login(lark), lark)
    assert err.value.status == status
    assert "app-secret" not in err.value.message


def test_lark_not_returning_the_user_is_reported():
    lark = FakeLark(user_reply={"code": 20005, "msg": "invalid token"})
    with pytest.raises(AuthError) as err:
        finish(make_login(lark), lark)
    assert err.value.status == 502


def test_an_unreachable_lark_is_reported_without_details():
    import httpx

    def down(request):
        raise httpx.ConnectError("boom with app-secret")

    login = make_login()
    login._http = httpx.Client(transport=httpx.MockTransport(down))
    _, cookie, query = started(login)
    with pytest.raises(AuthError) as err:
        login.complete("the-code", query["state"][0], cookie)
    assert err.value.status == 502 and "app-secret" not in err.value.message


# -- sessions ----------------------------------------------------------------


def test_a_session_is_read_back_and_expires():
    now = [1_000_000.0]
    login = make_login(clock=lambda: now[0])
    session = Session("ou_ann", "Ann", "csrf-1", int(now[0]) + 100)
    cookie = login.session_cookie(session)
    assert login.read_session(cookie) == session
    now[0] += 101
    assert login.read_session(cookie) is None


@pytest.mark.parametrize("cookie", [None, "", "x", "a.b", "....", "e30.e30"])
def test_junk_is_not_a_session(cookie):
    assert make_login().read_session(cookie) is None


def test_a_session_from_another_secret_or_changed_is_not_accepted():
    session = Session("ou_ann", "Ann", "csrf-1", 2_000_000_000)
    cookie = make_login(session_secret="o" * 40).session_cookie(session)
    assert make_login().read_session(cookie) is None

    login = make_login()
    body, signature = login.session_cookie(session).split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=="))
    payload["sub"] = "ou_someone_else"
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    assert login.read_session(f"{forged}.{signature}") is None


def test_a_login_cookie_is_not_a_session():
    login = make_login()
    _, cookie, _ = started(login)
    assert login.read_session(cookie) is None


def test_csrf_tokens_are_compared_exactly():
    login = make_login()
    session = Session("ou_ann", "Ann", "csrf-1", 2_000_000_000)
    assert login.check_csrf(session, "csrf-1")
    assert not login.check_csrf(session, "csrf-2")
    assert not login.check_csrf(session, "")
    assert not login.check_csrf(session, None)


# -- where sign-in may return to ---------------------------------------------


@pytest.mark.parametrize("target", [
    "/run", "/status", "/run?prompt=rpc_ptp,claiming_paid", "/run?prompt=all"])
def test_the_pages_are_valid_places_to_return_to(target):
    assert safe_next(target) == target


@pytest.mark.parametrize("target", [
    None, "", "https://evil.example/run", "//evil.example/run", "/\\evil.example", "/login", "/logout",
    "/oauth/callback", "run", "/run#x", "/run\r\nSet-Cookie: a=b", "javascript:alert(1)", "/runaway"])
def test_anything_else_goes_to_the_default_page(target):
    assert safe_next(target) == DEFAULT_NEXT


# -- configuration -----------------------------------------------------------


def config(**overrides):
    return AuthConfig(**{"app_id": "cli_test", "app_secret": "s", "domain": "https://open.larksuite.com",
                         "redirect_uri": REDIRECT_URI, "session_secret": "s" * 40, "tenant_key": TENANT,
                         **overrides})


def test_a_good_configuration_is_accepted_and_https_cookies_are_secure():
    LarkLogin(config())
    assert not make_login().cookie_secure
    assert make_login(redirect_uri="https://x.vercel.app/oauth/callback").cookie_secure


@pytest.mark.parametrize("overrides", [
    {"session_secret": "short"},
    {"redirect_uri": "http://example.com/oauth/callback"},
    {"redirect_uri": "https://example.com/callback"},
    {"redirect_uri": "https://example.com/oauth/callback?x=1"},
    {"redirect_uri": "https://example.com/oauth/callback#x"},
    {"redirect_uri": "/oauth/callback"},
])
def test_a_bad_configuration_is_refused(overrides):
    with pytest.raises(ConfigError):
        LarkLogin(config(**overrides))


def test_the_configuration_is_read_from_the_environment(monkeypatch):
    for name, value in {"LARK_APP_ID": "cli_x", "LARK_APP_SECRET": "sec", "LARK_REDIRECT_URI": REDIRECT_URI,
                        "SESSION_SECRET": "s" * 40, "LARK_TENANT_KEY": " t1 "}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LARK_DOMAIN", raising=False)
    cfg = AuthConfig.from_env()
    assert (cfg.app_id, cfg.tenant_key, cfg.domain) == ("cli_x", "t1", "https://open.larksuite.com")


@pytest.mark.parametrize("missing", ["LARK_REDIRECT_URI", "SESSION_SECRET", "LARK_APP_ID", "LARK_APP_SECRET"])
def test_a_missing_setting_is_named(monkeypatch, missing):
    for name, value in {"LARK_APP_ID": "cli_x", "LARK_APP_SECRET": "sec", "LARK_REDIRECT_URI": REDIRECT_URI,
                        "SESSION_SECRET": "s" * 40}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(missing)
    with pytest.raises(ConfigError, match=missing):
        AuthConfig.from_env()
