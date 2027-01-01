"""Regression tests for the bugfix pass (see PR description)."""
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import app as server
from config import DOWNLOADS_DIR
from utils import cleaner, video_cache
from utils.downloader import VideoDownloader, is_valid_url


class BugfixSocketTests(unittest.TestCase):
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

    # --- плейлист: инъекции и абсолютные пути ---

    def test_playlist_rejects_outside_filepath_and_unknown_fields(self):
        leader = self.join('alice')
        leader.emit('playlist_add_local', {'video': {
            'title': 'x', 'filepath': '/etc/passwd', 'video_id': 'hacked',
            'evil': 'DROP', 'duration': -5,
        }})
        self.assertEqual(server.playlist, [])

    def test_playlist_entry_is_sanitized_and_state_hides_absolute_path(self):
        leader = self.join('alice')
        inside = os.path.join(DOWNLOADS_DIR, 'abc123_clip.mp4')
        leader.emit('playlist_add_local', {'video': {
            'title': '  ok title  ', 'filepath': inside,
            'duration': 'not-a-number', 'evil': {'nested': True},
        }})
        self.assertEqual(len(server.playlist), 1)
        entry = server.playlist[0]
        self.assertEqual(entry['filepath'], 'abc123_clip.mp4')
        self.assertNotIn('evil', entry)
        self.assertEqual(entry['duration'], 0)
        # и даже старая запись с абсолютным путём не течёт в state_sync
        server.playlist.append({
            'title': 'old', 'filepath': '/home/user/secret/video.mp4',
            'video_id': 'v', 'duration': 5, 'added_by': 'alice', 'evil': 1,
        })
        state_entry = server.get_state()['playlist'][1]
        self.assertEqual(state_entry['filepath'], 'video.mp4')
        self.assertNotIn('evil', state_entry)

    def test_nonleader_adding_first_video_does_not_steal_leadership(self):
        leader = self.join('alice')
        follower = self.join('bob')
        leader.emit('playlist_add_local', {'video': {'title': 'one'}})
        leader.emit('playlist_remove', {'index': 0})
        self.assertEqual(server.leader_nickname, 'alice')
        follower.emit('playlist_add_local', {'video': {'title': 'two'}})
        self.assertEqual(server.current_video_index, 0)
        self.assertEqual(server.leader_nickname, 'alice')

    def test_remove_current_video_hands_leadership_to_next_adder(self):
        leader = self.join('alice')
        follower = self.join('bob')
        leader.emit('playlist_add_local', {'video': {'title': 'one'}})
        follower.emit('playlist_add_local', {'video': {'title': 'two'}})
        leader.emit('playlist_remove', {'index': 0})
        self.assertEqual(server.current_video_index, 0)
        self.assertEqual(server.leader_nickname, 'bob')

    # --- битые payload-ы не роняют обработчики и не травят состояние ---

    def test_malformed_payloads_do_not_crash_or_poison_state(self):
        leader = self.join('alice')
        leader.emit('join', None)
        leader.emit('join', {'nickname': 123})
        leader.emit('chat_send', None)
        leader.emit('chat_send', {'text': 42})
        leader.emit('sync_time', {'time': 'soon', 'playing': 'yes'})
        self.assertEqual(server.current_time, 0)
        leader.emit('pause', {'time': [1, 2]})
        self.assertEqual(server.current_time, 0)
        self.assertFalse(server.is_playing)
        leader.emit('seek', {'time': -10})
        self.assertEqual(server.current_time, 0)
        leader.emit('playlist_remove', {'index': '0'})
        leader.emit('playlist_add_url', {'url': 123})
        leader.emit('vote_cast', None)
        # все сообщения выше дошли до сервера без исключений

    def test_garbage_vote_is_not_counted_as_no(self):
        leader = self.join('alice')
        follower = self.join('bob')
        third = self.join('carol')
        leader.emit('playlist_add_local', {'video': {'title': 'one'}})
        follower.emit('vote_start', {'type': 'skip'})
        self.assertIsNotNone(server.active_vote)
        third.emit('vote_cast', {'vote': 'banana'})
        self.assertEqual(server.active_vote['votes_no'], set())
        third.emit('vote_cast', {'vote': 'no'})
        self.assertEqual(server.active_vote['votes_no'], {'carol'})

    # --- голосование: валидность цели и предмета ---

    def test_change_leader_requires_online_target(self):
        self.join('alice')
        follower = self.join('bob')
        follower.get_received()
        follower.emit('vote_start', {'type': 'change_leader', 'target': 'ghost'})
        self.assertIsNone(server.active_vote)
        self.assertIn('vote_error', [e['name'] for e in follower.get_received()])
        follower.emit('vote_start', {'type': 'change_leader', 'target': {'x': 1}})
        self.assertIsNone(server.active_vote)

    def test_skip_vote_without_video_is_rejected_without_cooldown(self):
        self.join('alice')
        follower = self.join('bob')
        follower.get_received()
        follower.emit('vote_start', {'type': 'skip'})
        self.assertIsNone(server.active_vote)
        self.assertEqual(server.last_vote_time, 0)
        self.assertIn('vote_error', [e['name'] for e in follower.get_received()])

    # --- ники: регистр и разметка ---

    def test_nickname_uniqueness_is_case_insensitive(self):
        self.join('Alice')
        other = server.socketio.test_client(server.app)
        self.clients.append(other)
        other.emit('join', {'nickname': 'alice'})
        self.assertEqual(server.get_online_nicknames(), ['Alice'])
        self.assertIn('join_error', [e['name'] for e in other.get_received()])

    def test_nickname_markup_chars_are_stripped(self):
        self.join('<img src=x onerror=alert(1)>')
        nick = server.get_online_nicknames()[0]
        for ch in '<>"\'':
            self.assertNotIn(ch, nick)

    # --- join/disconnect/heartbeat ---

    def test_join_broadcasts_state_to_existing_clients(self):
        alice = self.join('alice')
        alice.get_received()
        self.join('bob')
        self.assertIn('state_sync', [e['name'] for e in alice.get_received()])

    def test_disconnect_after_heartbeat_timeout_is_not_announced_twice(self):
        leader = self.join('alice')
        follower = self.join('bob')
        # heartbeat_checker уже «объявил» alice отключившейся
        for user in server.users.values():
            if user['nickname'] == 'alice':
                user['online'] = False
        follower.get_received()
        leader.disconnect()
        names = [e['name'] for e in follower.get_received()]
        self.assertNotIn('chat_message', names)

    def test_transfer_leadership_to_same_person_is_silent(self):
        self.join('alice')
        server.chat_history.clear()  # убрать «alice joined» от самого join
        server.transfer_leadership()
        self.assertEqual(server.leader_nickname, 'alice')
        self.assertEqual(server.chat_history, [])

    # --- загрузка по URL: ошибки только запросившему ---

    def test_playlist_add_url_invalid_url_errors_to_requester(self):
        client = self.join('alice')
        client.emit('playlist_add_url', {'url': '--exec=touch /tmp/pwned'})
        events = client.get_received()
        errors = [e for e in events if e['name'] == 'download_progress']
        self.assertTrue(errors)
        self.assertEqual(errors[-1]['args'][0]['status'], 'error')

    def test_playlist_add_url_passes_requester_sid_to_downloader(self):
        client = self.join('alice')
        with patch.object(server.downloader, 'download_video') as download:
            client.emit('playlist_add_url', {'url': 'https://example.com/watch?v=1'})
            download.assert_called_once()
            self.assertIsNotNone(download.call_kwargs.get('requester_sid')
                                 or (download.call_args.kwargs or {}).get('requester_sid'))


