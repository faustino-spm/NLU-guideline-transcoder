import importlib
import re
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

import backend.web as web
from fakes import REDIRECT_URI, TENANT, FakeClient, FakeLark, attachment, make_login, record
from backend.lark_auth import LOGIN_COOKIE, SESSION_COOKIE, AuthConfig, LarkLogin, Session
from backend.lark_base import FIELD_OUTPUT, FIELD_PROCESS, FIELD_STATUS, ConfigError, LarkApiError

CSRF = "csrf-token"


class CountingLLM:
    def __init__(self, csv_text: str = "a,b\n1,2\n"):
        self.calls = 0
        self.csv_text = csv_text

    def generate_csv(self, row_date, sub_campaign, files):
        self.calls += 1
        return self.csv_text


class BlockingLLM(CountingLLM):
    """Holds a run open until the test releases it."""

    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def generate_csv(self, row_date, sub_campaign, files):
        super().generate_csv(row_date, sub_campaign, files)
        self.started.set()
        assert self.release.wait(5), "test never released the run"
        return "a,b\n1,2\n"


class DownClient(FakeClient):
    def list_records(self, **_):
        raise LarkApiError(91403, "Forbidden", 403)


def sign_in_as(site, login, csrf=CSRF, open_id="ou_ann", name="Ann"):
    session = Session(open_id, name, csrf, int(time.time()) + 3600)
    site.cookies.set(SESSION_COOKIE, login.session_cookie(session))


def make(records, llm=None, client=None, signed_in=True, login=None, **kwargs):
    """(site, client, llm). The site is signed in as a member unless `signed_in` is False."""
    client = client or FakeClient(records)
    llm = llm or CountingLLM()
    login = login or make_login()
    kwargs.setdefault("strict_rule_output", False)
    site = TestClient(web.create_app(client, llm, login, **kwargs), follow_redirects=False)
    site.login = login
    site.csrf = CSRF
    if signed_in:
        sign_in_as(site, login)
    return site, client, llm


def post_run(site, extra="", **kwargs):
    """POST /run the way the page's form does: urlencoded, with the CSRF token."""
    return site.post("/run", content=f"csrf={site.csrf}{extra}",
                     headers={"content-type": "application/x-www-form-urlencoded"}, **kwargs)


# -- signing in --------------------------------------------------------------


@pytest.mark.parametrize("path, expected", [
    ("/run", "/run"),
    ("/status", "/status"),
    ("/run?prompt=claiming_paid", "/run?prompt=claiming_paid"),
])
def test_a_page_without_a_session_sends_you_to_sign_in_and_changes_nothing(path, expected):
    site, client, llm = make([record("r1")], signed_in=False)
    response = site.get(path)
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert location.path == "/login"
    assert parse_qs(location.query)["next"] == [expected]
    assert client.updates == [] and client.downloads == [] and llm.calls == 0


def test_post_run_without_a_session_is_refused_and_changes_nothing():
    site, client, llm = make([record("r1")], signed_in=False)
    response = post_run(site)
    assert response.status_code == 403
    assert client.updates == [] and client.downloads == [] and llm.calls == 0


@pytest.mark.parametrize("cookie", ["junk", "a.b", ""])
def test_a_bad_session_cookie_is_the_same_as_none(cookie):
    site, client, llm = make([record("r1")], signed_in=False)
    site.cookies.set(SESSION_COOKIE, cookie)
    assert site.get("/run").status_code == 303
    assert post_run(site).status_code == 403
    assert llm.calls == 0


def test_a_session_from_another_secret_is_not_accepted():
    site, _, llm = make([record("r1")], signed_in=False)
    sign_in_as(site, make_login(session_secret="o" * 40))
    assert site.get("/run").status_code == 303
    assert post_run(site).status_code == 403
    assert llm.calls == 0


def test_an_expired_session_is_not_accepted():
    now = [time.time()]
    login = make_login(clock=lambda: now[0])
    site, _, llm = make([record("r1")], login=login, signed_in=False)
    session = Session("ou_ann", "Ann", CSRF, int(now[0]) + 60)
    site.cookies.set(SESSION_COOKIE, login.session_cookie(session))
    assert site.get("/run").status_code == 200
    now[0] += 61
    assert site.get("/run").status_code == 303
    assert post_run(site).status_code == 403


