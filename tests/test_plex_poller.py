from unittest.mock import MagicMock, patch

from services import plex_poller


def test_has_active_plex_sessions_true_when_playing():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {'MediaContainer': {'size': 1, 'Metadata': [{'ratingKey': '1688'}]}}
    mock_resp.raise_for_status.return_value = None

    with patch.object(plex_poller, 'get_plex_credentials', return_value=('http://plex:32400', 'tok')), \
         patch.object(plex_poller.requests, 'get', return_value=mock_resp):
        assert plex_poller._has_active_plex_sessions() is True


def test_has_active_plex_sessions_false_when_idle():
    mock_resp = MagicMock()
    mock_resp.json.return_value = {'MediaContainer': {'size': 0}}
    mock_resp.raise_for_status.return_value = None

    with patch.object(plex_poller, 'get_plex_credentials', return_value=('http://plex:32400', 'tok')), \
         patch.object(plex_poller.requests, 'get', return_value=mock_resp):
        assert plex_poller._has_active_plex_sessions() is False


def test_execute_poll_defers_cleanup_when_plex_stream_active():
    watched = [{'type': 'episode', 'ratingKey': '1687', 'grandparentTitle': 'Everwood', 'parentIndex': 1, 'index': 19}]

    with patch.object(plex_poller, 'get_plex_credentials', return_value=('http://plex:32400', 'tok')), \
         patch.object(plex_poller, 'get_jellyfin_credentials', return_value=(None, None)), \
         patch.object(plex_poller, 'sync_plex_watchlist'), \
         patch.object(plex_poller, '_fetch_all_watched_from_library', return_value=watched), \
         patch.object(plex_poller, '_has_active_plex_sessions', return_value=True), \
         patch.object(plex_poller, '_process_episode') as mock_process, \
         patch.object(plex_poller, '_plex_delete_item') as mock_delete, \
         patch.object(plex_poller, '_activity_log'):
        processed = plex_poller._execute_poll()

    assert processed == 0
    mock_process.assert_not_called()
    mock_delete.assert_not_called()


def test_execute_poll_processes_cleanup_when_plex_idle():
    watched = [{'type': 'episode', 'ratingKey': '1687', 'grandparentTitle': 'Everwood', 'parentIndex': 1, 'index': 19}]

    with patch.object(plex_poller, 'get_plex_credentials', return_value=('http://plex:32400', 'tok')), \
         patch.object(plex_poller, 'get_jellyfin_credentials', return_value=(None, None)), \
         patch.object(plex_poller, 'sync_plex_watchlist'), \
         patch.object(plex_poller, '_fetch_all_watched_from_library', return_value=watched), \
         patch.object(plex_poller, '_has_active_plex_sessions', return_value=False), \
         patch.object(plex_poller, '_process_episode', return_value=('success', 'processed')) as mock_process, \
         patch.object(plex_poller, 'get_config', return_value=0), \
         patch.object(plex_poller, 'save_config'), \
         patch.object(plex_poller, '_activity_log'):
        processed = plex_poller._execute_poll()

    assert processed == 1
    mock_process.assert_called_once()


def test_nzbgeek_proxy_from_env(monkeypatch):
    from integrations import nzbgeek
    monkeypatch.setenv('NZBGEEK_PROXY', 'http://nzbproxy:8888')
    assert nzbgeek.get_nzbgeek_proxies() == {'http': 'http://nzbproxy:8888', 'https': 'http://nzbproxy:8888'}
    monkeypatch.delenv('NZBGEEK_PROXY')
    monkeypatch.setattr(nzbgeek, 'get_config', lambda *a, **k: '')
    assert nzbgeek.get_nzbgeek_proxies() is None
