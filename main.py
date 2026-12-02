import os
import json
import secrets
import logging
from contextlib import contextmanager

import requests
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request

# ---------------------------------------------------------
# LEADPULSE — Telegram CRM bot
# Database: PostgreSQL (Neon)
# Required Render environment variables: BOT_TOKEN, DATABASE_URL
# Optional: ADMIN_IDS (comma-separated Telegram user IDs)
# ---------------------------------------------------------

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("leadpulse")

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_IDS = {
    item.strip() for item in os.getenv("ADMIN_IDS", "").split(",") if item.strip()
}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is missing")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
app = Flask(__name__)


# -------------------------- DATABASE ----------------------

@contextmanager
def db():
    conn = psycopg2.connect(DATABASE_URL, sslmode="require", cursor_factory=RealDictCursor)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    statements = [
        """
        CREATE TABLE IF NOT EXISTS companies (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            owner_id BIGINT NOT NULL,
            invite_code TEXT UNIQUE NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS employees (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(company_id, user_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS leads (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            client_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            request TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            priority TEXT NOT NULL DEFAULT 'normal',
            note TEXT DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_states (
            user_id BIGINT PRIMARY KEY,
            state TEXT NOT NULL,
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_leads_company_created ON leads(company_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_status ON leads(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_employees_user ON employees(user_id)",
    ]
    with db() as conn:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)


def query_one(sql, params=()):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()


def query_all(sql, params=()):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def execute(sql, params=(), returning=False):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone() if returning else None


# -------------------------- TELEGRAM ----------------------

def tg(method, payload=None, files=None):
    try:
        response = requests.post(
            f"{API}/{method}",
            data=payload if files else None,
            json=payload if not files else None,
            files=files,
            timeout=20
        )
        result = response.json()
        if not result.get("ok"):
            logger.warning("Telegram API %s: %s", method, result)
        return result
    except Exception:
        logger.exception("Telegram API request failed")
        return {"ok": False}


def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg("sendMessage", payload)


def answer_callback(callback_id, text=""):
    return tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def main_keyboard():
    return {
        "keyboard": [
            [{"text": "📥 Заявки"}, {"text": "📊 Статистика"}],
            [{"text": "🏢 Компания"}, {"text": "⚙️ Настройки"}],
            [{"text": "👥 Сотрудники"}, {"text": "❓ Помощь"}],
        ],
        "resize_keyboard": True
    }


def inline_keyboard(rows):
    return {"inline_keyboard": rows}


# -------------------------- USER / COMPANY ----------------

def get_company_for_user(user_id):
    company = query_one(
        "SELECT * FROM companies WHERE owner_id = %s ORDER BY id LIMIT 1",
        (user_id,)
    )
    if company:
        return company, "owner"

    employee = query_one(
        """
        SELECT c.* FROM companies c
        JOIN employees e ON e.company_id = c.id
        WHERE e.user_id = %s ORDER BY c.id LIMIT 1
        """,
        (user_id,)
    )
    if employee:
        return employee, "employee"
    return None, None


def get_company_by_code(code):
    return query_one("SELECT * FROM companies WHERE invite_code = %s", (code,))


def get_lead_for_company(lead_id, company_id):
    return query_one(
        "SELECT * FROM leads WHERE id = %s AND company_id = %s",
        (lead_id, company_id)
    )


def set_state(user_id, state, data=None):
    execute(
        """
        INSERT INTO user_states(user_id, state, data, updated_at)
        VALUES(%s, %s, %s::jsonb, NOW())
        ON CONFLICT(user_id) DO UPDATE
        SET state = EXCLUDED.state, data = EXCLUDED.data, updated_at = NOW()
        """,
        (user_id, state, json.dumps(data or {}, ensure_ascii=False))
    )


def get_state(user_id):
    return query_one("SELECT state, data FROM user_states WHERE user_id = %s", (user_id,))


def clear_state(user_id):
    execute("DELETE FROM user_states WHERE user_id = %s", (user_id,))


def create_company(owner_id, name, description="", phone=""):
    code = secrets.token_urlsafe(9)
    return query_one(
        """
        INSERT INTO companies(name, description, phone, owner_id, invite_code)
        VALUES(%s, %s, %s, %s, %s)
        RETURNING *
        """,
        (name, description, phone, owner_id, code)
    )


def company_link(company):
    return f"https://t.me/LeadPulseSystemBot?start={company['invite_code']}"


def company_card(company, role):
    text = (
        f"🏢 Компания: {company['name']}\n"
        f"🆔 Номер компании: {company['id']}\n"
        f"👤 Ваша роль: {'Владелец' if role == 'owner' else 'Сотрудник'}"
    )
    if company.get("description"):
        text += f"\n📝 Описание: {company['description']}"
    if company.get("phone"):
        text += f"\n📞 Контакт: {company['phone']}"
    text += f"\n\n🔗 Ссылка для клиентов:\n{company_link(company)}"
    return text


def notify_company(company_id, text):
    company = query_one("SELECT owner_id FROM companies WHERE id = %s", (company_id,))
    if company:
        send_message(company["owner_id"], text)
    employees = query_all("SELECT user_id FROM employees WHERE company_id = %s", (company_id,))
    for employee in employees:
        send_message(employee["user_id"], text)


# -------------------------- HELPERS -----------------------

def parse_command(text):
    parts = text.split(maxsplit=1)
    command = parts[0].split("@")[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""
    return command, argument


def safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def format_date(value):
    if not value:
        return "—"
    return value.strftime("%d.%m.%Y %H:%M")


def help_text():
    return (
        "📚 Команды LEADPULSE\n\n"
        "🏢 Компания\n"
        "/create — создать компанию\n"
        "/company — информация о компании\n"
        "/settings — настройки компании\n"
        "/cancel — отменить текущий шаг\n\n"
        "📥 Заявки\n"
        "/leads — последние заявки\n"
        "/leads new — только новые\n"
        "/leads closed — закрытые\n"
        "/lead ID — подробности заявки\n"
        "/search текст — поиск по заявкам\n"
        "/done ID — закрыть заявку\n"
        "/reopen ID — открыть заявку снова\n"
        "/priority ID high|normal|low — приоритет\n"
        "/note ID текст — заметка к заявке\n"
        "/delete ID — удалить заявку\n\n"
        "👥 Команда\n"
        "/employees — сотрудники\n"
        "/add_employee TELEGRAM_ID — добавить\n"
        "/remove_employee TELEGRAM_ID — удалить\n\n"
        "/stats — статистика\n"
        "/plans — тарифы"
    )


# -------------------------- COMPANY WIZARD ----------------

def start_company_creation(chat_id, user_id):
    existing, _ = get_company_for_user(user_id)
    if existing:
        send_message(
            chat_id,
            "У вас уже есть компания.\nОткройте её карточку командой /company "
            "или измените данные через /settings.",
            main_keyboard()
        )
        return
    set_state(user_id, "company_name", {})
    send_message(chat_id, "🏢 Как называется ваша компания?")


def finish_company_creation(chat_id, user_id, data):
    company = create_company(
        user_id,
        data["name"],
        data.get("description", ""),
        data.get("phone", "")
    )
    clear_state(user_id)
    send_message(
        chat_id,
        "✅ Компания создана!\n\n" + company_card(company, "owner"),
        main_keyboard()
    )


def handle_company_wizard(chat_id, user_id, state, data, text):
    if state == "company_name":
        if len(text) < 2 or len(text) > 80:
            send_message(chat_id, "Название должно содержать от 2 до 80 символов. Попробуйте ещё раз.")
            return True
        data["name"] = text
        set_state(user_id, "company_description", data)
        send_message(chat_id, "📝 Добавьте описание компании или отправьте /skip, чтобы пропустить.")
        return True

    if state == "company_description":
        data["description"] = "" if text.lower() == "/skip" else text[:500]
        set_state(user_id, "company_phone", data)
        send_message(chat_id, "📞 Укажите контактный телефон компании или отправьте /skip.")
        return True

    if state == "company_phone":
        data["phone"] = "" if text.lower() == "/skip" else text[:40]
        finish_company_creation(chat_id, user_id, data)
        return True

    return False


# -------------------------- LEAD INTAKE -------------------

def start_lead_intake(chat_id, user_id, company):
    set_state(user_id, "lead_client_name", {"company_id": company["id"]})
    send_message(chat_id, f"👋 Вы оставляете заявку компании «{company['name']}».\n\nКак вас зовут?")


def handle_lead_wizard(chat_id, user_id, state, data, text):
    if state == "lead_client_name":
        if len(text) < 2 or len(text) > 100:
            send_message(chat_id, "Введите имя длиной от 2 до 100 символов.")
            return True
        data["client_name"] = text
        set_state(user_id, "lead_phone", data)
        send_message(chat_id, "📞 Укажите номер телефона для связи.")
        return True

    if state == "lead_phone":
        if len(text) < 5 or len(text) > 40:
            send_message(chat_id, "Проверьте номер телефона и отправьте его ещё раз.")
            return True
        data["phone"] = text
        set_state(user_id, "lead_request", data)
        send_message(chat_id, "📝 Опишите, что вам требуется.")
        return True

    if state == "lead_request":
        if len(text) < 2 or len(text) > 2000:
            send_message(chat_id, "Описание запроса должно содержать от 2 до 2000 символов.")
            return True
        company_id = data["company_id"]
        lead = query_one(
            """
            INSERT INTO leads(company_id, client_name, phone, request)
            VALUES(%s, %s, %s, %s) RETURNING *
            """,
            (company_id, data["client_name"], data["phone"], text)
        )
        clear_state(user_id)
        send_message(chat_id, "✅ Спасибо! Ваша заявка отправлена компании.")
        notify_company(
            company_id,
            f"🔔 Новая заявка №{lead['id']}!\n"
            f"👤 Клиент: {lead['client_name']}\n"
            f"📞 Телефон: {lead['phone']}\n"
            f"📝 Запрос: {lead['request']}"
        )
        return True

    return False


# -------------------------- COMMANDS ----------------------

def handle_message(message):
    chat_id = message["chat"]["id"]
    user = message.get("from", {})
    user_id = user.get("id")
    text = (message.get("text") or "").strip()

    if not user_id or not text:
        return

    if text == "📥 Заявки":
        text = "/leads"
    elif text == "📊 Статистика":
        text = "/stats"
    elif text == "🏢 Компания":
        text = "/company"
    elif text == "⚙️ Настройки":
        text = "/settings"
    elif text == "👥 Сотрудники":
        text = "/employees"
    elif text == "❓ Помощь":
        text = "/help"

    if text.startswith("/cancel"):
        clear_state(user_id)
        send_message(chat_id, "Текущий шаг отменён.", main_keyboard())
        return

    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            company = get_company_by_code(parts[1].strip())
            if company:
                start_lead_intake(chat_id, user_id, company)
                return
        send_message(
            chat_id,
            "👋 Добро пожаловать в LEADPULSE!\n\n"
            "Создайте компанию командой /create\n"
            "Или используйте меню ниже.",
            main_keyboard()
        )
        return

    if text.startswith("/create"):
        start_company_creation(chat_id, user_id)
        return

    state_row = get_state(user_id)
    if state_row:
        state = state_row["state"]
        data = state_row["data"] or {}
        if handle_company_wizard(chat_id, user_id, state, data, text):
            return
        if handle_lead_wizard(chat_id, user_id, state, data, text):
            return

    command, argument = parse_command(text)

    if command in ("/help",):
        send_message(chat_id, help_text(), main_keyboard())
        return

    company, role = get_company_for_user(user_id)

    if command == "/company":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create", main_keyboard())
        else:
            send_message(chat_id, company_card(company, role), main_keyboard())
        return

    if command == "/settings":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Изменять настройки компании может только владелец.")
            return
        keyboard = inline_keyboard([
            [{"text": "Изменить название", "callback_data": "set_name"}],
            [{"text": "Изменить описание", "callback_data": "set_description"}],
            [{"text": "Изменить телефон", "callback_data": "set_phone"}],
        ])
        send_message(chat_id, "⚙️ Настройки компании. Что хотите изменить?", keyboard)
        return

    if command == "/leads":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        status_filter = argument.lower() if argument else "all"
        if status_filter not in ("all", "new", "closed"):
            send_message(chat_id, "Использование: /leads [new|closed]")
            return
        if status_filter == "all":
            rows = query_all(
                "SELECT * FROM leads WHERE company_id=%s ORDER BY created_at DESC LIMIT 15",
                (company["id"],)
            )
        else:
            rows = query_all(
                "SELECT * FROM leads WHERE company_id=%s AND status=%s ORDER BY created_at DESC LIMIT 15",
                (company["id"], status_filter)
            )
        if not rows:
            send_message(chat_id, "Заявок пока нет.")
            return
        lines = ["📥 Заявки компании «%s»:" % company["name"]]
        for lead in rows:
            status = "🆕" if lead["status"] == "new" else "✅"
            priority = {"high": "🔴", "normal": "🟡", "low": "🟢"}.get(lead["priority"], "🟡")
            lines.append(
                f"{status} №{lead['id']} {priority} — {lead['client_name']} "
                f"({format_date(lead['created_at'])})"
            )
        lines.append("\nПодробности: /lead ID")
        send_message(chat_id, "\n".join(lines))
        return

    if command == "/lead":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        lead_id = safe_int(argument)
        lead = get_lead_for_company(lead_id, company["id"]) if lead_id else None
        if not lead:
            send_message(chat_id, "Заявка не найдена.")
            return
        status = "Новая" if lead["status"] == "new" else "Закрыта"
        priority = {"high": "Высокий", "normal": "Обычный", "low": "Низкий"}.get(lead["priority"], "Обычный")
        send_message(
            chat_id,
            f"📄 Заявка №{lead['id']}\n"
            f"👤 Клиент: {lead['client_name']}\n"
            f"📞 Телефон: {lead['phone']}\n"
            f"📝 Запрос: {lead['request']}\n"
            f"📌 Статус: {status}\n"
            f"🚦 Приоритет: {priority}\n"
            f"💬 Заметка: {lead['note'] or '—'}\n"
            f"🕒 Создана: {format_date(lead['created_at'])}",
            inline_keyboard([
                [{"text": "Закрыть" if lead["status"] == "new" else "Открыть снова",
                  "callback_data": f"toggle_{lead['id']}"}],
            ])
        )
        return

    if command == "/done" or command == "/reopen":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        lead_id = safe_int(argument)
        lead = get_lead_for_company(lead_id, company["id"]) if lead_id else None
        if not lead:
            send_message(chat_id, "Заявка не найдена.")
            return
        new_status = "closed" if command == "/done" else "new"
        execute(
            "UPDATE leads SET status=%s, updated_at=NOW() WHERE id=%s AND company_id=%s",
            (new_status, lead_id, company["id"])
        )
        send_message(chat_id, "✅ Заявка закрыта." if new_status == "closed" else "↩️ Заявка снова открыта.")
        return

    if command == "/delete":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        lead_id = safe_int(argument)
        if not lead_id or not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute("DELETE FROM leads WHERE id=%s AND company_id=%s", (lead_id, company["id"]))
        send_message(chat_id, "🗑 Заявка удалена.")
        return

    if command == "/priority":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        parts = argument.split(maxsplit=1)
        if len(parts) != 2 or not safe_int(parts[0]) or parts[1] not in ("high", "normal", "low"):
            send_message(chat_id, "Использование: /priority ID high|normal|low")
            return
        lead_id = int(parts[0])
        if not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute(
            "UPDATE leads SET priority=%s, updated_at=NOW() WHERE id=%s AND company_id=%s",
            (parts[1], lead_id, company["id"])
        )
        send_message(chat_id, "🚦 Приоритет обновлён.")
        return

    if command == "/note":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        parts = argument.split(maxsplit=1)
        if len(parts) != 2 or not safe_int(parts[0]):
            send_message(chat_id, "Использование: /note ID текст заметки")
            return
        lead_id = int(parts[0])
        if not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute(
            "UPDATE leads SET note=%s, updated_at=NOW() WHERE id=%s AND company_id=%s",
            (parts[1][:1000], lead_id, company["id"])
        )
        send_message(chat_id, "💬 Заметка сохранена.")
        return

    if command == "/search":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if not argument:
            send_message(chat_id, "Укажите текст для поиска: /search имя или телефон")
            return
        pattern = f"%{argument}%"
        rows = query_all(
            """
            SELECT * FROM leads
            WHERE company_id=%s AND
            (client_name ILIKE %s OR phone ILIKE %s OR request ILIKE %s)
            ORDER BY created_at DESC LIMIT 15
            """,
            (company["id"], pattern, pattern, pattern)
        )
        if not rows:
            send_message(chat_id, "Ничего не найдено.")
        else:
            lines = ["🔎 Результаты поиска:"]
            for lead in rows:
                lines.append(f"№{lead['id']} — {lead['client_name']} — {lead['phone']}")
            send_message(chat_id, "\n".join(lines))
        return

    if command == "/stats":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        stats = query_one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE status='new') AS new_count,
                   COUNT(*) FILTER (WHERE status='closed') AS closed_count,
                   COUNT(*) FILTER (WHERE priority='high') AS high_count
            FROM leads WHERE company_id=%s
            """,
            (company["id"],)
        )
        employee_count = query_one(
            "SELECT COUNT(*) AS n FROM employees WHERE company_id=%s",
            (company["id"],)
        )["n"]
        send_message(
            chat_id,
            f"📊 Статистика «{company['name']}»\n\n"
            f"📥 Всего заявок: {stats['total']}\n"
            f"🆕 Новых: {stats['new_count']}\n"
            f"✅ Закрытых: {stats['closed_count']}\n"
            f"🔴 Высокий приоритет: {stats['high_count']}\n"
            f"👥 Сотрудников: {employee_count}"
        )
        return

    if command == "/employees":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        rows = query_all(
            "SELECT user_id FROM employees WHERE company_id=%s ORDER BY created_at",
            (company["id"],)
        )
        if not rows:
            send_message(chat_id, "Пока сотрудников нет.\nДобавить: /add_employee TELEGRAM_ID")
        else:
            lines = ["👥 Сотрудники:"]
            lines.extend(f"• {row['user_id']}" for row in rows)
            lines.append("\nУдалить: /remove_employee TELEGRAM_ID")
            send_message(chat_id, "\n".join(lines))
        return

    if command == "/add_employee":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Добавлять сотрудников может только владелец.")
            return
        employee_id = safe_int(argument)
        if not employee_id or employee_id == user_id:
            send_message(chat_id, "Укажите корректный Telegram ID сотрудника.")
            return
        execute(
            "INSERT INTO employees(company_id, user_id) VALUES(%s, %s) ON CONFLICT DO NOTHING",
            (company["id"], employee_id)
        )
        send_message(chat_id, f"✅ Сотрудник {employee_id} добавлен.")
        send_message(employee_id, f"Вас добавили в компанию «{company['name']}» в LEADPULSE.")
        return

    if command == "/remove_employee":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Удалять сотрудников может только владелец.")
            return
        employee_id = safe_int(argument)
        if not employee_id:
            send_message(chat_id, "Использование: /remove_employee TELEGRAM_ID")
            return
        execute(
            "DELETE FROM employees WHERE company_id=%s AND user_id=%s",
            (company["id"], employee_id)
        )
        send_message(chat_id, "✅ Сотрудник удалён.")
        send_message(employee_id, f"Ваш доступ к компании «{company['name']}» был закрыт.")
        return

    if command == "/plans":
        send_message(
            chat_id,
            "💳 Тарифы LEADPULSE\n\n"
            "🆓 Бесплатный — базовое управление заявками.\n"
            "🚀 Pro — расширенная аналитика, больше сотрудников и дополнительные инструменты.\n\n"
            "Оплата пока не подключена. Тарифы приведены для ознакомления."
        )
        return

    if command == "/admin_stats":
        if str(user_id) not in ADMIN_IDS:
            send_message(chat_id, "⛔ Команда доступна только администратору.")
            return
        stats = query_one(
            "SELECT (SELECT COUNT(*) FROM companies) AS companies, "
            "(SELECT COUNT(*) FROM leads) AS leads, "
            "(SELECT COUNT(*) FROM employees) AS employees"
        )
        send_message(
            chat_id,
            f"🛠 Статистика LEADPULSE\n"
            f"🏢 Компаний: {stats['companies']}\n"
            f"📥 Заявок: {stats['leads']}\n"
            f"👥 Сотрудников: {stats['employees']}"
        )
        return

    if text.startswith("/"):
        send_message(chat_id, "Неизвестная команда. Напишите /help.")
    else:
        send_message(chat_id, "Используйте меню или команду /help.")


