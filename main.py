
import os
import sqlite3
import secrets
from flask import Flask, request
import requests

TOKEN = os.environ.get("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

API = f"https://api.telegram.org/bot{TOKEN}"

app = Flask(__name__)


def db():
    connection = sqlite3.connect("leadpulse.db")
    connection.row_factory = sqlite3.Row
    return connection


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS companies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                code TEXT UNIQUE NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL,
                client_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                request TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new'
            )
        """)


def send_message(chat_id, text):
    requests.post(
        f"{API}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=15
    )


def handle_message(message):
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = message.get("text", "").strip()

    if text == "/start":
        send_message(
            chat_id,
            "👋 Добро пожаловать в LEADPULSE!\n\n"
            "Создайте компанию командой /create.\n"
            "Ваши заявки — команда /leads."
        )
        return

    if text.startswith("/create"):
        name = text.replace("/create", "", 1).strip()

        if not name:
            send_message(chat_id, "Напишите название компании:\n/create Моя компания")
            return

        code = secrets.token_urlsafe(8)

        with db() as con:
            existing = con.execute(
                "SELECT id FROM companies WHERE owner_id = ?",
                (user_id,)
            ).fetchone()

            if existing:
                send_message(chat_id, "У вас уже есть зарегистрированная компания.")
                return

            con.execute(
                "INSERT INTO companies (owner_id, name, code) VALUES (?, ?, ?)",
                (user_id, name[:100], code)
            )

        send_message(
            chat_id,
            f"✅ Компания «{name[:100]}» создана!\n\n"
            f"Код компании: {code}\n"
            "Следующий этап — подключение приёма заявок."
        )
        return

    if text == "/leads":
        with db() as con:
            company = con.execute(
                "SELECT id FROM companies WHERE owner_id = ?",
                (user_id,)
            ).fetchone()

            if not company:
                send_message(chat_id, "Сначала создайте компанию: /create")
                return

            leads = con.execute(
                "SELECT id, client_name, phone, request, status "
                "FROM leads WHERE company_id = ? ORDER BY id DESC LIMIT 20",
                (company["id"],)
            ).fetchall()

        if not leads:
            send_message(chat_id, "📭 Пока заявок нет.")
            return

        result = ["📋 Последние заявки:"]
        for lead in leads:
            result.append(
                f"\n№{lead['id']} — {lead['client_name']}\n"
                f"📞 {lead['phone']}\n"
                f"📝 {lead['request']}\n"
                f"Статус: {lead['status']}"
            )

        send_message(chat_id, "\n".join(result))
        return

    if text.startswith("/done"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /done НОМЕР")
            return

        lead_id = int(parts[1])

        with db() as con:
            company = con.execute(
                "SELECT id FROM companies WHERE owner_id = ?",
                (user_id,)
            ).fetchone()

            if not company:
                send_message(chat_id, "Сначала создайте компанию: /create")
                return

            result = con.execute(
                "UPDATE leads SET status = 'completed' "
                "WHERE id = ? AND company_id = ?",
                (lead_id, company["id"])
            )

        if result.rowcount:
            send_message(chat_id, f"✅ Заявка №{lead_id} закрыта.")
        else:
            send_message(chat_id, "Заявка не найдена.")
        return

    if text == "/cancel":
        send_message(chat_id, "Действие отменено.")
        return

    send_message(chat_id, "Неизвестная команда. Используйте /start.")


@app.route("/", methods=["GET"])
def home():
    return "LEADPULSE is running!"


@app.route("/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}

    if "message" in update:
        try:
            handle_message(update["message"])
        except Exception as error:
            print("Ошибка обработки:", error)

    return "OK", 200


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
 
