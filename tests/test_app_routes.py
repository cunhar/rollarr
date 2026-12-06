import os
import unittest

os.environ['ROLARR_NO_BACKGROUND'] = '1'

import app as rolarr_app


class TestAppRoutes(unittest.TestCase):
    def setUp(self):
        self.client = rolarr_app.app.test_client()

    def test_index_renders_without_legacy_services(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('NZBgeek', html)
        self.assertIn('Usenet', html)
        self.assertIn('tab-shows', html)
        self.assertIn('tab-movies', html)
        self.assertNotIn('Sonarr Connection', html)
        self.assertNotIn('Radarr Connection', html)
        self.assertNotIn('NZBGet', html)

    def test_api_endpoints_respond(self):
        r_conn = self.client.get('/api/connection-status')
        self.assertEqual(r_conn.status_code, 200)
        data = r_conn.get_json()
        self.assertIn('nzbgeek', data)
        self.assertIn('usenet', data)
        self.assertNotIn('sonarr', data)
        self.assertNotIn('radarr', data)

        r_dl = self.client.get('/api/downloads-status')
        self.assertEqual(r_dl.status_code, 200)
        dl_data = r_dl.get_json()
        self.assertIn('downloads', dl_data)
        self.assertIn('min_free_disk_gb', dl_data)

        r_ag = self.client.get('/api/autograb-status')
        self.assertEqual(r_ag.status_code, 200)
        ag_data = r_ag.get_json()
        self.assertIn('enabled', ag_data)
        self.assertIn('interval_hours', ag_data)
        self.assertIn('status', ag_data)

        r_recent = self.client.get('/api/recently-downloaded')
        self.assertEqual(r_recent.status_code, 200)
        self.assertIn('items', r_recent.get_json())

        r_lib = self.client.get('/api/library')
        self.assertEqual(r_lib.status_code, 200)
        self.assertIn('shows', r_lib.get_json())
        self.assertIn('movies', r_lib.get_json())

    def test_watchers_rendered_on_activity_tab_not_dashboard(self):
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)

        dash_start = html.index('id="panel-dashboard"')
        dash_end = html.index('<!-- /panel-dashboard -->')
        dashboard_html = html[dash_start:dash_end]

        act_start = html.index('id="panel-activity"')
        act_end = html.index('id="panel-config"')
        activity_html = html[act_start:act_end]

        # Watchers removed from dashboard
        self.assertNotIn('Shutdown Watcher', dashboard_html)
        self.assertNotIn('btn-run-poller', dashboard_html)
        self.assertNotIn('btn-run-autograb', dashboard_html)

        # Recently Downloaded placed above Airing This Week calendar on dashboard
        self.assertIn('id="recently-downloaded-container"', dashboard_html)
        self.assertLess(
            dashboard_html.index('id="recently-downloaded-container"'),
            dashboard_html.index('id="calendar-container"'),
        )

        # All background services consolidated into one compact card on activity tab (no watched/watcher wording)
        self.assertIn('Background Services', activity_html)
        self.assertIn('Media Recycler', activity_html)
        self.assertIn('Auto-Grab', activity_html)
        self.assertIn('Downloads &amp; Disk Guard', activity_html)
        self.assertIn('Power Saver', activity_html)
        svc_start = activity_html.index('id="bg-services-section"')
        svc_end = activity_html.index('Activity Log')
        svc_html = activity_html[svc_start:svc_end].lower()
        self.assertNotIn('watched', svc_html)
        self.assertNotIn('watcher', svc_html)

    def test_pwa_manifest_and_service_worker(self):
        r_man = self.client.get('/manifest.json')
        self.assertEqual(r_man.status_code, 200)
        manifest = r_man.get_json()
        self.assertEqual(manifest['display'], 'standalone')
        sizes = {icon['sizes'] for icon in manifest['icons']}
        self.assertIn('192x192', sizes)
        self.assertIn('512x512', sizes)

        r_sw = self.client.get('/sw.js')
        self.assertEqual(r_sw.status_code, 200)
        self.assertEqual(r_sw.headers.get('Service-Worker-Allowed'), '/')

    def test_manual_blocklist_release_endpoint(self):
        guid = 'test-manual-blocklist-guid-123'
        title = 'Show.S01E01.1080p.WEB-DL-GRP'

        r_add = self.client.post('/api/releases/blocklist', json={
            'nzb_guid': guid,
            'nzb_title': title,
        })
        self.assertEqual(r_add.status_code, 200)
        self.assertTrue(r_add.get_json()['blocklisted'])
        self.assertIn(guid, rolarr_app.db.get_blocklisted_guids())

        r_del = self.client.delete('/api/releases/blocklist', json={
            'nzb_guid': guid,
            'nzb_title': title,
        })
        self.assertEqual(r_del.status_code, 200)
        self.assertFalse(r_del.get_json()['blocklisted'])
        self.assertNotIn(guid, rolarr_app.db.get_blocklisted_guids())

    def test_recently_downloaded_deduplicates_shows_and_sorts(self):
        from unittest.mock import patch

        fake_shows = [
            {'id': 1, 'title': 'Dexter: Resurrection', 'year': 2025, 'poster_url': 'http://img/dexter.jpg', 'added_at': '2026-11-20 10:00:00'},
            {'id': 2, 'title': 'Empty Show', 'year': 2024, 'poster_url': '', 'added_at': '2026-11-29 10:00:00'},
        ]
        fake_movies = [
            {'id': 10, 'title': 'Dune: Part Two', 'year': 2024, 'poster_url': 'http://img/dune.jpg', 'file_path': '/movies/dune.mkv', 'added_at': '2026-11-21 10:00:00'},
        ]
        fake_completed = [
            {'media_type': 'episode', 'media_id': 1, 'title': 'Dexter: Resurrection', 'season': 2, 'episode': 5, 'updated_at': '2026-11-30 18:00:00'},
            {'media_type': 'episode', 'media_id': 1, 'title': 'Dexter: Resurrection', 'season': 2, 'episode': 4, 'updated_at': '2026-11-30 17:00:00'},
            {'media_type': 'movie', 'media_id': 10, 'title': 'Dune: Part Two', 'updated_at': '2026-11-30 19:00:00'},
        ]

        with patch.object(rolarr_app.db, 'list_completed_downloads', return_value=fake_completed), \
             patch.object(rolarr_app.db, 'list_shows', return_value=fake_shows), \
             patch.object(rolarr_app.db, 'list_movies', return_value=fake_movies), \
             patch.object(rolarr_app.media_manager, '_scan_show_episode_files_on_disk', side_effect=lambda t: {(2, 4): '/tv/e4.mkv', (2, 5): '/tv/e5.mkv'} if 'Dexter' in t else {}), \
             patch('services.media_manager.os.path.isfile', return_value=True):
            items = rolarr_app.media_manager.get_recently_downloaded(limit=8)

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]['type'], 'movie')
        self.assertEqual(items[0]['title'], 'Dune: Part Two')
        self.assertEqual(items[1]['type'], 'tv')
        self.assertEqual(items[1]['title'], 'Dexter: Resurrection')

    def test_startup_logs_to_activity_log(self):
        from unittest.mock import patch

        with patch.object(rolarr_app.activity_log, 'log_call') as mock_log, \
             patch.object(rolarr_app.plex_poller, 'start') as mock_poller, \
             patch.object(rolarr_app.plex_watcher, 'start') as mock_watcher, \
             patch.object(rolarr_app.usenet_downloader, 'start') as mock_dl, \
             patch.object(rolarr_app.media_manager, 'start_autograb') as mock_ag:
            rolarr_app.start_background_services()

        mock_log.assert_called_once_with('info', 'Rolarr started')
        mock_poller.assert_called_once()
        mock_watcher.assert_called_once()
        mock_dl.assert_called_once()
        mock_ag.assert_called_once()

    def test_power_action_options_and_commands(self):
        from unittest.mock import patch
        from services import plex_watcher

        # Settings UI renders power action dropdown with shutdown, hibernate, sleep
        res = self.client.get('/')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="cfg-PLEX_POWER_ACTION"', html)
        self.assertIn('value="shutdown"', html)
        self.assertIn('value="hibernate"', html)
        self.assertIn('value="sleep"', html)

        # Command builder handles all three actions with and without password
        self.assertEqual(
            plex_watcher._build_power_command('shutdown', ''),
            'sudo shutdown -h now || sudo poweroff',
        )
        self.assertEqual(
            plex_watcher._build_power_command('hibernate', ''),
            'sudo systemctl hibernate || sudo pm-hibernate',
        )
        self.assertEqual(
            plex_watcher._build_power_command('sleep', 'pw'),
            'echo "pw" | sudo -S systemctl suspend || echo "pw" | sudo -S pm-suspend',
        )

        # Dry-run respects configured power action and state exposes power_action
        cfg_values = {
            'PLEX_SHUTDOWN_MODE': 'dry_run',
            'PLEX_POWER_ACTION': 'hibernate',
            'SSH_HOST': '127.0.0.1',
            'SSH_PORT': 22,
            'SSH_USER': 'ricardo',
            'SSH_PASSWORD': '',
            'SSH_KEY_PATH': '',
        }
        with patch.object(plex_watcher, 'get_config', side_effect=lambda k, d=None: cfg_values.get(k, d)):
            ok, msg = plex_watcher._ssh_shutdown()
            self.assertTrue(ok)
            self.assertIn('systemctl hibernate', msg)
            state = plex_watcher.get_state(refresh_live=False)
            self.assertEqual(state['power_action'], 'hibernate')


if __name__ == '__main__':
    unittest.main()