@pytest.mark.parametrize("body", ["", "csrf=", "csrf=wrong", "other=csrf-token"])
def test_post_run_needs_the_csrf_token(body):
    site, client, llm = make([record("r1")])
    response = site.post("/run", content=body, headers={"content-type": "application/x-www-form-urlencoded"})
    assert response.status_code == 403
    assert client.updates == [] and client.downloads == [] and llm.calls == 0


def test_a_csrf_token_in_the_url_does_not_count():
    site, _, llm = make([record("r1")])
    assert site.post("/run", params={"csrf": CSRF}).status_code == 403
    assert llm.calls == 0


def test_the_run_form_carries_the_csrf_token():
    site, *_ = make([record("r1")])
    text = site.get("/run").text
    assert f'name="csrf" value="{CSRF}"' in text
    assert 'action="/run"' in text


def test_the_pages_say_who_is_signed_in_and_offer_sign_out():
    site, *_ = make([record("r1")])
    for text in (site.get("/run").text, site.get("/status").text, post_run(site).text):
        assert "Signed in as Ann" in text
        assert 'action="/logout"' in text


def test_the_signed_in_name_is_escaped():
    site, *_ = make([record("r1")], signed_in=False)
    sign_in_as(site, site.login, name="<script>x</script>")
    text = site.get("/run").text
    assert "<script>x</script>" not in text and "&lt;script&gt;x" in text


def test_signing_out_clears_the_session():
    site, *_ = make([record("r1")], signed_in=False)
    sign_in_through_lark(site)
    page = site.get("/run")
    assert page.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    response = site.post("/logout", content=f"csrf={csrf}",
                         headers={"content-type": "application/x-www-form-urlencoded"})
    assert response.status_code == 200 and "signed out" in response.text.lower()
    assert SESSION_COOKIE in response.headers["set-cookie"] and "Max-Age=0" in response.headers["set-cookie"]
    assert site.get("/run").status_code == 303  # the browser dropped the cookie


def test_signing_out_needs_the_csrf_token_so_another_site_cannot_do_it():
    site, *_ = make([record("r1")])
    assert site.post("/logout").status_code == 403
    assert site.get("/run").status_code == 200


def test_get_logout_does_nothing():
    site, *_ = make([record("r1")])
    assert site.get("/logout").status_code == 405


def sign_in_through_lark(site, lark_next="/run", code="the-code"):
    """Walk the whole flow: /login, Lark's page (skipped), then the callback."""
    start = site.get("/login", params={"next": lark_next})
    assert start.status_code == 303
    target = urlsplit(start.headers["location"])
    query = parse_qs(target.query)
    assert f"{target.scheme}://{target.netloc}{target.path}" == (
        "https://accounts.larksuite.com/open-apis/authen/v1/authorize")
    return site.get("/oauth/callback", params={"code": code, "state": query["state"][0]}), start


def test_the_whole_sign_in_flow_ends_on_the_requested_page_with_a_working_session():
    lark = FakeLark()
    site, _, _ = make([record("r1")], signed_in=False, login=make_login(lark))
    response, start = sign_in_through_lark(site, "/run?prompt=unrelated")

    assert response.status_code == 303
    assert response.headers["location"] == "/run?prompt=unrelated"
    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in cookies if c.startswith(SESSION_COOKIE + "="))
    assert "HttpOnly" in session_cookie and "SameSite=lax" in session_cookie and "Path=/;" in session_cookie
    assert any(c.startswith(LOGIN_COOKIE + "=") and "Max-Age=0" in c for c in cookies)
    login_cookie = next(c for c in start.headers.get_list("set-cookie") if c.startswith(LOGIN_COOKIE + "="))
    assert "HttpOnly" in login_cookie and "Path=/oauth/callback" in login_cookie

    page = site.get("/run", params={"prompt": "unrelated"})
    assert page.status_code == 200 and "Signed in as Ann" in page.text


def test_the_session_cookie_is_secure_when_the_site_is_https():
    login = make_login(redirect_uri="https://example.vercel.app/oauth/callback")
    site, *_ = make([record("r1")], signed_in=False, login=login)
    start = site.get("/login")
    assert "Secure" in start.headers["set-cookie"]


