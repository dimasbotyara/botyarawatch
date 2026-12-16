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
