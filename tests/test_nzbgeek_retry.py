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


def test_query_records_error_without_apikey_and_clears_on_success():
    import requests
    nzbgeek.clear_last_error()
    err_resp = _resp(429)
    err_resp.reason = "Too Many Requests"
    err_resp.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "429 Client Error: Too Many Requests for url: https://api.nzbgeek.info/api?apikey=SECRET123",
        response=err_resp,
    )

    with patch.object(nzbgeek, "get_nzbgeek_url", return_value="https://api.nzbgeek.info"), \
         patch.object(nzbgeek, "get_nzbgeek_api_key", return_value="SECRET123"), \
         patch.object(nzbgeek, "_get_with_retry", return_value=err_resp):
        assert nzbgeek._query({"t": "tvsearch"}) == []
    err = nzbgeek.get_last_error()
    assert err == "HTTP 429 Too Many Requests"
    assert "SECRET123" not in err

    ok_resp = _resp(200)
    ok_resp.text = "<rss><channel></channel></rss>"
    ok_resp.raise_for_status.return_value = None
    with patch.object(nzbgeek, "get_nzbgeek_url", return_value="https://api.nzbgeek.info"), \
         patch.object(nzbgeek, "get_nzbgeek_api_key", return_value="SECRET123"), \
         patch.object(nzbgeek, "_get_with_retry", return_value=ok_resp):
        assert nzbgeek._query({"t": "tvsearch"}) == []
    assert nzbgeek.get_last_error() is None


def test_queue_episode_reports_nzbgeek_error_instead_of_no_results():
    from services import media_manager
    show = {"id": 1, "title": "Everwood"}
    with patch.object(media_manager, "episode_exists_on_disk", return_value=False), \
         patch.object(media_manager.db, "has_active_download", return_value=False), \
         patch.object(media_manager, "_get_episode_airdate", return_value=None), \
         patch.object(media_manager, "_get_show_alt_titles", return_value=[]), \
         patch.object(media_manager.nzbgeek, "search_episode", return_value=[]), \
         patch.object(media_manager.nzbgeek, "get_last_error", return_value="HTTP 429 Too Many Requests"):
        ok, msg = media_manager.queue_episode(show, 3, 21)
    assert ok is False
    assert msg == "NZBgeek error for Everwood S03E21: HTTP 429 Too Many Requests"