def test_a_member_of_another_organization_gets_no_session():
    site, client, llm = make([record("r1")], signed_in=False, login=make_login(FakeLark(tenant_key="other-org")))
    response, _ = sign_in_through_lark(site)
    assert response.status_code == 403
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert site.get("/run").status_code == 303
    assert post_run(site).status_code == 403
    assert llm.calls == 0 and client.downloads == []


def test_a_callback_with_the_wrong_state_gets_no_session():
    site, *_ = make([record("r1")], signed_in=False)
    site.get("/login")
    response = site.get("/oauth/callback", params={"code": "the-code", "state": "forged"})
    assert response.status_code == 400
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert site.get("/run").status_code == 303


def test_a_callback_from_a_browser_that_did_not_start_the_sign_in_gets_no_session():
    lark = FakeLark()
    victim, *_ = make([record("r1")], signed_in=False, login=make_login(lark))
    attacker, *_ = make([record("r1")], signed_in=False, login=victim.login)
    state = parse_qs(urlsplit(attacker.get("/login").headers["location"]).query)["state"][0]
    # the victim's browser is sent a link carrying the attacker's code and state
    response = victim.get("/oauth/callback", params={"code": "attackers-code", "state": state})
    assert response.status_code == 400
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert lark.requests == []


def test_declining_in_lark_gets_no_session():
    site, *_ = make([record("r1")], signed_in=False)
    response = site.get("/oauth/callback", params={"error": "access_denied", "state": "x"})
    assert response.status_code == 403
    assert SESSION_COOKIE not in response.headers.get("set-cookie", "")


def test_a_login_code_cannot_be_replayed_after_the_attempt_is_finished():
    lark = FakeLark()
    site, *_ = make([record("r1")], signed_in=False, login=make_login(lark))
    start = site.get("/login")
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    assert site.get("/oauth/callback", params={"code": "c", "state": state}).status_code == 303
    # the login cookie was cleared, so the same callback URL no longer works
    assert site.get("/oauth/callback", params={"code": "c", "state": state}).status_code == 400


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example", "/login", "javascript:alert(1)"])
def test_sign_in_cannot_send_you_to_another_site(target):
    site, *_ = make([record("r1")], signed_in=False)
    response, _ = sign_in_through_lark(site, target)
    assert response.headers["location"] == "/run"


def test_the_error_page_does_not_echo_the_url():
    site, *_ = make([record("r1")], signed_in=False)
    response = site.get("/oauth/callback", params={"code": "<script>x</script>", "state": "<b>"})
    assert "<script>x</script>" not in response.text and "<b>" not in response.text


@pytest.mark.parametrize("path, method", [("/run", "get"), ("/status", "get"), ("/login", "get"), ("/run", "post")])
def test_pages_are_not_cached_or_framed(path, method):
    site, *_ = make([record("r1")])
    response = getattr(site, method)(path, **({"content": f"csrf={CSRF}"} if method == "post" else {}))
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"


def test_the_old_key_in_the_url_opens_nothing():
    site, client, llm = make([record("r1")], signed_in=False)
    assert site.get("/run", params={"key": "anything"}).status_code == 303
    assert site.post("/run", params={"key": "anything"}).status_code == 403
    assert llm.calls == 0 and client.updates == []


def test_api_docs_are_not_exposed():
    site, *_ = make([])
    assert site.get("/docs").status_code == 404
    assert site.get("/openapi.json").status_code == 404


# -- confirmation page -------------------------------------------------------


def test_get_run_lists_ticked_rows_and_changes_nothing():
    site, client, llm = make([record("r1"), record("r2", ticked=False), record("r3")])
    response = site.get("/run")

    assert response.status_code == 200
    assert "r1" in response.text and "r3" in response.text and "r2" not in response.text
    assert "Run 2 row(s)" in response.text
    assert 'method="post"' in response.text
    assert client.updates == [] and client.downloads == [] and llm.calls == 0  # a link preview or double click starts nothing


def test_get_run_with_nothing_ticked_has_no_run_button():
    site, *_ = make([record("r1", ticked=False)])
    text = site.get("/run").text
    assert "No rows are ticked" in text
    assert 'name="prompt"' not in text and "row(s)</button>" not in text


