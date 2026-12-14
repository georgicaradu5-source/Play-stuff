"""Tests for OAuth 2.0 token lifecycle and callback hardening (issue #41)."""

from __future__ import annotations

import json
import os
import sys
import time
import types
from unittest.mock import MagicMock, patch

import pytest

import auth as auth_mod
from auth import OAuthCallbackHandler, UnifiedAuth
from tests.oauth2_fakes import fake_oauth2_auth
from x_client import XClient


class DummyResp:
    def __init__(self, status: int, payload: dict | None = None):
        self.status_code = status
        self._payload = payload or {}
        self.headers: dict[str, str] = {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            err = Exception(f"{self.status_code} error")
            err.response = self  # type: ignore[attr-defined]
            raise err


# ==================== Token file ====================


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX file permissions")
def test_save_tokens_file_is_private(tmp_path):
    token_file = tmp_path / "tok.json"
    token_file.write_text("{}")
    os.chmod(token_file, 0o644)  # simulate a file written by an older version

    UnifiedAuth(mode="oauth2", token_file=str(token_file))._save_tokens({"access_token": "A"})

    assert (os.stat(token_file).st_mode & 0o777) == 0o600


def test_save_tokens_without_expiry_leaves_expiry_unknown(tmp_path):
    ua = UnifiedAuth(mode="oauth2", token_file=str(tmp_path / "tok.json"))
    ua._save_tokens({"access_token": "A", "refresh_token": "R"})
    assert ua.oauth2_expires_at is None
    assert "expires_at" not in json.loads((tmp_path / "tok.json").read_text())


def test_load_tokens_reads_expiry(tmp_path):
    token_file = tmp_path / "tok.json"
    token_file.write_text(json.dumps({"access_token": "A", "refresh_token": "R", "expires_at": 1234}))
    ua = UnifiedAuth(mode="oauth2", token_file=str(token_file))
    ua._load_tokens()
    assert ua.oauth2_expires_at == 1234.0


# ==================== Automatic refresh ====================


def _auth_with_tokens(tmp_path, expires_at, refresh_token="R"):
    token_file = tmp_path / "tok.json"
    data = {"access_token": "OLD", "expires_at": expires_at}
    if refresh_token:
        data["refresh_token"] = refresh_token
    token_file.write_text(json.dumps(data))
    return UnifiedAuth(mode="oauth2", client_id="cid", token_file=str(token_file)), token_file


def test_expired_token_is_refreshed_and_saved(monkeypatch, tmp_path):
    ua, token_file = _auth_with_tokens(tmp_path, expires_at=time.time() - 10)

    def fake_post(url, data=None, headers=None, auth=None, timeout=None):
        assert data["grant_type"] == "refresh_token"
        assert data["refresh_token"] == "R"
        assert timeout == UnifiedAuth.HTTP_TIMEOUT
        return DummyResp(200, {"access_token": "NEW", "refresh_token": "R2", "expires_in": 7200})

    monkeypatch.setattr(auth_mod, "requests", types.SimpleNamespace(post=fake_post))

    assert ua.get_oauth2_access_token() == "NEW"
    saved = json.loads(token_file.read_text())
    assert saved["access_token"] == "NEW"
    assert saved["refresh_token"] == "R2"
    assert saved["expires_at"] > time.time() + 7000
    # Fresh token is now reused without another refresh
    monkeypatch.setattr(auth_mod, "requests", types.SimpleNamespace(post=MagicMock(side_effect=AssertionError)))
    assert ua.get_oauth2_access_token() == "NEW"


def test_token_about_to_expire_is_refreshed(monkeypatch, tmp_path):
    ua, _ = _auth_with_tokens(tmp_path, expires_at=time.time() + UnifiedAuth.EXPIRY_MARGIN / 2)
    monkeypatch.setattr(
        auth_mod,
        "requests",
        types.SimpleNamespace(post=lambda *a, **k: DummyResp(200, {"access_token": "NEW", "expires_in": 7200})),
    )
    assert ua.get_oauth2_access_token() == "NEW"


def test_valid_token_is_not_refreshed(monkeypatch, tmp_path):
    ua, _ = _auth_with_tokens(tmp_path, expires_at=time.time() + 3600)
    monkeypatch.setattr(auth_mod, "requests", types.SimpleNamespace(post=MagicMock(side_effect=AssertionError)))
    assert ua.get_oauth2_access_token() == "OLD"


def test_expired_token_without_refresh_token_is_returned(monkeypatch, tmp_path):
    ua, _ = _auth_with_tokens(tmp_path, expires_at=time.time() - 10, refresh_token=None)
    monkeypatch.setattr(auth_mod, "requests", types.SimpleNamespace(post=MagicMock(side_effect=AssertionError)))
    assert ua.get_oauth2_access_token() == "OLD"


# ==================== Authorization callback (state check) ====================


def test_callback_records_state():
    handler = OAuthCallbackHandler.__new__(OAuthCallbackHandler)
    handler.path = "/callback?code=abc&state=xyz"
    handler.send_response = MagicMock()
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    handler.wfile = MagicMock()

    handler.do_GET()

    assert OAuthCallbackHandler.auth_code == "abc"
    assert OAuthCallbackHandler.returned_state == "xyz"


def _run_authorize(returned_state_for):
    """Run authorize_oauth2 with a fake callback; returned_state_for(state) decides the echoed state."""
    ua = UnifiedAuth(mode="oauth2", client_id="cid")
    captured = {}

    def fake_open(url):
        captured["state"] = url.split("state=")[1].split("&")[0]

    def fake_handle_request():
        OAuthCallbackHandler.auth_code = "code123"
        OAuthCallbackHandler.returned_state = returned_state_for(captured["state"])

    server = MagicMock()
    server.handle_request.side_effect = fake_handle_request
    with (
        patch("auth.webbrowser.open", side_effect=fake_open),
        patch("auth.HTTPServer", return_value=server),
        patch.object(UnifiedAuth, "_exchange_code", return_value="TOKEN") as exchange,
    ):
        result = ua.authorize_oauth2(["tweet.read"])
    return result, exchange


def test_authorize_accepts_matching_state():
    result, exchange = _run_authorize(lambda state: state)
    assert result == "TOKEN"
    exchange.assert_called_once()


@pytest.mark.parametrize("bad_state", ["forged", None])
def test_authorize_rejects_wrong_or_missing_state(bad_state):
    with pytest.raises(RuntimeError, match="state mismatch"):
        _run_authorize(lambda state: bad_state)


# ==================== XClient uses the OAuth 2.0 token ====================


def test_xclient_sends_oauth2_token_not_oauth1_token(monkeypatch, tmp_path):
    token_file = tmp_path / "tok.json"
    token_file.write_text(json.dumps({"access_token": "OAUTH2", "expires_at": time.time() + 3600}))
    ua = UnifiedAuth(mode="oauth2", client_id="cid", access_token="OAUTH1", token_file=str(token_file))
    seen = {}

    def fake_request(method, url, **kwargs):
        seen["auth"] = kwargs["headers"]["Authorization"]
        return DummyResp(200, {"data": {"id": "1"}})

    monkeypatch.setattr("x_client.request_with_retries", fake_request)
    XClient(ua).get_me()
    assert seen["auth"] == "Bearer OAUTH2"


def test_xclient_refreshes_and_retries_once_on_401(monkeypatch):
    auth = fake_oauth2_auth("OLD", refreshed="NEW")
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append(kwargs["headers"]["Authorization"])
        resp = DummyResp(401 if len(calls) == 1 else 200, {"data": {"id": "1"}})
        resp.raise_for_status()
        return resp

    monkeypatch.setattr("x_client.request_with_retries", fake_request)
    XClient(auth).get_tweet("123")

    assert calls == ["Bearer OLD", "Bearer NEW"]
    assert auth.refresh_calls == 1


def test_xclient_401_without_refresh_token_raises_original_error(monkeypatch):
    auth = fake_oauth2_auth("OLD", refreshed=None)

    def fake_request(method, url, **kwargs):
        DummyResp(401).raise_for_status()

    monkeypatch.setattr("x_client.request_with_retries", fake_request)
    with pytest.raises(Exception, match="401 error"):
        XClient(auth).get_tweet("123")
    assert auth.refresh_calls == 1


def test_xclient_other_errors_do_not_refresh(monkeypatch):
    auth = fake_oauth2_auth("OLD", refreshed="NEW")

    def fake_request(method, url, **kwargs):
        DummyResp(403).raise_for_status()

    monkeypatch.setattr("x_client.request_with_retries", fake_request)
    with pytest.raises(Exception, match="403 error"):
        XClient(auth).get_tweet("123")
    assert auth.refresh_calls == 0


def test_save_tokens_tolerates_chmod_failure(tmp_path):
    ua = UnifiedAuth(mode="oauth2", token_file=str(tmp_path / "tok.json"))
    with patch("auth.os.chmod", side_effect=OSError("not supported")):
        ua._save_tokens({"access_token": "A"})
    assert json.loads((tmp_path / "tok.json").read_text())["access_token"] == "A"


def test_xclient_empty_oauth2_token_is_not_authenticated():
    auth = fake_oauth2_auth("token")
    auth.get_oauth2_access_token = lambda: ""
    with pytest.raises(RuntimeError, match="Not authenticated"):
        XClient(auth)._oauth2_token()
