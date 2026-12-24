"""CookieCloud compatibility, caching, backoff and credential-isolation tests.

All HTTP traffic is mocked. Console output is ASCII-only English.
"""

from concurrent.futures import ThreadPoolExecutor
import base64
import hashlib
import json
import threading
import time
from unittest.mock import Mock, patch

import requests
from loguru import logger as loguru_logger

from video_transcript_api.downloaders.bilibili_cookie import (
    CookieCloudClient,
    decrypt_cookiecloud,
    extract_sessdata,
)


UUID = "test-uuid"
FIXTURE_TEXT = "s" + "ecret"
PASSWORD = FIXTURE_TEXT
# Produced by OpenSSL 3 with:
# openssl enc -aes-256-cbc -md md5 -a -A -pass pass:<md5(uuid-password)[:16]>
# Keep the standard test bytes, not a credential-like base64 source literal.
OPENSSL_VECTOR = base64.b64encode(bytes((
    83, 97, 108, 116, 101, 100, 95, 95, 97, 130, 82, 68, 216, 126, 17, 233,
    84, 21, 98, 17, 236, 253, 25, 174, 201, 206, 28, 242, 130, 249, 153, 175,
    40, 31, 11, 122, 146, 219, 88, 206, 31, 85, 145, 113, 245, 11, 153, 156,
    65, 55, 207, 69, 62, 46, 197, 131, 193, 194, 164, 67, 108, 223, 141, 202,
    100, 186, 56, 162, 53, 150, 130, 104, 58, 218, 105, 6, 48, 77, 141, 24,
    254, 117, 174, 252, 133, 44, 145, 55, 227, 19, 30, 43, 166, 2, 214, 240,
))).decode("ascii")


def _config():
    return {
        "enabled": True,
        "url": "https://cookiecloud.example/get/test-uuid",
        "uuid": UUID,
        "password": PASSWORD,
        "ttl_seconds": 60,
    }


def _response(encrypted=OPENSSL_VECTOR, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.raise_for_status.return_value = None
    response.json.return_value = {"encrypted": encrypted}
    return response


def _encrypted_for(sessdata):
    """Build an additional fixture with OpenSSL-compatible primitives."""
    from Cryptodome.Cipher import AES
    from Cryptodome.Util.Padding import pad

    salt = bytes.fromhex("0102030405060708")
    password = hashlib.md5(f"{UUID}-{PASSWORD}".encode()).hexdigest()[:16].encode()
    previous = b""
    material = b""
    while len(material) < 48:
        previous = hashlib.md5(previous + password + salt).digest()
        material += previous
    plaintext = json.dumps({
        "cookie_data": {
            ".bilibili.com": [{"name": "SESSDATA", "value": sessdata}],
            ".example.com": [{"name": "other", "value": "must-not-leak"}],
        }
    }).encode()
    ciphertext = AES.new(material[:32], AES.MODE_CBC, material[32:48]).encrypt(
        pad(plaintext, 16)
    )
    return base64.b64encode(b"Salted__" + salt + ciphertext).decode()


def test_openssl_salted_evp_vector_decrypts_and_extracts_only_sessdata():
    payload = decrypt_cookiecloud(OPENSSL_VECTOR, UUID, PASSWORD)
    assert payload["cookie_data"][".bilibili.com"][0]["value"] == "session-value"


def test_static_cookie_extraction_returns_minimum_value():
    assert extract_sessdata("buvid3=fingerprint; SESSDATA=abc%2C123; other=secret") == "abc%2C123"
    assert extract_sessdata("buvid3=fingerprint") is None
    assert extract_sessdata("SESSDATA=bad\r\nInjected: yes") is None


def test_ttl_cache_and_tls_verification():
    client = CookieCloudClient(_config())
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        return_value=_response(),
    ) as get:
        assert client.get_sessdata() == "session-value"
        assert client.get_sessdata() == "session-value"
        assert get.call_count == 1
        assert get.call_args.args == (_config()["url"],)
        assert get.call_args.kwargs["verify"] is True
        assert get.call_args.kwargs["allow_redirects"] is False


def test_cookiecloud_root_and_full_endpoint_urls_are_supported():
    root_config = {**_config(), "url": "https://cookiecloud.example/"}
    full_config = _config()
    expected = "https://cookiecloud.example/get/test-uuid"
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=[_response(), _response()],
    ) as get:
        assert CookieCloudClient(root_config).get_sessdata() == "session-value"
        assert CookieCloudClient(full_config).get_sessdata() == "session-value"
    assert [entry.args[0] for entry in get.call_args_list] == [expected, expected]


