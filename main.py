import os
import json
import secrets
import logging
from contextlib import contextmanager
from datetime import datetime, timezone

import requests
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request
from control_bot import register_control_bot

# LEADPULSE — Telegram CRM bot
# Required Render variables: BOT_TOKEN, DATABASE_URL
# Optional: ADMIN_IDS (comma-separated Telegram user IDs)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("leadpulse")

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is missing")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is missing")

API = f"https://api.telegram.org/bot{BOT_TOKEN}"
app = Flask(__name__)

PLANS = {
    "free": {"name": "FREE", "price_rub": 0, "stars": 0, "leads": 20, "users": 1},
    "start": {"name": "START", "price_rub": 199, "stars": 120, "leads": 100, "users": 3},
    "pro": {"name": "PRO", "price_rub": 499, "stars": 300, "leads": 500, "users": 10},
    "business": {"name": "BUSINESS", "price_rub": 999, "stars": 600, "leads": None, "users": 30},
}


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
        """CREATE TABLE IF NOT EXISTS companies (
            id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '',
            phone TEXT DEFAULT '', owner_id BIGINT NOT NULL, invite_code TEXT UNIQUE NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS employees (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(company_id, user_id))""",
        """CREATE TABLE IF NOT EXISTS leads (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            client_name TEXT NOT NULL, phone TEXT NOT NULL, request TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new', priority TEXT NOT NULL DEFAULT 'normal',
            note TEXT DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS user_states (
            user_id BIGINT PRIMARY KEY, state TEXT NOT NULL,
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS plans (
            code TEXT PRIMARY KEY, name TEXT NOT NULL, price_rub INTEGER NOT NULL,
            monthly_lead_limit INTEGER, employee_limit INTEGER NOT NULL,
            features JSONB NOT NULL DEFAULT '{}'::jsonb,
            is_active BOOLEAN NOT NULL DEFAULT TRUE)""",
        """CREATE TABLE IF NOT EXISTS subscriptions (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
            plan_code TEXT NOT NULL REFERENCES plans(code),
            status TEXT NOT NULL DEFAULT 'active',
            starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ends_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS payments (
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            plan_code TEXT NOT NULL REFERENCES plans(code),
            provider TEXT NOT NULL DEFAULT 'telegram_stars',
            provider_payment_id TEXT UNIQUE,
            idempotency_key TEXT NOT NULL UNIQUE,
            amount_rub INTEGER NOT NULL,
            amount_stars INTEGER,
            currency TEXT NOT NULL DEFAULT 'XTR',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            paid_at TIMESTAMPTZ,
            raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb)""",
        """CREATE TABLE IF NOT EXISTS payment_events (
            id BIGSERIAL PRIMARY KEY, provider TEXT NOT NULL,
            provider_event_id TEXT NOT NULL, payment_id BIGINT REFERENCES payments(id),
            event_type TEXT NOT NULL, payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            processed_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(provider, provider_event_id))""",
        """CREATE TABLE IF NOT EXISTS promo_codes (
            id BIGSERIAL PRIMARY KEY, code TEXT NOT NULL UNIQUE,
            plan_code TEXT NOT NULL REFERENCES plans(code),
            discount_percent INTEGER NOT NULL DEFAULT 0,
            duration_days INTEGER NOT NULL DEFAULT 30, max_uses INTEGER,
            uses_count INTEGER NOT NULL DEFAULT 0, expires_at TIMESTAMPTZ,
            is_active BOOLEAN NOT NULL DEFAULT TRUE)""",
        """CREATE TABLE IF NOT EXISTS user_rate_limits (
            user_id BIGINT PRIMARY KEY,
            window_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            message_count INTEGER NOT NULL DEFAULT 0,
            blocked_until TIMESTAMPTZ
        )""",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_created ON leads(company_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_status ON leads(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_employees_user ON employees(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_payments_company ON payments(company_id, created_at DESC)",
    ]
    with db() as conn:
        with conn.cursor() as cur:
            for statement in statements:
                cur.execute(statement)
            for code, p in PLANS.items():
                cur.execute(
                    """INSERT INTO plans(code,name,price_rub,monthly_lead_limit,employee_limit,is_active)
                    VALUES(%s,%s,%s,%s,%s,TRUE)
                    ON CONFLICT(code) DO UPDATE SET name=EXCLUDED.name,
                    price_rub=EXCLUDED.price_rub,
                    monthly_lead_limit=EXCLUDED.monthly_lead_limit,
                    employee_limit=EXCLUDED.employee_limit,is_active=TRUE""",
                    (code, p["name"], p["price_rub"], p["leads"], p["users"])
                )
            cur.execute(
                """INSERT INTO subscriptions(company_id,plan_code,status)
                SELECT c.id,'free','active' FROM companies c
                ON CONFLICT(company_id) DO NOTHING"""
            )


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

def tg(method, payload=None):
    try:
        response = requests.post(f"{API}/{method}", json=payload or {}, timeout=25)
        result = response.json()
        if not result.get("ok"):
            logger.warning("Telegram API %s: %s", method, result)
        return result
    except Exception:
        logger.exception("Telegram API request failed: %s", method)
        return {"ok": False}


def send_message(chat_id, text, reply_markup=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return tg("sendMessage", payload)


def answer_callback(callback_id, text=""):
    return tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def main_keyboard():
    return {"keyboard": [
        [{"text": "📥 Заявки"}, {"text": "📊 Статистика"}],
        [{"text": "🏢 Компания"}, {"text": "⚙️ Настройки"}],
        [{"text": "👥 Пользователи"}, {"text": "💳 Тарифы"}],
        [{"text": "❓ Помощь"}],
    ], "resize_keyboard": True}


def inline_keyboard(rows):
    return {"inline_keyboard": rows}


# -------------------------- USERS / COMPANY ----------------

def get_company_for_user(user_id):
    company = query_one("SELECT * FROM companies WHERE owner_id=%s ORDER BY id LIMIT 1", (user_id,))
    if company:
        return company, "owner"
    employee = query_one(
        """SELECT c.* FROM companies c JOIN employees e ON e.company_id=c.id
        WHERE e.user_id=%s ORDER BY c.id LIMIT 1""", (user_id,)
    )
    return (employee, "employee") if employee else (None, None)


def get_company_by_code(code):
    return query_one("SELECT * FROM companies WHERE invite_code=%s", (code,))


def get_lead_for_company(lead_id, company_id):
    return query_one("SELECT * FROM leads WHERE id=%s AND company_id=%s", (lead_id, company_id))


def set_state(user_id, state, data=None):
    execute(
        """INSERT INTO user_states(user_id,state,data,updated_at)
        VALUES(%s,%s,%s::jsonb,NOW())
        ON CONFLICT(user_id) DO UPDATE SET state=EXCLUDED.state,
        data=EXCLUDED.data,updated_at=NOW()""",
        (user_id, state, json.dumps(data or {}, ensure_ascii=False))
    )


def get_state(user_id):
    return query_one("SELECT state,data FROM user_states WHERE user_id=%s", (user_id,))


def clear_state(user_id):
    execute("DELETE FROM user_states WHERE user_id=%s", (user_id,))


def create_company(owner_id, name, description="", phone=""):
    code = secrets.token_urlsafe(9)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO companies(name,description,phone,owner_id,invite_code)
                VALUES(%s,%s,%s,%s,%s) RETURNING *""",
                (name, description, phone, owner_id, code)
            )
            company = cur.fetchone()
            cur.execute(
                """INSERT INTO subscriptions(company_id,plan_code,status)
                VALUES(%s,'free','active') ON CONFLICT(company_id) DO NOTHING""",
                (company["id"],)
            )
            return company


def company_link(company):
    return f"https://t.me/LeadPulseSystemBot?start={company['invite_code']}"


def ensure_active_subscription(company_id, cur=None):
    """Downgrade an expired paid subscription to FREE, retaining all CRM data."""
    own_cursor = cur is None
    if own_cursor:
        with db() as conn:
            with conn.cursor() as cursor:
                return ensure_active_subscription(company_id, cursor)
    cur.execute(
        """SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,
        p.employee_limit FROM subscriptions s JOIN plans p ON p.code=s.plan_code
        WHERE s.company_id=%s FOR UPDATE OF s""", (company_id,)
    )
    sub = cur.fetchone()
    if not sub:
        cur.execute(
            """INSERT INTO subscriptions(company_id,plan_code,status)
            VALUES(%s,'free','active') ON CONFLICT(company_id) DO NOTHING""", (company_id,)
        )
        cur.execute(
            """SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,
            p.employee_limit FROM subscriptions s JOIN plans p ON p.code=s.plan_code
            WHERE s.company_id=%s FOR UPDATE OF s""", (company_id,)
        )
        sub = cur.fetchone()
    if sub and sub["plan_code"] != "free" and sub["ends_at"] and sub["ends_at"] <= datetime.now(timezone.utc):
        cur.execute(
            """UPDATE subscriptions SET plan_code='free',status='active',
            starts_at=NOW(),ends_at=NULL,updated_at=NOW() WHERE company_id=%s""",
            (company_id,)
        )
        cur.execute(
            """SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,
            p.employee_limit FROM subscriptions s JOIN plans p ON p.code=s.plan_code
            WHERE s.company_id=%s""", (company_id,)
        )
        sub = cur.fetchone()
    return sub


def get_subscription(company_id):
    return ensure_active_subscription(company_id)


def get_company_usage(company_id):
    return query_one(
        """SELECT COUNT(*) AS leads_count FROM leads WHERE company_id=%s
        AND created_at>=date_trunc('month',NOW())
        AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""", (company_id,)
    )


def get_company_user_count(company_id):
    row = query_one(
        """SELECT (SELECT COUNT(*) FROM employees WHERE company_id=%s)
        + 1 AS users_count""", (company_id,)
    )
    return row["users_count"]


def get_subscription_text(company_id):
    sub = get_subscription(company_id)
    if not sub:
        return "Подписка не найдена. Обратитесь в поддержку."
    usage = get_company_usage(company_id)["leads_count"]
    users = get_company_user_count(company_id)
    lead_limit = "без ограничений" if sub["monthly_lead_limit"] is None else str(sub["monthly_lead_limit"])
    end_text = sub["ends_at"].strftime("%d.%m.%Y %H:%M UTC") if sub["ends_at"] else "не ограничен (FREE)"
    return (
        f"💳 Текущий тариф: {sub['plan_name']}\n"
        f"💰 Стоимость: {sub['price_rub']} ₽ / 30 дней\n"
        f"📥 Заявки за месяц: {usage} / {lead_limit}\n"
        f"👥 Пользователи: {users} / {sub['employee_limit']}\n"
        f"📌 Статус: {sub['status']}\n"
        f"🗓 Действует до: {end_text}"
    )


def company_card(company, role):
    text = (
        f"🏢 Компания: {company['name']}\n🆔 Номер компании: {company['id']}\n"
        f"👤 Ваша роль: {'Владелец' if role == 'owner' else 'Пользователь'}"
    )
    if company.get("description"):
        text += f"\n📝 Описание: {company['description']}"
    if company.get("phone"):
        text += f"\n📞 Контакт: {company['phone']}"
    return text + f"\n\n🔗 Ссылка для клиентов:\n{company_link(company)}"


def notify_company(company_id, text):
    company = query_one("SELECT owner_id FROM companies WHERE id=%s", (company_id,))
    if company:
        send_message(company["owner_id"], text)
    for row in query_all("SELECT user_id FROM employees WHERE company_id=%s", (company_id,)):
        send_message(row["user_id"], text)


# -------------------------- PLANS / PAYMENTS ----------------

def plans_text():
    return (
        "💳 Тарифы LEADPULSE\n\n"
        "🆓 FREE — 0 ₽\n20 заявок в месяц · 1 пользователь\n\n"
        "🚀 START — 199 ₽/мес. · 120 ⭐\n100 заявок в месяц · 3 пользователя\n\n"
        "⚡ PRO — 499 ₽/мес. · 300 ⭐\n500 заявок в месяц · 10 пользователей\n\n"
        "🏢 BUSINESS — 999 ₽/мес. · 600 ⭐\nБезлимитные заявки* · 30 пользователей\n\n"
        "Оплата платных тарифов — Telegram Stars за 30 дней.\n"
        "*При разумном использовании."
    )


def plans_keyboard():
    return inline_keyboard([
        [{"text": "🚀 START — 120 ⭐", "callback_data": "buy_start"}],
        [{"text": "⚡ PRO — 300 ⭐", "callback_data": "buy_pro"}],
        [{"text": "🏢 BUSINESS — 600 ⭐", "callback_data": "buy_business"}],
        [{"text": "📊 Моя подписка", "callback_data": "show_subscription"}],
    ])


def create_invoice(chat_id, company, plan_code):
    plan = PLANS.get(plan_code)
    if not plan or plan_code == "free":
        send_message(chat_id, "Неизвестный платный тариф.")
        return
    sub = get_subscription(company["id"])
    if sub and sub["plan_code"] == plan_code and sub["ends_at"] and sub["ends_at"] > datetime.now(timezone.utc):
        send_message(chat_id, "У вас уже активен этот тариф. Посмотреть срок: /subscription")
        return

    payload = f"lp:{company['id']}:{plan_code}:{secrets.token_urlsafe(12)}"
    try:
        execute(
            """INSERT INTO payments(company_id,plan_code,provider,idempotency_key,
            amount_rub,amount_stars,currency,status,raw_payload)
            VALUES(%s,%s,'telegram_stars',%s,%s,%s,'XTR','pending',%s::jsonb)""",
            (company["id"], plan_code, payload, plan["price_rub"], plan["stars"],
             json.dumps({"telegram_user_id": company["owner_id"]}))
        )
    except Exception:
        logger.exception("Could not create payment record")
        send_message(chat_id, "Не удалось создать счёт. Попробуйте ещё раз позже.")
        return

    result = tg("sendInvoice", {
        "chat_id": chat_id,
        "title": f"LEADPULSE — {plan['name']}",
        "description": f"Подписка LEADPULSE на тариф {plan['name']} сроком на 30 дней.",
        "payload": payload,
        "provider_token": "",
        "currency": "XTR",
        "prices": [{"label": f"{plan['name']} на 30 дней", "amount": plan["stars"]}],
        "start_parameter": f"leadpulse-{plan_code}",
    })
    if not result.get("ok"):
        execute("UPDATE payments SET status='failed' WHERE idempotency_key=%s AND status='pending'", (payload,))
        send_message(chat_id, "Telegram не смог выставить счёт. Попробуйте ещё раз или обратитесь в поддержку.")


def process_pre_checkout(query):
    checkout_id = query["id"]
    payload = query.get("invoice_payload", "")
    payment = query_one(
        "SELECT * FROM payments WHERE idempotency_key=%s AND status='pending'",
        (payload,)
    )
    valid = bool(payment and query.get("currency") == "XTR"
                 and query.get("total_amount") == payment["amount_stars"])
    if valid:
        tg("answerPreCheckoutQuery", {"pre_checkout_query_id": checkout_id, "ok": True})
    else:
        tg("answerPreCheckoutQuery", {
            "pre_checkout_query_id": checkout_id,
            "ok": False,
            "error_message": "Счёт недействителен или уже обработан. Откройте /plans и создайте новый."
        })


def process_successful_payment(message):
    successful = message.get("successful_payment") or {}
    payload = successful.get("invoice_payload")
    charge_id = successful.get("telegram_payment_charge_id")
    currency = successful.get("currency")
    amount = successful.get("total_amount")
    if not payload or not charge_id:
        logger.error("Successful payment missing payload or charge id")
        return

    owner_chat_id = message.get("chat", {}).get("id")
    company_id = None
    plan_code = None
    activated = False
    try:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM payments WHERE idempotency_key=%s FOR UPDATE", (payload,))
                payment = cur.fetchone()
                if not payment:
                    logger.error("Payment payload not found: %s", payload)
                    return
                company_id = payment["company_id"]
                plan_code = payment["plan_code"]
                if payment["status"] == "succeeded":
                    logger.info("Duplicate successful payment update ignored: %s", charge_id)
                    return
                if currency != "XTR" or amount != payment["amount_stars"]:
                    cur.execute("UPDATE payments SET status='review' WHERE id=%s", (payment["id"],))
                    logger.error("Payment amount/currency mismatch for payment id=%s", payment["id"])
                    return
                cur.execute(
                    """UPDATE payments SET status='succeeded',provider_payment_id=%s,
                    paid_at=NOW() WHERE id=%s AND status='pending'""",
                    (charge_id, payment["id"])
                )
                if cur.rowcount != 1:
                    return
                cur.execute(
                    """INSERT INTO subscriptions(company_id,plan_code,status,starts_at,ends_at,updated_at)
                    VALUES(%s,%s,'active',NOW(),NOW()+INTERVAL '30 days',NOW())
                    ON CONFLICT(company_id) DO UPDATE SET
                    plan_code=EXCLUDED.plan_code,status='active',
                    starts_at=NOW(),ends_at=NOW()+INTERVAL '30 days',updated_at=NOW()""",
                    (company_id, plan_code)
                )
                cur.execute(
                    """INSERT INTO payment_events(provider,provider_event_id,payment_id,event_type,payload,processed_at)
                    VALUES('telegram_stars',%s,%s,'successful_payment',%s::jsonb,NOW())
                    ON CONFLICT(provider,provider_event_id) DO NOTHING""",
                    (charge_id, payment["id"], json.dumps(successful, ensure_ascii=False))
                )
                activated = True
    except Exception:
        logger.exception("Could not process successful payment")
        if owner_chat_id:
            send_message(owner_chat_id, "Платёж получен, но автоматическая активация не завершилась. Напишите в поддержку; повторно платить не нужно.")
        return

    if activated and owner_chat_id:
        send_message(
            owner_chat_id,
            f"🎉 Оплата прошла успешно!\nТариф {PLANS[plan_code]['name']} активирован на 30 дней.\n\n"
            + get_subscription_text(company_id),
            main_keyboard()
        )


# -------------------------- HELPERS -----------------------

def parse_command(text):
    parts = text.split(maxsplit=1)
    return parts[0].split("@")[0].lower(), parts[1].strip() if len(parts) > 1 else ""


def safe_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def format_date(value):
    return value.strftime("%d.%m.%Y %H:%M") if value else "—"


def help_text():
    return (
        "📚 Команды LEADPULSE\n\n"
        "🏢 Компания\n/create — создать компанию\n/company — информация о компании\n"
        "/settings — настройки компании\n/cancel — отменить текущий шаг\n\n"
        "📥 Заявки\n/leads — последние заявки\n/leads new — новые\n/leads closed — закрытые\n"
        "/lead ID — подробности\n/search текст — поиск\n/done ID — закрыть\n"
        "/reopen ID — открыть снова\n/priority ID high|normal|low — приоритет\n"
        "/note ID текст — заметка\n/delete ID — удалить\n\n"
        "👥 Пользователи\n/employees — список пользователей\n/add_employee TELEGRAM_ID — добавить\n"
        "/remove_employee TELEGRAM_ID — удалить\n\n"
        "/stats — статистика\n/plans — тарифы\n/subscription — моя подписка\n/buy start|pro|business — купить тариф"
    )


# -------------------------- COMPANY WIZARD ----------------

def start_company_creation(chat_id, user_id):
    existing, _ = get_company_for_user(user_id)
    if existing:
        send_message(chat_id, "У вас уже есть компания.\nОткройте её командой /company или измените через /settings.", main_keyboard())
        return
    set_state(user_id, "company_name", {})
    send_message(chat_id, "🏢 Как называется ваша компания?")


def finish_company_creation(chat_id, user_id, data):
    company = create_company(user_id, data["name"], data.get("description", ""), data.get("phone", ""))
    clear_state(user_id)
    send_message(chat_id, "✅ Компания создана!\n\n" + company_card(company, "owner")
                 + "\n\n" + get_subscription_text(company["id"]), main_keyboard())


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
        send_message(chat_id, "📞 Укажите контактный телефон или отправьте /skip.")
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


def create_lead_if_allowed(company_id, client_name, phone, request_text):
    """Check quota and insert atomically under a subscription-row lock."""
    with db() as conn:
        with conn.cursor() as cur:
            sub = ensure_active_subscription(company_id, cur)
            if not sub:
                return None, "Подписка компании не найдена. Обратитесь к владельцу."
            cur.execute(
                """SELECT COUNT(*) AS n FROM leads WHERE company_id=%s
                AND created_at>=date_trunc('month',NOW())
                AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""",
                (company_id,)
            )
            used = cur.fetchone()["n"]
            limit = sub["monthly_lead_limit"]
            if limit is not None and used >= limit:
                return None, (
                    f"⚠️ Компания достигла лимита тарифа {sub['plan_name']} "
                    f"({used}/{limit} заявок за месяц).\nПопробуйте позже или свяжитесь с компанией."
                )
            cur.execute(
                """INSERT INTO leads(company_id,client_name,phone,request)
                VALUES(%s,%s,%s,%s) RETURNING *""",
                (company_id, client_name, phone, request_text)
            )
            return cur.fetchone(), None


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
        lead, error = create_lead_if_allowed(data["company_id"], data["client_name"], data["phone"], text)
        clear_state(user_id)
        if error:
            send_message(chat_id, "⚠️ К сожалению, " + error)
            return True
        send_message(chat_id, "✅ Спасибо! Ваша заявка отправлена компании.")
        notify_company(
            data["company_id"],
            f"🔔 Новая заявка №{lead['id']}!\n👤 Клиент: {lead['client_name']}\n"
            f"📞 Телефон: {lead['phone']}\n📝 Запрос: {lead['request']}"
        )
        return True
    return False


# -------------------------- SPAM PROTECTION / DIAGNOSTICS ------------

def check_spam_limit(user_id):
    """Allow 12 updates per 10 seconds; then block the user for 60 seconds."""
    if not user_id or str(user_id) in ADMIN_IDS:
        return True, False
    try:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO user_rate_limits(user_id,window_started_at,message_count,blocked_until)
                    VALUES(%s,NOW(),1,NULL)
                    ON CONFLICT(user_id) DO UPDATE SET
                        window_started_at = CASE
                            WHEN user_rate_limits.blocked_until IS NOT NULL
                                 AND user_rate_limits.blocked_until > NOW()
                                THEN user_rate_limits.window_started_at
                            WHEN user_rate_limits.window_started_at <= NOW() - INTERVAL '10 seconds'
                                THEN NOW()
                            ELSE user_rate_limits.window_started_at
                        END,
                        message_count = CASE
                            WHEN user_rate_limits.blocked_until IS NOT NULL
                                 AND user_rate_limits.blocked_until > NOW()
                                THEN user_rate_limits.message_count
                            WHEN user_rate_limits.window_started_at <= NOW() - INTERVAL '10 seconds'
                                THEN 1
                            ELSE user_rate_limits.message_count + 1
                        END,
                        blocked_until = CASE
                            WHEN user_rate_limits.blocked_until IS NOT NULL
                                 AND user_rate_limits.blocked_until > NOW()
                                THEN user_rate_limits.blocked_until
                            WHEN user_rate_limits.window_started_at <= NOW() - INTERVAL '10 seconds'
                                THEN NULL
                            WHEN user_rate_limits.message_count + 1 > 12
                                THEN NOW() + INTERVAL '60 seconds'
                            ELSE NULL
                        END
                    RETURNING message_count, blocked_until,
                        (blocked_until IS NOT NULL AND blocked_until > NOW()) AS is_blocked""",
                    (user_id,)
                )
                row = cur.fetchone()
                blocked = bool(row["is_blocked"])
                # Do not send repeated warning messages while the user is blocked.
                return not blocked, False
    except Exception:
        logger.exception("Spam guard failed; allowing update to avoid locking out users")
        return True, False


def run_devtest(chat_id):
    """Read-only production diagnostics. Does not create invoices or alter subscriptions."""
    checks = []
    def add(name, ok, detail=""):
        checks.append((name, bool(ok), str(detail)))

    try:
        with open(__file__, "r", encoding="utf-8") as f:
            current_source = f.read()
        compile(current_source, __file__, "exec")
        add("Целостность Python-кода", True, f"Файл компилируется: {len(current_source.splitlines())} строк")
    except SyntaxError as exc:
        lines = current_source.splitlines() if "current_source" in locals() else []
        source_line = lines[exc.lineno - 1].strip() if exc.lineno and len(lines) >= exc.lineno else ""
        add("Целостность Python-кода", False,
            f"Строка {exc.lineno}, позиция {exc.offset}: {exc.msg}. Код: {source_line}")
    except Exception as exc:
        add("Целостность Python-кода", False, f"{type(exc).__name__}: {exc}")

    required = {
        "companies": {"id", "name", "owner_id", "invite_code"},
        "employees": {"id", "company_id", "user_id"},
        "leads": {"id", "company_id", "client_name", "phone", "request", "status", "priority", "note"},
        "user_states": {"user_id", "state", "data"},
        "plans": {"code", "name", "price_rub", "monthly_lead_limit", "employee_limit"},
        "subscriptions": {"company_id", "plan_code", "status", "starts_at", "ends_at"},
        "payments": {"id", "company_id", "plan_code", "idempotency_key", "amount_stars", "status"},
        "payment_events": {"provider", "provider_event_id", "payment_id", "event_type"},
        "promo_codes": {"code", "plan_code", "duration_days"},
        "user_rate_limits": {"user_id", "window_started_at", "message_count", "blocked_until"},
    }
    try:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                add("Подключение PostgreSQL", cur.fetchone()["ok"] == 1, "SELECT 1")
                for table, expected_columns in required.items():
                    cur.execute(
                        """SELECT column_name FROM information_schema.columns
                        WHERE table_schema=current_schema() AND table_name=%s""", (table,)
                    )
                    found = {r["column_name"] for r in cur.fetchall()}
                    missing = expected_columns - found
                    add(f"Таблица {table}", not missing,
                        "OK" if not missing else "Нет колонок: " + ", ".join(sorted(missing)))
                cur.execute("SELECT code,monthly_lead_limit,employee_limit FROM plans")
                plan_rows = {r["code"]: r for r in cur.fetchall()}
                for code, p in PLANS.items():
                    row = plan_rows.get(code)
                    valid = bool(row and row["monthly_lead_limit"] == p["leads"] and row["employee_limit"] == p["users"])
                    add(f"Тариф {code.upper()}", valid,
                        "Лимиты совпадают" if valid else "Лимиты в БД не совпадают с конфигурацией")
                cur.execute(
                    """SELECT indexname FROM pg_indexes
                    WHERE schemaname=current_schema() AND tablename IN ('payments','payment_events')"""
                )
                indexes = {r["indexname"] for r in cur.fetchall()}
                add("Индексы платежей", "payments_pkey" in indexes and "payment_events_pkey" in indexes,
                    ", ".join(sorted(indexes)) or "Индексы не найдены")
    except Exception as exc:
        add("Проверка PostgreSQL/структуры", False, f"{type(exc).__name__}: {exc}")

    for name in ("handle_message", "handle_callback", "process_pre_checkout",
                 "process_successful_payment", "check_spam_limit", "webhook"):
        add(f"Функция {name}", callable(globals().get(name)), "Загружена" if callable(globals().get(name)) else "Не найдена")

    try:
        me = tg("getMe")
        add("Telegram Bot API", bool(me.get("ok")), me.get("result", {}).get("username", "API недоступен"))
        wh = tg("getWebhookInfo")
        wh_info = wh.get("result", {}) if wh.get("ok") else {}
        webhook_url = wh_info.get("url", "")
        webhook_ok = bool(wh.get("ok") and webhook_url.endswith("/webhook") and not wh_info.get("last_error_message"))
        detail = webhook_url or "Webhook URL не задан"
        if wh_info.get("last_error_message"):
            detail += " | Ошибка: " + str(wh_info["last_error_message"])[:250]
        add("Telegram Webhook", webhook_ok, detail)
    except Exception as exc:
        add("Telegram API/Webhook", False, f"{type(exc).__name__}: {exc}")

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    lines = [f"🧪 LEADPULSE DEVTEST", f"✅ Успешно: {passed}", f"❌ Ошибок: {failed}", ""]
    for name, ok, detail in checks:
        lines.append(f"{'✅' if ok else '❌'} {name}")
        if detail:
            lines.append(f"   {detail}")
    lines += ["", "ℹ️ Проверка платежей структурная: реальные списания и активация Stars не запускаются."]
    output = "\n".join(lines)
    # Telegram message limit is 4096 characters.
    for offset in range(0, len(output), 3900):
        send_message(chat_id, output[offset:offset + 3900])


# -------------------------- COMMANDS ----------------------

def handle_message(message):
    chat_id = message["chat"]["id"]
    user = message.get("from", {})
    user_id = user.get("id")
    text = (message.get("text") or "").strip()

    if message.get("successful_payment"):
        process_successful_payment(message)
        return
    if not user_id or not text:
        return

    text = {
        "📥 Заявки": "/leads", "📊 Статистика": "/stats",
        "🏢 Компания": "/company", "⚙️ Настройки": "/settings",
        "👥 Пользователи": "/employees", "👥 Сотрудники": "/employees",
        "💳 Тарифы": "/plans", "❓ Помощь": "/help",
    }.get(text, text)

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
        send_message(chat_id, "👋 Добро пожаловать в LEADPULSE!\n\nСоздайте компанию командой /create\nИли используйте меню ниже.", main_keyboard())
        return

    if text.startswith("/create"):
        start_company_creation(chat_id, user_id)
        return

    state_row = get_state(user_id)
    if state_row:
        state, data = state_row["state"], state_row["data"] or {}
        if handle_company_wizard(chat_id, user_id, state, data, text):
            return
        if handle_lead_wizard(chat_id, user_id, state, data, text):
            return

    command, argument = parse_command(text)

    if command == "/devtest":
        if str(user_id) not in ADMIN_IDS:
            send_message(chat_id, "⛔ Команда доступна только разработчику.")
            return
        run_devtest(chat_id)
        return

    if command == "/help":
        send_message(chat_id, help_text(), main_keyboard())
        return

    company, role = get_company_for_user(user_id)

    if command == "/plans":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
        else:
            send_message(chat_id, plans_text(), plans_keyboard())
        return

    if command == "/subscription":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
        else:
            send_message(chat_id, get_subscription_text(company["id"]), plans_keyboard())
        return

    if command == "/buy":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Покупать и менять тариф может только владелец компании.")
            return
        plan_code = argument.lower()
        if plan_code not in ("start", "pro", "business"):
            send_message(chat_id, "Использование: /buy start|pro|business")
            return
        create_invoice(chat_id, company, plan_code)
        return

    if command == "/company":
        send_message(chat_id, company_card(company, role), main_keyboard()) if company else send_message(chat_id, "Сначала создайте компанию: /create", main_keyboard())
        return

    if command == "/settings":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
        elif role != "owner":
            send_message(chat_id, "Изменять настройки компании может только владелец.")
        else:
            send_message(chat_id, "⚙️ Настройки компании. Что хотите изменить?", inline_keyboard([
                [{"text": "Изменить название", "callback_data": "set_name"}],
                [{"text": "Изменить описание", "callback_data": "set_description"}],
                [{"text": "Изменить телефон", "callback_data": "set_phone"}],
            ]))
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
            rows = query_all("SELECT * FROM leads WHERE company_id=%s ORDER BY created_at DESC LIMIT 15", (company["id"],))
        else:
            rows = query_all("SELECT * FROM leads WHERE company_id=%s AND status=%s ORDER BY created_at DESC LIMIT 15", (company["id"], status_filter))
        if not rows:
            send_message(chat_id, "Заявок пока нет.")
            return
        lines = [f"📥 Заявки компании «{company['name']}»:"] 
        for lead in rows:
            status = "🆕" if lead["status"] == "new" else "✅"
            priority = {"high": "🔴", "normal": "🟡", "low": "🟢"}.get(lead["priority"], "🟡")
            lines.append(f"{status} №{lead['id']} {priority} — {lead['client_name']} ({format_date(lead['created_at'])})")
        lines.append("\nПодробности: /lead ID")
        send_message(chat_id, "\n".join(lines))
        return

    if command == "/lead":
        lead_id = safe_int(argument)
        lead = get_lead_for_company(lead_id, company["id"]) if company and lead_id else None
        if not lead:
            send_message(chat_id, "Заявка не найдена.")
            return
        status = "Новая" if lead["status"] == "new" else "Закрыта"
        priority = {"high": "Высокий", "normal": "Обычный", "low": "Низкий"}.get(lead["priority"], "Обычный")
        send_message(chat_id, f"📄 Заявка №{lead['id']}\n👤 Клиент: {lead['client_name']}\n📞 Телефон: {lead['phone']}\n📝 Запрос: {lead['request']}\n📌 Статус: {status}\n🚦 Приоритет: {priority}\n💬 Заметка: {lead['note'] or '—'}\n🕒 Создана: {format_date(lead['created_at'])}",
                     inline_keyboard([[{"text": "Закрыть" if lead["status"] == "new" else "Открыть снова", "callback_data": f"toggle_{lead['id']}"}]]))
        return

    if command in ("/done", "/reopen"):
        lead_id = safe_int(argument)
        lead = get_lead_for_company(lead_id, company["id"]) if company and lead_id else None
        if not lead:
            send_message(chat_id, "Заявка не найдена.")
            return
        new_status = "closed" if command == "/done" else "new"
        execute("UPDATE leads SET status=%s,updated_at=NOW() WHERE id=%s AND company_id=%s", (new_status, lead_id, company["id"]))
        send_message(chat_id, "✅ Заявка закрыта." if new_status == "closed" else "↩️ Заявка снова открыта.")
        return

    if command == "/delete":
        lead_id = safe_int(argument)
        if not company or not lead_id or not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute("DELETE FROM leads WHERE id=%s AND company_id=%s", (lead_id, company["id"]))
        send_message(chat_id, "🗑 Заявка удалена.")
        return

    if command == "/priority":
        parts = argument.split(maxsplit=1)
        if not company or len(parts) != 2 or not safe_int(parts[0]) or parts[1] not in ("high", "normal", "low"):
            send_message(chat_id, "Использование: /priority ID high|normal|low")
            return
        lead_id = int(parts[0])
        if not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute("UPDATE leads SET priority=%s,updated_at=NOW() WHERE id=%s AND company_id=%s", (parts[1], lead_id, company["id"]))
        send_message(chat_id, "🚦 Приоритет обновлён.")
        return

    if command == "/note":
        parts = argument.split(maxsplit=1)
        if not company or len(parts) != 2 or not safe_int(parts[0]):
            send_message(chat_id, "Использование: /note ID текст заметки")
            return
        lead_id = int(parts[0])
        if not get_lead_for_company(lead_id, company["id"]):
            send_message(chat_id, "Заявка не найдена.")
            return
        execute("UPDATE leads SET note=%s,updated_at=NOW() WHERE id=%s AND company_id=%s", (parts[1][:1000], lead_id, company["id"]))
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
        rows = query_all("""SELECT * FROM leads WHERE company_id=%s AND
            (client_name ILIKE %s OR phone ILIKE %s OR request ILIKE %s)
            ORDER BY created_at DESC LIMIT 15""", (company["id"], pattern, pattern, pattern))
        send_message(chat_id, "Ничего не найдено." if not rows else "🔎 Результаты поиска:\n" + "\n".join(f"№{x['id']} — {x['client_name']} — {x['phone']}" for x in rows))
        return

    if command == "/stats":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        stats = query_one("""SELECT COUNT(*) AS total,
            COUNT(*) FILTER(WHERE status='new') AS new_count,
            COUNT(*) FILTER(WHERE status='closed') AS closed_count,
            COUNT(*) FILTER(WHERE priority='high') AS high_count
            FROM leads WHERE company_id=%s""", (company["id"],))
        users_count = get_company_user_count(company["id"])
        send_message(chat_id, f"📊 Статистика «{company['name']}»\n\n📥 Всего заявок: {stats['total']}\n🆕 Новых: {stats['new_count']}\n✅ Закрытых: {stats['closed_count']}\n🔴 Высокий приоритет: {stats['high_count']}\n👥 Пользователей: {users_count}")
        return

    if command in ("/employees", "/users"):
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        rows = query_all("SELECT user_id FROM employees WHERE company_id=%s ORDER BY created_at", (company["id"],))
        sub = get_subscription(company["id"])
        lines = [f"👥 Пользователи компании ({get_company_user_count(company['id'])}/{sub['employee_limit']}):"]
        lines.append(f"• Владелец: {company['owner_id']}")
        lines.extend(f"• {row['user_id']}" for row in rows)
        lines.append("\nДобавить: /add_employee TELEGRAM_ID")
        if rows:
            lines.append("Удалить: /remove_employee TELEGRAM_ID")
        send_message(chat_id, "\n".join(lines))
        return

    if command == "/add_employee":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Добавлять пользователей может только владелец.")
            return
        employee_id = safe_int(argument)
        if not employee_id or employee_id == user_id:
            send_message(chat_id, "Укажите корректный Telegram ID пользователя.")
            return
        sub = get_subscription(company["id"])
        existing = query_one("SELECT id FROM employees WHERE company_id=%s AND user_id=%s", (company["id"], employee_id))
        if existing:
            send_message(chat_id, "Этот пользователь уже добавлен.")
            return
        count = get_company_user_count(company["id"])
        if count >= sub["employee_limit"]:
            send_message(chat_id, f"⚠️ Лимит пользователей тарифа {sub['plan_name']} исчерпан ({count}/{sub['employee_limit']}). Посмотрите тарифы: /plans")
            return
        execute("INSERT INTO employees(company_id,user_id) VALUES(%s,%s) ON CONFLICT DO NOTHING", (company["id"], employee_id))
        send_message(chat_id, f"✅ Пользователь {employee_id} добавлен.")
        send_message(employee_id, f"Вас добавили в компанию «{company['name']}» в LEADPULSE.")
        return

    if command == "/remove_employee":
        if not company:
            send_message(chat_id, "Сначала создайте компанию: /create")
            return
        if role != "owner":
            send_message(chat_id, "Удалять пользователей может только владелец.")
            return
        employee_id = safe_int(argument)
        if not employee_id:
            send_message(chat_id, "Использование: /remove_employee TELEGRAM_ID")
            return
        execute("DELETE FROM employees WHERE company_id=%s AND user_id=%s", (company["id"], employee_id))
        send_message(chat_id, "✅ Пользователь удалён.")
        send_message(employee_id, f"Ваш доступ к компании «{company['name']}» был закрыт.")
        return

    if command == "/admin_stats":
        if str(user_id) not in ADMIN_IDS:
            send_message(chat_id, "⛔ Команда доступна только администратору.")
            return
        stats = query_one("SELECT (SELECT COUNT(*) FROM companies) AS companies,(SELECT COUNT(*) FROM leads) AS leads,(SELECT COUNT(*) FROM employees) AS users")
        send_message(chat_id, f"🛠 Статистика LEADPULSE\n🏢 Компаний: {stats['companies']}\n📥 Заявок: {stats['leads']}\n👥 Пользователей: {stats['users']}")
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
        state = {"set_name": "edit_company_name", "set_description": "edit_company_description", "set_phone": "edit_company_phone"}[data]
        set_state(user_id, state, {})
        prompts = {"set_name": "Введите новое название компании.", "set_description": "Введите новое описание или /skip, чтобы очистить.", "set_phone": "Введите новый телефон или /skip, чтобы очистить."}
        answer_callback(callback_id)
        send_message(chat_id, prompts[data])
        return

    if data.startswith("buy_"):
        if not company or role != "owner":
            answer_callback(callback_id, "Покупать тариф может только владелец")
            return
        plan_code = data[4:].lower()
        if plan_code not in ("start", "pro", "business"):
            answer_callback(callback_id, "Неизвестный тариф")
            return
        answer_callback(callback_id)
        create_invoice(chat_id, company, plan_code)
        return

    if data == "show_subscription":
        if not company:
            answer_callback(callback_id, "Компания не найдена")
        else:
            answer_callback(callback_id)
            send_message(chat_id, get_subscription_text(company["id"]), plans_keyboard())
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
        execute("UPDATE leads SET status=%s,updated_at=NOW() WHERE id=%s AND company_id=%s", (new_status, lead_id, company["id"]))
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
    execute(f"UPDATE companies SET {field}=%s WHERE id=%s", (value, company["id"]))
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
        if "pre_checkout_query" in update:
            process_pre_checkout(update["pre_checkout_query"])
        elif "message" in update:
            message = update["message"]
            user_id = message.get("from", {}).get("id")
            text = (message.get("text") or "").strip()
            if message.get("successful_payment"):
                process_successful_payment(message)
            elif user_id and text:
                allowed, newly_blocked = check_spam_limit(user_id)
                if not allowed:
                    if newly_blocked:
                        send_message(message["chat"]["id"], "⏳ Слишком много сообщений. Подождите минуту и попробуйте снова.")
                    return "OK", 200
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
            callback = update["callback_query"]
            user_id = callback.get("from", {}).get("id")
            allowed, newly_blocked = check_spam_limit(user_id)
            if not allowed:
                answer_callback(callback.get("id"), "Слишком много действий. Подождите минуту.")
                return "OK", 200
            handle_callback(callback)
    except Exception:
        logger.exception("Webhook processing error")
    return "OK", 200


# -------------------------- STARTUP -----------------------

init_db()

register_control_bot(app, DATABASE_URL, os.getenv("CONTROL_BOT_TOKEN"), ADMIN_IDS)

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)