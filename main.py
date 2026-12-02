
import os
import sqlite3
import secrets
from contextlib import contextmanager

import requests
from flask import Flask, request

# =========================
# CONFIGURATION
# =========================

TOKEN = os.environ.get("BOT_TOKEN")

if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

API = f"https://api.telegram.org/bot{TOKEN}"
BOT_USERNAME = "LeadPulseSystemBot"

ADMIN_IDS = {
    int(x.strip())
    for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

app = Flask(__name__)


# =========================
# DATABASE
# =========================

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

        con.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                UNIQUE(company_id, user_id)
            )
        """)


# =========================
# TELEGRAM HELPERS
# =========================

def telegram(method, data):
    try:
        response = requests.post(
            f"{API}/{method}",
            json=data,
            timeout=15
        )
        response.raise_for_status()
        return response.json()
    except requests.RequestException as error:
        print("Telegram API error:", error)
        return None


def send_message(chat_id, text, reply_markup=None):
    data = {
        "chat_id": chat_id,
        "text": text
    }

    if reply_markup:
        data["reply_markup"] = reply_markup

    return telegram("sendMessage", data)


def answer_callback(callback_id, text=""):
    telegram("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text
    })


def main_menu():
    return {
        "keyboard": [
            [
                {"text": "📋 Заявки"},
                {"text": "📊 Статистика"}
            ],
            [
                {"text": "🔗 Ссылка"},
                {"text": "🏢 Компания"}
            ],
            [
                {"text": "👥 Сотрудники"},
                {"text": "❓ Помощь"}
            ]
        ],
        "resize_keyboard": True
    }


# =========================
# COMPANY ACCESS
# =========================

def get_company(user_id):
    with db() as con:
        return con.execute("""
            SELECT c.*
            FROM companies c
            LEFT JOIN employees e ON e.company_id = c.id
            WHERE c.owner_id = ? OR e.user_id = ?
            ORDER BY CASE WHEN c.owner_id = ? THEN 0 ELSE 1 END
            LIMIT 1
        """, (user_id, user_id, user_id)).fetchone()


def get_owned_company(user_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM companies WHERE owner_id = ?",
            (user_id,)
        ).fetchone()


def is_owner(user_id, company):
    return company and company["owner_id"] == user_id


# =========================
# COMPANY
# =========================

def create_company(chat_id, user_id, name):
    if not name:
        send_message(
            chat_id,
            "Укажите название компании:\n/create Моя компания"
        )
        return

    existing = get_owned_company(user_id)

    if existing:
        company = existing
    else:
        code = secrets.token_urlsafe(8)

        with db() as con:
            con.execute(
                "INSERT INTO companies (owner_id, name, code) "
                "VALUES (?, ?, ?)",
                (user_id, name[:100], code)
            )

        company = get_owned_company(user_id)

    link = f"https://t.me/{BOT_USERNAME}?start={company['code']}"

    send_message(
        chat_id,
        f"✅ Компания «{company['name']}» готова!\n\n"
        f"🔗 Ссылка для клиентов:\n{link}\n\n"
        "Отправьте эту ссылку своим клиентам.",
        main_menu()
    )


def show_company(chat_id, user_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Сначала создайте компанию: /create")
        return

    role = "Владелец" if is_owner(user_id, company) else "Сотрудник"

    send_message(
        chat_id,
        f"🏢 Компания: {company['name']}\n"
        f"🆔 Номер компании: {company['id']}\n"
        f"👤 Ваша роль: {role}\n"
        f"🔗 Ссылка:\n"
        f"https://t.me/{BOT_USERNAME}?start={company['code']}",
        main_menu()
    )


def rename_company(chat_id, user_id, name):
    company = get_owned_company(user_id)

    if not company:
        send_message(chat_id, "Только владелец может изменить название.")
        return

    if not name:
        send_message(chat_id, "Используйте: /rename Новое название")
        return

    with db() as con:
        con.execute(
            "UPDATE companies SET name = ? WHERE id = ?",
            (name[:100], company["id"])
        )

    send_message(chat_id, f"✅ Новое название: {name[:100]}")


def show_link(chat_id, user_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Сначала создайте компанию: /create")
        return

    send_message(
        chat_id,
        "🔗 Ваша ссылка для клиентов:\n\n"
        f"https://t.me/{BOT_USERNAME}?start={company['code']}",
        main_menu()
    )


# =========================
# LEADS
# =========================

def lead_buttons(lead):
    lead_id = lead["id"]

    status_button = (
        {"text": "↩️ Вернуть в новые", "callback_data": f"reopen:{lead_id}"}
        if lead["status"] == "completed"
        else {"text": "✅ Закрыть", "callback_data": f"close:{lead_id}"}
    )

    return {
        "inline_keyboard": [
            [
                {"text": "🔍 Подробнее", "callback_data": f"view:{lead_id}"},
                status_button
            ],
            [
                {"text": "🗑 Удалить", "callback_data": f"delete:{lead_id}"}
            ]
        ]
    }


def show_leads(chat_id, user_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Сначала создайте компанию: /create")
        return

    with db() as con:
        leads = con.execute("""
            SELECT *
            FROM leads
            WHERE company_id = ?
            ORDER BY id DESC
            LIMIT 20
        """, (company["id"],)).fetchall()

    if not leads:
        send_message(chat_id, "📭 Пока заявок нет.", main_menu())
        return

    send_message(
        chat_id,
        f"📋 Последние заявки компании «{company['name']}»:",
        main_menu()
    )

    for lead in leads:
        status = (
            "✅ Закрыта"
            if lead["status"] == "completed"
            else "🆕 Новая"
        )

        send_message(
            chat_id,
            f"Заявка №{lead['id']}\n"
            f"👤 {lead['client_name']}\n"
            f"📞 {lead['phone']}\n"
            f"📌 {status}",
            lead_buttons(lead)
        )


def show_lead(chat_id, user_id, lead_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Компания не найдена.")
        return

    with db() as con:
        lead = con.execute("""
            SELECT *
            FROM leads
            WHERE id = ? AND company_id = ?
        """, (lead_id, company["id"])).fetchone()

    if not lead:
        send_message(chat_id, "❌ Заявка не найдена.")
        return

    status = (
        "✅ Закрыта"
        if lead["status"] == "completed"
        else "🆕 Новая"
    )

    send_message(
        chat_id,
        f"📄 Заявка №{lead['id']}\n\n"
        f"🏢 Компания: {company['name']}\n"
        f"👤 Клиент: {lead['client_name']}\n"
        f"📞 Телефон: {lead['phone']}\n"
        f"📝 Запрос: {lead['request']}\n"
        f"📌 Статус: {status}",
        lead_buttons(lead)
    )


def update_lead_status(chat_id, user_id, lead_id, status):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Компания не найдена.")
        return

    with db() as con:
        result = con.execute(
            "UPDATE leads SET status = ? "
            "WHERE id = ? AND company_id = ?",
            (status, lead_id, company["id"])
        )

    if result.rowcount:
        message = (
            "✅ Заявка закрыта."
            if status == "completed"
            else "↩️ Заявка снова открыта."
        )
        send_message(chat_id, message)
        show_lead(chat_id, user_id, lead_id)
    else:
        send_message(chat_id, "Заявка не найдена.")


def delete_lead(chat_id, user_id, lead_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Компания не найдена.")
        return

    with db() as con:
        result = con.execute(
            "DELETE FROM leads WHERE id = ? AND company_id = ?",
            (lead_id, company["id"])
        )

    if result.rowcount:
        send_message(chat_id, f"🗑 Заявка №{lead_id} удалена.")
    else:
        send_message(chat_id, "Заявка не найдена.")


# =========================
# STATISTICS
# =========================

def show_stats(chat_id, user_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Сначала создайте компанию: /create")
        return

    with db() as con:
        stats = con.execute("""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'new' THEN 1 ELSE 0 END) AS new_count,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count
            FROM leads
            WHERE company_id = ?
        """, (company["id"],)).fetchone()

    with db() as con:
        employees = con.execute(
            "SELECT COUNT(*) AS total FROM employees WHERE company_id = ?",
            (company["id"],)
        ).fetchone()["total"]

    send_message(
        chat_id,
        f"📊 Статистика «{company['name']}»\n\n"
        f"📥 Всего заявок: {stats['total'] or 0}\n"
        f"🆕 Новых: {stats['new_count'] or 0}\n"
        f"✅ Закрытых: {stats['completed_count'] or 0}\n"
        f"👥 Сотрудников: {employees}",
        main_menu()
    )


# =========================
# EMPLOYEES
# =========================

def show_employees(chat_id, user_id):
    company = get_company(user_id)

    if not company:
        send_message(chat_id, "Сначала создайте компанию: /create")
        return

    with db() as con:
        employees = con.execute(
            "SELECT user_id FROM employees WHERE company_id = ?",
            (company["id"],)
        ).fetchall()

    if not employees:
        send_message(
            chat_id,
            "👥 Пока сотрудников нет.\n\n"
            "Добавить сотрудника:\n/add_employee TELEGRAM_ID"
        )
        return

    result = ["👥 Сотрудники компании:"]

    for employee in employees:
        result.append(f"ID: {employee['user_id']}")

    result.append("\nУдалить сотрудника:\n/remove_employee TELEGRAM_ID")

    send_message(chat_id, "\n".join(result))


def add_employee(chat_id, user_id, employee_id):
    company = get_owned_company(user_id)

    if not company:
        send_message(chat_id, "Добавлять сотрудников может только владелец.")
        return

    try:
        employee_id = int(employee_id)
    except ValueError:
        send_message(chat_id, "Укажите числовой Telegram ID.")
        return

    if employee_id == user_id:
        send_message(chat_id, "Вы уже являетесь владельцем компании.")
        return

    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO employees (company_id, user_id) "
            "VALUES (?, ?)",
            (company["id"], employee_id)
        )

    send_message(chat_id, f"✅ Сотрудник {employee_id} добавлен.")


def remove_employee(chat_id, user_id, employee_id):
    company = get_owned_company(user_id)

    if not company:
        send_message(chat_id, "Удалять сотрудников может только владелец.")
        return

    try:
        employee_id = int(employee_id)
    except ValueError:
        send_message(chat_id, "Укажите числовой Telegram ID.")
        return

    with db() as con:
        result = con.execute(
            "DELETE FROM employees WHERE company_id = ? AND user_id = ?",
            (company["id"], employee_id)
        )

    if result.rowcount:
        send_message(chat_id, "✅ Сотрудник удалён.")
    else:
        send_message(chat_id, "Сотрудник не найден.")


# =========================
# PLANS
# =========================

def show_plans(chat_id):
    send_message(
        chat_id,
        "💳 Тарифы LEADPULSE\n\n"
        "🆓 START — базовое управление заявками.\n"
        "🚀 PRO — расширенная аналитика и инструменты.\n"
        "🏢 BUSINESS — функции для команд.\n\n"
        "Платёжная система пока не подключена. "
        "Сейчас тарифы информационные."
    )


# =========================
# ADMIN
# =========================

def admin_stats(chat_id, user_id):
    if user_id not in ADMIN_IDS:
        send_message(chat_id, "⛔ Доступ запрещён.")
        return

    with db() as con:
        companies = con.execute(
            "SELECT COUNT(*) FROM companies"
        ).fetchone()[0]

        leads = con.execute(
            "SELECT COUNT(*) FROM leads"
        ).fetchone()[0]

        employees = con.execute(
            "SELECT COUNT(*) FROM employees"
        ).fetchone()[0]

    send_message(
        chat_id,
        "🛡 Административная панель LEADPULSE\n\n"
        f"🏢 Компаний: {companies}\n"
        f"📥 Заявок: {leads}\n"
        f"👥 Сотрудников: {employees}"
    )


# =========================
# CLIENT APPLICATION
# =========================

def start_application(chat_id, code):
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
            (chat_id, company_id, client_name, phone, request, step)
            VALUES (?, ?, NULL, NULL, NULL, 'name')
        """, (chat_id, company["id"]))

    send_message(
        chat_id,
        f"👋 Вы оставляете заявку компании «{company['name']}».\n\n"
        "Как вас зовут?\n\n"
        "Для отмены отправьте /cancel"
    )


