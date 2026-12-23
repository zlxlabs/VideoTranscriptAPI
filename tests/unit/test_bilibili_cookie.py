"""CookieCloud compatibility, caching, backoff and credential-isolation tests.

All HTTP traffic is mocked. Console output is ASCII-only English.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading
from unittest.mock import Mock, patch

from loguru import logger as loguru_logger

from video_transcript_api.downloaders.bilibili_cookie import (
    CookieCloudClient,
    decrypt_cookiecloud,
    extract_sessdata,
)


UUID = "test-uuid"
PASSWORD = "secret"  # pragma: allowlist secret -- dummy fixture
# Produced by OpenSSL 3 with:
# openssl enc -aes-256-cbc -md md5 -a -A -pass pass:<md5(uuid-password)[:16]>
# The fixed vector makes this a cross-implementation compatibility check rather
# than encryption and decryption by the same Python helper.
OPENSSL_VECTOR = (
    "U2FsdGVkX19hglJE2H4R6VQVYhHs/Rmuyc4c8oL5ma8oHwt6kttYzh9VkXH1C5mcQTfPRT4u"  # pragma: allowlist secret
    "xYPBwqRDbN+NymS6OKI1loJoOtppBjBNjRj+da78hSyRN+MTHiumAtbw"  # pragma: allowlist secret
)


def _config():
    return {
        "enabled": True,
        "url": "https://cookiecloud.example/get/test-uuid",
        "uuid": UUID,
        "password": PASSWORD,
        "ttl_seconds": 60,
    }


def _response(encrypted=OPENSSL_VECTOR):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"encrypted": encrypted}
    return response


def _encrypted_for(sessdata):
    """Build an additional fixture with OpenSSL-compatible primitives."""
    from Cryptodome.Cipher import AES
    from Cryptodome.Random import get_random_bytes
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
    import base64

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
