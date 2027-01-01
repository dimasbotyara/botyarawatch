import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from flask import (
    Flask, jsonify, make_response, render_template, request,
    send_from_directory,
)
from flask_socketio import SocketIO, emit
from config import (
    HOST, PORT, SECRET_KEY, DOWNLOADS_DIR,
    VOTE_TIMEOUT_SECONDS, VOTE_COOLDOWN_SECONDS,
    HEARTBEAT_TIMEOUT_SECONDS, CHAT_HISTORY_FILE
)
from utils.downloader import VideoDownloader, is_valid_url
from utils.cleaner import start_cleanup_thread
from utils.video_cache import (
    add_video_to_cache, get_all_videos, mark_video_watched,
)

app = Flask(__name__)
app.config['SECRET_KEY'] = SECRET_KEY
# Тот же лимит, что у SocketIO ниже: раньше HTTP-upload был не ограничен,
# и одним запросом можно было забить диск целиком.
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024

ALLOWED_VIDEO_EXTENSIONS = {
    '.mp4', '.webm', '.mov', '.m4v', '.mkv', '.avi',
    '.ogv', '.ogg', '.3gp', '.ts', '.mp3', '.wav', '.flac', '.m4a',
}
MAX_CHAT_HISTORY = 500

socketio = SocketIO(app, async_mode='gevent', cors_allowed_origins="*",
                    max_http_buffer_size=500 * 1024 * 1024)

downloader = VideoDownloader(socketio)

# ========================
# Глобальное состояние
# ========================

users = {}  # sid -> {nickname, uuid, ip, last_heartbeat, online}
playlist = []  # [{video_id, title, filepath, duration, added_by}, ...]
current_video_index = -1
current_time = 0.0
is_playing = False
leader_nickname = None
paused_by = None

# Голосование
active_vote = None  # {type, started_by, started_at, votes_yes: set, votes_no: set, required, timer}
last_vote_time = 0

# Чат
chat_history = []


_chat_lock = threading.RLock()