def process_application(chat_id, text):
    with db() as con:
        session = con.execute(
            "SELECT * FROM lead_sessions WHERE chat_id = ?",
            (chat_id,)
        ).fetchone()

        if not session:
            return False

        if session["step"] == "name":
            con.execute(
                "UPDATE lead_sessions SET client_name = ?, step = 'phone' "
                "WHERE chat_id = ?",
                (text[:100], chat_id)
            )

            send_message(chat_id, "📞 Теперь отправьте номер телефона.")
            return True

        if session["step"] == "phone":
            con.execute(
                "UPDATE lead_sessions SET phone = ?, step = 'request' "
                "WHERE chat_id = ?",
                (text[:30], chat_id)
            )

            send_message(chat_id, "📝 Опишите, какая услуга вам нужна.")
            return True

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

            owner = con.execute(
                "SELECT owner_id, name FROM companies WHERE id = ?",
                (session["company_id"],)
            ).fetchone()

            employees = con.execute(
                "SELECT user_id FROM employees WHERE company_id = ?",
                (session["company_id"],)
            ).fetchall()

            lead_id = con.execute(
                "SELECT last_insert_rowid()"
            ).fetchone()[0]

            con.execute(
                "DELETE FROM lead_sessions WHERE chat_id = ?",
                (chat_id,)
            )

    if owner:
        notification = (
            f"🔔 Новая заявка №{lead_id}!\n\n"
            f"🏢 Компания: {owner['name']}\n"
            f"👤 Клиент: {session['client_name']}\n"
            f"📞 Телефон: {session['phone']}\n"
            f"📝 Запрос: {text[:1000]}"
        )

        send_message(
            owner["owner_id"],
            notification,
            {
                "inline_keyboard": [[
                    {
                        "text": "🔍 Открыть заявку",
                        "callback_data": f"view:{lead_id}"
                    }
                ]]
            }
        )

        for employee in employees:
            send_message(employee["user_id"], notification)

    send_message(
        chat_id,
        "✅ Ваша заявка успешно отправлена!\n"
        "Спасибо за обращение."
    )

    return True


