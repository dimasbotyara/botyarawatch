import json
import os
import tempfile
import threading
import time
from config import METADATA_FILE

# _load_metadata/_save_metadata были read-modify-write без блокировки:
# параллельные потоки (скачивания, upload, cleaner, mark_video_watched)
# затирали друг друга и могли испортить metadata.json посреди записи.
_LOCK = threading.RLock()


def _load_metadata():
    if os.path.exists(METADATA_FILE):
        try:
            with open(METADATA_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Испорченный файл или JSON не того типа не должен ронять всё приложение:
            # считаем валидным только словарь метаданных.
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_metadata(data):
    directory = os.path.dirname(METADATA_FILE) or '.'
    os.makedirs(directory, exist_ok=True)
    # Атомарная запись: сначала временный файл в той же папке, затем rename.
    # Краш посреди записи больше не оставит битый JSON, из-за которого
    # раньше терялись все записи кеша.
    fd, tmp_path = tempfile.mkstemp(dir=directory, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, METADATA_FILE)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def find_cached_video(source_url):
    """Ищет видео по исходному URL. Возвращает метаданные или None."""
    if not source_url or not isinstance(source_url, str):
        return None
    with _LOCK:
        metadata = _load_metadata()
        for video_id, info in metadata.items():
            if isinstance(info, dict) and info.get('source_url') == source_url:
                filepath = info.get('filepath', '')
                if filepath and os.path.exists(filepath):
                    return info
    return None


def add_video_to_cache(video_id, title, filepath, source_url=None, duration=None):
    """Добавляет видео в кеш."""
    with _LOCK:
        metadata = _load_metadata()
        metadata[video_id] = {
            'title': title,
            'filepath': filepath,
            'source_url': source_url,
            'duration': duration,
            'downloaded_at': time.time(),
            'watched': False,
            'video_id': video_id
        }
        _save_metadata(metadata)
        return metadata[video_id]


def mark_video_watched(video_id):
    """Помечает видео как просмотренное."""
    with _LOCK:
        metadata = _load_metadata()
        if video_id in metadata:
            metadata[video_id]['watched'] = True
            metadata[video_id]['watched_at'] = time.time()
            _save_metadata(metadata)


def get_all_videos():
    """Возвращает все видео из кеша."""
    with _LOCK:
        metadata = _load_metadata()
        # Удаляем записи о несуществующих файлах
        cleaned = {}
        for vid, info in metadata.items():
            if isinstance(info, dict) and os.path.exists(info.get('filepath', '')):
                cleaned[vid] = info
        if len(cleaned) != len(metadata):
            _save_metadata(cleaned)
        return cleaned


def remove_video_from_cache(video_id):
    """Удаляет видео из кеша и с диска."""
    with _LOCK:
        metadata = _load_metadata()
        if video_id in metadata:
            filepath = metadata[video_id].get('filepath', '') if isinstance(metadata[video_id], dict) else ''
            try:
                if filepath and os.path.isfile(filepath):
                    os.remove(filepath)
            except OSError:
                # Не удаляем запись из метаданных, если файл удалить не
                # получилось: cleaner сможет повторить попытку позже, а
                # одна неудачная запись не должна ронять всю очистку.
                return False
            del metadata[video_id]
            _save_metadata(metadata)
            return True
    return False
