import asyncio
import logging
import os
from urllib.parse import urlparse
import psycopg
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

DEFAULT_TOKEN = "9017025212:AAGg1R7ReeZfQv2tr58kqDRz7OzV1anZyTg"
DEFAULT_DB_URL = (
    "postgresql://userghost:igNXGfDat91eXOGXGIvO5FPZPC2Wed49@dpg-dco1di7lk1mc73dgq1c0-a/dbauthor"
)

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or DEFAULT_TOKEN).strip()
DATABASE_URL = (os.environ.get("DATABASE_URL") or DEFAULT_DB_URL).strip()
PORT = int(os.environ.get("PORT", "10000"))
WEBHOOK_PATH = "webhook"


def get_webhook_base_url() -> str:
    url = (
        os.environ.get("WEBHOOK_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip().rstrip("/")
    if not url:
        raise RuntimeError(
            "WEBHOOK_URL veya RENDER_EXTERNAL_URL tanımlı değil."
        )
    return url


def get_conn():
    host = (urlparse(DATABASE_URL).hostname or "").lower()
    sslmode = "disable" if host in ("localhost", "127.0.0.1") else "require"
    return psycopg.connect(DATABASE_URL, sslmode=sslmode)


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    username TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
        conn.commit()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO UPDATE SET username = EXCLUDED.username;
                """,
                (user.id, user.username),
            )
        conn.commit()

    await update.message.reply_text(
        f"Selam {user.first_name}, Web Service + PostgreSQL aktif.\n"
        "Komutlar:\n"
        "/not <metin> - Not ekle\n"
        "/notlarim - Notlarını listele"
    )


async def add_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    content = " ".join(context.args).strip()
    if not content:
        await update.message.reply_text("Kullanım: /not <metin>")
        return

    user = update.effective_user
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username)
                VALUES (%s, %s)
                ON CONFLICT (user_id) DO NOTHING;
                """,
                (user.id, user.username),
            )
            cur.execute(
                "INSERT INTO notes (user_id, content) VALUES (%s, %s) RETURNING id;",
                (user.id, content),
            )
            note_id = cur.fetchone()[0]
        conn.commit()

    await update.message.reply_text(f"Not kaydedildi (#{note_id}).")


async def list_notes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, content FROM notes
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT 20;
                """,
                (user_id,),
            )
            rows = cur.fetchall()

    if not rows:
        await update.message.reply_text("Henüz kayıtlı notun yok.")
        return

    lines = [f"#{row[0]}: {row[1]}" for row in rows]
    await update.message.reply_text("\n".join(lines))


async def custom_health_handler(request):
    from aiohttp import web

    return web.Response(text="OK", status=200)


def main():
    # Python 3.12+ / Render ortamında event loop garanti altına alınır
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    init_db()
    webhook_url = f"{get_webhook_base_url()}/{WEBHOOK_PATH}"

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("not", add_note))
    app.add_handler(CommandHandler("notlarim", list_notes))

    # Not: python-telegram-bot v21'de run_webhook dahili HTTP sunucusu açar;
    # /health için ayrı bir aiohttp route eklemek istersen post_init veya reverse proxy kullan.
    app.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=WEBHOOK_PATH,
        webhook_url=webhook_url,
        allowed_updates=Update.ALL_TYPES,
    )


if __name__ == "__main__":
    main()
