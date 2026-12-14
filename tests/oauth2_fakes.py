"""Shared fakes for XClient tests that run in OAuth 2.0 mode."""

from __future__ import annotations

import types


def fake_oauth2_auth(token: str | None = "token", refreshed: str | None = None) -> types.SimpleNamespace:
    """Minimal stand-in for UnifiedAuth in OAuth 2.0 mode.

    ``token`` is what get_oauth2_access_token() returns (None means not authorized).
    ``refreshed`` is what refresh_oauth2_token() returns (None means no refresh token).
    """
    auth = types.SimpleNamespace(mode="oauth2", oauth2_access_token=token, refresh_calls=0)

    def get_oauth2_access_token() -> str:
        if not auth.oauth2_access_token:
            raise RuntimeError("No access token available. Run --authorize first.")
        return auth.oauth2_access_token

    def refresh_oauth2_token() -> str:
        auth.refresh_calls += 1
        if refreshed is None:
            raise RuntimeError("No refresh token available. Re-authorize.")
        auth.oauth2_access_token = refreshed
        return refreshed

    auth.get_oauth2_access_token = get_oauth2_access_token
    auth.refresh_oauth2_token = refresh_oauth2_token
    return auth