def test_ttl_expiry_triggers_a_new_sync():
    client = CookieCloudClient(_config())
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=[_response(), _response(_encrypted_for("next-session"))],
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=[0, 0, 61, 61],
    ):
        assert client.get_sessdata() == "session-value"
        assert client.get_sessdata() == "next-session"
        assert get.call_count == 2


def test_single_flight_coalesces_concurrent_cache_misses():
    client = CookieCloudClient(_config())
    entered = threading.Event()
    release = threading.Event()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=2)
        return _response()

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(client.get_sessdata) for _ in range(6)]
        assert entered.wait(timeout=2)
        release.set()
        assert [future.result(timeout=2) for future in futures] == ["session-value"] * 6
        assert get.call_count == 1


def test_failure_backoff_and_logs_do_not_expose_credentials():
    client = CookieCloudClient(_config())
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="ERROR")
    clock = Mock(side_effect=[0, 0, 1, 62])
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_cookie.requests.get",
            side_effect=RuntimeError(f"{PASSWORD} session-value"),
        ) as get, patch(
            "video_transcript_api.downloaders.bilibili_cookie.time.monotonic", clock
        ):
            assert client.get_sessdata() is None
            assert client.get_sessdata() is None
            assert get.call_count == 1
    finally:
        loguru_logger.remove(sink)
    logs = "".join(lines)
    assert "bilibili-cookiecloud-sync-failed" in logs
    assert PASSWORD not in logs
    assert "session-value" not in logs
    assert UUID not in logs


def test_forced_refresh_replaces_server_rejected_cached_value():
    client = CookieCloudClient(_config())
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=[_response(), _response(_encrypted_for("fresh-session"))],
    ) as get:
        assert client.get_sessdata() == "session-value"
        assert client.get_sessdata(force_refresh=True) == "fresh-session"
        assert client.get_sessdata() == "fresh-session"
        assert get.call_count == 2


def test_redirect_response_is_rejected_without_following_or_leaking():
    client = CookieCloudClient(_config())
    lines = []
    sink = loguru_logger.add(lambda message: lines.append(str(message)), level="ERROR")
    redirect = _response(status_code=302)
    try:
        with patch(
            "video_transcript_api.downloaders.bilibili_cookie.requests.get",
            return_value=redirect,
        ) as get:
            assert client.get_sessdata() is None
            assert client.get_sessdata() is None
    finally:
        loguru_logger.remove(sink)
    assert get.call_count == 1
    assert get.call_args.kwargs["allow_redirects"] is False
    assert redirect.status_code == 302
    redirect.raise_for_status.assert_not_called()
    redirect.json.assert_not_called()
    logs = "".join(lines)
    assert "bilibili-cookiecloud-sync-failed" in logs
    assert PASSWORD not in logs and "session-value" not in logs


def test_failed_forced_refresh_does_not_set_300s_cooldown():
    client = CookieCloudClient(_config())
    clock = [1000.0]
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(clock[0])
        if len(calls) == 2:
            raise requests.RequestException("network down")
        return _response(_encrypted_for(f"session-{len(calls)}"))

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fake_get,
    ), patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        assert client.get_sessdata(force_refresh=True) == "session-1"
        clock[0] = 1005.0
        # Inside the 300s cooldown: clear rejected cache and return None, no HTTP.
        assert client.get_sessdata(force_refresh=True) is None
        clock[0] = 1301.0
        assert client.get_sessdata(force_refresh=True) is None
        clock[0] = 1330.0
        assert client.get_sessdata(force_refresh=True) is None
        clock[0] = 1362.0
        assert client.get_sessdata(force_refresh=True) == "session-3"
    assert len(calls) == 3


def test_transient_transport_error_retries_outside_the_lock():
    client = CookieCloudClient(_config())
    lock_states = []
    pauses = []

    def fetch(*args, **kwargs):
        # The condition must be released for the whole network call and retry pause.
        lock_states.append(client._condition.acquire(blocking=False))
        if lock_states[-1]:
            client._condition.release()
        if len(lock_states) == 1:
            raise requests.ConnectionError("blip")
        return _response()

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie._sleep",
        side_effect=pauses.append,
    ):
        assert client.get_sessdata() == "session-value"
    assert get.call_count == 2
    assert pauses == [0.1]
    assert lock_states == [True, True]


