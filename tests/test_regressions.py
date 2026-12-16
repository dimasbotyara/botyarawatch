import os
import tempfile
import time
import unittest
from unittest.mock import patch

import app as server
from utils import cleaner, video_cache


class SocketRegressionTests(unittest.TestCase):
    def setUp(self):
        server.users.clear()
        server.playlist.clear()
        server.chat_history.clear()
        server.current_video_index = -1
        server.current_time = 0
        server.is_playing = False
        server.paused_by = None
        server.leader_nickname = None
        server.active_vote = None
        server.last_vote_time = 0
        self.save = patch.object(server, 'save_chat_history')
        self.save.start()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            if client.is_connected():
                client.disconnect()
        self.save.stop()

    def join(self, nickname):
        client = server.socketio.test_client(server.app)
        self.clients.append(client)
        client.emit('join', {'nickname': nickname})
        client.get_received()
        return client

    def connect_with_cookie(self, browser_id=None):
        http = server.app.test_client()
        if browser_id is not None:
            http.set_cookie('botyara_uuid', browser_id)
        client = server.socketio.test_client(server.app, flask_test_client=http)
        self.clients.append(client)
        return client

    def test_reload_reclaims_nickname_and_preserves_leader(self):
        old = self.connect_with_cookie('browser-a')
        old.emit('join', {'nickname': 'leader'})
        old.get_received()
        follower = self.join('follower')
        server.active_vote = {'type': 'skip', 'started_by': 'leader',
                              'started_at': time.time(), 'votes_yes': {'leader'},
                              'votes_no': set(), 'required': 2}
        replacement = self.connect_with_cookie('browser-a')
        replacement.emit('join', {'nickname': 'leader'})
        self.assertIn('join_success', [e['name'] for e in replacement.get_received()])
        self.assertIn('session_replaced', [e['name'] for e in old.get_received()])
        self.assertEqual(server.leader_nickname, 'leader')
        self.assertEqual(server.get_online_nicknames().count('leader'), 1)
        self.assertEqual(server.active_vote['votes_yes'], {'leader'})
        old.emit('pause', {'time': 50})
        self.assertNotEqual(server.current_time, 50)
        old.disconnect()
        self.assertEqual(server.leader_nickname, 'leader')

    def test_same_ip_different_browser_cannot_claim_live_nickname(self):
        old = self.connect_with_cookie('browser-a')
        old.emit('join', {'nickname': 'leader'})
        other = self.connect_with_cookie('browser-b')
        other.emit('join', {'nickname': 'leader', 'uuid': 'browser-a'})
        self.assertIn('join_error', [e['name'] for e in other.get_received()])
        self.assertEqual(server.get_online_nicknames(), ['leader'])
        other.emit('join', {'nickname': 'other'})
        self.assertIn('join_success', [e['name'] for e in other.get_received()])

    def test_missing_cookie_does_not_reclaim_live_nickname(self):
        first = self.connect_with_cookie()
        first.emit('join', {'nickname': 'leader'})
        second = self.connect_with_cookie()
        second.emit('join', {'nickname': 'leader'})
        self.assertIn('join_error', [e['name'] for e in second.get_received()])

    def test_expired_session_is_retired_before_new_user_joins(self):
        first = self.connect_with_cookie('browser-a')
        first.emit('join', {'nickname': 'leader'})
        next(iter(server.users.values()))['last_heartbeat'] = 0
        second = self.connect_with_cookie('browser-b')
        second.emit('join', {'nickname': 'leader'})
        self.assertIn('join_success', [e['name'] for e in second.get_received()])
        first.emit('heartbeat')
        self.assertEqual(server.get_online_nicknames(), ['leader'])

    def test_vote_start_is_registered(self):
        leader = self.join('leader')
        follower = self.join('follower')
        follower.emit('vote_start', {'type': 'change_leader', 'target': 'follower'})
        self.assertEqual(server.leader_nickname, 'follower')
        self.assertIsNone(server.active_vote)

    def test_disconnect_transfers_leadership_immediately(self):
        leader = self.join('leader')
        self.join('follower')
        leader.disconnect()
        self.assertEqual(server.leader_nickname, 'follower')
        self.assertEqual(server.get_online_nicknames(), ['follower'])

    def test_pause_resume_preserves_position_for_new_joiners(self):
        leader = self.join('leader')
        leader.emit('pause', {'time': 42})
        self.assertEqual(server.get_state()['current_time'], 42)
        leader.emit('resume', {'time': 43})
        self.assertEqual(server.get_state()['current_time'], 43)

    def test_remove_last_video_allows_new_video_to_start(self):
        leader = self.join('leader')
        leader.emit('playlist_add_local', {'video': {'title': 'one'}})
        leader.emit('playlist_remove', {'index': 0})
        self.assertEqual(server.current_video_index, -1)
        self.assertFalse(server.is_playing)
        leader.emit('playlist_add_local', {'video': {'title': 'two'}})
        self.assertEqual(server.current_video_index, 0)
        self.assertTrue(server.is_playing)


class CacheRegressionTests(unittest.TestCase):
    def test_cache_keys_by_source_url_not_title(self):
        with tempfile.TemporaryDirectory() as directory:
            metadata = os.path.join(directory, 'metadata.json')
            filepath = os.path.join(directory, 'video.mp4')
            open(filepath, 'wb').close()
            with patch.object(video_cache, 'METADATA_FILE', metadata):
                video_cache.add_video_to_cache('id', 'Same title', filepath, source_url='https://example.com/a')
                self.assertIsNotNone(video_cache.find_cached_video('https://example.com/a'))
                self.assertIsNone(video_cache.find_cached_video('https://example.com/b'))

    def test_watched_age_is_measured_from_watching(self):
        now = time.time()
        videos = {'id': {'downloaded_at': now - 6 * 86400, 'watched': True, 'watched_at': now - 60}}
        with patch.object(cleaner, 'get_all_videos', return_value=videos), patch.object(cleaner, 'remove_video_from_cache') as remove:
            cleaner.cleanup_old_videos()
            remove.assert_not_called()
            videos['id']['watched_at'] = now - 2 * 86400
            cleaner.cleanup_old_videos()
            remove.assert_called_once_with('id')


if __name__ == '__main__':
    unittest.main()
