import os
import logging
import psycopg
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from keep_alive import keep_alive

keep_alive()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)

BOT_TOKEN = os.environ["9017025212:AAGg1R7ReeZfQv2tr58kqDRz7OzV1anZyTg"]
DATABASE_URL = os.environ["postgresql://userghost:igNXGfDat91eXOGXGIvO5FPZPC2Wed49@dpg-dco1di7lk1mc73dgq1c0-a/dbauthor"]


def get_conn():
    # Render PostgreSQL genellikle SSL gerektirir
    sslmode = "disable" if "localhost" in DATABASE_URL else "require"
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
        f"Selam {user.first_name}, PostgreSQL bağlantısı aktif.\n"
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


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("not", add_note))
    app.add_handler(CommandHandler("notlarim", list_notes))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