def test_links_carry_no_key():
    site, *_ = make([record("r1")])
    for text in (site.get("/run").text, post_run(site).text, site.get("/status").text):
        assert 'href="/run"' in text and 'href="/status"' in text
        assert "key=" not in text


def test_row_data_is_html_escaped():
    site, *_ = make([record("r1", sub_campaign="<script>alert(1)</script>")])
    text = site.get("/run").text
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;" in text


def test_an_unreadable_grid_gives_502_with_the_reason():
    site, *_ = make([], client=DownClient([]))
    response = site.get("/run")
    assert response.status_code == 502
    assert "91403" in response.text


# -- running -----------------------------------------------------------------


def test_post_run_processes_ticked_rows_and_embeds_downloadable_csv():
    site, client, llm = make([record("r1"), record("r2", ticked=False)], llm=CountingLLM("col1,col2\n<v>,2\n"))
    response = post_run(site)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert llm.calls == 1
    assert client.downloads == ["tok-r1"]
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Integrated"
    assert client.records["r1"]["fields"][FIELD_PROCESS] is False
    assert client.records["r1"]["fields"][FIELD_OUTPUT] == [{"file_token": "up1"}]
    assert client.records["r2"]["fields"][FIELD_STATUS] == "Not Processed"
    assert "2026-03-01_r1.csv" in response.text
    assert "data:text/csv;charset=utf-8," in response.text
    uri = response.text.split('href="data:text/csv;charset=utf-8,', 1)[1].split('"', 1)[0]
    assert unquote(uri) == "col1,col2\n<v>,2\n"
    assert "&lt;v&gt;,2" in response.text
    assert "Done: 1 integrated, 0 failed." in response.text
    assert "still ticked" not in response.text
    assert response.text.rstrip().endswith("</html>")


def test_post_run_with_nothing_ticked_says_so():
    site, client, llm = make([record("r1", ticked=False)])
    text = post_run(site).text
    assert "No rows were ticked." in text
    assert client.updates == [] and client.downloads == [] and llm.calls == 0


def test_rows_not_reached_before_the_budget_ends_stay_ticked_and_are_reported():
    site, client, llm = make([record("r1"), record("r2")], budget_seconds=0)
    text = post_run(site).text
    assert llm.calls == 0
    assert "2 row(s) are still ticked" in text
    assert client.records["r1"]["fields"][FIELD_PROCESS] is True


def test_a_failed_row_is_shown_with_its_reason_and_counted():
    site, client, _ = make([record("r1", attachments=None), record("r2")])
    text = post_run(site).text
    assert "no attachment" in text
    assert "Done: 1 integrated, 1 failed." in text
    assert client.records["r1"]["fields"][FIELD_STATUS] == "Failed"


def test_a_run_that_cannot_read_the_grid_says_so_and_releases_the_lock():
    broken = DownClient([])
    site, *_ = make([], client=broken)
    text = post_run(site).text
    assert "Run failed" in text and "91403" in text
    assert "already in progress" not in post_run(site).text


def test_a_second_run_in_the_same_process_is_refused_while_one_is_going():
    llm = BlockingLLM()
    site, client, _ = make([record("r1")], llm=llm)
    other = TestClient(site.app)
    sign_in_as(other, site.login)
    other.csrf = CSRF
    first = {}
    runner = threading.Thread(target=lambda: first.update(text=post_run(site).text))
    runner.start()
    try:
        assert llm.started.wait(5)
        second = post_run(other).text
        assert "already in progress" in second
    finally:
        llm.release.set()
        runner.join(10)

    assert llm.calls == 1
    assert "Done: 1 integrated, 0 failed." in first["text"]
    # once finished, a new run can start again
    client.records["r1"]["fields"][FIELD_PROCESS] = True
    assert "Done: 1 integrated" in post_run(site).text


# -- status page -------------------------------------------------------------