# -------------------------- CALLBACKS ---------------------

def handle_callback(callback):
    callback_id = callback["id"]
    data = callback.get("data", "")
    message = callback.get("message", {})
    chat_id = message.get("chat", {}).get("id")
    user_id = callback.get("from", {}).get("id")

    company, role = get_company_for_user(user_id) if user_id else (None, None)

    if data in ("set_name", "set_description", "set_phone"):
        if not company or role != "owner":
            answer_callback(callback_id, "Нет доступа")
            return
        state = {
            "set_name": "edit_company_name",
            "set_description": "edit_company_description",
            "set_phone": "edit_company_phone",
        }[data]
        set_state(user_id, state, {})
        prompts = {
            "set_name": "Введите новое название компании.",
            "set_description": "Введите новое описание или /skip, чтобы очистить.",
            "set_phone": "Введите новый телефон или /skip, чтобы очистить.",
        }
        answer_callback(callback_id)
        send_message(chat_id, prompts[data])
        return

    if data.startswith("toggle_"):
        if not company:
            answer_callback(callback_id, "Компания не найдена")
            return
        lead_id = safe_int(data.split("_", 1)[1])
        lead = get_lead_for_company(lead_id, company["id"]) if lead_id else None
        if not lead:
            answer_callback(callback_id, "Заявка не найдена")
            return
        new_status = "closed" if lead["status"] == "new" else "new"
        execute(
            "UPDATE leads SET status=%s, updated_at=NOW() WHERE id=%s AND company_id=%s",
            (new_status, lead_id, company["id"])
        )
        answer_callback(callback_id, "Статус обновлён")
        send_message(chat_id, "✅ Заявка закрыта." if new_status == "closed" else "↩️ Заявка снова открыта.")
        return

    answer_callback(callback_id)


