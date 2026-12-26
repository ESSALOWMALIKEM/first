"""TikTok we YouTube wideo ýükleýji Telegram boty (ýeke faýl).

Render web service (webhook) + Render Postgres.
Videolar saklanmaz: YouTube dosyası geçici klasöre iner, gönderilir gönderilmez silinir.

DİKKAT: Bu dosyada bot token ve veritabanı şifresi var. GitHub reposu PRIVATE olmalı.
"""
import contextlib
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sysconfig
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import psycopg
import requests
import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

try:
    import yt_dlp
except ImportError:  # Build Command güncellenmediyse TikTok yine çalışsın
    yt_dlp = None

# ====================== AYARLAR ======================
TOKEN = "8988720331:AAEdH-TPb7sXwxRnkHuvOPI32YPK8f5qau0"
DATABASE_URL = ("postgresql://userghost:igNXGfDat91eXOGXGIvO5FPZPC2Wed49"
                "@dpg-dco1di7lk1mc73dgq1c0-a.oregon-postgres.render.com/dbauthor"
                "?sslmode=require")
ADMIN_ID = 8136252664
ADMIN_PASSWORD = "0000"
DAILY_LIMIT = 20                    # admin /setlimit ile değiştirebilir
TZ = timezone(timedelta(hours=5))   # Türkmenistan: limit gece 00:00'da sıfırlanır
ADMIN_SESSION = 12 * 3600           # şifre kaç saniye geçerli
# =====================================================

# ====================== TEKSTLER =====================
WELCOME = (
    "👋 Salam, {name}!\n\n"
    "Men TikTok we YouTube wideolaryny ýüklemäge kömek edýän bot.\n\n"
    "📎 Maňa wideonyň linkini iberiň, soňra hilini saýlaň:\n"
    "• TikTok — watermarksyz SD / HD, suratlar, MP3\n"
    "• YouTube — 144p–1080p ýa-da diňe ses\n\n"
    "📊 Gündelik limit: {limit} ýükleme\n"
    "/limit — galan limit\n"
    "/id — ID belgiňiz"
)
USER_HELP = (
    "ℹ️ Nähili ulanmaly:\n"
    "1. TikTok ýa-da YouTube linkini iberiň\n"
    "2. Hilini saýlaň\n"
    "3. Wideony alyň 🎉\n\n"
    "/start — başlamak\n"
    "/limit — galan limit\n"
    "/id — ID belgiňiz\n"
    "/help — kömek"
)
ADMIN_HELP = (
    "❓ Ähli komandalar\n\n"
    "👤 Ulanyjy:\n"
    "/start — boty başlatmak\n"
    "/help — kömek\n"
    "/limit — galan limit\n"
    "/id — ID belgisi\n\n"
    "🛠 Admin:\n"
    "/admin — admin paneli\n"
    "/stats — statistika\n"
    "/users — soňky ulanyjylar\n"
    "/user ID — ulanyjy barada maglumat\n"
    "/plus 10 ID — goşmaça limit bermek\n"
    "/setlimit 20 — gündelik limiti üýtgetmek\n"
    "/ban ID — bloklamak\n"
    "/unban ID — blokdan çykarmak\n"
    "/broadcast — hemmelere habar ibermek\n"
    "/cancel — häzirki amaly ýatyrmak\n"
    "/cookies — YouTube cookies ýüklemek\n"
    "/delcookies — cookies aýyrmak\n"
    "/logout — panelden çykmak"
)
SEND_LINK = "🔗 Maňa TikTok ýa-da YouTube linkini iberiň."
BANNED = "⛔ Siz bu botda bloklandyňyz."
ASK_PASSWORD = "🔐 Admin parolyny ýazyň:"
TIKTOK_FAIL = "❌ Wideony alyp bolmady. Linkiň dogrudygyny we wideonyň açykdygyny barlaň."
DB_DOWN = "❌ Maglumat bazasy häzir işlänok."

USER_COMMANDS = [
    {"command": "start", "description": "Başlamak"},
    {"command": "help", "description": "Kömek"},
    {"command": "limit", "description": "Galan limit"},
    {"command": "id", "description": "ID belgiňiz"},
]
ADMIN_MENU = USER_COMMANDS + [
    {"command": "admin", "description": "Admin paneli"},
    {"command": "stats", "description": "Statistika"},
    {"command": "broadcast", "description": "Hemmelere habar"},
    {"command": "plus", "description": "Goşmaça limit"},
    {"command": "cancel", "description": "Ýatyrmak"},
]
ADMIN_COMMANDS = {"/admin", "/stats", "/users", "/user", "/plus", "/setlimit", "/ban",
                  "/unban", "/broadcast", "/cancel", "/cookies", "/delcookies", "/logout"}
# =====================================================

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("bot")

BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "")  # Render kendisi ayarlar
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:40]
API = f"https://api.telegram.org/bot{TOKEN}"
TIKWM = "https://www.tikwm.com/"
HEADERS = {"User-Agent": "Mozilla/5.0"}
MAX_UPLOAD = 49 * 1024 * 1024  # botlar en fazla 50 MB yükleyebilir
QUALITIES = (144, 240, 360, 480, 720, 1080)
TIKTOK_RE = re.compile(r"https?://(?:[\w-]+\.)?tiktok\.com/\S+", re.I)
YOUTUBE_RE = re.compile(
    r"https?://(?:(?:www|m|music)\.)?"
    r"(?:youtube\.com/(?:watch\?\S*?v=|shorts/|live/|embed/)|youtu\.be/)[\w-]{11}\S*", re.I)