def test_status_lists_processed_rows_from_the_grid():
    site, *_ = make([
        record("r1", ticked=False, status="Integrated", output=[attachment("t", "2026-03-01_r1.csv")]),
        record("r2", ticked=False, status="Failed"),
        record("r3", ticked=False, status="Queued"),
        record("r4", ticked=False, status="Not Processed"),
        record("r5", ticked=False, status=None),
    ])
    text = site.get("/status").text
    assert "r1" in text and "Integrated" in text and "2026-03-01_r1.csv" in text
    assert "r2" in text and "Failed" in text
    assert "r3" in text and "Queued" in text
    assert "r4" not in text and "r5" not in text


def test_status_needs_no_memory_of_an_earlier_request():
    site, client, _ = make([record("r1")])
    post_run(site)
    fresh = TestClient(web.create_app(client, CountingLLM(), site.login, strict_rule_output=False))  # a different instance
    sign_in_as(fresh, site.login)
    assert "Integrated" in fresh.get("/status").text


def test_status_with_nothing_processed():
    site, *_ = make([record("r1", status="Not Processed")])
    assert "No row has been processed yet." in site.get("/status").text


def test_status_escapes_row_data():
    site, *_ = make([record("r1", ticked=False, status="Integrated", sub_campaign="<b>x</b>")])
    text = site.get("/status").text
    assert "<b>x</b>" not in text and "&lt;b&gt;" in text


def test_status_with_an_unreadable_grid_gives_502():
    site, *_ = make([], client=DownClient([]))
    assert site.get("/status").status_code == 502


# -- multi-disposition prompt selector and CSV slicing -----------------------


def test_get_run_renders_disposition_checkboxes_with_rpc_ptp_default():
    site, *_ = make([record("r1")])
    text = site.get("/run").text
    assert 'type="checkbox" name="prompt" value="rpc_ptp" checked' in text
    assert 'type="checkbox" name="prompt" value="claiming_paid">' in text
    assert 'type="checkbox" name="prompt" value="unrelated">' in text


def test_get_run_preselects_prompts_from_query_string():
    site, *_ = make([record("r1")])
    text = site.get("/run", params={"prompt": "claiming_paid,unrelated"}).text
    assert 'type="checkbox" name="prompt" value="rpc_ptp">' in text
    assert 'type="checkbox" name="prompt" value="claiming_paid" checked' in text
    assert 'type="checkbox" name="prompt" value="unrelated" checked' in text


@pytest.mark.parametrize("method", ["get", "post"])
def test_unknown_prompt_returns_400(method):
    site, client, llm = make([record("r1")])
    if method == "get":
        response = site.get("/run", params={"prompt": "does_not_exist"})
    else:
        response = post_run(site, "&prompt=does_not_exist")
    assert response.status_code == 400
    assert "Unknown prompt" in response.text
    assert client.downloads == [] and llm.calls == 0


def test_post_run_uses_selected_form_prompts_and_renders_sliced_downloads():
    captured = []

    class CapturingLLM:
        def generate_csv(self, row_date, sub_campaign, files, *, prompt_text=None):
            captured.append(prompt_text)
            return (
                "Rule Name,Placement Name\n"
                "CLASS_A_CLAIMING_PAID,default_placement\n"
                "CLASS_A_UNRELATED,default_placement\n"
            )

    site, client, *_ = make([record("r1")], llm=CapturingLLM())
    response = post_run(site, "&prompt=claiming_paid&prompt=unrelated")
    assert response.status_code == 200
    assert len(captured) == 1
    assert "CLAIMING_PAID" in captured[0] and "UNRELATED" in captured[0]
    assert "Download CLASS_A_CLAIMING_PAID.csv" in response.text
    assert "Download CLASS_A_UNRELATED.csv" in response.text
    assert "Download All (2026-03-01_r1.csv)" in response.text
    assert client.records["r1"]["fields"][FIELD_OUTPUT] == [
        {"file_token": "up1"},
        {"file_token": "up2"},
    ]


def test_status_reads_latest_outputs_after_rerun():
    site, client, _ = make([record("r1")], llm=CountingLLM("a,b\n1,2\n"))
    post_run(site, "&prompt=rpc_ptp")
    client.records["r1"]["fields"][FIELD_PROCESS] = True
    post_run(site, "&prompt=claiming_paid")
    text = site.get("/status").text
    assert "Integrated" in text
    assert "2026-03-01_r1.csv" in text


