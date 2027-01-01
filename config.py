import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Папка для скачанных видео
DOWNLOADS_DIR = os.path.join(BASE_DIR, 'downloads')
METADATA_FILE = os.path.join(DOWNLOADS_DIR, 'metadata.json')
CHAT_HISTORY_FILE = os.path.join(BASE_DIR, 'chat_history.json')

# Автоочистка
VIDEO_MAX_AGE_DAYS = 7
VIDEO_WATCHED_AGE_DAYS = 1
CLEANUP_INTERVAL_SECONDS = 3600  # 1 час

# Голосования
VOTE_TIMEOUT_SECONDS = 30
VOTE_COOLDOWN_SECONDS = 60

# Синхронизация
SYNC_INTERVAL_SECONDS = 2
SYNC_THRESHOLD_SECONDS = 0.5

# Heartbeat
HEARTBEAT_INTERVAL_SECONDS = 3
HEARTBEAT_TIMEOUT_SECONDS = 10

# yt-dlp
YTDLP_FORMAT = 'bestvideo[height<=1080]+bestaudio/best[height<=1080]/best'

# Сервер (HOST/PORT можно переопределить переменными окружения,
# например на хостингах, где порт задаётся через PORT)
HOST = os.environ.get('BOTYARA_HOST') or '0.0.0.0'
try:
    PORT = int(os.environ.get('BOTYARA_PORT') or os.environ.get('PORT') or 5000)
except (TypeError, ValueError):
    PORT = 5000

# Раньше секрет был захардкожен в репозитории ('botyarawatch-secret-key-2024') —
# он публичен и ничего толком не защищает. Задавайте свой через окружение;
# если не задан, генерируется случайный на каждый запуск процесса
# (приложение однопроцессное, постоянные сессии ему не нужны).
SECRET_KEY = (
    os.environ.get('BOTYARA_SECRET_KEY')
    or os.environ.get('SECRET_KEY')
    or secrets.token_hex(32)
)

os.makedirs(DOWNLOADS_DIR, exist_ok=True)