def handle_edit_state(chat_id, user_id, state, text):
    company, role = get_company_for_user(user_id)
    if not company or role != "owner":
        clear_state(user_id)
        send_message(chat_id, "Нет доступа к настройкам компании.")
        return True

    fields = {
        "edit_company_name": ("name", "Название обновлено."),
        "edit_company_description": ("description", "Описание обновлено."),
        "edit_company_phone": ("phone", "Телефон обновлён."),
    }
    if state not in fields:
        return False

    field, success = fields[state]
    value = "" if text.lower() == "/skip" else text[:500]
    if field == "name" and len(value) < 2:
        send_message(chat_id, "Название слишком короткое. Попробуйте ещё раз.")
        return True

    execute(
        f"UPDATE companies SET {field}=%s WHERE id=%s",
        (value, company["id"])
    )
    clear_state(user_id)
    updated = query_one("SELECT * FROM companies WHERE id=%s", (company["id"],))
    send_message(chat_id, "✅ " + success + "\n\n" + company_card(updated, "owner"), main_keyboard())
    return True


# -------------------------- WEBHOOK -----------------------

@app.route("/", methods=["GET"])
def home():
    return "LEADPULSE is running", 200


@app.route("/health", methods=["GET"])
def health():
    try:
        query_one("SELECT 1 AS ok")
        return {"status": "ok", "database": "connected"}, 200
    except Exception:
        logger.exception("Health check failed")
        return {"status": "error", "database": "unavailable"}, 500


@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        update = request.get_json(force=True, silent=True) or {}
        if "message" in update:
            message = update["message"]
            user_id = message.get("from", {}).get("id")
            text = (message.get("text") or "").strip()
            if user_id and text:
                state_row = get_state(user_id)
                if state_row and state_row["state"].startswith("edit_company_"):
                    if text.startswith("/cancel"):
                        clear_state(user_id)
                        send_message(message["chat"]["id"], "Изменение отменено.", main_keyboard())
                    else:
                        handle_edit_state(message["chat"]["id"], user_id, state_row["state"], text)
                else:
                    handle_message(message)
        elif "callback_query" in update:
            handle_callback(update["callback_query"])
    except Exception:
        logger.exception("Webhook processing error")
    return "OK", 200


# -------------------------- STARTUP -----------------------

init_db()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
