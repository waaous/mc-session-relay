from __future__ import annotations

from pathlib import Path

import pytest

from mc_relay.auth import (
    MC_LOGIN_URL,
    MS_DEVICE_CODE_URL,
    MS_TOKEN_URL,
    SESSION_JOIN_URL,
    XSTS_AUTH_URL,
    ApiError,
    AuthCancelled,
    AuthError,
    AuthManager,
)
from mc_relay.secure_store import TokenStore

from .helpers import FakeHttp, auth_routes

CLIENT_ID = "11111111-1111-4111-8111-111111111111"
OTHER_CLIENT_ID = "22222222-2222-4222-8222-222222222222"
PROFILE_ID = "11223344556677889900aabbccddeeff"


class MutableClock:
    def __init__(self, value: float = 1_800_000_000.0):
        self.value = value

    def __call__(self) -> float:
        return self.value


def _manager(tmp_path: Path, routes: dict, clock: MutableClock | None = None) -> tuple[AuthManager, FakeHttp]:
    clock = clock or MutableClock()
    http = FakeHttp(routes)
    manager = AuthManager(
        TokenStore(tmp_path / "auth.dat"),
        http=http,
        sleep_func=lambda _seconds: None,
        clock=clock,
    )
    return manager, http


def _login(manager: AuthManager, client_id: str = CLIENT_ID):
    device = manager.start_device_flow(client_id)
    return manager.complete_device_login(device, client_id)