# =========================
# CALLBACK BUTTONS
# =========================

def handle_callback(callback):
    callback_id = callback["id"]
    user_id = callback["from"]["id"]
    chat_id = callback["message"]["chat"]["id"]
    data = callback.get("data", "")

    parts = data.split(":")

    if len(parts) != 2 or not parts[1].isdigit():
        answer_callback(callback_id, "Некорректное действие.")
        return

    action = parts[0]
    lead_id = int(parts[1])

    company = get_company(user_id)

    if not company:
        answer_callback(callback_id, "Нет доступа к компании.")
        return

    with db() as con:
        lead = con.execute(
            "SELECT id FROM leads WHERE id = ? AND company_id = ?",
            (lead_id, company["id"])
        ).fetchone()

    if not lead:
        answer_callback(callback_id, "Заявка не найдена.")
        return

    answer_callback(callback_id)

    if action == "view":
        show_lead(chat_id, user_id, lead_id)

    elif action == "close":
        update_lead_status(chat_id, user_id, lead_id, "completed")

    elif action == "reopen":
        update_lead_status(chat_id, user_id, lead_id, "new")

    elif action == "delete":
        telegram("sendMessage", {
            "chat_id": chat_id,
            "text": f"Удалить заявку №{lead_id}?",
            "reply_markup": {
                "inline_keyboard": [[
                    {
                        "text": "Да, удалить",
                        "callback_data": f"confirmdelete:{lead_id}"
                    },
                    {
                        "text": "Отмена",
                        "callback_data": f"canceldelete:{lead_id}"
                    }
                ]]
            }
        })

    elif action == "confirmdelete":
        delete_lead(chat_id, user_id, lead_id)

    elif action == "canceldelete":
        send_message(chat_id, "Удаление отменено.")