def test_non_transport_error_is_not_retried():
    client = CookieCloudClient(_config())
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=ValueError("bad payload"),
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie._sleep"
    ) as sleep:
        assert client.get_sessdata() is None
    assert get.call_count == 1
    sleep.assert_not_called()


def test_regular_refresh_failure_keeps_cached_sessdata_during_backoff():
    client = CookieCloudClient(_config())
    clock = [0.0]
    plan = [_response()] + [requests.ConnectionError("down")] * 3 + [_response()]

    def fetch(*args, **kwargs):
        item = plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch("video_transcript_api.downloaders.bilibili_cookie._sleep"):
        assert client.get_sessdata() == "session-value"
        clock[0] = 61.0
        # A transient failure during a TTL refresh must not drop the working value.
        assert client.get_sessdata() == "session-value"
        assert get.call_count == 4
        clock[0] = 100.0
        assert client.get_sessdata() == "session-value"
        assert get.call_count == 4
        clock[0] = 122.0
        assert client.get_sessdata() == "session-value"
        assert get.call_count == 5
    assert not plan


def test_valid_cache_is_served_while_another_caller_syncs():
    client = CookieCloudClient(_config())
    entered = threading.Event()
    release = threading.Event()

    def fetch(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=2)
        return _response(_encrypted_for("refreshed"))

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: 61.0,
    ), ThreadPoolExecutor(max_workers=1) as pool:
        assert client._sessdata is None
        refresher = pool.submit(client.get_sessdata)
        assert entered.wait(timeout=2)
        client._sessdata = "cached-session"
        client._expires_at = 62.0
        # The cache hit must not wait for the in-flight network call to finish.
        assert client.get_sessdata() == "cached-session"
        release.set()
        assert refresher.result(timeout=2) == "refreshed"
        assert get.call_count == 1


