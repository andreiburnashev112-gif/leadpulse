
import os
import sqlite3
import secrets
from contextlib import contextmanager

import requests
from flask import Flask, request

TOKEN = os.environ.get("BOT_TOKEN")

if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

API = f"https://api.telegram.org/bot{TOKEN}"
BOT_USERNAME = "LeadPulseSystemBot"

app = Flask(__name__)


@contextmanager
def db():
    con = sqlite3.connect("leadpulse.db")
    con.row_factory = sqlite3.Row

    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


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

        con.execute("""
            CREATE TABLE IF NOT EXISTS lead_sessions (
                chat_id INTEGER PRIMARY KEY,
                company_id INTEGER NOT NULL,
                client_name TEXT,
                phone TEXT,
                request TEXT,
                step TEXT NOT NULL
            )
        """)


def send_message(chat_id, text):
    try:
        response = requests.post(
            f"{API}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text
            },
            timeout=15
        )
        response.raise_for_status()
    except requests.RequestException as error:
        print("Ошибка отправки сообщения:", error)


def get_company(user_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM companies WHERE owner_id = ?",
            (user_id,)
        ).fetchone()


def handle_message(message):
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = message.get("text", "").strip()

    if not text:
        send_message(chat_id, "Пожалуйста, отправьте текстовое сообщение.")
        return

    # START
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)

        if len(parts) == 2:
            code = parts[1].strip()

            with db() as con:
                company = con.execute(
                    "SELECT id, name FROM companies WHERE code = ?",
                    (code,)
                ).fetchone()

                if not company:
                    send_message(chat_id, "❌ Компания не найдена.")
                    return

                con.execute("""
                    INSERT OR REPLACE INTO lead_sessions
                    (chat_id, company_id, step)
                    VALUES (?, ?, 'name')
                """, (chat_id, company["id"]))

            send_message(
                chat_id,
                f"👋 Вы оставляете заявку компании «{company['name']}».\n\n"
                "Как вас зовут?"
            )
            return

        send_message(
            chat_id,
            "👋 Добро пожаловать в LEADPULSE!\n\n"
            "Создайте компанию командой:\n"
            "/create Название компании\n\n"
            "Ваши заявки: /leads\n"
            "Ссылка для клиентов: /link\n"
            "Помощь: /help"
        )
        return

    # CANCEL
    if text == "/cancel":
        with db() as con:
            con.execute(
                "DELETE FROM lead_sessions WHERE chat_id = ?",
                (chat_id,)
            )

        send_message(chat_id, "Действие отменено.")
        return

    # HELP
    if text == "/help":
        send_message(
            chat_id,
            "📚 Команды LEADPULSE:\n\n"
            "/create Название — создать компанию\n"
            "/link — получить ссылку для клиентов\n"
            "/leads — посмотреть заявки\n"
            "/done НОМЕР — закрыть заявку\n"
            "/cancel — отменить заполнение заявки"
        )
        return

    # CREATE COMPANY
    if text == "/create" or text.startswith("/create "):
        name = text[len("/create"):].strip()

        if not name:
            send_message(
                chat_id,
                "Напишите название компании:\n/create Моя компания"
            )
            return

        with db() as con:
            existing = con.execute(
                "SELECT name, code FROM companies WHERE owner_id = ?",
                (user_id,)
            ).fetchone()

            if existing:
                company_name = existing["name"]
                code = existing["code"]
            else:
                code = secrets.token_urlsafe(8)
                company_name = name[:100]

                con.execute(
                    "INSERT INTO companies (owner_id, name, code) "
                    "VALUES (?, ?, ?)",
                    (user_id, company_name, code)
                )

        send_message(
            chat_id,
            f"✅ Компания «{company_name}» готова!\n\n"
            f"🔗 Ссылка для клиентов:\n"
            f"https://t.me/{BOT_USERNAME}?start={code}\n\n"
            "Отправьте эту ссылку своим клиентам."
        )
        return

    # GET COMPANY LINK
    if text == "/link":
        company = get_company(user_id)

        if not company:
            send_message(chat_id, "Сначала создайте компанию командой /create.")
            return

        send_message(
            chat_id,
            "🔗 Ваша ссылка для клиентов:\n\n"
            f"https://t.me/{BOT_USERNAME}?start={company['code']}"
        )
        return

    # SHOW LEADS
    if text == "/leads":
        company = get_company(user_id)

        if not company:
            send_message(chat_id, "Сначала создайте компанию командой /create.")
            return

        with db() as con:
            leads = con.execute(
                "SELECT id, client_name, phone, request, status "
                "FROM leads WHERE company_id = ? "
                "ORDER BY id DESC LIMIT 20",
                (company["id"],)
            ).fetchall()

        if not leads:
            send_message(chat_id, "📭 Пока заявок нет.")
            return

        result = ["📋 Последние заявки:"]

        for lead in leads:
            status = "✅ Закрыта" if lead["status"] == "completed" else "🆕 Новая"

            result.append(
                f"\n№{lead['id']} — {lead['client_name']}\n"
                f"📞 {lead['phone']}\n"
                f"📝 {lead['request']}\n"
                f"Статус: {status}"
            )

        send_message(chat_id, "\n".join(result))
        return

    # CLOSE LEAD
    if text.startswith("/done"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /done НОМЕР")
            return

        lead_id = int(parts[1])
        company = get_company(user_id)

        if not company:
            send_message(chat_id, "Сначала создайте компанию командой /create.")
            return

        with db() as con:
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

    # CLIENT APPLICATION FORM
    with db() as con:
        session = con.execute(
            "SELECT * FROM lead_sessions WHERE chat_id = ?",
            (chat_id,)
        ).fetchone()

        if session:
            if session["step"] == "name":
                con.execute(
                    "UPDATE lead_sessions "
                    "SET client_name = ?, step = 'phone' "
                    "WHERE chat_id = ?",
                    (text[:100], chat_id)
                )

                send_message(chat_id, "📞 Теперь отправьте номер телефона.")
                return

            if session["step"] == "phone":
                con.execute(
                    "UPDATE lead_sessions "
                    "SET phone = ?, step = 'request' "
                    "WHERE chat_id = ?",
                    (text[:30], chat_id)
                )

                send_message(chat_id, "📝 Опишите, какая услуга вам нужна.")
                return

            if session["step"] == "request":
                con.execute(
                    "INSERT INTO leads "
                    "(company_id, client_name, phone, request) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        session["company_id"],
                        session["client_name"],
                        session["phone"],
                        text[:1000]
                    )
                )

                con.execute(
                    "DELETE FROM lead_sessions WHERE chat_id = ?",
                    (chat_id,)
                )

                send_message(
                    chat_id,
                    "✅ Ваша заявка успешно отправлена!\n"
                    "Спасибо за обращение."
                )
                return

    send_message(chat_id, "Неизвестная команда. Используйте /help.")


# Initialize database when the application starts
init_db()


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
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
