"""TikTok filigransız indirici Telegram botu (tek dosya).

Render web service (webhook) + Render Postgres (günlük limit, istatistik).
Videolar diske ya da veritabanına KAYDEDİLMEZ.

DİKKAT: Bu dosyada token ve veritabanı şifresi var. GitHub reposu PRIVATE olmalı.
"""
import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import psycopg
import requests
import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

# ========== AYARLAR ==========
TOKEN = "9017025212:AAGg1R7ReeZfQv2tr58kqDRz7OzV1anZyTg"
DATABASE_URL = ("postgresql://userghost:igNXGfDat91eXOGXGIvO5FPZPC2Wed49"
                "@dpg-dco1di7lk1mc73dgq1c0-a.oregon-postgres.render.com/dbauthor"
                "?sslmode=require")
DAILY_LIMIT = 30  # kişi başı günlük indirme
# =============================

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("bot")

BASE_URL = os.environ.get("RENDER_EXTERNAL_URL", "")  # Render kendisi ayarlar
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:40]
API = f"https://api.telegram.org/bot{TOKEN}"
TIKWM = "https://www.tikwm.com/"
HEADERS = {"User-Agent": "Mozilla/5.0"}
MAX_UPLOAD = 49 * 1024 * 1024  # botlar en fazla 50 MB yükleyebilir
LINK_RE = re.compile(r"https?://(?:[\w-]+\.)?tiktok\.com/\S+", re.I)

HELP = (
    "👋 TikTok linkini gönder, videoyu filigransız indireyim.\n"
    "Fotoğraflı (slayt) paylaşımlar da olur.\n\n"
    "/istatistik - indirme sayın"
)

pool = ThreadPoolExecutor(max_workers=3)  # aynı anda en fazla 3 iş (RAM az)


# ---------- Veritabanı ----------

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS tiktok_downloads ("
    "user_id BIGINT NOT NULL, day DATE NOT NULL DEFAULT CURRENT_DATE, "
    "n INT NOT NULL, PRIMARY KEY (user_id, day))"
)
schema_ready = False


def db(query, *params):
    """Sorguyu çalıştırır. Veritabanı yoksa None döner; bot yine de indirir."""
    global schema_ready
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5) as conn:
            if not schema_ready:
                conn.execute(SCHEMA)
                schema_ready = True
            cur = conn.execute(query, params)
            return cur.fetchall() if cur.description else []
    except psycopg.Error as e:
        log.warning("Veritabanı hatası: %s", e)
        return None


# ---------- Telegram ----------

def tg(method, files=None, **params):
    params = {k: v for k, v in params.items() if v is not None}
    try:
        if files:  # dosya yüklerken iç içe alanlar JSON metni olmalı
            data = {k: v if isinstance(v, str) else json.dumps(v) for k, v in params.items()}
            response = requests.post(f"{API}/{method}", data=data, files=files, timeout=180)
        else:
            response = requests.post(f"{API}/{method}", json=params, timeout=60)
        result = response.json()
    except (requests.RequestException, ValueError) as e:
        # Hata metninde token geçebilir, sadece türünü yaz
        log.warning("Telegram %s başarısız: %s", method, type(e).__name__)
        return {"ok": False}
    if not result.get("ok"):
        log.warning("Telegram %s: %s", method, result.get("description"))
    return result


def say(chat_id, text, **extra):
    return tg("sendMessage", chat_id=chat_id, text=text, **extra)


# ---------- TikTok ----------

api_lock = threading.Lock()
last_call = 0.0


def tiktok_info(link):
    """tikwm.com'dan video bilgisini alır (ücretsiz API: saniyede 1 istek)."""
    global last_call
    for _ in range(2):
        with api_lock:
            time.sleep(max(0, last_call + 1.1 - time.monotonic()))
            try:
                reply = requests.post(f"{TIKWM}api/", data={"url": link, "hd": 1},
                                      headers=HEADERS, timeout=30).json()
            except (requests.RequestException, ValueError) as e:
                reply = {"msg": type(e).__name__}
            last_call = time.monotonic()
        if reply.get("code") == 0 and reply.get("data"):
            return reply["data"]
        log.warning("tikwm: %s", reply.get("msg"))
    return None


def download(url):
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
        return
    data = download(url)
    if data and tg(method, files={kind: (filename, data)}, chat_id=chat_id, **extra)["ok"]:
        return
    say(chat_id, f"Dosya Telegram'a yüklenemedi (çok büyük olabilir). Buradan indir:\n{url}")