pool = ThreadPoolExecutor(max_workers=4)     # mesajlar ve TikTok
yt_pool = ThreadPoolExecutor(max_workers=1)  # YouTube sırayla (RAM 512 MB)
lock = threading.Lock()
busy = set()                                 # indirmesi süren kullanıcılar

admin_until = 0.0                            # şifre bu zamana kadar geçerli
admin_state = None                           # None / password / broadcast / cookies
draft = {"ids": [], "timer": None}           # gönderilecek toplu mesaj


# ====================== VERİTABANI ===================
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS bot_users ("
    "user_id BIGINT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', "
    "username TEXT NOT NULL DEFAULT '', started BOOLEAN NOT NULL DEFAULT FALSE, "
    "banned BOOLEAN NOT NULL DEFAULT FALSE, blocked BOOLEAN NOT NULL DEFAULT FALSE, "
    "bonus INT NOT NULL DEFAULT 0, used INT NOT NULL DEFAULT 0, used_day DATE, "
    "joined_at TIMESTAMPTZ NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS bot_downloads ("
    "id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL, platform TEXT NOT NULL, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT now())",
    "CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)
schema_ready = False
limit_cache = None


def db(query, *params):
    """Sorguyu çalıştırır. Veritabanı yoksa None döner; bot yine de indirir."""
    global schema_ready
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5) as conn:
            if not schema_ready:
                for statement in SCHEMA:
                    conn.execute(statement)
                schema_ready = True
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else []
    except psycopg.Error as e:
        log.warning("Veritabanı hatası: %s", e)
        return None


def get_setting(key):
    rows = db("SELECT value FROM bot_settings WHERE key = %s", key)
    return rows[0][0] if rows else None


def set_setting(key, value):
    return db("INSERT INTO bot_settings (key, value) VALUES (%s, %s) "
              "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", key, value) is not None


def daily_limit():
    global limit_cache
    if limit_cache is None:
        rows = db("SELECT value FROM bot_settings WHERE key = 'daily_limit'")
        if rows is None:
            return DAILY_LIMIT
        limit_cache = int(rows[0][0]) if rows else DAILY_LIMIT
    return limit_cache


def today():
    return datetime.now(TZ).date()


def touch_user(user, started=False):
    """Kullanıcıyı kaydeder; banlı olup olmadığını döndürür."""
    rows = db("INSERT INTO bot_users (user_id, name, username, started) VALUES (%s, %s, %s, %s) "
              "ON CONFLICT (user_id) DO UPDATE SET name = EXCLUDED.name, "
              "username = EXCLUDED.username, started = bot_users.started OR EXCLUDED.started, "
              "blocked = FALSE RETURNING banned",
              user["id"], user.get("first_name", "")[:100], user.get("username", ""), started)
    return bool(rows and rows[0][0])


def remaining(user_id):
    """(bugün kalan günlük hak, ek hak)"""
    rows = db("SELECT CASE WHEN used_day = %s THEN used ELSE 0 END, bonus "
              "FROM bot_users WHERE user_id = %s", today(), user_id)
    used, bonus = rows[0] if rows else (0, 0)
    return max(0, daily_limit() - used), bonus


def has_quota(user_id):
    return user_id == ADMIN_ID or sum(remaining(user_id)) > 0


def take_quota(user_id):
    """Bir hak düşer. 'admin', 'free', 'bonus' ya da hak yoksa None döner."""
    if user_id == ADMIN_ID:
        return "admin"
    day = today()
    if db("UPDATE bot_users SET used = 0, used_day = %s "
          "WHERE user_id = %s AND used_day IS DISTINCT FROM %s", day, user_id, day) is None:
        return "admin"  # veritabanı yoksa kimseyi engelleme
    if db("UPDATE bot_users SET used = used + 1 WHERE user_id = %s AND used < %s RETURNING used",
          user_id, daily_limit()):
        return "free"
    if db("UPDATE bot_users SET bonus = bonus - 1 WHERE user_id = %s AND bonus > 0 "
          "RETURNING bonus", user_id):
        return "bonus"
    return None


def refund_quota(user_id, source):
    if source == "free":
        db("UPDATE bot_users SET used = used - 1 WHERE user_id = %s AND used > 0", user_id)
    elif source == "bonus":
        db("UPDATE bot_users SET bonus = bonus + 1 WHERE user_id = %s", user_id)


# ====================== TELEGRAM =====================
def tg(method, files=None, **params):
    params = {k: v for k, v in params.items() if v is not None}
    for attempt in range(2):
        try:
            if files:  # dosya yüklerken iç içe alanlar JSON metni olmalı
                data = {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items()}
                response = requests.post(f"{API}/{method}", data=data, files=files, timeout=300)
            else:
                response = requests.post(f"{API}/{method}", json=params, timeout=60)
            result = response.json()
        except (requests.RequestException, ValueError) as e:
            # Hata metninde token geçebilir, sadece türünü yaz
            log.warning("Telegram %s başarısız: %s", method, type(e).__name__)
            return {"ok": False}
        if result.get("error_code") == 429 and not files and attempt == 0:
            time.sleep(result.get("parameters", {}).get("retry_after", 1) + 0.5)
            continue
        break
    if not result.get("ok"):
        log.warning("Telegram %s: %s", method, result.get("description"))
    return result