# =========================
# MESSAGE HANDLER
# =========================

def handle_message(message):
    chat_id = message["chat"]["id"]
    user_id = message["from"]["id"]
    text = message.get("text", "").strip()

    if not text:
        send_message(chat_id, "Отправьте текстовое сообщение.")
        return

    # Cancel
    if text == "/cancel":
        with db() as con:
            con.execute(
                "DELETE FROM lead_sessions WHERE chat_id = ?",
                (chat_id,)
            )
        send_message(chat_id, "❌ Действие отменено.")
        return

    # Start
    if text == "/start" or text.startswith("/start "):
        parts = text.split(maxsplit=1)

        if len(parts) == 2:
            start_application(chat_id, parts[1].strip())
        else:
            send_message(
                chat_id,
                "👋 Добро пожаловать в LEADPULSE!\n\n"
                "Создайте компанию:\n/create Название\n\n"
                "📋 Заявки: /leads\n"
                "📊 Статистика: /stats\n"
                "🔗 Ссылка: /link\n"
                "❓ Помощь: /help",
                main_menu()
            )
        return

    # Help
    if text in ("/help", "❓ Помощь"):
        send_message(
            chat_id,
            "📚 Команды LEADPULSE\n\n"
            "/create Название — создать компанию\n"
            "/link — ссылка для клиентов\n"
            "/company — информация о компании\n"
            "/rename Название — изменить название\n"
            "/leads — список заявок\n"
            "/lead НОМЕР — открыть заявку\n"
            "/done НОМЕР — закрыть заявку\n"
            "/reopen НОМЕР — вернуть заявку\n"
            "/delete НОМЕР — удалить заявку\n"
            "/stats — статистика\n"
            "/add_employee ID — добавить сотрудника\n"
            "/remove_employee ID — удалить сотрудника\n"
            "/employees — список сотрудников\n"
            "/plans — тарифы\n"
            "/cancel — отменить заполнение",
            main_menu()
        )
        return

    # Create
    if text == "/create" or text.startswith("/create "):
        create_company(
            chat_id,
            user_id,
            text[len("/create"):].strip()
        )
        return

    # Company
    if text in ("/company", "🏢 Компания"):
        show_company(chat_id, user_id)
        return

    # Rename
    if text.startswith("/rename"):
        rename_company(
            chat_id,
            user_id,
            text[len("/rename"):].strip()
        )
        return

    # Link
    if text in ("/link", "🔗 Ссылка"):
        show_link(chat_id, user_id)
        return

    # Leads
    if text in ("/leads", "📋 Заявки"):
        show_leads(chat_id, user_id)
        return

    # Single lead
    if text.startswith("/lead"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /lead НОМЕР")
            return

        show_lead(chat_id, user_id, int(parts[1]))
        return

    # Close lead
    if text.startswith("/done"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /done НОМЕР")
            return

        update_lead_status(
            chat_id, user_id, int(parts[1]), "completed"
        )
        return

    # Reopen lead
    if text.startswith("/reopen"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /reopen НОМЕР")
            return

        update_lead_status(
            chat_id, user_id, int(parts[1]), "new"
        )
        return

    # Delete lead
    if text.startswith("/delete"):
        parts = text.split()

        if len(parts) != 2 or not parts[1].isdigit():
            send_message(chat_id, "Используйте: /delete НОМЕР")
            return

        lead_id = int(parts[1])
        company = get_company(user_id)

        if not company:
            send_message(chat_id, "Компания не найдена.")
            return

        with db() as con:
            lead = con.execute(
                "SELECT id FROM leads WHERE id = ? AND company_id = ?",
                (lead_id, company["id"])
            ).fetchone()

        if not lead:
            send_message(chat_id, "Заявка не найдена.")
            return

        send_message(
            chat_id,
            f"Удалить заявку №{lead_id}?",
            {
                "inline_keyboard": [[
                    {
                        "text": "Да, удалить",
                        "callback_data": f"confirmdelete:{lead_id}"
                    },
                    {
                        "text": "Отмена",
                        "callback_data": f"canceldelete:{lead_id}"
                    }
                ]]
            }
        )
        return

    # Statistics
    if text in ("/stats", "📊 Статистика"):
        show_stats(chat_id, user_id)
        return

    # Employees
    if text in ("/employees", "👥 Сотрудники"):
        show_employees(chat_id, user_id)
        return

    if text.startswith("/add_employee"):
        parts = text.split(maxsplit=1)
        if len(parts) != 2:
            send_message(chat_id, "Используйте: /add_employee TELEGRAM_ID")
            return
        add_employee(chat_id, user_id, parts[1])
        return

    if text.startswith("/remove_employee"):
        parts = text.split(maxsplit=1)
        if len(parts) != 2:
            send_message(chat_id, "Используйте: /remove_employee TELEGRAM_ID")
            return
        remove_employee(chat_id, user_id, parts[1])
        return

    # Plans
    if text in ("/plans", "💳 Тарифы"):
        show_plans(chat_id)
        return

    # Admin
    if text == "/admin_stats":
        admin_stats(chat_id, user_id)
        return

    # Client application
    if process_application(chat_id, text):
        return

    send_message(chat_id, "Неизвестная команда. Используйте /help.")


# =========================
# FLASK WEBHOOK
# =========================

init_db()


@app.route("/", methods=["GET"])
def home():
    return "LEADPULSE is running!"


@app.route("/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}

    try:
        if "message" in update:
            handle_message(update["message"])

        elif "callback_query" in update:
            handle_callback(update["callback_query"])

    except Exception as error:
        print("Ошибка обработки:", error)

    return "OK", 200


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 10000))
    )