def send_post(chat_id, message_id, post):
    reply = {"message_id": message_id, "allow_sending_without_reply": True}
    author = (post.get("author") or {}).get("unique_id", "")
    caption = f"{(post.get('title') or '')[:900]}\n👤 @{author}".strip()
    buttons = []
    if post.get("music"):
        buttons.append({"text": "🎵 Sesi indir", "callback_data": "mp3"})

    if post.get("images"):  # slayt paylaşımı
        urls = [urljoin(TIKWM, u) for u in post["images"]]
        for i in range(0, len(urls), 10):  # albüm başına en fazla 10 foto
            group = urls[i:i + 10]
            media = [{"type": "photo", "media": u} for u in group]
            if len(group) > 1 and tg("sendMediaGroup", chat_id=chat_id, media=media,
                                     reply_parameters=reply)["ok"]:
                continue
            for url in group:
                send_file(chat_id, "photo", url, "foto.jpg", reply_parameters=reply)
        say(chat_id, caption, reply_parameters=reply,
            reply_markup={"inline_keyboard": [buttons]} if buttons else None)
        return

    if post.get("hdplay"):
        buttons.append({"text": "📺 HD", "callback_data": "hd"})
    send_file(chat_id, "video", post["play"], "tiktok.mp4",  # "play" = filigransız
              caption=caption, supports_streaming=True, reply_parameters=reply,
              reply_markup={"inline_keyboard": [buttons]} if buttons else None)


# ---------- Komutlar ----------

def handle_link(chat_id, user_id, message_id, link):
    # Hakkı baştan düş; video alınamazsa geri ver
    rows = db("INSERT INTO tiktok_downloads (user_id, n) VALUES (%s, 1) "
              "ON CONFLICT (user_id, day) DO UPDATE SET n = tiktok_downloads.n + 1 "
              "RETURNING n", user_id)
    over_limit = bool(rows) and rows[0][0] > DAILY_LIMIT
    if not over_limit:
        tg("sendChatAction", chat_id=chat_id, action="upload_video")
        post = tiktok_info(link)
        if post:
            send_post(chat_id, message_id, post)
            return
    db("UPDATE tiktok_downloads SET n = n - 1 "
       "WHERE user_id = %s AND day = CURRENT_DATE AND n > 0", user_id)
    say(chat_id, f"Günlük {DAILY_LIMIT} indirme hakkın doldu, yarın tekrar dene." if over_limit
        else "Videoyu alamadım. Link doğru ve video herkese açık mı? Birazdan tekrar dene.")


def stats(user_id):
    rows = db("SELECT COALESCE(SUM(n) FILTER (WHERE day = CURRENT_DATE), 0), "
              "COALESCE(SUM(n), 0) FROM tiktok_downloads WHERE user_id = %s", user_id)
    if rows is None:
        return "İstatistik şu an alınamıyor (veritabanı bağlantısı yok)."
    today, total = rows[0]
    return f"📊 Bugün: {today}/{DAILY_LIMIT}\nToplam: {total}"


def handle_message(message):
    chat_id = message["chat"]["id"]
    user_id = message.get("from", {}).get("id", chat_id)
    text = message.get("text") or message.get("caption") or ""
    private = message["chat"].get("type") == "private"

    link = LINK_RE.search(text)
    parts = text.split(maxsplit=1) or [""]
    command = parts[0].split("@")[0].lower()

    if link:
        handle_link(chat_id, user_id, message["message_id"], link.group())
    elif command == "/istatistik":
        say(chat_id, stats(user_id))
    elif private or command == "/start":
        say(chat_id, HELP)


def handle_button(query):
    tg("answerCallbackQuery", callback_query_id=query["id"], text="Hazırlanıyor...")
    message = query.get("message") or {}
    if "chat" not in message:
        return
    chat_id = message["chat"]["id"]
    original = message.get("reply_to_message") or {}  # kullanıcının link mesajı
    link = LINK_RE.search(original.get("text") or original.get("caption") or "")
    post = tiktok_info(link.group()) if link else None
    if not post:
        say(chat_id, "Linki tekrar gönderir misin?")
    elif query.get("data") == "mp3" and post.get("music"):
        title = (post.get("music_info") or {}).get("title") or "TikTok sesi"
        send_file(chat_id, "audio", post["music"], "tiktok.mp3", title=title)
    elif query.get("data") == "hd" and post.get("hdplay"):
        send_file(chat_id, "video", post["hdplay"], "tiktok_hd.mp4", supports_streaming=True)


def handle_update(update):
    try:
        if "callback_query" in update:
            handle_button(update["callback_query"])
        elif "message" in update:
            handle_message(update["message"])
    except Exception:
        log.exception("Güncelleme işlenemedi")


# ---------- Web service ----------

async def health(request):
    return PlainTextResponse("Bot çalışıyor")


async def webhook(request):
    if request.headers.get("x-telegram-bot-api-secret-token") != SECRET:
        return PlainTextResponse("yasak", status_code=403)
    pool.submit(handle_update, await request.json())  # Telegram'a hemen cevap ver
    return PlainTextResponse("ok")


@contextlib.asynccontextmanager
async def lifespan(app):
    db("SELECT 1")  # tabloyu oluşturur
    if BASE_URL:
        tg("setWebhook", url=f"{BASE_URL}/webhook", secret_token=SECRET,
           allowed_updates=["message", "callback_query"])
        tg("setMyCommands", commands=[
            {"command": "start", "description": "Başla"},
            {"command": "istatistik", "description": "İndirme sayın"},
        ])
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
