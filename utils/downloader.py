import subprocess
import json
import os
import sys
import uuid
import re
import threading
from urllib.parse import urlparse
from config import DOWNLOADS_DIR, YTDLP_FORMAT
from utils.video_cache import find_cached_video, add_video_to_cache


def _yt_dlp_command():
    """Команда yt-dlp через модуль текущего интерпретатора.

    Раньше использовался голый 'yt-dlp' из PATH: если сервер запущен не из
    активированного venv, бинарь не находился и все загрузки падали.
    """
    return [sys.executable, '-m', 'yt_dlp']


def is_valid_url(url):
    """URL должен быть строкой с http/https-схемой.

    Без этой проверки клиент мог передать yt-dlp строку вида '--exec=...'
    или '-o/...', которая была бы разобрана как опция командной строки
    (выполнение команд / запись файлов), а не как URL.
    """
    if not isinstance(url, str):
        return False
    url = url.strip()
    if not url or len(url) > 2000 or any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


class VideoDownloader:
    def __init__(self, socketio):
        self.socketio = socketio
        self.active_downloads = {}
        self._active_lock = threading.Lock()

    def _emit(self, download_id, payload, to=None):
        # Прогресс загрузки должен получать только тот клиент, который её
        # запросил. Раньше события шли broadcast-ом всем подключённым, и
        # КАЖДЫЙ клиент по событию 'complete' добавлял видео в плейлист —
        # одно скачивание создавало столько дублей, сколько людей онлайн.
        data = {'download_id': download_id}
        data.update(payload)
        if to is not None:
            self.socketio.emit('download_progress', data, to=to)
        else:
            self.socketio.emit('download_progress', data)

    def get_video_info(self, url):
        """Получает информацию о видео без скачивания."""
        if not is_valid_url(url):
            return None
        try:
            result = subprocess.run(
                _yt_dlp_command() + ['--dump-json', '--no-download', '--', url.strip()],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                info = json.loads(result.stdout)
                return {
                    'title': info.get('title', 'Unknown'),
                    'duration': info.get('duration', 0),
                    'url': url
                }
        except Exception as e:
            print(f"[Downloader] Error getting info: {e}")
        return None

    def download_video(self, url, added_by, download_id=None, requester_sid=None):
        """Скачивает видео в фоновом потоке."""
        if download_id is None:
            download_id = str(uuid.uuid4())[:8]

        thread = threading.Thread(
            target=self._download_worker,
            args=(url, added_by, download_id, requester_sid),
            daemon=True
        )
        thread.start()
        return download_id

    def _download_worker(self, url, added_by, download_id, requester_sid=None):
        process = None
        try:
            if isinstance(url, str):
                url = url.strip()

            # Получаем инфо
            self._emit(download_id, {
                'status': 'getting_info',
                'message': 'Getting video info...'
            }, to=requester_sid)

            info = self.get_video_info(url)
            if not info:
                self._emit(download_id, {
                    'status': 'error',
                    'message': 'Failed to get video info'
                }, to=requester_sid)
                return

            title = info['title']
            duration = info['duration']

            # Проверяем кеш
            cached = find_cached_video(url)
            if cached:
                self._emit(download_id, {
                    'status': 'cached',
                    'message': 'Video already downloaded!',
                    'video': {
                        'video_id': cached['video_id'],
                        'title': cached['title'],
                        'filepath': cached['filepath'],
                        'duration': cached.get('duration', 0),
                        'added_by': added_by
                    }
                }, to=requester_sid)
                return

            # Скачиваем
            video_id = str(uuid.uuid4())[:12]
            safe_title = re.sub(r'[^\w\s\-\.]', '_', title)[:80] or 'video'
            output_path = os.path.join(DOWNLOADS_DIR, f"{video_id}_{safe_title}.mp4")

            self._emit(download_id, {
                'status': 'downloading',
                'title': title,
                'percent': 0,
                'speed': '',
                'eta': ''
            }, to=requester_sid)

            process = subprocess.Popen(
                _yt_dlp_command() + [
                    '-f', YTDLP_FORMAT,
                    '--merge-output-format', 'mp4',
                    '-o', output_path,
                    '--newline',
                    '--progress',
                    '--', url
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1
            )

            with self._active_lock:
                self.active_downloads[download_id] = process

            if process.stdout is not None:
                for line in process.stdout:
                    line = line.strip()
                    if '[download]' in line and '%' in line:
                        parsed = self._parse_progress(line)
                        if parsed:
                            self._emit(download_id, {
                                'status': 'downloading',
                                'title': title,
                                **parsed
                            }, to=requester_sid)

            process.wait()

            if process.returncode == 0:
                # Ищем выходной файл (yt-dlp может добавить расширение).
                # .part/.ytdl и прочие служебные файлы не годятся.
                actual_path = output_path
                if not (os.path.isfile(actual_path) and os.path.getsize(actual_path) > 0):
                    actual_path = None
                    for f in sorted(os.listdir(DOWNLOADS_DIR)):
                        if not f.startswith(video_id):
                            continue
                        if f.endswith(('.part', '.ytdl', '.temp')) or '.part.' in f:
                            continue
                        candidate = os.path.join(DOWNLOADS_DIR, f)
                        if os.path.isfile(candidate) and os.path.getsize(candidate) > 0:
                            actual_path = candidate
                            break

                if actual_path:
                    add_video_to_cache(
                        video_id, title, actual_path,
                        source_url=url, duration=duration
                    )
                    self._emit(download_id, {
                        'status': 'complete',
                        'message': 'Download complete!',
                        'video': {
                            'video_id': video_id,
                            'title': title,
                            'filepath': actual_path,
                            'duration': duration,
                            'added_by': added_by
                        }
                    }, to=requester_sid)
                else:
                    self._emit(download_id, {
                        'status': 'error',
                        'message': 'Download finished but file not found'
                    }, to=requester_sid)
            else:
                self._emit(download_id, {
                    'status': 'error',
                    'message': 'Download failed'
                }, to=requester_sid)

        except Exception as e:
            self._emit(download_id, {
                'status': 'error',
                'message': str(e)
            }, to=requester_sid)
        finally:
            with self._active_lock:
                self.active_downloads.pop(download_id, None)
            if process is not None and process.poll() is None:
                process.kill()

    def _parse_progress(self, line):
        """Парсит строку прогресса yt-dlp."""
        try:
            percent = 0
            speed = ''
            eta = ''
            size = ''

            # [download]  45.2% of 150.00MiB at 5.00MiB/s ETA 00:16
            m_percent = re.search(r'([\d.]+)%', line)
            if m_percent:
                percent = float(m_percent.group(1))

            m_speed = re.search(r'at\s+([\d.]+\w+/s)', line)
            if m_speed:
                speed = m_speed.group(1)

            m_eta = re.search(r'ETA\s+([\d:]+)', line)
            if m_eta:
                eta = m_eta.group(1)

            m_size = re.search(r'of\s+~?([\d.]+\w+)', line)
            if m_size:
                size = m_size.group(1)

            return {
                'percent': percent,
                'speed': speed,
                'eta': eta,
                'size': size
            }
        except Exception:
            return None