def test_device_login_uses_full_official_chain_and_persists_securely(tmp_path: Path) -> None:
    routes = auth_routes(profile_id=PROFILE_ID, profile_name="RelayTester")
    manager, http = _manager(tmp_path, routes)
    device = manager.start_device_flow(CLIENT_ID)
    assert device.user_code == "ABCD-EFGH"
    assert device.verification_uri == "https://www.microsoft.com/link"
    session = manager.complete_device_login(device, CLIENT_ID)

    assert session.profile.id == PROFILE_ID
    assert session.profile.name == "RelayTester"
    assert session.access_token == "mc-access-token-1"
    raw_file = (tmp_path / "auth.dat").read_text(encoding="ascii")
    assert "ms-refresh-token-1" not in raw_file
    assert "mc-access-token-1" not in raw_file
    assert "ms-access-token-1" not in raw_file
    stored = TokenStore(tmp_path / "auth.dat").load()
    assert stored["refresh_token"] == "ms-refresh-token-1"
    assert stored["mc_access_token"] == "mc-access-token-1"
    assert stored["client_id"] == CLIENT_ID

    urls = [call[1] for call in http.calls]
    assert MS_DEVICE_CODE_URL in urls
    assert urls.count(MS_TOKEN_URL) == 1
    device_form = http.calls[0][2]
    assert device_form["client_id"] == CLIENT_ID
    assert "XboxLive.signin" in device_form["scope"]
    assert "offline_access" in device_form["scope"]
    token_form = next(call[2] for call in http.calls if call[1] == MS_TOKEN_URL)
    assert token_form["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
    xbox_call = next(call for call in http.calls if call[1] == "https://user.auth.xboxlive.com/user/authenticate")
    assert xbox_call[2]["body"]["Properties"]["RpsTicket"] == "d=ms-access-token-1"
    mc_call = next(call for call in http.calls if call[1] == MC_LOGIN_URL)
    assert mc_call[2]["body"]["identityToken"] == "XBL3.0 x=userhash;xsts-token"
    profile_call = next(call for call in http.calls if call[1].endswith("/minecraft/profile"))
    assert profile_call[2]["headers"]["Authorization"] == "Bearer mc-access-token-1"


def test_saved_account_reuse_and_client_id_mismatch(tmp_path: Path) -> None:
    manager, http = _manager(tmp_path, auth_routes(profile_id=PROFILE_ID))
    _login(manager)
    calls_after_login = len(http.calls)
    assert manager.has_saved_login() is True
    assert manager.saved_account(CLIENT_ID).name == "RelayTester"
    assert manager.saved_account(OTHER_CLIENT_ID) is None
    session = manager.ensure_session(CLIENT_ID)
    assert session.profile.id == PROFILE_ID
    assert len(http.calls) == calls_after_login  # still-valid token reused
    with pytest.raises(AuthError) as exc_info:
        manager.ensure_session(OTHER_CLIENT_ID)
    assert exc_info.value.requires_login is True
    assert manager.has_saved_login() is True  # old credentials kept for the old client ID


def test_ensure_session_refreshes_expired_token_and_rotates_refresh_token(tmp_path: Path) -> None:
    clock = MutableClock()
    routes = auth_routes(profile_id=PROFILE_ID)
    manager, http = _manager(tmp_path, routes, clock)
    _login(manager)
    clock.value += 86_400 + 10  # beyond the Minecraft access-token lifetime
    http.routes[MS_TOKEN_URL] = {
        "access_token": "ms-access-token-2",
        "refresh_token": "ms-refresh-token-2",
    }
    http.routes[MC_LOGIN_URL] = {"access_token": "mc-access-token-2", "expires_in": 86400}
    session = manager.ensure_session(CLIENT_ID)
    assert session.access_token == "mc-access-token-2"
    stored = TokenStore(tmp_path / "auth.dat").load()
    assert stored["refresh_token"] == "ms-refresh-token-2"
    assert stored["mc_access_token"] == "mc-access-token-2"
    refresh_call = [call for call in http.calls if call[1] == MS_TOKEN_URL][-1]
    assert refresh_call[2]["grant_type"] == "refresh_token"
    assert refresh_call[2]["refresh_token"] == "ms-refresh-token-1"
    assert refresh_call[2]["client_id"] == CLIENT_ID
    xbox_call = [call for call in http.calls if call[1].endswith("user/authenticate")][-1]
    assert xbox_call[2]["body"]["Properties"]["RpsTicket"] == "d=ms-access-token-2"


def test_invalid_refresh_token_clears_store_and_requires_relogin(tmp_path: Path) -> None:
    clock = MutableClock()
    manager, http = _manager(tmp_path, auth_routes(profile_id=PROFILE_ID), clock)
    _login(manager)
    clock.value += 200_000
    http.routes[MS_TOKEN_URL] = ApiError(
        400, {"error": "invalid_grant", "error_description": "refresh token expired"}
    )
    with pytest.raises(AuthError) as exc_info:
        manager.ensure_session(CLIENT_ID)
    assert exc_info.value.requires_login is True
    assert exc_info.value.clear_credentials is True
    assert not (tmp_path / "auth.dat").exists()
    assert manager.saved_account(CLIENT_ID) is None
    with pytest.raises(AuthError) as second:
        manager.ensure_session(CLIENT_ID)
    assert second.value.requires_login is True


def test_xsts_child_account_and_invalid_app_registration_messages(tmp_path: Path) -> None:
    routes = auth_routes()
    routes[XSTS_AUTH_URL] = ApiError(
        401, {"XErr": 2148916238, "Message": "", "Redirect": "https://example.invalid"}
    )
    manager, _ = _manager(tmp_path, routes)
    with pytest.raises(AuthError, match="未成年人") as exc_info:
        _login(manager)
    assert exc_info.value.requires_login is False
    assert not (tmp_path / "auth.dat").exists()

    routes = auth_routes()
    routes[MC_LOGIN_URL] = ApiError(403, {"errorMessage": "Invalid app registration"})
    manager2, _ = _manager(tmp_path / "second", routes)
    with pytest.raises(AuthError, match="Mojang 批准") as exc_info:
        _login(manager2)
    assert exc_info.value.requires_login is True


def test_device_flow_cancel_pending_and_expiry(tmp_path: Path) -> None:
    routes = auth_routes()
    manager, _ = _manager(tmp_path, routes)
    device = manager.start_device_flow(CLIENT_ID)
    cancel = __import__("threading").Event()
    cancel.set()
    with pytest.raises(AuthCancelled):
        manager.complete_device_login(device, CLIENT_ID, cancel_event=cancel)

    routes[MS_TOKEN_URL] = [
        ApiError(400, {"error": "authorization_pending"}),
        {
            "access_token": "ms-access-token-1",
            "refresh_token": "ms-refresh-token-1",
        },
    ]
    routes[MS_DEVICE_CODE_URL]["interval"] = 0
    manager2, http2 = _manager(tmp_path / "second", routes)
    device2 = manager2.start_device_flow(CLIENT_ID)
    session = manager2.complete_device_login(device2, CLIENT_ID)
    assert session.profile.name == "RelayTester"
    assert len([c for c in http2.calls if c[1] == MS_TOKEN_URL]) == 2

    routes[MS_TOKEN_URL] = ApiError(400, {"error": "expired_token"})
    manager3, _ = _manager(tmp_path / "third", routes)
    device3 = manager3.start_device_flow(CLIENT_ID)
    with pytest.raises(AuthError, match="过期"):
        manager3.complete_device_login(device3, CLIENT_ID)


def test_cancel_immediately_after_token_response_does_not_persist(tmp_path: Path) -> None:
    import threading

    routes = auth_routes()
    manager, http = _manager(tmp_path, routes)
    device = manager.start_device_flow(CLIENT_ID)
    cancel = threading.Event()

    def token_response(_payload):
        cancel.set()
        return {
            "access_token": "ms-access-token-1",
            "refresh_token": "ms-refresh-token-1",
        }

    routes[MS_TOKEN_URL] = token_response
    with pytest.raises(AuthCancelled):
        manager.complete_device_login(device, CLIENT_ID, cancel_event=cancel)
    assert not (tmp_path / "auth.dat").exists()
    assert not any(call[1] == "https://user.auth.xboxlive.com/user/authenticate" for call in http.calls)


def test_session_join_rejection_invalidates_mc_token_without_deleting_refresh(tmp_path: Path) -> None:
    manager, http = _manager(tmp_path, auth_routes(profile_id=PROFILE_ID))
    session = _login(manager)
    http.routes[SESSION_JOIN_URL] = ApiError(403, {"errorMessage": "Invalid session"})
    with pytest.raises(AuthError) as exc_info:
        manager.join_server(session, "abc123")
    assert exc_info.value.requires_login is False
    assert (tmp_path / "auth.dat").exists()
    http.routes[MS_TOKEN_URL] = {
        "access_token": "ms-access-token-2",
        "refresh_token": "ms-refresh-token-2",
    }
    refreshed = manager.ensure_session(CLIENT_ID)
    assert refreshed.access_token == "mc-access-token-1"  # static fixture still returns this token
    # The forced refresh must have gone through the token endpoint.
    assert any(call[1] == MS_TOKEN_URL and call[2].get("grant_type") == "refresh_token" for call in http.calls)


def test_logout_clears_encrypted_store_and_memory(tmp_path: Path) -> None:
    manager, _ = _manager(tmp_path, auth_routes(profile_id=PROFILE_ID))
    _login(manager)
    assert (tmp_path / "auth.dat").exists()
    manager.logout()
    assert not (tmp_path / "auth.dat").exists()
    assert manager.saved_account(CLIENT_ID) is None
    with pytest.raises(AuthError):
        manager.ensure_session(CLIENT_ID)


def test_access_token_is_hidden_from_repr(tmp_path: Path) -> None:
    manager, _ = _manager(tmp_path, auth_routes(profile_id=PROFILE_ID))
    session = _login(manager)
    assert "mc-access-token-1" not in repr(session)
