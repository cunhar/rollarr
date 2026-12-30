from unittest.mock import MagicMock, patch

from integrations import nzbgeek


def _resp(code, headers=None):
    r = MagicMock()
    r.status_code = code
    r.headers = headers or {}
    return r


def test_retries_on_429_then_succeeds():
    with patch.object(nzbgeek.requests, "get", side_effect=[_resp(429), _resp(429), _resp(200)]) as g, \
         patch.object(nzbgeek.time, "sleep") as sleep:
        r = nzbgeek._get_with_retry("http://x")
    assert r.status_code == 200
    assert g.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [3, 8]


def test_gives_up_after_max_retries_and_honors_retry_after():
    with patch.object(nzbgeek.requests, "get", return_value=_resp(429, {"Retry-After": "5"})) as g, \
         patch.object(nzbgeek.time, "sleep") as sleep:
        r = nzbgeek._get_with_retry("http://x")
    assert r.status_code == 429
    assert g.call_count == 4
    assert [c.args[0] for c in sleep.call_args_list] == [5.0, 5.0, 5.0]


def test_no_retry_on_403():
    with patch.object(nzbgeek.requests, "get", return_value=_resp(403)) as g, \
         patch.object(nzbgeek.time, "sleep") as sleep:
        nzbgeek._get_with_retry("http://x")
    assert g.call_count == 1
    sleep.assert_not_called()


def test_long_retry_after_pauses_requests_without_retrying():
    import pytest
    nzbgeek._set_blocked_until(0.0)
    try:
        with patch.object(nzbgeek.requests, "get", return_value=_resp(429, {"Retry-After": "1655"})) as g, \
             patch.object(nzbgeek.time, "sleep") as sleep:
            r = nzbgeek._get_with_retry("http://x")
            assert r.status_code == 429
            assert g.call_count == 1
            sleep.assert_not_called()
            # subsequent calls are skipped entirely while the cooldown is active
            with pytest.raises(nzbgeek.requests.exceptions.HTTPError):
                nzbgeek._get_with_retry("http://x")
            assert g.call_count == 1
    finally:
        nzbgeek._set_blocked_until(0.0)