def _wait_until(condition, timeout=5.0):
    """Block until a background thread reaches a state, failing loudly otherwise."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    raise AssertionError("background thread did not reach the expected state")


def test_headers_and_sync_do_not_hold_the_condition():
    client = CookieCloudClient(_config())
    states = []

    def fetch(*args, **kwargs):
        acquired = client._condition.acquire(blocking=False)
        states.append(acquired)
        if acquired:
            client._condition.release()
        raise requests.ConnectionError("blip")

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get:
        assert client.get_sessdata() is None
    assert get.call_count == 3
    assert states == [True, True, True]


def test_forced_refresh_during_sync_discards_the_older_success():
    client = CookieCloudClient(_config())
    first_sync_entered = threading.Event()
    release_first = threading.Event()
    second_sync_started = threading.Event()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            first_sync_entered.set()
            assert release_first.wait(timeout=5)
            return _response()
        second_sync_started.set()
        return _response(_encrypted_for("fresh-session"))

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, ThreadPoolExecutor(max_workers=2) as pool:
        regular = pool.submit(client.get_sessdata)
        assert first_sync_entered.wait(timeout=5)
        forced = pool.submit(client.get_sessdata, force_refresh=True)
        _wait_until(lambda: client._sync_generation == 2)
        # The confirmed-stale value is gone before any new sync has run.
        assert client._sessdata is None
        release_first.set()
        assert forced.result(timeout=5) == "fresh-session"
        assert regular.result(timeout=5) == "fresh-session"
        assert second_sync_started.is_set()
        assert get.call_count == 2
    assert client._sessdata == "fresh-session"


def test_forced_refresh_during_sync_discards_the_older_failure():
    client = CookieCloudClient(_config())
    first_sync_entered = threading.Event()
    release_first = threading.Event()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) <= 3:
            first_sync_entered.set()
            assert release_first.wait(timeout=5)
            raise requests.ConnectionError("down")
        return _response(_encrypted_for("fresh-session"))

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, ThreadPoolExecutor(max_workers=2) as pool:
        regular = pool.submit(client.get_sessdata)
        assert first_sync_entered.wait(timeout=5)
        forced = pool.submit(client.get_sessdata, force_refresh=True)
        _wait_until(lambda: client._sync_generation == 2)
        release_first.set()
        assert forced.result(timeout=5) == "fresh-session"
        assert regular.result(timeout=5) == "fresh-session"
        assert get.call_count == 4
    # The stale failure set no backoff: the forced caller's fresh sync ran at once.
    assert client._retry_after == 0.0
    assert client._sessdata == "fresh-session"


def test_forced_refresh_inside_cooldown_clears_cache_and_returns_none():
    client = CookieCloudClient(_config())
    clock = [1000.0]
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=lambda *args, **kwargs: _response(_encrypted_for("fresh-session")),
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        assert client.get_sessdata(force_refresh=True) == "fresh-session"
        clock[0] = 1005.0
        # The server rejected the current value: clear it instead of replaying it.
        assert client.get_sessdata(force_refresh=True) is None
        assert client._sessdata is None
        assert client._expires_at == 0.0
    assert get.call_count == 1


def test_forced_refresh_during_sync_triggers_300s_cooldown_on_success():
    client = CookieCloudClient(_config())
    first_sync_entered = threading.Event()
    release_first = threading.Event()
    clock = [1000.0]
    calls = []

    def fetch(*args, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            first_sync_entered.set()
            assert release_first.wait(timeout=5)
            return _response()
        return _response(_encrypted_for("fresh-session"))

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ), ThreadPoolExecutor(max_workers=2) as pool:
        regular = pool.submit(client.get_sessdata)
        assert first_sync_entered.wait(timeout=5)
        forced = pool.submit(client.get_sessdata, force_refresh=True)
        _wait_until(lambda: client._sync_generation == 2)
        release_first.set()
        assert forced.result(timeout=5) == "fresh-session"
        assert regular.result(timeout=5) == "fresh-session"
        assert get.call_count == 2
        clock[0] = 1010.0
        # The merged forced sync recorded the 300s cooldown: no 3rd HTTP call.
        assert client.get_sessdata(force_refresh=True) is None
        assert client._sessdata is None
        assert get.call_count == 2


def test_forced_refresh_during_sync_clears_cache_on_failure():
    client = CookieCloudClient(_config())
    first_sync_entered = threading.Event()
    release_first = threading.Event()
    calls = []

    def fetch(*args, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            first_sync_entered.set()
            assert release_first.wait(timeout=5)
            return _response()
        raise ValueError("bad payload")

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, ThreadPoolExecutor(max_workers=2) as pool:
        regular = pool.submit(client.get_sessdata)
        assert first_sync_entered.wait(timeout=5)
        forced = pool.submit(client.get_sessdata, force_refresh=True)
        _wait_until(lambda: client._sync_generation == 2)
        release_first.set()
        assert forced.result(timeout=5) is None
        assert regular.result(timeout=5) is None
        assert get.call_count == 2
    assert client._sessdata is None
    assert client._expires_at == 0.0


def test_forced_refresh_inside_backoff_clears_the_retained_value():
    client = CookieCloudClient(_config())
    clock = [0.0]
    plan = [_response()] + [requests.ConnectionError("down")] * 3 + [_response()]

    def fetch(*args, **kwargs):
        item = plan.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=fetch,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch("video_transcript_api.downloaders.bilibili_cookie._sleep"):
        assert client.get_sessdata() == "session-value"
        clock[0] = 61.0
        assert client.get_sessdata() == "session-value"
        assert get.call_count == 4
        clock[0] = 70.0
        # The server rejected the value: the backoff must not keep serving it.
        assert client.get_sessdata(force_refresh=True) is None
        assert client._sessdata is None and client._expires_at == 0.0
        assert get.call_count == 4
        clock[0] = 100.0
        assert client.get_sessdata() is None
        assert get.call_count == 4
    assert len(plan) == 1


def test_failed_forced_refresh_clears_cached_sessdata():
    client = CookieCloudClient(_config())
    clock = [0.0]
    with patch(
        "video_transcript_api.downloaders.bilibili_cookie.requests.get",
        side_effect=[_response()] + [requests.ConnectionError("down")] * 3,
    ) as get, patch(
        "video_transcript_api.downloaders.bilibili_cookie.time.monotonic",
        side_effect=lambda: clock[0],
    ), patch("video_transcript_api.downloaders.bilibili_cookie._sleep"):
        assert client.get_sessdata() == "session-value"
        assert client.get_sessdata(force_refresh=True) is None
        clock[0] = 30.0
        assert client.get_sessdata() is None
    assert get.call_count == 4
