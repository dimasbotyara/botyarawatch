import threading
import time
import os
from config import (
    VIDEO_MAX_AGE_DAYS, VIDEO_WATCHED_AGE_DAYS,
    CLEANUP_INTERVAL_SECONDS
)
from utils.video_cache import get_all_videos, remove_video_from_cache


def _valid_timestamp(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def cleanup_old_videos(protected_ids=None):
    """Удаляет старые видео.

    protected_ids — необязательный набор защищённых идентификаторов:
    video_id из кеша ИЛИ basename файла. Видео, которое сейчас находится
    в плейлисте (в том числе проигрывается), удалять нельзя: раньше
    cleaner мог снести файл прямо во время просмотра, и у всех клиентов
    оставалась битая запись плейлиста.
    """
    protected = set(protected_ids or ())
    now = time.time()
    videos = get_all_videos()

    for video_id, info in videos.items():
        if not isinstance(info, dict):
            continue
        if video_id in protected or os.path.basename(info.get('filepath', '')) in protected:
            continue

        downloaded_at = info.get('downloaded_at', 0)
        watched = info.get('watched', False)

        if watched:
            max_age = VIDEO_WATCHED_AGE_DAYS * 86400
            timestamp = info.get('watched_at', downloaded_at)
        else:
            max_age = VIDEO_MAX_AGE_DAYS * 86400
            timestamp = downloaded_at

        # Битая метка времени — не повод удалять файл неизвестно какого возраста.
        if not _valid_timestamp(timestamp):
            continue

        if now - timestamp > max_age:
            try:
                remove_video_from_cache(video_id)
                print(f"[Cleaner] Removed old video: {info.get('title', video_id)}")
            except Exception as e:
                # Одна неудачная запись не должна прерывать очистку остальных.
                print(f"[Cleaner] Failed to remove {video_id}: {e}")


def start_cleanup_thread(protected_ids_provider=None):
    """Запускает фоновый поток автоочистки.

    protected_ids_provider — callable, возвращающий актуальный набор
    защищённых video_id/basename (например, видео из текущего плейлиста).
    """
    def loop():
        while True:
            try:
                protected = None
                if protected_ids_provider is not None:
                    try:
                        protected = protected_ids_provider()
                    except Exception:
                        protected = None
                cleanup_old_videos(protected)
            except Exception as e:
                print(f"[Cleaner] Error: {e}")
            time.sleep(CLEANUP_INTERVAL_SECONDS)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    print("[Cleaner] Background cleanup thread started")