class UploadRouteTests(unittest.TestCase):
    def test_upload_rejects_html_and_serving_rejects_metadata(self):
        http = server.app.test_client()
        resp = http.post('/upload_local', data={
            'video': (io.BytesIO(b'<script>alert(1)</script>'), 'evil.html'),
        }, content_type='multipart/form-data')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(http.get('/video/metadata.json').status_code, 404)
        self.assertEqual(http.get('/video/../config.py').status_code, 404)

    def test_upload_mp4_ok_and_response_hides_absolute_path(self):
        http = server.app.test_client()
        video_id = None
        try:
            resp = http.post('/upload_local', data={
                'video': (io.BytesIO(b'fake-video'), 'my clip.mp4'),
            }, content_type='multipart/form-data')
            self.assertEqual(resp.status_code, 200)
            video = resp.get_json()['video']
            video_id = video['video_id']
            self.assertNotIn('/', video['filepath'])
            self.assertTrue(os.path.isfile(os.path.join(DOWNLOADS_DIR, video['filename'])))
        finally:
            if video_id:
                video_cache.remove_video_from_cache(video_id)


class DownloaderTests(unittest.TestCase):
    def test_is_valid_url(self):
        self.assertTrue(is_valid_url('https://example.com/watch?v=1'))
        self.assertTrue(is_valid_url('http://127.0.0.1:8080/v'))
        for bad in ('--exec=touch /tmp/pwned', '-o/tmp/x', 'ftp://example.com/v',
                    'example.com/no-scheme', '', 123, None, 'https://exa mple.com'):
            self.assertFalse(is_valid_url(bad), bad)

    def test_get_video_info_never_runs_ytdlp_for_option_like_url(self):
        dl = VideoDownloader(Mock())
        with patch('utils.downloader.subprocess.run') as run:
            self.assertIsNone(dl.get_video_info('--version'))
            run.assert_not_called()

    def test_download_progress_is_targeted_to_requester(self):
        class FakeSocketIO:
            def __init__(self):
                self.calls = []

            def emit(self, event, data=None, **kwargs):
                self.calls.append((event, data, kwargs))

        fake = FakeSocketIO()
        dl = VideoDownloader(fake)
        dl.get_video_info = lambda url: None  # test stub
        dl._download_worker('https://example.com/v', 'alice', 'dl1', requester_sid='sid-A')
        self.assertTrue(fake.calls)
        for _event, _data, kwargs in fake.calls:
            self.assertEqual(kwargs.get('to'), 'sid-A')