def say(chat_id, text, **extra):
    return tg("sendMessage", chat_id=chat_id, text=text, **extra)


def delete(chat_id, message_id):
    if message_id:
        tg("deleteMessage", chat_id=chat_id, message_id=message_id)


def status_message(chat_id, text):
    return say(chat_id, text).get("result", {}).get("message_id")


def keyboard(*rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def reply_to(message_id):
    return {"message_id": message_id, "allow_sending_without_reply": True}


def limit_message(chat_id, user_id):
    say(chat_id,
        f"🚫 Şu günki {daily_limit()} ýükleme limitiňiz gutardy.\n"
        "Ertir ýene synanyşyň ýa-da goşmaça limit üçin admine ýazyň.\n"
        f"ID belgiňiz: <code>{user_id}</code>", parse_mode="HTML")


def mb(size):
    return f" · {max(1, round(size / 1048576))} MB" if size else ""


# ====================== TIKTOK =======================
api_lock = threading.Lock()
last_call = 0.0
tt_cache = {}


def tiktok_info(link):
    """tikwm.com'dan video bilgisini alır (ücretsiz API: saniyede 1 istek)."""
    global last_call
    cached = tt_cache.get(link)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    for _ in range(2):
        with api_lock:
            time.sleep(max(0, last_call + 1.1 - time.monotonic()))
            try:
                answer = requests.post(f"{TIKWM}api/", data={"url": link, "hd": 1},
                                       headers=HEADERS, timeout=30).json()
            except (requests.RequestException, ValueError) as e:
                answer = {"msg": type(e).__name__}
            last_call = time.monotonic()
        if answer.get("code") == 0 and answer.get("data"):
            if len(tt_cache) > 200:
                tt_cache.clear()
            tt_cache[link] = (time.time(), answer["data"])
            return answer["data"]
        log.warning("tikwm: %s", answer.get("msg"))
    return None


def fetch(url):
    """Dosyayı diske yazmadan belleğe alır. Çok büyükse ya da inmezse None."""
    try:
        with requests.get(url, headers=HEADERS, stream=True, timeout=60) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(256 * 1024):
                data += chunk
                if len(data) > MAX_UPLOAD:
                    return None
            return data
    except requests.RequestException as e:
        log.warning("İndirme hatası: %s", type(e).__name__)
        return None


def send_file(chat_id, kind, url, filename, **extra):
    """kind: video, audio, photo. Önce Telegram linkten çeker, olmazsa biz yükleriz."""
    url = urljoin(TIKWM, url)
    method = "send" + kind.capitalize()
    if tg(method, chat_id=chat_id, **{kind: url}, **extra)["ok"]:
        return True
    data = fetch(url)
    if data and tg(method, files={kind: (filename, data)}, chat_id=chat_id, **extra)["ok"]:
        return True
    return say(chat_id, "⚠️ Faýl Telegram üçin gaty uly. Şu ýerden ýükläp bilersiňiz:\n"
               + url)["ok"]


def send_photos(chat_id, images, reply):
    urls = [urljoin(TIKWM, u) for u in images]
    sent = False
    for i in range(0, len(urls), 10):  # albüm başına en fazla 10 foto
        group = urls[i:i + 10]
        media = [{"type": "photo", "media": u} for u in group]
        if len(group) > 1 and tg("sendMediaGroup", chat_id=chat_id, media=media,
                                 reply_parameters=reply)["ok"]:
            sent = True
            continue
        for url in group:
            sent = send_file(chat_id, "photo", url, "surat.jpg", reply_parameters=reply) or sent
    return sent


def tiktok_title(post):
    author = (post.get("author") or {}).get("unique_id", "")
    return f"{(post.get('title') or '')[:900]}\n👤 @{author}".strip()


def tiktok_menu(chat_id, message_id, link):
    post = tiktok_info(link)
    if not post:
        say(chat_id, TIKTOK_FAIL)
        return
    rows = []
    if post.get("images"):
        rows.append([(f"🖼 Suratlar ({len(post['images'])})", "dl:tt:img")])
    else:
        row = [("📱 SD" + mb(post.get("size")), "dl:tt:sd")]
        if post.get("hdplay"):
            row.append(("📺 HD" + mb(post.get("hd_size")), "dl:tt:hd"))
        rows.append(row)
    if post.get("music"):
        rows.append([("🎵 MP3 (ses)", "dl:tt:mp3")])
    say(chat_id, f"🎬 {tiktok_title(post)}\n\n👇 Hilini saýlaň:",
        reply_parameters=reply_to(message_id), reply_markup=keyboard(*rows))


def tiktok_download(chat_id, reply, option, link):
    post = tiktok_info(link)
    if not post:
        say(chat_id, TIKTOK_FAIL)
        return False
    if option == "img" and post.get("images"):
        return send_photos(chat_id, post["images"], reply)
    if option == "mp3" and post.get("music"):
        title = (post.get("music_info") or {}).get("title") or "TikTok"
        return send_file(chat_id, "audio", post["music"], "tiktok.mp3",
                         title=title, reply_parameters=reply)
    url = post.get("hdplay") if option == "hd" else post.get("play")  # watermarksyz
    if not url:
        say(chat_id, TIKTOK_FAIL)
        return False
    return send_file(chat_id, "video", url, "tiktok.mp4", caption=tiktok_title(post),
                     supports_streaming=True, reply_parameters=reply)


# ====================== YOUTUBE ======================
last_admin_warning = 0.0


def js_runtimes():
    """YouTube'un istediği JavaScript motoru: pip'teki deno, yoksa Render'daki node."""
    deno = shutil.which("deno") or os.path.join(sysconfig.get_path("scripts"), "deno")
    return {"deno": {"path": deno} if os.path.exists(deno) else {}, "node": {}}


def ytdlp(link, folder, download, **options):
    opts = {"quiet": True, "noprogress": True, "noplaylist": True, "socket_timeout": 30,
            "retries": 3, "js_runtimes": js_runtimes(), **options}
    cookies = get_setting("yt_cookies")
    if cookies:
        opts["cookiefile"] = os.path.join(folder, "cookies.txt")
        with open(opts["cookiefile"], "w", encoding="utf-8") as f:
            f.write(cookies)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(link, download=download)


def youtube_error(chat_id, error):
    global last_admin_warning
    log.warning("YouTube: %s", str(error)[:500])
    if "Sign in to confirm" not in str(error):
        say(chat_id, "❌ YouTube wideosyny ýükläp bolmady. "
            "Linki barlaň ýa-da biraz soň synanyşyň.")
        return
    say(chat_id, "❌ YouTube häzir serwerimizi bloklady. Biraz soň synanyşyň.")
    if time.time() - last_admin_warning > 6 * 3600:
        last_admin_warning = time.time()
        say(ADMIN_ID, "⚠️ YouTube serweriň IP salgysyny bloklady. "
            "/admin → 🍪 YouTube cookies arkaly cookies.txt ýükläň.")


def format_size(f, duration):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 125 * duration
    return int(size or 0)


def quality_of(f):
    note = re.match(r"(\d{3,4})p", str(f.get("format_note") or ""))
    if note:
        return int(note[1])
    width, height = f.get("width") or 0, f.get("height") or 0
    return min(width, height) if width and height else height


def youtube_choices(info):
    """([(kalite, format, boyut)], (format, boyut) ses) — sadece 49 MB'a sığanlar."""
    duration = info.get("duration") or 0
    formats = info.get("formats") or []

    def direct(f):
        return f.get("protocol") in ("https", "http")

    audios = [f for f in formats if f.get("vcodec") == "none"
              and f.get("acodec") not in (None, "none")]
    audio = max(audios, default=None, key=lambda f: (
        f.get("ext") == "m4a", f.get("language_preference") or 0, direct(f),
        f.get("abr") or f.get("tbr") or 0))

    best = {}
    for f in formats:
        quality = quality_of(f)
        if f.get("vcodec") in (None, "none") or quality not in QUALITIES:
            continue
        # Telegram'da sorunsuz oynasın diye H.264 (avc1) + mp4 tercih edilir
        rank = (str(f.get("vcodec")).startswith("avc1"), direct(f), f.get("ext") == "mp4",
                f.get("tbr") or 0)
        if quality not in best or rank > best[quality][0]:
            best[quality] = (rank, f)

    videos = []
    for quality in sorted(best):
        f = best[quality][1]
        size, fmt = format_size(f, duration), f["format_id"]
        if f.get("acodec") in (None, "none"):
            if not audio:
                continue
            size += format_size(audio, duration)
            fmt += "+" + audio["format_id"]
        if size <= MAX_UPLOAD:
            videos.append((quality, fmt, size))

    sound = None
    if audio and format_size(audio, duration) <= MAX_UPLOAD:
        sound = (audio["format_id"], format_size(audio, duration))
    return videos, sound


def duration_text(seconds):
    hours, rest = divmod(int(seconds or 0), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def youtube_menu(chat_id, message_id, link, status):
    try:
        with tempfile.TemporaryDirectory() as folder:
            info = ytdlp(link, folder, download=False)
        if info.get("is_live"):
            say(chat_id, "❌ Göni ýaýlym wideolaryny ýükläp bolmaýar.")
            return
        videos, sound = youtube_choices(info)
        buttons = [(f"{q}p{mb(size)}", f"dl:yt:{q}:{fmt}") for q, fmt, size in videos]
        rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
        if sound:
            rows.append([("🎵 Diňe ses" + mb(sound[1]), f"dl:yt:a:{sound[0]}")])
        if not rows:
            say(chat_id, "⚠️ Bu wideo gaty uzyn: 50 MB-dan uly faýly Telegramda iberip bolmaýar.")
            return
        hint = ("👇 Hilini saýlaň:" if videos else
                "⚠️ Wideo hilleriniň ählisi 50 MB-dan uly, diňe sesi ýükläp bilersiňiz.")
        say(chat_id,
            f"🎬 {(info.get('title') or '')[:300]}\n👤 {info.get('channel') or ''} · "
            f"⏱ {duration_text(info.get('duration'))}\n\n{hint}",
            reply_parameters=reply_to(message_id), reply_markup=keyboard(*rows))
    except Exception as e:
        youtube_error(chat_id, e)
    finally:
        delete(chat_id, status)


def youtube_download(chat_id, reply, option, link):
    quality, _, fmt = option.partition(":")
    if not re.fullmatch(r"a|\d{3,4}", quality) or not re.fullmatch(r"[\w+-]+", fmt):
        return False
    fallback = "ba[ext=m4a]/ba" if quality == "a" else (
        f"bv*[height<={quality}]+ba/b[height<={quality}]")
    with tempfile.TemporaryDirectory() as folder:  # gönderimden sonra silinir
        try:
            info = ytdlp(link, folder, download=True, format=f"{fmt}/{fallback}",
                         outtmpl=os.path.join(folder, "v.%(ext)s"),
                         merge_output_format="mp4", max_filesize=MAX_UPLOAD)
        except Exception as e:
            youtube_error(chat_id, e)
            return False
        names = [n for n in os.listdir(folder) if re.fullmatch(r"v\.\w+", n)]
        path = os.path.join(folder, names[0]) if names else None
        if not path or os.path.getsize(path) > MAX_UPLOAD:
            say(chat_id, "⚠️ Faýl 50 MB-dan uly. Pesräk hili saýlaň.")
            return False
        with open(path, "rb") as f:
            data = f.read()

    title = info.get("title") or "YouTube"
    channel = info.get("channel") or ""
    seconds = int(info.get("duration") or 0) or None
    if quality == "a":
        return tg("sendAudio", files={"audio": (names[0].replace("v", "audio", 1), data)},
                  chat_id=chat_id, title=title[:100], performer=channel[:100],
                  duration=seconds, reply_parameters=reply)["ok"]
    return tg("sendVideo", files={"video": ("youtube.mp4", data)}, chat_id=chat_id,
              caption=f"🎬 {title[:900]}\n👤 {channel}", duration=seconds,
              width=info.get("width"), height=info.get("height"),
              supports_streaming=True, reply_parameters=reply)["ok"]


# ====================== İNDİRME ======================
def run_download(chat_id, user_id, reply, platform, option, link, source, status):
    ok = False
    try:
        tg("sendChatAction", chat_id=chat_id, action="upload_video")
        download = tiktok_download if platform == "tt" else youtube_download
        ok = download(chat_id, reply, option, link)
    except Exception:
        log.exception("İndirme başarısız")
        say(chat_id, "❌ Ýalňyşlyk ýüze çykdy. Gaýtadan synanyşyň.")
    finally:
        delete(chat_id, status)
        if ok:
            db("INSERT INTO bot_downloads (user_id, platform) VALUES (%s, %s)",
               user_id, "tiktok" if platform == "tt" else "youtube")
        else:
            refund_quota(user_id, source)
        busy.discard(user_id)


def choose_quality(query, chat_id, choice):
    """Kalite düğmesine basıldı."""
    user_id = query["from"]["id"]

    def answer(text=None, alert=None):
        tg("answerCallbackQuery", callback_query_id=query["id"], text=text, show_alert=alert)

    if touch_user(query["from"]):
        answer(BANNED, True)
        return
    original = (query["message"].get("reply_to_message")) or {}  # kullanıcının link mesajı
    platform, _, option = choice.partition(":")
    pattern = TIKTOK_RE if platform == "tt" else YOUTUBE_RE
    found = pattern.search(original.get("text") or original.get("caption") or "")
    if not found or (platform == "yt" and yt_dlp is None):
        answer()
        say(chat_id, "🔁 Linki gaýtadan iberiň.")
        return
    with lock:
        if user_id in busy:
            answer("⏳ Öňki ýükleme tamamlanýança garaşyň.", True)
            return
        busy.add(user_id)
    source = take_quota(user_id)
    if source is None:
        busy.discard(user_id)
        answer()
        limit_message(chat_id, user_id)
        return
    answer("⏳ Ýüklenýär...")
    status = status_message(chat_id, "⏳ Ýüklenýär, biraz garaşyň...")
    (yt_pool if platform == "yt" else pool).submit(
        run_download, chat_id, user_id, reply_to(original.get("message_id")),
        platform, option, found.group(), source, status)


# ====================== ADMIN ========================
def show_panel(chat_id):
    tg("setMyCommands", commands=ADMIN_MENU, scope={"type": "chat", "chat_id": chat_id})
    say(chat_id, "🛠 Admin paneli\nBölümi saýlaň:", reply_markup=keyboard(
        [("📊 Statistika", "adm:stats"), ("👥 Ulanyjylar", "adm:users")],
        [("📢 Bildiriş ibermek", "adm:broadcast")],
        [("➕ Limit goşmak", "adm:plus"), ("⚙️ Gündelik limit", "adm:setlimit")],
        [("🚫 Bloklamak", "adm:ban"), ("✅ Blokdan çykarmak", "adm:unban")],
        [("🍪 YouTube cookies", "adm:cookies"), ("❓ Kömek", "adm:help")],
        [("🔒 Çykmak", "adm:logout")],
    ))


def stats_text():
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    users = db("SELECT COUNT(*), COUNT(*) FILTER (WHERE started), "
               "COUNT(*) FILTER (WHERE joined_at >= %s), COUNT(*) FILTER (WHERE banned), "
               "COUNT(*) FILTER (WHERE blocked) FROM bot_users", start)
    loads = db("SELECT COUNT(*), COUNT(*) FILTER (WHERE platform = 'tiktok'), "
               "COUNT(*) FILTER (WHERE platform = 'youtube'), "
               "COUNT(*) FILTER (WHERE created_at >= %s), "
               "COUNT(DISTINCT user_id) FILTER (WHERE created_at >= %s) FROM bot_downloads",
               start, start)
    if not users or not loads:
        return DB_DOWN
    total, started, new, banned, blocked = users[0]
    downloads, tiktok, youtube, today_count, active = loads[0]
    return ("📊 Statistika\n\n"
            f"👥 Jemi ulanyjy: {total}\n"
            f"▶️ /start basanlar: {started}\n"
            f"🆕 Şu gün goşulan: {new}\n"
            f"🔥 Şu gün işjeň: {active}\n"
            f"⛔ Bloklanan: {banned}\n"
            f"🔕 Boty bloklanlar: {blocked}\n\n"
            f"📥 Jemi ýüklenen: {downloads}\n"
            f"   • TikTok: {tiktok}\n"
            f"   • YouTube: {youtube}\n"
            f"📅 Şu gün ýüklenen: {today_count}\n\n"
            f"⚙️ Gündelik limit: {daily_limit()}\n"
            f"🎞 YouTube moduly: {'işleýär' if yt_dlp else 'gurnalmadyk'}")


def user_info(user_id):
    rows = db("SELECT name, username, started, banned, bonus, "
              "CASE WHEN used_day = %s THEN used ELSE 0 END, "
              "to_char(joined_at AT TIME ZONE 'Asia/Ashgabat', 'DD.MM.YYYY'), "
              "(SELECT COUNT(*) FROM bot_downloads d WHERE d.user_id = u.user_id) "
              "FROM bot_users u WHERE user_id = %s", today(), user_id)
    if not rows:
        return DB_DOWN if rows is None else "❌ Beýle ulanyjy tapylmady."
    name, username, started, banned, bonus, used, joined, total = rows[0]
    yes = {True: "Hawa", False: "Ýok"}
    return (f"👤 {name} {'@' + username if username else ''}\n"
            f"ID: {user_id}\n"
            f"▶️ /start: {yes[started]}\n"
            f"⛔ Bloklanan: {yes[banned]}\n"
            f"📅 Şu gün ulanan: {used}\n"
            f"🎁 Goşmaça limit: {bonus}\n"
            f"📥 Jemi ýüklän: {total}\n"
            f"🗓 Goşulan senesi: {joined}")


def recent_users():
    rows = db("SELECT user_id, name, username FROM bot_users ORDER BY joined_at DESC LIMIT 15")
    if rows is None:
        return DB_DOWN
    lines = [f"<code>{i}</code> — {html.escape(n)}" + (f" (@{u})" if u else "")
             for i, n, u in rows]
    return "👥 Soňky 15 ulanyjy:\n\n" + "\n".join(lines)


def number(text, maximum=10 ** 15):
    return int(text) if text.isdigit() and len(text) <= 16 and int(text) <= maximum else None


def admin_command(chat_id, command, args):
    global admin_state, admin_until, limit_cache
    admin_state = None
    if command == "/admin":
        show_panel(chat_id)
    elif command == "/help":
        say(chat_id, ADMIN_HELP)
    elif command == "/stats":
        say(chat_id, stats_text())
    elif command == "/users":
        say(chat_id, recent_users(), parse_mode="HTML")
    elif command == "/user":
        user_id = number(args[0]) if args else None
        say(chat_id, user_info(user_id) if user_id else "Ulanylyşy: /user 123456789")
    elif command == "/plus":
        amount = number(args[0], 100000) if len(args) == 2 else None
        user_id = number(args[1]) if len(args) == 2 else None
        if not amount or not user_id:
            say(chat_id, "➕ Ulanylyşy: <code>/plus 10 123456789</code>\n"
                "(10 sany goşmaça ýükleme berýär)", parse_mode="HTML")
            return
        rows = db("UPDATE bot_users SET bonus = bonus + %s WHERE user_id = %s RETURNING bonus",
                  amount, user_id)
        if rows is None:
            say(chat_id, DB_DOWN)
        elif not rows:
            say(chat_id, "❌ Beýle ulanyjy tapylmady. Ol ilki botda /start basmaly.")
        else:
            say(chat_id, f"✅ {user_id} ulanyja +{amount} ýükleme goşuldy.\n"
                f"Goşmaça balans: {rows[0][0]}")
            say(user_id, f"🎁 Admin size +{amount} goşmaça ýükleme berdi!")
    elif command == "/setlimit":
        value = number(args[0], 100000) if args else None
        if value is None:
            say(chat_id, f"⚙️ Häzirki gündelik limit: {daily_limit()}\n"
                "Üýtgetmek üçin: <code>/setlimit 30</code>", parse_mode="HTML")
        elif set_setting("daily_limit", str(value)):
            limit_cache = value
            say(chat_id, f"✅ Gündelik limit indi: {value}")
        else:
            say(chat_id, DB_DOWN)
    elif command in ("/ban", "/unban"):
        user_id = number(args[0]) if args else None
        if not user_id or user_id == ADMIN_ID:
            say(chat_id, f"Ulanylyşy: <code>{command} 123456789</code>", parse_mode="HTML")
            return
        rows = db("UPDATE bot_users SET banned = %s WHERE user_id = %s RETURNING user_id",
                  command == "/ban", user_id)
        if not rows:
            say(chat_id, DB_DOWN if rows is None else "❌ Beýle ulanyjy tapylmady.")
        else:
            say(chat_id, f"⛔ {user_id} bloklandy." if command == "/ban"
                else f"✅ {user_id} blokdan çykaryldy.")
    elif command == "/broadcast":
        with lock:
            draft["ids"] = []
        admin_state = "broadcast"
        say(chat_id, "📢 Ibermeli habaryňyzy iberiň:\n"
            "• tekst\n• surat + tekst\n• wideo + tekst\n• albom (suratlar we wideolar)\n\n"
            "Telegram formatlaşdyrmasy (galyň, ýapgyt, link, spoýler) saklanýar.\n"
            "Ýatyrmak: /cancel")
    elif command == "/cancel":
        with lock:
            draft["ids"] = []
        say(chat_id, "❌ Ýatyryldy.")
    elif command == "/cookies":
        admin_state = "cookies"
        say(chat_id, "🍪 YouTube cookies.txt faýlyny şu ýere iberiň.\nÝatyrmak: /cancel")
    elif command == "/delcookies":
        ok = db("DELETE FROM bot_settings WHERE key = 'yt_cookies'") is not None
        say(chat_id, "🗑 Cookies aýryldy." if ok else DB_DOWN)
    elif command == "/logout":
        admin_until = 0.0
        say(chat_id, "🔒 Panelden çykdyňyz.")


def save_cookies(message):
    chat_id = message["chat"]["id"]
    info = tg("getFile", file_id=message["document"]["file_id"])
    path = info.get("result", {}).get("file_path")
    content = ""
    if path:
        try:
            content = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{path}",
                                   timeout=60).content.decode("utf-8", "replace")
        except requests.RequestException as e:
            log.warning("Cookies inmedi: %s", type(e).__name__)
    delete(chat_id, message["message_id"])  # gizli bilgi sohbette kalmasın
    if "youtube.com" not in content or "\t" not in content:
        say(chat_id, "❌ Bu YouTube cookies.txt faýly däl.")
    elif set_setting("yt_cookies", content):
        say(chat_id, "✅ Cookies ýatda saklandy.")
    else:
        say(chat_id, DB_DOWN)


def copy_to(chat_id, from_chat, ids):
    """Mesajı olduğu gibi kopyalar: yazı biçimi, foto, video ve albüm korunur."""
    if len(ids) == 1:
        return tg("copyMessage", chat_id=chat_id, from_chat_id=from_chat, message_id=ids[0])
    return tg("copyMessages", chat_id=chat_id, from_chat_id=from_chat, message_ids=ids)


def recipients():
    return db("SELECT user_id FROM bot_users WHERE NOT blocked AND NOT banned "
              "AND user_id <> %s", ADMIN_ID) or []


def preview_broadcast(chat_id):
    global admin_state
    with lock:
        draft["timer"] = None
        draft["ids"] = ids = sorted(draft["ids"])
        admin_state = None
    if not ids:
        return
    copy_to(chat_id, chat_id, ids)
    say(chat_id, f"👆 Habar şeýle görüner.\n{len(recipients())} ulanyja ibermelimi?",
        reply_markup=keyboard([("✅ Hawa, iber", "bc:send"), ("❌ Ýok, ýatyr", "bc:cancel")]))


def collect_broadcast(message):
    chat_id = message["chat"]["id"]
    with lock:
        draft["ids"].append(message["message_id"])
        if message.get("media_group_id"):  # albümün tüm parçalarını bekle
            if draft["timer"] is None:
                draft["timer"] = threading.Timer(2.5, preview_broadcast, args=(chat_id,))
                draft["timer"].start()
            return
    preview_broadcast(chat_id)


def broadcast(admin_chat, ids):
    sent = failed = 0
    for (user_id,) in recipients():
        result = copy_to(user_id, admin_chat, ids)
        if result.get("ok"):
            sent += 1
        else:
            failed += 1
            if result.get("error_code") == 403:  # botu engellemiş
                db("UPDATE bot_users SET blocked = TRUE WHERE user_id = %s", user_id)
        time.sleep(0.05 * len(ids))  # Telegram hız sınırı
    say(admin_chat, f"📢 Tamamlandy!\n✅ Iberildi: {sent}\n❌ Iberilmedi: {failed}")


def admin_button(query, chat_id, kind, action):
    global admin_state
    tg("answerCallbackQuery", callback_query_id=query["id"])
    if query["from"]["id"] != ADMIN_ID:
        return
    if time.time() >= admin_until:
        admin_state = "password"
        say(chat_id, ASK_PASSWORD)
        return
    if kind == "adm":
        admin_command(chat_id, "/" + action, [])
        return
    tg("editMessageReplyMarkup", chat_id=chat_id, message_id=query["message"]["message_id"],
       reply_markup={"inline_keyboard": []})
    with lock:
        ids, draft["ids"] = draft["ids"], []
    if action != "send":
        say(chat_id, "❌ Ýatyryldy.")
    elif not ids:
        say(chat_id, "⌛ Bu habaryň wagty geçdi. /broadcast bilen gaýtadan başlaň.")
    else:
        say(chat_id, "🚀 Habar iberilýär...")
        threading.Thread(target=broadcast, args=(chat_id, ids), daemon=True).start()


def handle_admin(message, command, args):
    """Admin'e özel mesajları işler; işlediyse True döner."""
    global admin_state, admin_until
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    if admin_state == "password" and text and not command and "http" not in text:
        admin_state = None
        delete(chat_id, message["message_id"])
        if text == ADMIN_PASSWORD:
            admin_until = time.time() + ADMIN_SESSION
            show_panel(chat_id)
        else:
            say(chat_id, "❌ Parol nädogry. Gaýtadan synanyşmak üçin /admin ýazyň.")
        return True
    unlocked = time.time() < admin_until
    if command in ADMIN_COMMANDS:
        if unlocked:
            admin_command(chat_id, command, args)
        else:
            admin_state = "password"
            say(chat_id, ASK_PASSWORD)
        return True
    if not unlocked:
        return False
    if command == "/help":
        say(chat_id, ADMIN_HELP)
    elif admin_state == "broadcast" and not command:
        collect_broadcast(message)
    elif admin_state == "cookies" and "document" in message:
        admin_state = None
        save_cookies(message)
    else:
        return False
    return True


# ====================== MESAJLAR =====================
def handle_message(message):
    user = message.get("from")
    if not user or user.get("is_bot"):
        return
    chat_id, user_id = message["chat"]["id"], user["id"]
    private = message["chat"].get("type") == "private"
    text = (message.get("text") or message.get("caption") or "").strip()
    parts = text.split()
    command = parts[0].split("@")[0].lower() if parts and parts[0].startswith("/") else ""

    banned = touch_user(user, started=command == "/start")
    if private and user_id == ADMIN_ID and handle_admin(message, command, parts[1:]):
        return
    if banned:
        if private:
            say(chat_id, BANNED)
        return

    tiktok, youtube = TIKTOK_RE.search(text), YOUTUBE_RE.search(text)
    if tiktok or youtube:
        if not has_quota(user_id):
            limit_message(chat_id, user_id)
        elif tiktok:
            tiktok_menu(chat_id, message["message_id"], tiktok.group())
        elif yt_dlp is None:
            say(chat_id, "❌ YouTube häzirlikçe elýeterli däl.")
        else:
            status = status_message(chat_id, "🔎 Barlanýar...")
            yt_pool.submit(youtube_menu, chat_id, message["message_id"], youtube.group(), status)
    elif not private:
        return
    elif command == "/start":
        say(chat_id, WELCOME.format(name=user.get("first_name", ""), limit=daily_limit()))
    elif command == "/help":
        say(chat_id, USER_HELP)
    elif command == "/id":
        say(chat_id, f"ID belgiňiz: <code>{user_id}</code>", parse_mode="HTML")
    elif command == "/limit":
        total = db("SELECT COUNT(*) FROM bot_downloads WHERE user_id = %s", user_id)
        if total is None:
            say(chat_id, DB_DOWN)
        elif user_id == ADMIN_ID:
            say(chat_id, f"♾ Siz admin, limit ýok.\n📥 Jemi ýüklänleriňiz: {total[0][0]}")
        else:
            free, bonus = remaining(user_id)
            say(chat_id, f"📊 Şu gün galan: {free}/{daily_limit()}\n"
                f"🎁 Goşmaça limit: {bonus}\n📥 Jemi ýüklänleriňiz: {total[0][0]}")
    elif command == "/admin":
        say(chat_id, "⛔ Bu komanda diňe admin üçin.")
    else:
        say(chat_id, SEND_LINK)


def handle_button(query):
    message = query.get("message") or {}
    kind, _, rest = query.get("data", "").partition(":")
    chat_id = message.get("chat", {}).get("id")
    if chat_id and kind == "dl":
        choose_quality(query, chat_id, rest)
    elif chat_id and kind in ("adm", "bc"):
        admin_button(query, chat_id, kind, rest)
    else:
        tg("answerCallbackQuery", callback_query_id=query["id"])


def handle_update(update):
    try:
        if "callback_query" in update:
            handle_button(update["callback_query"])
        elif "message" in update:
            handle_message(update["message"])
    except Exception:
        log.exception("Güncelleme işlenemedi")


# ====================== WEB SERVICE ==================
async def health(request):
    return PlainTextResponse("Bot işleýär")


async def webhook(request):
    if request.headers.get("x-telegram-bot-api-secret-token") != SECRET:
        return PlainTextResponse("yasak", status_code=403)
    pool.submit(handle_update, await request.json())  # Telegram'a hemen cevap ver
    return PlainTextResponse("ok")


@contextlib.asynccontextmanager
async def lifespan(app):
    db("SELECT 1")  # tabloları oluşturur
    if yt_dlp is None:
        log.error("yt-dlp kurulu değil: Render'da Build Command'i güncelle!")
    if BASE_URL:
        tg("setWebhook", url=f"{BASE_URL}/webhook", secret_token=SECRET,
           allowed_updates=["message", "callback_query"])
        tg("setMyCommands", commands=USER_COMMANDS)
        tg("setMyCommands", commands=ADMIN_MENU, scope={"type": "chat", "chat_id": ADMIN_ID})
    yield


app = Starlette(
    routes=[
        Route("/", health),
        Route("/health", health),
        Route("/webhook", webhook, methods=["POST"]),
    ],
    lifespan=lifespan,
)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")), workers=1)