# -- configuration and entrypoint --------------------------------------------


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(web, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(web, "client_from_env", lambda: FakeClient([record("r1")]))
    monkeypatch.setattr(web, "llm_from_env", lambda: CountingLLM())
    monkeypatch.setenv("LARK_APP_ID", "cli_test")
    monkeypatch.setenv("LARK_APP_SECRET", "app-secret")
    monkeypatch.setenv("LARK_REDIRECT_URI", REDIRECT_URI)
    monkeypatch.setenv("SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("LARK_TENANT_KEY", TENANT)
    monkeypatch.delenv("LARK_DOMAIN", raising=False)
    monkeypatch.delenv("RUN_BUDGET_SECONDS", raising=False)
    return monkeypatch


def test_app_from_env_builds_a_working_app(env):
    site = TestClient(web.app_from_env(), follow_redirects=False)
    assert site.get("/run").status_code == 303  # not signed in
    sign_in_as(site, LarkLogin(AuthConfig.from_env()))
    assert "Run 1 row(s)" in site.get("/run").text


def test_app_from_env_reads_the_budget(env):
    env.setenv("RUN_BUDGET_SECONDS", "0.5")
    captured = {}
    real = web.create_app
    env.setattr(web, "create_app", lambda *args, **kwargs: captured.update(budget=args[3]) or real(*args, **kwargs))
    web.app_from_env()
    assert captured["budget"] == 0.5


def test_app_from_env_defaults_the_budget(env):
    captured = {}
    real = web.create_app
    env.setattr(web, "create_app", lambda *args, **kwargs: captured.update(budget=args[3]) or real(*args, **kwargs))
    web.app_from_env()
    assert captured["budget"] == web.DEFAULT_BUDGET_SECONDS


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
def test_app_from_env_rejects_a_bad_budget(env, value):
    env.setenv("RUN_BUDGET_SECONDS", value)
    with pytest.raises(ConfigError, match="RUN_BUDGET_SECONDS"):
        web.app_from_env()


@pytest.mark.parametrize("name", ["LARK_REDIRECT_URI", "SESSION_SECRET"])
def test_app_from_env_needs_the_sign_in_settings(env, name):
    env.delenv(name)
    with pytest.raises(ConfigError, match=name):
        web.app_from_env()


def test_app_from_env_refuses_a_weak_session_secret(env):
    env.setenv("SESSION_SECRET", "short")
    with pytest.raises(ConfigError, match="SESSION_SECRET"):
        web.app_from_env()


def test_backend_app_exposes_the_app_that_web_builds(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(web, "app_from_env", lambda: sentinel)
    monkeypatch.delitem(sys.modules, "backend.app", raising=False)
    try:
        assert importlib.import_module("backend.app").app is sentinel
    finally:
        sys.modules.pop("backend.app", None)


# -- RPC + PTP baseline warning ----------------------------------------------


def test_run_page_warns_when_ticked_rows_have_no_rpc_ptp_baseline():
    site, _, _ = make([
        record("r1"),
        record("r2", output=[
            attachment("t1", "2026-03-01_r2_A_RIGHT_PARTY_CONTACT.csv", 10, "text/csv"),
            attachment("t2", "2026-03-01_r2_A_PTP.csv", 10, "text/csv"),
        ]),
    ])
    page = site.get("/run?prompt=follow_up").text
    assert 'id="baseline-warn" class="warn">' in page  # shown: RPC + PTP is not selected
    assert "1 ticked row(s) have no stored RPC + PTP CSV" in page
    assert "Add RPC + PTP" in page


def test_baseline_warning_starts_hidden_when_rpc_ptp_is_selected():
    site, _, _ = make([record("r1")])
    page = site.get("/run?prompt=rpc_ptp&prompt=follow_up").text
    assert 'id="baseline-warn" class="warn" hidden>' in page


def test_no_baseline_warning_when_every_ticked_row_has_a_baseline():
    site, _, _ = make([record("r1", output=[
        attachment("t1", "x_A_RIGHT_PARTY_CONTACT.csv", 10, "text/csv"),
        attachment("t2", "x_A_PTP.csv", 10, "text/csv"),
    ])])
    assert 'id="baseline-warn"' not in site.get("/run?prompt=follow_up").text