class CleanerCacheChatTests(unittest.TestCase):
    def test_cleaner_protects_playlist_videos(self):
        now = time.time()
        videos = {'vid1': {
            'downloaded_at': now - 30 * 86400, 'watched': True,
            'watched_at': now - 30 * 86400, 'filepath': '/x/vid1.mp4', 'title': 'old',
        }}
        with patch.object(cleaner, 'get_all_videos', return_value=videos), \
                patch.object(cleaner, 'remove_video_from_cache') as remove:
            cleaner.cleanup_old_videos(protected_ids={'vid1'})
            remove.assert_not_called()
            cleaner.cleanup_old_videos(protected_ids={'vid1.mp4'})
            remove.assert_not_called()
            # без защиты тот же ролик удаляется (поведение прежних тестов)
            cleaner.cleanup_old_videos()
            remove.assert_called_once_with('vid1')

    def test_cleaner_ignores_broken_timestamps(self):
        videos = {'vid1': {'downloaded_at': 'garbage', 'watched': False, 'title': 'x'}}
        with patch.object(cleaner, 'get_all_videos', return_value=videos), \
                patch.object(cleaner, 'remove_video_from_cache') as remove:
            cleaner.cleanup_old_videos()
            remove.assert_not_called()

    def test_cache_survives_wrong_type_metadata_and_concurrent_adds(self):
        with tempfile.TemporaryDirectory() as directory:
            metadata = os.path.join(directory, 'metadata.json')
            with open(metadata, 'w', encoding='utf-8') as f:
                f.write('[1, 2, 3]')  # не словарь — раньше сыпались ошибки ниже
            with patch.object(video_cache, 'METADATA_FILE', metadata):
                self.assertEqual(video_cache.get_all_videos(), {})
                filepath = os.path.join(directory, 'v.mp4')
                open(filepath, 'wb').close()
                threads = []
                import threading

                def add(i):
                    video_cache.add_video_to_cache(f'id{i}', 't', filepath)

                for i in range(20):
                    t = threading.Thread(target=add, args=(i,))
                    threads.append(t)
                    t.start()
                for t in threads:
                    t.join()
                with open(metadata, encoding='utf-8') as f:
                    saved = json.load(f)
                self.assertEqual(len(saved), 20)
                self.assertEqual([f for f in os.listdir(directory) if f.endswith('.tmp')], [])

    def test_chat_history_load_rejects_non_list_file(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as f:
            json.dump({'not': 'a list'}, f)
            path = f.name
        try:
            with patch.object(server, 'CHAT_HISTORY_FILE', path):
                server.load_chat_history()
                self.assertEqual(server.chat_history, [])
        finally:
            os.unlink(path)
            server.chat_history.clear()

    def test_chat_history_in_memory_is_trimmed(self):
        server.chat_history.clear()
        server.chat_history.extend([{'type': 'user'}] * 500)
        with patch.object(server, 'save_chat_history'):
            server._append_chat_message({'type': 'user', 'text': 'last'})
        self.assertEqual(len(server.chat_history), 500)
        self.assertEqual(server.chat_history[-1]['text'], 'last')
        server.chat_history.clear()


class FrontendRegressionTests(unittest.TestCase):
    """Без JS-тестхарнесса хотя бы фиксируем ключевые места маркерами."""

    @staticmethod
    def _read(name):
        path = os.path.join(os.path.dirname(__file__), '..', 'static', 'js', name)
        with open(path, encoding='utf-8') as f:
            return f.read()

    def test_frontend_guards(self):
        self.assertIn("replace(/\"/g, '&quot;')", self._read('playlist.js'))
        self.assertIn('escapeHtml(appState.leader', self._read('app.js'))
        self.assertIn('escapeHtml(vote.target)', self._read('voting.js'))
        self.assertIn('data.download_id !== activeDownloadId', self._read('upload.js'))
        self.assertIn("chatContainer.innerHTML = ''", self._read('socket.js'))
        self.assertIn("nicknameInput.addEventListener('change'", self._read('settings.js'))
        self.assertIn('activeDownloadId = data.download_id', self._read('socket.js'))


if __name__ == '__main__':
    unittest.main()