def load_chat_history():
    global chat_history
    if os.path.exists(CHAT_HISTORY_FILE):
        try:
            with open(CHAT_HISTORY_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Битый файл (не список) раньше ронял приложение на старте:
            # dict[-500:] — TypeError, строка — каша вместо сообщений.
            if isinstance(data, list):
                chat_history = [m for m in data if isinstance(m, dict)][-MAX_CHAT_HISTORY:]
            else:
                chat_history = []
        except (json.JSONDecodeError, OSError):
            chat_history = []


def save_chat_history():
    with _chat_lock:
        try:
            directory = os.path.dirname(CHAT_HISTORY_FILE) or '.'
            # Атомарная запись через временный файл: краш/параллельная
            # запись посреди json.dump больше не испортит историю.
            fd, tmp_path = tempfile.mkstemp(dir=directory, suffix='.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump(chat_history[-MAX_CHAT_HISTORY:], f, ensure_ascii=False)
                os.replace(tmp_path, CHAT_HISTORY_FILE)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except OSError:
            pass


def _append_chat_message(msg):
    """Добавляет сообщение в историю, обрезанную до MAX_CHAT_HISTORY.

    Раньше в памяти история росла без предела (срез до 500 был только
    при записи и загрузке) — долгоживущий сервер ел всё больше памяти.
    """
    with _chat_lock:
        chat_history.append(msg)
        if len(chat_history) > MAX_CHAT_HISTORY:
            del chat_history[:-MAX_CHAT_HISTORY]
        save_chat_history()


load_chat_history()


# ========================
# Валидация входных данных
# ========================

def _payload(data):
    """SocketIO-события могут прийти без данных или не словарём —
    раньше обработчики падали на data.get(...)."""
    return data if isinstance(data, dict) else {}


def _clean_str(value, max_length):
    if not isinstance(value, str):
        return ''
    cleaned = ''.join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7f)
    return cleaned.strip()[:max_length]


def _clean_nickname(raw):
    """Ник вставляется на фронте в innerHTML (шапка, голосование), поэтому
    символы разметки из него вырезаем на сервере в дополнение к
    escapeHtml на клиенте."""
    nick = _clean_str(raw, 20)
    nick = ''.join(ch for ch in nick if ch not in '<>&"\'`')
    return nick.strip()[:20] or 'Anonymous'


def _coerce_time(value):
    """Возвращает float >= 0 или None, если значение не число/не конечное."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or result < 0:
        return None
    return result


def _safe_duration(value):
    coerced = _coerce_time(value)
    if coerced is None:
        return 0
    return min(coerced, 365 * 86400)


def get_online_users():
    """Возвращает список онлайн пользователей."""
    now = time.time()
    online = []
    for user in users.values():
        if (user.get('online', False)
                and now - user.get('last_heartbeat', 0) < HEARTBEAT_TIMEOUT_SECONDS):
            online.append(user)
    return online


def get_online_nicknames():
    return [u['nickname'] for u in get_online_users()]


def get_online_count():
    return len(get_online_users())


def find_sid_by_nickname(nickname):
    now = time.time()
    for sid, user in users.items():
        if (user['nickname'] == nickname and user.get('online', False)
                and now - user.get('last_heartbeat', 0) < HEARTBEAT_TIMEOUT_SECONDS):
            return sid
    return None


def _public_playlist_entry(video):
    """Публичная копия записи плейлиста: только нужные поля, а filepath —
    basename. Раньше всем клиентам рассылался абсолютный путь сервера
    вида /home/user/.../downloads/... вместе с любыми полями, которые
    прислал клиент-добавитель."""
    if not isinstance(video, dict):
        video = {}
    filepath = video.get('filepath', '')
    return {
        'video_id': _clean_str(video.get('video_id'), 64),
        'title': _clean_str(video.get('title'), 200) or '?',
        'filepath': os.path.basename(str(filepath)) if filepath else '',
        'duration': _safe_duration(video.get('duration')),
        'added_by': _clean_str(video.get('added_by'), 20) or '?',
    }


def get_state():
    """Возвращает полное состояние для синхронизации."""
    return {
        'playlist': [_public_playlist_entry(v) for v in playlist],
        'current_video_index': current_video_index,
        'current_time': current_time,
        'is_playing': is_playing,
        'leader': leader_nickname,
        'paused_by': paused_by,
        'users': get_online_nicknames(),
        'active_vote': serialize_vote(),
    }


def serialize_vote():
    if active_vote is None:
        return None
    return {
        'type': active_vote['type'],
        'started_by': active_vote['started_by'],
        'started_at': active_vote['started_at'],
        'votes_yes': list(active_vote['votes_yes']),
        'votes_no': list(active_vote['votes_no']),
        'required': active_vote['required'],
        'timeout': VOTE_TIMEOUT_SECONDS,
        'elapsed': time.time() - active_vote['started_at'],
        'target': active_vote.get('target', None)
    }


def broadcast_state():
    socketio.emit('state_sync', get_state())


def broadcast_users():
    socketio.emit('users_update', {'users': get_online_nicknames()})


def add_system_message(text_ru, text_en):
    msg = {
        'type': 'system',
        'text_ru': text_ru,
        'text_en': text_en,
        'timestamp': time.time()
    }
    _append_chat_message(msg)
    socketio.emit('chat_message', msg)


def transfer_leadership(reason_ru="", reason_en=""):
    """Передаёт лидерство."""
    global leader_nickname, paused_by

    online = get_online_nicknames()
    if not online:
        leader_nickname = None
        return

    # Ищем следующего в плейлисте
    new_leader = None
    if playlist:
        for i in range(len(playlist)):
            idx = (current_video_index + 1 + i) % len(playlist)
            added_by = playlist[idx].get('added_by', '')
            if added_by in online and added_by != leader_nickname:
                new_leader = added_by
                break

    if not new_leader:
        # Берём любого онлайн, кроме текущего лидера
        others = [n for n in online if n != leader_nickname]
        if others:
            new_leader = others[0]
        elif online:
            new_leader = online[0]

    old_leader = leader_nickname
    leader_nickname = new_leader

    # Лидер по факту не сменился (например, остался единственным онлайн) —
    # не объявляем «нового лидера» с тем же именем в чат.
    if leader_nickname and leader_nickname != old_leader:
        if paused_by == old_leader:
            paused_by = None
        add_system_message(
            f"🔄 {reason_ru}Новый лидер: {leader_nickname}",
            f"🔄 {reason_en}New leader: {leader_nickname}"
        )
    broadcast_state()


# ========================
# Heartbeat checker
# ========================

def _recompute_vote_required():
    """Пересчитывает порог голосов по тем, кто сейчас онлайн."""
    if not active_vote:
        return
    online = get_online_nicknames()
    if active_vote['type'] == 'change_leader':
        eligible = [n for n in online if n != leader_nickname]
    else:
        eligible = online
    active_vote['required'] = max(1, math.ceil(len(eligible) / 2))


def _handle_user_gone(nickname):
    """Единая логика ухода пользователя: выход из голосования, сброс
    «paused_by» и передача лидерства. Раньше эта логика была продублирована
    в heartbeat_checker и handle_disconnect — и расходилась."""
    global paused_by
    if paused_by == nickname:
        paused_by = None

    # Пересчёт голосования
    if active_vote:
        active_vote['votes_yes'].discard(nickname)
        active_vote['votes_no'].discard(nickname)
        _recompute_vote_required()
        check_vote_result()

    # Лидер ушёл
    if nickname == leader_nickname:
        transfer_leadership(
            f"Лидер {nickname} отключился. ",
            f"Leader {nickname} disconnected. "
        )


# Сколько держать офлайн-сессию в users (возможность ожить по heartbeat
# после заморозки вкладки), после чего запись удаляется совсем.
_OFFLINE_SESSION_GRACE_SECONDS = 60


def heartbeat_checker():
    while True:
        time.sleep(3)
        now = time.time()
        disconnected = []

        for sid, user in list(users.items()):
            if (not user.get('online', False)
                    and user.get('offline_at')
                    and now - user['offline_at'] > _OFFLINE_SESSION_GRACE_SECONDS):
                # Давно офлайн — запись больше никому не нужна (была утечка
                # записей users на каждый полуоткрытый сокет).
                users.pop(sid, None)
                continue
            was_online = user.get('online', False)
            if was_online and now - user.get('last_heartbeat', 0) >= HEARTBEAT_TIMEOUT_SECONDS:
                user['online'] = False
                user['offline_at'] = now
                disconnected.append(user['nickname'])

        for nickname in disconnected:
            add_system_message(
                f"👻 {nickname} отключился",
                f"👻 {nickname} disconnected"
            )
            _handle_user_gone(nickname)

        if disconnected:
            broadcast_users()
            broadcast_state()


threading.Thread(target=heartbeat_checker, daemon=True).start()


# ========================
# Голосование таймер
# ========================

def vote_timer():
    global active_vote, last_vote_time
    while True:
        time.sleep(1)
        if active_vote:
            elapsed = time.time() - active_vote['started_at']
            if elapsed >= VOTE_TIMEOUT_SECONDS:
                vote = active_vote
                # На случай, если порог фактически уже набран: сначала
                # честно проверяем результат, и только если голосование
                # так и не завершилось — отклоняем по таймауту.
                check_vote_result()
                if active_vote is vote:
                    add_system_message(
                        "⏰ Голосование истекло. Отклонено.",
                        "⏰ Vote timed out. Rejected."
                    )
                    active_vote = None
                    last_vote_time = time.time()
                    broadcast_state()


threading.Thread(target=vote_timer, daemon=True).start()


def check_vote_result():
    global active_vote, last_vote_time, current_video_index, is_playing
    global current_time, paused_by, leader_nickname

    if not active_vote:
        return

    yes = len(active_vote['votes_yes'])
    no = len(active_vote['votes_no'])
    required = active_vote['required']

    total_voters = yes + no

    # Определяем, сколько всего могут голосовать
    if active_vote['type'] == 'change_leader':
        eligible = [n for n in get_online_nicknames() if n != leader_nickname]
    else:
        eligible = get_online_nicknames()

    # Проверяем: прошло ли голосование
    if yes >= required:
        # Принято!
        vote_type = active_vote['type']
        if vote_type == 'skip':
            add_system_message(
                "✅ Голосование за пропуск: принято!",
                "✅ Vote to skip: accepted!"
            )
            # Помечаем пропущенное видео как просмотренное (как в video_ended)
            if 0 <= current_video_index < len(playlist):
                vid = playlist[current_video_index].get('video_id')
                if vid:
                    mark_video_watched(vid)
            # Переключаем на следующее видео
            if playlist and current_video_index < len(playlist) - 1:
                current_video_index += 1
                current_time = 0
                is_playing = True
                paused_by = None
                # Обновляем лидера
                leader_nickname = playlist[current_video_index].get('added_by', leader_nickname)
                if leader_nickname not in get_online_nicknames():
                    transfer_leadership()
            else:
                is_playing = False
                current_time = 0

        elif vote_type == 'change_leader':
            target = active_vote.get('target')
            if target and target in get_online_nicknames():
                old = leader_nickname
                leader_nickname = target
                add_system_message(
                    f"✅ Смена лидера: {old} → {leader_nickname}",
                    f"✅ Leader changed: {old} → {leader_nickname}"
                )
            else:
                add_system_message(
                    "❌ Кандидат в лидеры недоступен.",
                    "❌ Leader candidate unavailable."
                )

        active_vote = None
        last_vote_time = time.time()
        broadcast_state()

    elif eligible and (no >= required or total_voters >= len(eligible)):
        # Отклонено или все проголосовали.
        # (При пустом списке голосующих условие total >= 0 было бы истиной
        # в любой момент и мгновенно отклоняло бы голосование.)
        if yes < required:
            add_system_message(
                "❌ Голосование отклонено.",
                "❌ Vote rejected."
            )
            active_vote = None
            last_vote_time = time.time()
            broadcast_state()


# ========================
# Routes
# ========================

@app.errorhandler(413)
def handle_too_large(_error):
    return jsonify({'error': 'File too large'}), 413


@app.route('/')
def index():
    resp = make_response(render_template('index.html'))
    if 'botyara_uuid' not in request.cookies:
        resp.set_cookie(
            'botyara_uuid', str(uuid.uuid4()),
            max_age=365 * 24 * 3600, path='/', httponly=True, samesite='Lax',
        )
    return resp


@app.route('/video/<path:filename>')
def serve_video(filename):
    # Только файлы видео напрямую из downloads/: раньше отсюда раздавался
    # вообще любой файл папки, включая metadata.json со служебными данными.
    if not filename or filename != os.path.basename(filename) or filename.startswith('.'):
        return jsonify({'error': 'Not found'}), 404
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        return jsonify({'error': 'Not found'}), 404
    if not os.path.isfile(os.path.join(DOWNLOADS_DIR, filename)):
        return jsonify({'error': 'Not found'}), 404
    return send_from_directory(DOWNLOADS_DIR, filename)


@app.route('/upload_local', methods=['POST'])
def upload_local_video():
    """Загрузка локального видео файла."""
    if 'video' not in request.files:
        return jsonify({'error': 'No file'}), 400

    file = request.files['video']
    if not file or not file.filename or not isinstance(file.filename, str):
        return jsonify({'error': 'No filename'}), 400

    # расширение — только из белого списка и в нижнем регистре: раньше
    # принималось любое (сохранялись .html/.svg/.php, которые потом
    # раздавались клиентам с /video/ — готовый stored-XSS).
    # re теперь импортируется наверху файла, а не после использования.
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        return jsonify({'error': 'Unsupported file type'}), 400

    video_id = uuid.uuid4().hex[:12]
    raw_base = os.path.basename(file.filename)
    raw_base = os.path.splitext(raw_base)[0]
    safe_name = re.sub(r'[^\w\s\-\.]', '_', raw_base)[:80].strip(' .') or 'video'
    save_path = os.path.join(DOWNLOADS_DIR, f"{video_id}_{safe_name}{ext}")

    try:
        file.save(save_path)
    except OSError:
        return jsonify({'error': 'Failed to save file'}), 500

    title = _clean_str(raw_base, 200) or safe_name
    add_video_to_cache(video_id, title, save_path, duration=0)

    return jsonify({
        'status': 'ok',
        'video': {
            'video_id': video_id,
            'title': title,
            'filepath': os.path.basename(save_path),
            'duration': 0,
            'filename': os.path.basename(save_path)
        }
    }), 200


# ========================
# SocketIO Events
# ========================

@socketio.on('connect')
def handle_connect():
    pass


@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    user = users.pop(sid, None)
    if not user:
        return
    nickname = user['nickname']
    # Если heartbeat_checker уже объявлял этого пользователя отключившимся
    # (online=False), не объявляем второй раз и не трогаем голосование/лидера
    # повторно — раньше уход фиксировался дважды: 👻 по таймауту и следом 👋
    # по реальному disconnect полуоткрытого сокета.
    if user.get('online', False):
        add_system_message(f"👋 {nickname} отключился", f"👋 {nickname} disconnected")
        _handle_user_gone(nickname)
    broadcast_users()
    broadcast_state()


@socketio.on('join')
def handle_join(data):
    global leader_nickname
    sid = request.sid
    nickname = _clean_nickname(_payload(data).get('nickname', 'Anonymous'))

    # Cookie identifies a browser, not an IP: several people may share an IP.
    browser_id = request.cookies.get('botyara_uuid', '')
    now = time.time()
    previous_sessions = []
    reclaimed_live_session = False
    for old_sid, user in list(users.items()):
        if old_sid == sid:
            continue
        # Ник занят без учёта регистра: 'Alice' и 'alice' — один ник,
        # иначе два человека оказываются «одинаковыми» для лидера/голосов.
        if user['nickname'].casefold() != nickname.casefold():
            continue
        online = user.get('online', False) and now - user.get('last_heartbeat', 0) < HEARTBEAT_TIMEOUT_SECONDS
        same_browser = bool(browser_id and browser_id == user.get('uuid'))
        if online and not same_browser:
            emit('join_error', {'message': 'Nickname taken', 'message_ru': 'Ник занят'})
            return
        if online and same_browser:
            reclaimed_live_session = True
        previous_sessions.append(old_sid)

    # Retire the old socket without treating a page reload as a user leaving.
    for old_sid in previous_sessions:
        users.pop(old_sid, None)
        socketio.emit('session_replaced', to=old_sid)

    users[sid] = {
        'nickname': nickname,
        'uuid': browser_id,
        'ip': request.remote_addr,
        'last_heartbeat': now,
        'online': True
    }

    # Первый пользователь = лидер
    if leader_nickname is None or leader_nickname not in get_online_nicknames():
        leader_nickname = nickname

    # Новый голосующий меняет порог активного голосования
    _recompute_vote_required()

    # «Присоединился» не объявляем только при перезагрузке той же вкладки;
    # если сессия была мёртвой/другой — человек реально зашёл впервые.
    if not reclaimed_live_session:
        add_system_message(
            f"👋 {nickname} присоединился",
            f"👋 {nickname} joined"
        )

    # Отправляем полное состояние новому пользователю
    emit('join_success', {
        'nickname': nickname,
        'state': get_state(),
        'chat_history': chat_history[-200:]
    })

    broadcast_users()
    # Остальным клиентам тоже нужно актуальное состояние (лидер мог
    # смениться именно этим входом) — раньше они узнавали об этом
    # только по следующему случайному state_sync.
    broadcast_state()


@socketio.on('heartbeat')
def handle_heartbeat():
    sid = request.sid
    if sid in users:
        users[sid]['last_heartbeat'] = time.time()
        users[sid]['online'] = True
        users[sid].pop('offline_at', None)


@socketio.on('chat_send')
def handle_chat_send(data):
    sid = request.sid
    if sid not in users:
        return

    text = _payload(data).get('text', '')
    if not isinstance(text, str):
        return
    text = text.strip()[:500]
    if not text:
        return

    msg = {
        'type': 'user',
        'nickname': users[sid]['nickname'],
        'text': text,
        'timestamp': time.time()
    }
    _append_chat_message(msg)
    socketio.emit('chat_message', msg)


@socketio.on('sync_time')
def handle_sync_time(data):
    """Лидер отправляет текущее время."""
    global current_time, is_playing
    sid = request.sid
    if sid not in users:
        return
    if users[sid]['nickname'] != leader_nickname:
        return

    data = _payload(data)
    coerced_time = _coerce_time(data.get('time'))
    if coerced_time is None:
        # Мусорное время ('soon', inf, -5) раньше отравляло состояние
        # и рассинхронизировало всех клиентов.
        return
    current_time = coerced_time
    is_playing = data.get('playing') is True

    socketio.emit('time_update', {
        'time': current_time,
        'playing': is_playing,
        'leader': leader_nickname
    })


@socketio.on('pause')
def handle_pause(data):
    """Любой может ставить на паузу."""
    global is_playing, paused_by, current_time
    sid = request.sid
    if sid not in users:
        return

    data = _payload(data)
    coerced_time = _coerce_time(data.get('time'))
    if coerced_time is not None:
        current_time = coerced_time

    is_playing = False
    paused_by = users[sid]['nickname']

    add_system_message(
        f"⏸ {paused_by} поставил на паузу",
        f"⏸ {paused_by} paused the video"
    )

    socketio.emit('video_pause', {
        'paused_by': paused_by,
        'time': current_time
    })


@socketio.on('resume')
def handle_resume(data):
    """Только лидер может снимать с паузы."""
    global is_playing, paused_by, current_time
    sid = request.sid
    if sid not in users:
        return
    if users[sid]['nickname'] != leader_nickname:
        emit('not_leader')
        return

    data = _payload(data)
    coerced_time = _coerce_time(data.get('time'))
    if coerced_time is not None:
        current_time = coerced_time

    is_playing = True
    paused_by = None

    socketio.emit('video_resume', {
        'time': current_time
    })


@socketio.on('seek')
def handle_seek(data):
    """Только лидер может перематывать."""
    global current_time
    sid = request.sid
    if sid not in users:
        return
    if users[sid]['nickname'] != leader_nickname:
        emit('not_leader')
        return

    coerced_time = _coerce_time(_payload(data).get('time'))
    if coerced_time is None:
        return
    current_time = coerced_time
    socketio.emit('video_seek', {
        'time': current_time
    })


@socketio.on('video_ended')
def handle_video_ended():
    """Видео закончилось — переходим к следующему."""
    global current_video_index, current_time, is_playing, paused_by, leader_nickname
    sid = request.sid
    if sid not in users:
        return
    if users[sid]['nickname'] != leader_nickname:
        return

    # Помечаем текущее видео как просмотренное
    if 0 <= current_video_index < len(playlist):
        vid = playlist[current_video_index].get('video_id')
        if vid:
            mark_video_watched(vid)

    if current_video_index < len(playlist) - 1:
        current_video_index += 1
        current_time = 0
        is_playing = True
        paused_by = None
        leader_nickname = playlist[current_video_index].get('added_by', leader_nickname)
        if leader_nickname not in get_online_nicknames():
            transfer_leadership()
        add_system_message(
            f"▶ Следующее видео: {playlist[current_video_index]['title']}",
            f"▶ Next video: {playlist[current_video_index]['title']}"
        )
    else:
        is_playing = False
        current_time = 0
        add_system_message(
            "🏁 Плейлист окончен!",
            "🏁 Playlist finished!"
        )

    broadcast_state()


def _sanitize_playlist_video(raw, added_by):
    """Приводит клиентское описание видео к доверенной записи плейлиста.

    Раньше словарь клиента добавлялся в плейлист как есть: любой участник
    мог прислать filepath='/etc/passwd', произвольные поля и отрицательную
    длительность, и всё это рассылалось всем клиентам. Теперь:
    - известные video_id берутся целиком из серверного кеша;
    - filepath обязан разрешаться внутрь DOWNLOADS_DIR и быть видео;
    - остаются только белые поля разумной длины.
    Возвращает None, если видео отклонить.
    """
    if not isinstance(raw, dict):
        return None

    video_id = _clean_str(raw.get('video_id'), 64)
    if video_id:
        cached = get_all_videos().get(video_id)
        if cached:
            return {
                'video_id': video_id,
                'title': _clean_str(cached.get('title'), 200) or '?',
                'filepath': os.path.basename(str(cached.get('filepath', ''))),
                'duration': _safe_duration(cached.get('duration')),
                'added_by': added_by,
            }

    filepath_raw = raw.get('filepath', '')
    filepath = ''
    if filepath_raw:
        if not isinstance(filepath_raw, str):
            return None
        downloads_real = os.path.realpath(DOWNLOADS_DIR)
        joined = (filepath_raw if os.path.isabs(filepath_raw)
                  else os.path.join(DOWNLOADS_DIR, filepath_raw))
        resolved = os.path.realpath(joined)
        try:
            inside = os.path.commonpath([resolved, downloads_real]) == downloads_real
        except ValueError:
            inside = False
        if not inside:
            return None
        filename = os.path.basename(resolved)
        if os.path.splitext(filename)[1].lower() not in ALLOWED_VIDEO_EXTENSIONS:
            return None
        filepath = filename

    return {
        'video_id': video_id,
        'title': _clean_str(raw.get('title'), 200) or '?',
        'filepath': filepath,
        'duration': _safe_duration(raw.get('duration')),
        'added_by': added_by,
    }


def _add_video_to_playlist(raw_video, nickname):
    """Общий путь playlist_add_complete / playlist_add_local
    (раньше это были два идентичных дублирующихся обработчика)."""
    global current_video_index, is_playing, leader_nickname

    video = _sanitize_playlist_video(raw_video, nickname)
    if video is None:
        return False

    playlist.append(video)

    add_system_message(
        f"📋 {video['added_by']} добавил: {video['title']}",
        f"📋 {video['added_by']} added: {video['title']}"
    )

    # Если это первое видео — стартуем. Лидером становится добавитель
    # только если текущего лидера нет среди онлайн: раньше любой мог
    # украсть лидерство, добавив первое видео в опустевший плейлист.
    if current_video_index == -1:
        current_video_index = 0
        is_playing = True
        if leader_nickname not in get_online_nicknames():
            leader_nickname = video['added_by']

    broadcast_state()
    return True


@socketio.on('playlist_add_url')
def handle_playlist_add_url(data):
    """Добавление видео по URL (через yt-dlp)."""
    sid = request.sid
    if sid not in users:
        return

    url = _payload(data).get('url', '')
    download_id = str(uuid.uuid4())[:8]
    if not isinstance(url, str) or not is_valid_url(url):
        # Сообщаем об ошибке именно запросившему, иначе его UI навсегда
        # останется в состоянии «загрузка» с запрещённой кнопкой.
        emit('download_progress', {
            'download_id': download_id,
            'status': 'error',
            'message': 'Invalid URL',
        })
        return

    nickname = users[sid]['nickname']

    emit('download_started', {'download_id': download_id, 'url': url.strip()})
    # sid запроса передаётся загрузчику: прогресс и завершение уйдут
    # только ему, а не всем — иначе каждый клиент добавит видео в плейлист.
    downloader.download_video(url.strip(), nickname, download_id, requester_sid=sid)


@socketio.on('playlist_add_complete')
def handle_playlist_add_complete(data):
    """Видео скачано или из кеша — добавляем в плейлист."""
    sid = request.sid
    if sid not in users:
        return
    _add_video_to_playlist(_payload(data).get('video'), users[sid]['nickname'])


@socketio.on('playlist_add_local')
def handle_playlist_add_local(data):
    """Локальное видео уже загружено через HTTP — добавляем в плейлист."""
    sid = request.sid
    if sid not in users:
        return
    _add_video_to_playlist(_payload(data).get('video'), users[sid]['nickname'])


@socketio.on('playlist_remove')
def handle_playlist_remove(data):
    """Удаление из плейлиста (только лидер)."""
    global current_video_index, current_time, is_playing, paused_by
    global leader_nickname, active_vote, last_vote_time
    sid = request.sid
    if sid not in users:
        return
    if users[sid]['nickname'] != leader_nickname:
        return

    index = _payload(data).get('index', -1)
    if isinstance(index, bool) or not isinstance(index, int):
        return
    if 0 <= index < len(playlist):
        was_current = index == current_video_index
        playlist.pop(index)
        if index < current_video_index:
            current_video_index -= 1
        elif was_current:
            current_time = 0
            paused_by = None
            # Голосование о пропуске относилось к удалённому видео
            if active_vote and active_vote['type'] == 'skip':
                active_vote = None
                last_vote_time = time.time()
            if not playlist:
                current_video_index = -1
                is_playing = False
            else:
                if current_video_index >= len(playlist):
                    current_video_index = len(playlist) - 1
                # Лидер следует за теперь-игранным видео, как в video_ended
                next_adder = playlist[current_video_index].get('added_by')
                if next_adder:
                    leader_nickname = next_adder
                if leader_nickname not in get_online_nicknames():
                    transfer_leadership()

        broadcast_state()


@socketio.on('vote_start')
def handle_vote_start(data):
    global active_vote, last_vote_time
    sid = request.sid
    if sid not in users:
        return

    data = _payload(data)
    nickname = users[sid]['nickname']
    vote_type = data.get('type', '')

    if active_vote:
        emit('vote_error', {'message': 'Vote already active', 'message_ru': 'Голосование уже идёт'})
        return

    if time.time() - last_vote_time < VOTE_COOLDOWN_SECONDS:
        remaining = int(VOTE_COOLDOWN_SECONDS - (time.time() - last_vote_time))
        emit('vote_error', {
            'message': f'Cooldown: {remaining}s',
            'message_ru': f'Кулдаун: {remaining} сек'
        })
        return

    if vote_type == 'change_leader':
        if nickname == leader_nickname:
            emit('vote_error', {
                'message': 'Leader cannot start this vote',
                'message_ru': 'Лидер не может начать это голосование'
            })
            return
        eligible = [n for n in get_online_nicknames() if n != leader_nickname]
        target = data.get('target', nickname)
        # Кандидат обязан быть реально онлайн и не быть лидером.
        # Раньше принимался любой мусор ('ghost', словарь, HTML-строка,
        # которая потом вставлялась в innerHTML у всех клиентов), а
        # голосование впустую жгло 30 секунд и кулдаун.
        if (not isinstance(target, str)
                or target == leader_nickname
                or target not in get_online_nicknames()):
            emit('vote_error', {
                'message': 'Leader candidate unavailable',
                'message_ru': 'Кандидат недоступен'
            })
            return
        required = math.ceil(len(eligible) / 2) if eligible else 1
        active_vote = {
            'type': vote_type,
            'started_by': nickname,
            'started_at': time.time(),
            'votes_yes': {nickname},
            'votes_no': set(),
            'required': required,
            'target': target
        }
        add_system_message(
            f"🗳 {nickname} начал голосование за смену лидера на {target}! ({VOTE_TIMEOUT_SECONDS} сек)",
            f"🗳 {nickname} started a vote to change leader to {target}! ({VOTE_TIMEOUT_SECONDS}s)"
        )
    elif vote_type == 'skip':
        # Пропускать нечего — например, при пустом плейлисте
        if not (0 <= current_video_index < len(playlist)):
            emit('vote_error', {
                'message': 'Nothing to skip',
                'message_ru': 'Нечего пропускать'
            })
            return
        online_count = get_online_count()
        required = math.ceil(online_count / 2) if online_count > 0 else 1
        active_vote = {
            'type': vote_type,
            'started_by': nickname,
            'started_at': time.time(),
            'votes_yes': {nickname},
            'votes_no': set(),
            'required': required
        }
        add_system_message(
            f"🗳 {nickname} начал голосование за пропуск! ({VOTE_TIMEOUT_SECONDS} сек)",
            f"🗳 {nickname} started a vote to skip! ({VOTE_TIMEOUT_SECONDS}s)"
        )
    else:
        return

    check_vote_result()
    broadcast_state()


@socketio.on('vote_cast')
def handle_vote_cast(data):
    global active_vote
    sid = request.sid
    if sid not in users or not active_vote:
        return

    nickname = users[sid]['nickname']
    vote = _payload(data).get('vote', '')

    # Только осмысленные голоса: раньше любое значение, не 'yes',
    # засчитывалось как «против» (включая опечатки и мусор).
    if vote not in ('yes', 'no'):
        return

    # Проверяем, может ли голосовать
    if active_vote['type'] == 'change_leader' and nickname == leader_nickname:
        return

    # Уже голосовал?
    if nickname in active_vote['votes_yes'] or nickname in active_vote['votes_no']:
        return

    if vote == 'yes':
        active_vote['votes_yes'].add(nickname)
    else:
        active_vote['votes_no'].add(nickname)

    check_vote_result()
    broadcast_state()


# ========================
# Main
# ========================

def _playlist_protected_ids():
    """Видео из текущего плейлиста нельзя удалять в автоочистке,
    даже если они старые/просмотренные."""
    protected = set()
    for video in playlist:
        if not isinstance(video, dict):
            continue
        if video.get('video_id'):
            protected.add(video['video_id'])
        if video.get('filepath'):
            protected.add(os.path.basename(str(video['filepath'])))
    return protected


if __name__ == '__main__':
    start_cleanup_thread(_playlist_protected_ids)
    print(f"""
    ╔══════════════════════════════════════╗
    ║         botyarawatch                 ║
    ║   http://{HOST}:{PORT}               ║
    ╚══════════════════════════════════════╝
    """)
    socketio.run(app, host=HOST, port=PORT, debug=False)
