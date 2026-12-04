import os
import json
import secrets
import logging
import csv
import io
from datetime import datetime, timezone
from contextlib import contextmanager

import requests
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request

from control_bot import register_control_bot
from core.ai import GeminiError, analyze_lead_request, is_configured, test_connection

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("leadpulse")

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
CONTROL_BOT_TOKEN = os.getenv("CONTROL_BOT_TOKEN")

ADMIN_IDS = {
    x.strip()
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip()
}

DEV_ID = os.getenv("DEV_ID", "").strip()
DEV_IDS = {DEV_ID} if DEV_ID else set()

try:
    AI_DAILY_LIMIT = max(0, int(os.getenv("AI_DAILY_LIMIT", "3")))
except ValueError:
    AI_DAILY_LIMIT = 3

AI_ALLOW_LEAD_TEXT = (
    os.getenv("AI_ALLOW_LEAD_TEXT", "false").strip().lower()
    in ("1", "true", "yes", "on")
)

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
if not WEBHOOK_SECRET:
    log.warning("WEBHOOK_SECRET is empty: main webhook requests are not authenticated")

if not BOT_TOKEN or not DATABASE_URL:
    raise RuntimeError("BOT_TOKEN and DATABASE_URL must be configured")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
app = Flask(__name__)

PLANS = {
    "free": {
        "name": "FREE",
        "rub": 0,
        "stars": 0,
        "leads": 20,
        "users": 1,
        "features": ["Базовый учёт заявок", "Статусы заявок"]
    },
    "start": {
        "name": "START",
        "rub": 199,
        "stars": 120,
        "leads": 100,
        "users": 3,
        "features": ["Приоритеты заявок", "Команда до 3 человек"]
    },
    "pro": {
        "name": "PRO",
        "rub": 499,
        "stars": 300,
        "leads": 500,
        "users": 10,
        "features": [
            "Экспорт заявок в CSV",
            "Внутренние заметки к заявкам",
            "Команда до 10 человек"
        ]
    },
    "business": {
        "name": "BUSINESS",
        "rub": 999,
        "stars": 600,
        "leads": None,
        "users": 30,
        "features": [
            "Безлимитные заявки",
            "Экспорт CSV и заметки",
            "Команда до 30 человек"
        ]
    }
}

STATUSES = {
    "new": "Новая",
    "in_progress": "В работе",
    "closed": "Закрыта"
}

PRIORITIES = {
    "low": "Низкий",
    "normal": "Обычный",
    "high": "Высокий"
}


# ---------------- DATABASE ----------------

@contextmanager
def db():
    conn = psycopg2.connect(
        DATABASE_URL,
        sslmode="require",
        cursor_factory=RealDictCursor
    )

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def one(sql, args=()):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone()


def all_rows(sql, args=()):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()


def run(sql, args=(), returning=False):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchone() if returning else None


def init_db():
    ddl = [
        """CREATE TABLE IF NOT EXISTS companies(
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            phone TEXT DEFAULT '',
            owner_id BIGINT NOT NULL,
            invite_code TEXT UNIQUE NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS employees(
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(company_id,user_id)
        )""",

        """CREATE TABLE IF NOT EXISTS leads(
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            client_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            request TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            priority TEXT NOT NULL DEFAULT 'normal',
            note TEXT DEFAULT '',
            client_telegram_id BIGINT,
            ai_consent BOOLEAN NOT NULL DEFAULT FALSE,
            ai_consent_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS user_profiles(
            user_id BIGINT PRIMARY KEY,
            first_name TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS user_states(
            user_id BIGINT PRIMARY KEY,
            state TEXT NOT NULL,
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS plans(
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            price_rub INTEGER NOT NULL,
            monthly_lead_limit INTEGER,
            employee_limit INTEGER NOT NULL,
            features JSONB NOT NULL DEFAULT '{}'::jsonb,
            is_active BOOLEAN NOT NULL DEFAULT TRUE
        )""",

        """CREATE TABLE IF NOT EXISTS subscriptions(
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
            plan_code TEXT NOT NULL REFERENCES plans(code),
            status TEXT NOT NULL DEFAULT 'active',
            starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            ends_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS payments(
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
            prechecked_at TIMESTAMPTZ,
            raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb
        )""",

        """CREATE TABLE IF NOT EXISTS payment_events(
            id BIGSERIAL PRIMARY KEY,
            provider TEXT NOT NULL,
            provider_event_id TEXT NOT NULL,
            payment_id BIGINT REFERENCES payments(id),
            event_type TEXT NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            processed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(provider,provider_event_id)
        )""",

        """CREATE TABLE IF NOT EXISTS promo_codes(
            id BIGSERIAL PRIMARY KEY,
            code TEXT NOT NULL UNIQUE,
            plan_code TEXT NOT NULL REFERENCES plans(code),
            discount_percent INTEGER NOT NULL DEFAULT 0,
            duration_days INTEGER NOT NULL DEFAULT 30,
            max_uses INTEGER,
            uses_count INTEGER NOT NULL DEFAULT 0,
            expires_at TIMESTAMPTZ,
            is_active BOOLEAN NOT NULL DEFAULT TRUE
        )""",

        """ALTER TABLE promo_codes
        ADD COLUMN IF NOT EXISTS reserved_uses INTEGER NOT NULL DEFAULT 0
        CHECK(reserved_uses >= 0)""",

        """ALTER TABLE payments
        ADD COLUMN IF NOT EXISTS prechecked_at TIMESTAMPTZ""",

        """ALTER TABLE leads
        ADD COLUMN IF NOT EXISTS priority TEXT NOT NULL DEFAULT 'normal'""",

        """ALTER TABLE leads
        ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT ''""",

        """ALTER TABLE leads
        ADD COLUMN IF NOT EXISTS client_telegram_id BIGINT""",

        """ALTER TABLE leads
        ADD COLUMN IF NOT EXISTS ai_consent BOOLEAN NOT NULL DEFAULT FALSE""",

        """ALTER TABLE leads
        ADD COLUMN IF NOT EXISTS ai_consent_at TIMESTAMPTZ""",

        """CREATE TABLE IF NOT EXISTS discount_settings(
            plan_code TEXT PRIMARY KEY REFERENCES plans(code),
            discount_percent INTEGER NOT NULL DEFAULT 0
                CHECK(discount_percent BETWEEN 0 AND 90),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        """CREATE TABLE IF NOT EXISTS user_rate_limits(
            user_id BIGINT PRIMARY KEY,
            window_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            message_count INTEGER NOT NULL DEFAULT 0,
            blocked_until TIMESTAMPTZ
        )""",

        "CREATE INDEX IF NOT EXISTS idx_leads_company_created ON leads(company_id,created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_status ON leads(company_id,status)",
        "CREATE INDEX IF NOT EXISTS idx_leads_client_telegram ON leads(client_telegram_id)",
        "CREATE INDEX IF NOT EXISTS idx_employees_user ON employees(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_payments_company ON payments(company_id,created_at DESC)",

        """CREATE TABLE IF NOT EXISTS ai_usage(
            id BIGSERIAL PRIMARY KEY,
            company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
            user_id BIGINT NOT NULL,
            model TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'reserved',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""",

        "CREATE INDEX IF NOT EXISTS idx_ai_usage_company_created ON ai_usage(company_id,created_at DESC)"
    ]

    with db() as conn:
        with conn.cursor() as cur:
            for stmt in ddl:
                cur.execute(stmt)

            for code, p in PLANS.items():
                cur.execute(
                    """INSERT INTO plans(
                        code,name,price_rub,monthly_lead_limit,employee_limit
                    )
                    VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT(code) DO UPDATE SET
                        name=EXCLUDED.name,
                        price_rub=EXCLUDED.price_rub,
                        monthly_lead_limit=EXCLUDED.monthly_lead_limit,
                        employee_limit=EXCLUDED.employee_limit,
                        is_active=TRUE""",
                    (
                        code,
                        p["name"],
                        p["rub"],
                        p["leads"],
                        p["users"]
                    )
                )

            cur.execute(
                """INSERT INTO subscriptions(company_id,plan_code,status)
                SELECT id,'free','active'
                FROM companies
                ON CONFLICT(company_id) DO NOTHING"""
            )


# ---------------- TELEGRAM / COMMON ----------------

def tg(method, payload=None):
    try:
        r = requests.post(
            f"{TG}/{method}",
            json=payload or {},
            timeout=25
        )

        data = r.json()

        if not data.get("ok"):
            log.warning("Telegram %s failed: %s", method, data)

        return data

    except Exception:
        log.exception("Telegram API failure: %s", method)
        return {"ok": False}


def send(chat_id, text, markup=None):
    p = {
        "chat_id": chat_id,
        "text": str(text)[:4000]
    }

    if markup:
        p["reply_markup"] = markup

    return tg("sendMessage", p)


def answer(callback_id, text=""):
    tg(
        "answerCallbackQuery",
        {
            "callback_query_id": callback_id,
            "text": text
        }
    )


def keyboard():
    return {
        "keyboard": [
            [{"text": "📥 Заявки"}, {"text": "📊 Статистика"}],
            [{"text": "🏢 Компания"}, {"text": "⚙️ Настройки"}],
            [{"text": "👥 Пользователи"}, {"text": "💳 Тарифы"}],
            [{"text": "👤 Мой профиль"}, {"text": "❓ Помощь"}]
        ],
        "resize_keyboard": True
    }


def ik(rows):
    return {"inline_keyboard": rows}


def parse(text):
    p = text.split(maxsplit=1)

    return (
        p[0].split("@")[0].lower(),
        p[1].strip() if len(p) > 1 else ""
    )


def integer(v):
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def datefmt(v):
    return v.strftime("%d.%m.%Y %H:%M") if v else "—"


def set_state(uid, state, data=None):
    run(
        """INSERT INTO user_states(user_id,state,data,updated_at)
        VALUES(%s,%s,%s::jsonb,NOW())
        ON CONFLICT(user_id) DO UPDATE SET
            state=EXCLUDED.state,
            data=EXCLUDED.data,
            updated_at=NOW()""",
        (
            uid,
            state,
            json.dumps(data or {}, ensure_ascii=False)
        )
    )


def get_state(uid):
    return one(
        "SELECT state,data FROM user_states WHERE user_id=%s",
        (uid,)
    )


def clear_state(uid):
    run(
        "DELETE FROM user_states WHERE user_id=%s",
        (uid,)
    )


# ---------------- USER PROFILES / REGISTRATION ----------------

def get_profile(uid):
    return one(
        "SELECT user_id,first_name FROM user_profiles WHERE user_id=%s",
        (uid,)
    )


def save_profile(uid, first_name):
    run(
        """INSERT INTO user_profiles(user_id,first_name,updated_at)
        VALUES(%s,%s,NOW())
        ON CONFLICT(user_id) DO UPDATE
        SET first_name=EXCLUDED.first_name,updated_at=NOW()""",
        (uid, first_name)
    )


def ask_registration(chat_id, uid, editing=False, pending_args=""):
    set_state(
        uid,
        "registration_name",
        {"editing": editing, "pending_args": pending_args}
    )

    if editing:
        send(
            chat_id,
            "✏️ Введите новое имя (от 2 до 50 символов). Для отмены — /cancel."
        )
    else:
        send(
            chat_id,
            "👋 Добро пожаловать в LEADPULSE!\n\n"
            "Давайте познакомимся. Как вас зовут?\n"
            "Введите имя, которым к вам обращаться."
        )


def profile_text(uid):
    p = get_profile(uid)

    if not p:
        return "Профиль ещё не создан."

    return (
        f"👤 Ваш профиль LEADPULSE\n\n"
        f"Имя: {p['first_name']}\n\n"
        f"Изменить имя: /editprofile"
    )


# ---------------- COMPANIES / SUBSCRIPTIONS ----------------

def company_for(uid):
    c = one(
        "SELECT * FROM companies WHERE owner_id=%s ORDER BY id LIMIT 1",
        (uid,)
    )

    if c:
        return c, "owner"

    c = one(
        """SELECT c.*
        FROM companies c
        JOIN employees e ON e.company_id=c.id
        WHERE e.user_id=%s
        ORDER BY c.id
        LIMIT 1""",
        (uid,)
    )

    return (c, "employee") if c else (None, None)


def company_code(code):
    return one(
        "SELECT * FROM companies WHERE invite_code=%s",
        (code,)
    )


def company_url(c):
    return f"https://t.me/LeadPulseSystemBot?start=lead_{c['invite_code']}"
    def employee_url(c):
    return f"https://t.me/LeadPulseSystemBot?start={c['invite_code']}"


def create_company(uid, name, desc="", phone=""):
    code = secrets.token_urlsafe(9)

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO companies(
                    name,description,phone,owner_id,invite_code
                )
                VALUES(%s,%s,%s,%s,%s)
                RETURNING *""",
                (name, desc, phone, uid, code)
            )

            c = cur.fetchone()

            cur.execute(
                """INSERT INTO subscriptions(
                    company_id,plan_code,status
                )
                VALUES(%s,'free','active')""",
                (c["id"],)
            )

            return c


def subscription(company_id, cur=None):
    if cur is None:
        with db() as conn:
            with conn.cursor() as c:
                return subscription(company_id, c)

    cur.execute(
        """SELECT s.*,p.name AS plan_name,p.price_rub,
                  p.monthly_lead_limit,p.employee_limit
        FROM subscriptions s
        JOIN plans p ON p.code=s.plan_code
        WHERE s.company_id=%s
        FOR UPDATE OF s""",
        (company_id,)
    )

    s = cur.fetchone()

    if not s:
        cur.execute(
            """INSERT INTO subscriptions(company_id,plan_code,status)
            VALUES(%s,'free','active')
            ON CONFLICT(company_id) DO NOTHING""",
            (company_id,)
        )

        cur.execute(
            """SELECT s.*,p.name AS plan_name,p.price_rub,
                      p.monthly_lead_limit,p.employee_limit
            FROM subscriptions s
            JOIN plans p ON p.code=s.plan_code
            WHERE s.company_id=%s
            FOR UPDATE OF s""",
            (company_id,)
        )

        s = cur.fetchone()

    if (
        s
        and s["plan_code"] != "free"
        and s["ends_at"]
        and s["ends_at"] <= datetime.now(timezone.utc)
    ):
        cur.execute(
            """UPDATE subscriptions
            SET plan_code='free',
                status='active',
                starts_at=NOW(),
                ends_at=NULL,
                updated_at=NOW()
            WHERE company_id=%s""",
            (company_id,)
        )

        cur.execute(
            """SELECT s.*,p.name AS plan_name,p.price_rub,
                      p.monthly_lead_limit,p.employee_limit
            FROM subscriptions s
            JOIN plans p ON p.code=s.plan_code
            WHERE s.company_id=%s""",
            (company_id,)
        )

        s = cur.fetchone()

    return s


def usage(company_id):
    row = one(
        """SELECT COUNT(*) AS n
        FROM leads
        WHERE company_id=%s
          AND created_at>=date_trunc('month',NOW())
          AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""",
        (company_id,)
    )

    return row["n"]


def user_count(company_id):
    return one(
        "SELECT COUNT(*)+1 AS n FROM employees WHERE company_id=%s",
        (company_id,)
    )["n"]


def plan_allows(company_id, minimum_plan):
    order = {"free": 0, "start": 1, "pro": 2, "business": 3}
    current = subscription(company_id)
    return bool(
        current
        and order.get(current["plan_code"], 0) >= order[minimum_plan]
    )


def send_csv(chat_id, company_id):
    if not plan_allows(company_id, "pro"):
        send(
            chat_id,
            "🔒 Экспорт доступен на тарифах PRO и BUSINESS. Используйте /plans."
        )
        return

    rows = all_rows(
        """SELECT id,client_name,phone,request,status,priority,note,created_at
           FROM leads WHERE company_id=%s ORDER BY created_at DESC""",
        (company_id,)
    )

    if not rows:
        send(chat_id, "📭 Пока нечего экспортировать — заявок нет.")
        return

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")

    writer.writerow([
        "ID", "Клиент", "Телефон", "Запрос", "Статус",
        "Приоритет", "Заметка", "Создана"
    ])

    for row in rows:
        writer.writerow([
            row["id"],
            row["client_name"],
            row["phone"],
            row["request"],
            STATUSES.get(row["status"], row["status"]),
            PRIORITIES.get(row["priority"], row["priority"]),
            row.get("note") or "",
            datefmt(row["created_at"])
        ])

    file_obj = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    file_name = f"leadpulse_leads_{company_id}.csv"

    try:
        response = requests.post(
            f"{TG}/sendDocument",
            data={
                "chat_id": chat_id,
                "caption": f"📊 Экспорт заявок: {len(rows)}"
            },
            files={
                "document": (file_name, file_obj, "text/csv")
            },
            timeout=40
        )

        result = response.json()

        if not result.get("ok"):
            log.error("CSV export failed: %s", result)
            send(chat_id, "⚠️ Не удалось отправить файл. Попробуйте позже.")

    except Exception:
        log.exception("CSV export failed")
        send(chat_id, "⚠️ Ошибка при подготовке экспорта.")


def subscription_text(company_id):
    s = subscription(company_id)

    if not s:
        return "Подписка не найдена."

    limit = (
        "∞"
        if s["monthly_lead_limit"] is None
        else s["monthly_lead_limit"]
    )

    until = (
        datefmt(s["ends_at"])
        if s["ends_at"]
        else "без срока (FREE)"
    )

    return (
        f"💳 Тариф: {s['plan_name']}\n"
        f"💰 Стоимость: {s['price_rub']} ₽ / 30 дней\n"
        f"📥 Заявки за месяц: {usage(company_id)} / {limit}\n"
        f"👥 Пользователи: {user_count(company_id)} / {s['employee_limit']}\n"
        f"📌 Статус: {s['status']}\n"
        f"🗓 До: {until}"
    )


def company_text(c, role):
    return (
        f"🏢 {c['name']}\n"
        f"🆔 Компания №{c['id']}\n"
        f"👤 Роль: {'Владелец' if role == 'owner' else 'Сотрудник'}\n"
        f"📝 {c.get('description') or 'Описание не указано'}\n"
        f"📞 {c.get('phone') or 'Телефон не указан'}\n\n"
        f"🔗 Ссылка для заявок:\n{company_url(c)}\n\n"
        f"👥 Ссылка для сотрудников:\n{employee_url(c)}"
    )


def notify(company_id, message):
    c = one(
        "SELECT owner_id FROM companies WHERE id=%s",
        (company_id,)
    )

    if c:
        recipients = {c["owner_id"]}

        recipients.update(
            x["user_id"]
            for x in all_rows(
                "SELECT user_id FROM employees WHERE company_id=%s",
                (company_id,)
            )
        )

        for uid in recipients:
            send(uid, message)


# ---------------- GEMINI AI ----------------

def reserve_ai_request(company_id, user_id):
    """Резервирует дневной AI-запрос для компании."""
    if AI_DAILY_LIMIT <= 0:
        return None, 0

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (company_id,)
            )

            cur.execute(
                """SELECT COUNT(*) AS n
                   FROM ai_usage
                   WHERE company_id=%s
                     AND created_at >= date_trunc('day', NOW())""",
                (company_id,)
            )

            used = cur.fetchone()["n"]

            if used >= AI_DAILY_LIMIT:
                return None, used

            cur.execute(
                """INSERT INTO ai_usage(company_id,user_id,model,status)
                   VALUES(%s,%s,%s,'reserved')
                   RETURNING id""",
                (
                    company_id,
                    user_id,
                    os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
                )
            )

            return cur.fetchone()["id"], used + 1


def finish_ai_request(request_id, success):
    if not request_id:
        return

    run(
        "UPDATE ai_usage SET status=%s WHERE id=%s",
        ("success" if success else "failed", request_id)
    )


def ai_test_command(chat_id, uid):
    if not is_admin(uid):
        send(chat_id, "⛔ Команда доступна только администратору.")
        return

    if not is_configured():
        send(
            chat_id,
            "🔑 Gemini не подключён. Добавьте GEMINI_API_KEY в Render → Environment."
        )
        return

    try:
        result = test_connection()
        send(
            chat_id,
            "✅ Связь с Gemini работает.\nОтвет модели: " + result
        )

    except GeminiError as exc:
        send(
            chat_id,
            "⚠️ Проверка Gemini не прошла.\n" + str(exc)
        )


def ai_analyze_command(chat_id, uid, args):
    company, role = company_for(uid)

    if not company:
        send(chat_id, "Сначала создайте компанию или присоединитесь к ней.")
        return

    if not args.strip().isdigit():
        send(chat_id, "Формат: /ai ID\nНапример: /ai 15")
        return

    if not is_configured():
        send(
            chat_id,
            "🔑 Gemini пока не подключён. Администратор должен добавить GEMINI_API_KEY в Render."
        )
        return

    # Глобальный переключатель остаётся выключенным до проверки правил обработки данных.
    if not AI_ALLOW_LEAD_TEXT:
        send(
            chat_id,
            "🔒 Передача текста заявок в Gemini пока выключена. "
            "Сначала проверьте согласие клиентов и правила обработки данных. "
            "После проверки администратор может включить AI_ALLOW_LEAD_TEXT=true в Render."
        )
        return

    lead_id = int(args.strip())
    lead = lead_for(lead_id, company["id"])

    if not lead:
        send(chat_id, "Заявка не найдена в вашей компании.")
        return

    # Проверяем согласие ДО резервирования лимита и отправки текста.
    if not lead.get("ai_consent"):
        send(
            chat_id,
            "🔒 Клиент не дал согласие на передачу текста заявки в Gemini. "
            "AI-анализ этой заявки запрещён."
        )
        return

    request_id, used = reserve_ai_request(company["id"], uid)

    if not request_id:
        send(
            chat_id,
            f"⏳ Дневной лимит AI-запросов компании исчерпан "
            f"({used}/{AI_DAILY_LIMIT}). Попробуйте завтра."
        )
        return

    send(chat_id, f"🧠 Анализирую заявку №{lead_id}…")

    try:
        # В Gemini передаётся только текст заявки, без имени и телефона.
        result = analyze_lead_request(
            lead.get("request") or "",
            consent=True
        )

        finish_ai_request(request_id, True)

        send(
            chat_id,
            f"🤖 AI-анализ заявки №{lead_id}\n\n"
            f"{result}\n\n"
            "⚠️ Это рекомендация модели, а не гарантия продажи."
        )

    except GeminiError as exc:
        finish_ai_request(request_id, False)
        send(
            chat_id,
            "⚠️ Не удалось проанализировать заявку.\n" + str(exc)
        )

    except Exception:
        finish_ai_request(request_id, False)
        log.exception(
            "Unexpected AI analysis failure for company_id=%s",
            company["id"]
        )
        send(
            chat_id,
            "⚠️ Внутренняя ошибка AI-модуля. Подробности записаны в журнал Render."
        )


# ---------------- LEADS ----------------

def lead_for(lead_id, company_id):
    return one(
        "SELECT * FROM leads WHERE id=%s AND company_id=%s",
        (lead_id, company_id)
    )


def create_lead(
    company_id,
    name,
    phone,
    request_text,
    client_telegram_id,
    ai_consent=False
):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (company_id,)
            )

            s = subscription(company_id, cur)

            cur.execute(
                """SELECT COUNT(*) AS n
                FROM leads
                WHERE company_id=%s
                  AND created_at>=date_trunc('month',NOW())
                  AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""",
                (company_id,)
            )

            used = cur.fetchone()["n"]

            if (
                s["monthly_lead_limit"] is not None
                and used >= s["monthly_lead_limit"]
            ):
                return None, (
                    f"Достигнут лимит заявок тарифа "
                    f"{s['plan_name']} ({used}/{s['monthly_lead_limit']})."
                )

            cur.execute(
                """INSERT INTO leads(
                    company_id,
                    client_name,
                    phone,
                    request,
                    client_telegram_id,
                    ai_consent,
                    ai_consent_at
                )
                VALUES(
                    %s,%s,%s,%s,%s,%s,
                    CASE WHEN %s THEN NOW() ELSE NULL END
                )
                RETURNING *""",
                (
                    company_id,
                    name,
                    phone,
                    request_text,
                    client_telegram_id,
                    bool(ai_consent),
                    bool(ai_consent)
                )
            )

            return cur.fetchone(), None


def lead_wizard(chat_id, uid, state, data, value):
    if state == "lead_name":
        if not 2 <= len(value) <= 100:
            send(chat_id, "Имя должно содержать 2–100 символов.")
            return True

        data["name"] = value
        set_state(uid, "lead_phone", data)
        send(chat_id, "📞 Укажите номер телефона.")
        return True

    if state == "lead_phone":
        if not 5 <= len(value) <= 40:
            send(chat_id, "Проверьте номер телефона.")
            return True

        data["phone"] = value
        set_state(uid, "lead_request", data)
        send(chat_id, "📝 Опишите, что вам требуется.")
        return True

    if state == "lead_request":
        if not 2 <= len(value) <= 2000:
            send(chat_id, "Опишите запрос (2–2000 символов).")
            return True

        lead, err = create_lead(
            data["company_id"],
            data["name"],
            data["phone"],
            value,
            uid,
            data.get("ai_consent", False)
        )

        clear_state(uid)

        if err:
            send(chat_id, "⚠️ " + err)
            return True

        send(chat_id, "✅ Заявка отправлена компании.")

        notify(
            data["company_id"],
            f"🔔 Новая заявка №{lead['id']}\n"
            f"👤 {lead['client_name']}\n"
            f"📞 {lead['phone']}\n"
            f"📝 {lead['request']}"
        )

        return True

    return False


# ---------------- PROMO CODES / DISCOUNTS ----------------

def get_discount(plan_code):
    row = one(
        """SELECT discount_percent
           FROM discount_settings
           WHERE plan_code=%s""",
        (plan_code,)
    )

    return int(row["discount_percent"]) if row else 0


def get_promo(code, plan_code):
    if not code:
        return None

    return one(
        """SELECT *
           FROM promo_codes
           WHERE UPPER(code)=UPPER(%s)
             AND plan_code=%s
             AND is_active=TRUE
             AND (expires_at IS NULL OR expires_at>NOW())
             AND (
                 max_uses IS NULL
                 OR uses_count + reserved_uses < max_uses
             )""",
        (code, plan_code)
    )


def calculate_price(plan_code, promo=None):
    plan = PLANS.get(plan_code)

    if not plan or plan_code == "free":
        return None

    base = int(plan["stars"])
    discount = get_discount(plan_code)
    promo_row = get_promo(promo, plan_code)

    promo_percent = (
        int(promo_row["discount_percent"])
        if promo_row else 0
    )

    final_discount = max(discount, promo_percent)

    amount = max(
        1,
        round(base * (100 - final_discount) / 100)
    )

    return {
        "base": base,
        "amount": amount,
        "discount": final_discount,
        "promo": promo_row
    }


def apply_promo(chat_id, uid, code):
    code = code.strip().upper()

    if not 3 <= len(code) <= 40:
        send(chat_id, "⚠️ Некорректный промокод.")
        return

    promo = one(
        """SELECT *
           FROM promo_codes
           WHERE UPPER(code)=UPPER(%s)
             AND is_active=TRUE
             AND (expires_at IS NULL OR expires_at>NOW())
             AND (
                 max_uses IS NULL
                 OR uses_count + reserved_uses < max_uses
             )""",
        (code,)
    )

    if not promo:
        send(chat_id, "❌ Промокод не найден, отключён или закончился.")
        return

    set_state(uid, "promo_applied", {
        "code": promo["code"],
        "plan_code": promo["plan_code"]
    })

    send(
        chat_id,
        f"🎉 Промокод {promo['code']} применён!\n\n"
        f"Тариф: {promo['plan_code'].upper()}\n"
        f"Скидка: {promo['discount_percent']}%\n\n"
        f"Для покупки используй:\n"
        f"/buy {promo['plan_code']}"
    )


# ---------------- PAYMENTS ----------------

def plans_text():
    lines = [
        "💳 Тарифы LEADPULSE",
        "",
        "Выберите подходящий тариф:",
        ""
    ]

    for code, p in PLANS.items():
        limit = p["leads"] if p["leads"] is not None else "∞"

        lines.extend([
            f"{'🆓' if code == 'free' else '💎'} {p['name']}",
            f"💰 {p['rub']} ₽ / 30 дней" if code != "free" else "Бесплатно",
            f"⭐ {p['stars']} Stars" if code != "free" else "",
            f"📥 Заявки: {limit}",
            f"👥 Пользователи: {p['users']}",
        ])

        lines.extend(f"✨ {feature}" for feature in p["features"])
        lines.append("")

    return "\n".join(line for line in lines if line != "")


def plans_markup():
    rows = []

    for code, p in PLANS.items():
        if code == "free":
            continue

        rows.append([
            {
                "text": f"{p['name']} — {p['stars']} ⭐",
                "callback_data": f"buy_{code}"
            }
        ])

    return ik(rows)


def reserve_promo(cur, promo_id):
    cur.execute(
        """UPDATE promo_codes
           SET reserved_uses=reserved_uses+1
           WHERE id=%s
             AND is_active=TRUE
             AND (
                 max_uses IS NULL
                 OR uses_count + reserved_uses < max_uses
             )
           RETURNING id""",
        (promo_id,)
    )

    return cur.fetchone() is not None


def release_promo(cur, promo_id):
    if not promo_id:
        return

    cur.execute(
        """UPDATE promo_codes
           SET reserved_uses=GREATEST(reserved_uses-1,0)
           WHERE id=%s""",
        (promo_id,)
    )


def expire_pending_payments():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id,raw_payload
                   FROM payments
                   WHERE status='pending'
                     AND created_at<NOW()-INTERVAL '30 minutes'
                     AND (
                         prechecked_at IS NULL
                         OR prechecked_at<NOW()-INTERVAL '30 minutes'
                     )
                   FOR UPDATE"""
            )

            rows = cur.fetchall()

            for p in rows:
                raw = p.get("raw_payload") or {}
                promo_id = raw.get("promo_id")

                release_promo(cur, promo_id)

                cur.execute(
                    """UPDATE payments
                       SET status='expired'
                       WHERE id=%s AND status='pending'""",
                    (p["id"],)
                )


def invoice(chat_id, company, code, uid=None):
    expire_pending_payments()

    plan = PLANS.get(code)

    if not plan or code == "free":
        send(chat_id, "❌ Неизвестный тариф.")
        return

    uid = int(uid if uid is not None else chat_id)

    if int(company["owner_id"]) != uid:
        send(chat_id, "❌ Только владелец компании может оплатить тариф.")
        return

    promo_state = get_state(uid)
    promo_code = None

    if (
        promo_state
        and promo_state["state"] == "promo_applied"
        and promo_state["data"].get("plan_code") == code
    ):
        promo_code = promo_state["data"].get("code")

    with db() as conn:
        with conn.cursor() as cur:
            promo = None
            promo_id = None

            if promo_code:
                cur.execute(
                    """SELECT *
                       FROM promo_codes
                       WHERE UPPER(code)=UPPER(%s)
                         AND plan_code=%s
                         AND is_active=TRUE
                         AND (expires_at IS NULL OR expires_at>NOW())
                       FOR UPDATE""",
                    (promo_code, code)
                )

                promo = cur.fetchone()

                if not promo:
                    send(chat_id, "❌ Промокод больше недоступен.")
                    return

                if not reserve_promo(cur, promo["id"]):
                    send(chat_id, "❌ Лимит использований промокода исчерпан.")
                    return

                promo_id = promo["id"]

            discount = get_discount(code)

            promo_discount = (
                int(promo["discount_percent"])
                if promo else 0
            )

            final_discount = max(discount, promo_discount)

            amount = max(
                1,
                round(plan["stars"] * (100 - final_discount) / 100)
            )

            key = secrets.token_urlsafe(24)

            raw = {
                "owner_id": uid,
                "company_id": company["id"],
                "plan_code": code,
                "promo_id": promo_id,
                "promo_code": promo_code,
                "duration_days": int(promo["duration_days"]) if promo else 30
            }

            cur.execute(
                """INSERT INTO payments(
                    company_id,plan_code,provider,idempotency_key,
                    amount_rub,amount_stars,currency,status,raw_payload
                )
                VALUES(
                    %s,%s,'telegram_stars',%s,%s,%s,'XTR','pending',%s::jsonb
                )
                RETURNING id""",
                (
                    company["id"],
                    code,
                    key,
                    plan["rub"],
                    amount,
                    json.dumps(raw, ensure_ascii=False)
                )
            )

            payment = cur.fetchone()

    payload = {
        "chat_id": chat_id,
        "title": f"LEADPULSE — {plan['name']}",
        "description": (
            f"Подписка {plan['name']} на "
            f"{int(promo['duration_days']) if promo else 30} дней."
            + (
                f" Скидка {final_discount}%."
                if final_discount else ""
            )
        ),
        "payload": key,
        "provider_token": "",
        "currency": "XTR",
        "prices": [
            {
                "label": (
                    f"{plan['name']} — "
                    f"{int(promo['duration_days']) if promo else 30} дней"
                ),
                "amount": amount
            }
        ]
    }

    result = tg("sendInvoice", payload)

    if not result.get("ok"):
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT raw_payload
                       FROM payments
                       WHERE id=%s AND status='pending'
                       FOR UPDATE""",
                    (payment["id"],)
                )

                row = cur.fetchone()

                if row:
                    release_promo(
                        cur,
                        (row["raw_payload"] or {}).get("promo_id")
                    )

                cur.execute(
                    """UPDATE payments
                       SET status='failed'
                       WHERE id=%s AND status='pending'""",
                    (payment["id"],)
                )

        send(chat_id, "❌ Не удалось создать счёт. Попробуйте позже.")
        return

    send(
        chat_id,
        f"🧾 Счёт на оплату тарифа {plan['name']} создан.\n"
        f"Стоимость: {amount} ⭐"
    )


def precheckout(q):
    query_id = q.get("id")
    uid = q.get("from", {}).get("id")
    payload = q.get("invoice_payload")
    currency = q.get("currency")
    total_amount = q.get("total_amount")

    if not query_id:
        return

    error = None

    if not uid or not payload:
        error = "Некорректные данные платежа."

    else:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT *,
                              (created_at < NOW() - INTERVAL '30 minutes')
                              AS is_expired
                       FROM payments
                       WHERE idempotency_key=%s
                       FOR UPDATE""",
                    (payload,)
                )

                payment = cur.fetchone()

                if not payment or payment["status"] != "pending":
                    error = "Счёт не найден или уже недействителен."

                elif payment["is_expired"]:
                    raw = payment.get("raw_payload") or {}

                    release_promo(
                        cur,
                        raw.get("promo_id")
                    )

                    cur.execute(
                        """UPDATE payments
                           SET status='expired'
                           WHERE id=%s AND status='pending'""",
                        (payment["id"],)
                    )

                    error = "Срок действия счёта истёк."

                else:
                    raw = payment.get("raw_payload") or {}

                    if int(raw.get("owner_id", 0)) != int(uid):
                        error = "Этот счёт принадлежит другому пользователю."

                    elif currency != "XTR":
                        error = "Неверная валюта платежа."

                    elif int(total_amount or 0) != int(payment["amount_stars"]):
                        error = "Сумма платежа не совпадает."

                    else:
                        cur.execute(
                            """UPDATE payments
                               SET prechecked_at=COALESCE(prechecked_at,NOW())
                               WHERE id=%s AND status='pending'""",
                            (payment["id"],)
                        )

    if error:
        tg(
            "answerPreCheckoutQuery",
            {
                "pre_checkout_query_id": query_id,
                "ok": False,
                "error_message": error
            }
        )
        return

    tg(
        "answerPreCheckoutQuery",
        {
            "pre_checkout_query_id": query_id,
            "ok": True
        }
    )


def successful_payment(message):
    sp = message.get("successful_payment") or {}

    uid = message.get("from", {}).get("id")
    charge = sp.get("telegram_payment_charge_id")
    payload = sp.get("invoice_payload")
    currency = sp.get("currency")
    total_amount = sp.get("total_amount")

    if not uid or not charge or not payload:
        log.warning("Incomplete successful payment payload")
        return False

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT *
                   FROM payments
                   WHERE idempotency_key=%s
                   FOR UPDATE""",
                (payload,)
            )

            p = cur.fetchone()

            if not p:
                log.warning("Payment not found: %s", payload)
                return False

            raw = p.get("raw_payload") or {}

            if int(raw.get("owner_id", 0)) != int(uid):
                log.warning("Payment owner mismatch: payment=%s", p["id"])
                return False

            if p["status"] == "paid":
                if p["provider_payment_id"] == charge:
                    return True

                log.warning(
                    "Payment already paid with another charge: payment=%s",
                    p["id"]
                )
                return False

            if p["status"] not in ("pending", "expired"):
                log.warning(
                    "Payment has invalid status: payment=%s status=%s",
                    p["id"],
                    p["status"]
                )
                return False

            if currency != "XTR":
                log.warning("Invalid payment currency: %s", currency)
                return False

            if int(total_amount or 0) != int(p["amount_stars"]):
                log.warning("Payment amount mismatch: %s", p["id"])
                return False

            cur.execute(
                """SELECT id
                   FROM payments
                   WHERE provider_payment_id=%s
                     AND id<>%s""",
                (charge, p["id"])
            )

            if cur.fetchone():
                log.warning("Duplicate Telegram charge: %s", charge)
                return False

            cur.execute(
                """INSERT INTO payment_events(
                    provider,provider_event_id,payment_id,
                    event_type,payload,processed_at
                )
                VALUES(
                    'telegram_stars',%s,%s,
                    'successful_payment',%s::jsonb,NOW()
                )
                ON CONFLICT(provider,provider_event_id)
                DO NOTHING
                RETURNING id""",
                (
                    charge,
                    p["id"],
                    json.dumps(sp, ensure_ascii=False)
                )
            )

            event = cur.fetchone()

            if not event:
                log.warning("Duplicate payment event: %s", charge)
                return False

            cur.execute(
                """UPDATE payments
                   SET status='paid',
                       provider_payment_id=%s,
                       paid_at=NOW()
                   WHERE id=%s AND status IN ('pending', 'expired')
                   RETURNING id""",
                (charge, p["id"])
            )

            updated = cur.fetchone()

            if not updated:
                raise RuntimeError(
                    f"Payment status update failed: {p['id']}"
                )

            promo_id = raw.get("promo_id")

            if promo_id:
                cur.execute(
                    """UPDATE promo_codes
                       SET reserved_uses=GREATEST(reserved_uses-1,0),
                           uses_count=uses_count+1
                       WHERE id=%s""",
                    (promo_id,)
                )

            company_id = p["company_id"]
            plan_code = p["plan_code"]

            cur.execute(
                """SELECT *
                   FROM subscriptions
                   WHERE company_id=%s
                   FOR UPDATE""",
                (company_id,)
            )

            sub = cur.fetchone()

            duration_days = int(raw.get("duration_days", 30))

            if (
                sub
                and sub["plan_code"] == plan_code
                and sub["status"] == "active"
                and sub["ends_at"]
                and sub["ends_at"] > datetime.now(timezone.utc)
            ):
                cur.execute(
                    """UPDATE subscriptions
                       SET ends_at=ends_at+(%s * INTERVAL '1 day'),
                           updated_at=NOW()
                       WHERE company_id=%s""",
                    (duration_days, company_id)
                )

            else:
                cur.execute(
                    """INSERT INTO subscriptions(
                        company_id,plan_code,status,starts_at,ends_at,updated_at
                    )
                    VALUES(
                        %s,%s,'active',NOW(),
                        NOW()+(%s * INTERVAL '1 day'),NOW()
                    )
                    ON CONFLICT(company_id) DO UPDATE SET
                        plan_code=EXCLUDED.plan_code,
                        status='active',
                        starts_at=NOW(),
                        ends_at=EXCLUDED.ends_at,
                        updated_at=NOW()""",
                    (company_id, plan_code, duration_days)
                )

            cur.execute(
                """UPDATE payment_events
                   SET processed_at=NOW()
                   WHERE provider='telegram_stars'
                     AND provider_event_id=%s""",
                (charge,)
            )

    send(
        uid,
        "✅ Оплата успешно прошла!\n\n"
        f"Ваш тариф {PLANS[plan_code]['name']} активирован на "
        f"{duration_days} дней.\n"
        "Спасибо, что пользуетесь LEADPULSE! 🚀"
    )

    return True
    
    # ---------------- SPAM PROTECTION ----------------

def spam_allowed(uid):
    if not uid:
        return False

    uid = str(uid)

    if uid in ADMIN_IDS or uid in DEV_IDS:
        return True

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO user_rate_limits(
                    user_id,window_started_at,message_count
                )
                VALUES(%s,NOW(),1)
                ON CONFLICT(user_id) DO UPDATE SET
                    window_started_at=CASE
                        WHEN user_rate_limits.window_started_at
                             < NOW()-INTERVAL '10 seconds'
                        THEN NOW()
                        ELSE user_rate_limits.window_started_at
                    END,
                    message_count=CASE
                        WHEN user_rate_limits.window_started_at
                             < NOW()-INTERVAL '10 seconds'
                        THEN 1
                        ELSE user_rate_limits.message_count+1
                    END
                RETURNING message_count,window_started_at""",
                (int(uid),)
            )

            row = cur.fetchone()

            return row["message_count"] <= 8


# ---------------- MESSAGE WIZARDS ----------------

def message_wizard(chat_id, uid, text):
    state_data = get_state(uid)

    if not state_data:
        return False

    state = state_data["state"]
    data = state_data["data"] or {}

    if state == "registration_name":
        name = text.strip()

        if not 2 <= len(name) <= 50:
            send(chat_id, "Имя должно содержать от 2 до 50 символов.")
            return True

        pending_args = data.get("pending_args", "")
        save_profile(uid, name)
        clear_state(uid)

        if pending_args:
            start_user(chat_id, uid, pending_args)
            return True

        send(
            chat_id,
            f"✅ Приятно познакомиться, {name}!\n\n"
            "Теперь можно создать компанию или присоединиться к существующей.",
            keyboard()
        )
        return True

    if state.startswith("lead_"):
        return lead_wizard(chat_id, uid, state, data, text)

    if state == "company_name":
        name = text.strip()

        if not 2 <= len(name) <= 100:
            send(chat_id, "Название должно содержать от 2 до 100 символов.")
            return True

        data["name"] = name
        set_state(uid, "company_description", data)
        send(chat_id, "📝 Введите описание компании или отправьте —")
        return True

    if state == "company_description":
        data["description"] = (
            "" if text.strip() == "—" else text.strip()
        )

        if len(data["description"]) > 500:
            send(chat_id, "Описание не должно превышать 500 символов.")
            return True

        set_state(uid, "company_phone", data)
        send(chat_id, "📞 Введите телефон компании или отправьте —")
        return True

    if state == "company_phone":
        phone = "" if text.strip() == "—" else text.strip()

        if len(phone) > 40:
            send(chat_id, "Телефон слишком длинный.")
            return True

        c = create_company(
            uid,
            data["name"],
            data["description"],
            phone
        )

        clear_state(uid)

        send(
            chat_id,
            "🎉 Компания успешно создана!\n\n"
            + company_text(c, "owner"),
            keyboard()
        )
        return True

    if state == "promo_applied":
        send(
            chat_id,
            "Промокод уже применён. Для покупки используйте /buy "
            + data.get("plan_code", "start")
        )
        return True

    return False


# ---------------- LEAD ACTIONS ----------------

def lead_details(lead, company_id):
    return (
        f"📥 Заявка №{lead['id']}\n\n"
        f"👤 Клиент: {lead['client_name']}\n"
        f"📞 Телефон: {lead['phone']}\n"
        f"📝 Запрос: {lead['request']}\n"
        f"📌 Статус: {STATUSES.get(lead['status'], lead['status'])}\n"
        f"⚡ Приоритет: {PRIORITIES.get(lead['priority'], lead['priority'])}\n"
        f"🗒 Комментарий: {lead.get('note') or '—'}\n"
        f"📅 Создана: {datefmt(lead['created_at'])}"
    )


def leads_markup(company_id, status=None):
    if status:
        rows = all_rows(
            """SELECT id,client_name,status
               FROM leads
               WHERE company_id=%s AND status=%s
               ORDER BY created_at DESC
               LIMIT 10""",
            (company_id, status)
        )
    else:
        rows = all_rows(
            """SELECT id,client_name,status
               FROM leads
               WHERE company_id=%s
               ORDER BY created_at DESC
               LIMIT 10""",
            (company_id,)
        )

    buttons = []

    for lead in rows:
        buttons.append([
            {
                "text": f"#{lead['id']} — {lead['client_name'][:25]}",
                "callback_data": f"lead_{lead['id']}"
            }
        ])

    return ik(buttons)


def show_leads(chat_id, company_id, status=None):
    rows = all_rows(
        """SELECT *
           FROM leads
           WHERE company_id=%s
             AND (%s IS NULL OR status=%s)
           ORDER BY created_at DESC
           LIMIT 10""",
        (company_id, status, status)
    )

    if not rows:
        send(chat_id, "📭 Заявок пока нет.")
        return

    send(
        chat_id,
        "📥 Последние заявки:",
        leads_markup(company_id, status)
    )


def stats_text(company_id):
    total = one(
        "SELECT COUNT(*) AS n FROM leads WHERE company_id=%s",
        (company_id,)
    )["n"]

    new = one(
        """SELECT COUNT(*) AS n
           FROM leads
           WHERE company_id=%s AND status='new'""",
        (company_id,)
    )["n"]

    progress = one(
        """SELECT COUNT(*) AS n
           FROM leads
           WHERE company_id=%s AND status='in_progress'""",
        (company_id,)
    )["n"]

    closed = one(
        """SELECT COUNT(*) AS n
           FROM leads
           WHERE company_id=%s AND status='closed'""",
        (company_id,)
    )["n"]

    month = usage(company_id)

    return (
        "📊 Статистика компании\n\n"
        f"📥 Всего заявок: {total}\n"
        f"🆕 Новые: {new}\n"
        f"🔄 В работе: {progress}\n"
        f"✅ Закрытые: {closed}\n\n"
        f"📅 За текущий месяц: {month}"
    )


# ---------------- EMPLOYEES ----------------

def employees_text(company_id):
    c = one(
        "SELECT owner_id FROM companies WHERE id=%s",
        (company_id,)
    )

    employees = all_rows(
        """SELECT user_id,created_at
           FROM employees
           WHERE company_id=%s
           ORDER BY created_at""",
        (company_id,)
    )

    lines = ["👥 Сотрудники компании", ""]

    if c:
        lines.append(f"👑 Владелец: {c['owner_id']}")

    for i, employee in enumerate(employees, 1):
        lines.append(
            f"{i}. ID: {employee['user_id']}\n"
            f"   Добавлен: {datefmt(employee['created_at'])}"
        )

    lines.append("")
    lines.append("Для добавления сотрудника отправьте ему ссылку компании.")

    return "\n".join(lines)


# ---------------- ADMIN ----------------

def is_admin(uid):
    return str(uid) in ADMIN_IDS or str(uid) in DEV_IDS


def admin_stats_text():
    companies = one(
        "SELECT COUNT(*) AS n FROM companies"
    )["n"]

    leads = one(
        "SELECT COUNT(*) AS n FROM leads"
    )["n"]

    users = one(
        "SELECT COUNT(*) AS n FROM user_profiles"
    )["n"]

    paid = one(
        """SELECT COUNT(*) AS n
           FROM payments
           WHERE status='paid'"""
    )["n"]

    revenue = one(
        """SELECT COALESCE(SUM(amount_rub),0) AS n
           FROM payments
           WHERE status='paid'"""
    )["n"]

    return (
        "🛠 Административная статистика\n\n"
        f"🏢 Компаний: {companies}\n"
        f"👤 Пользователей: {users}\n"
        f"📥 Заявок: {leads}\n"
        f"💳 Успешных платежей: {paid}\n"
        f"💰 Оплачено по тарифам: {revenue} ₽"
    )


# ---------------- START / COMMANDS ----------------

def start_user(chat_id, uid, args=""):
    profile = get_profile(uid)

    if not profile:
        ask_registration(chat_id, uid, pending_args=args)
        return

    if args:
        is_lead_link = args.startswith("lead_")
        invite_code = args[5:] if is_lead_link else args
        c = company_code(invite_code)

        if not c:
            send(chat_id, "❌ Ссылка компании недействительна.")
            return

        if is_lead_link:
            # Состояние сохраняем ДО показа кнопок согласия.
            set_state(
                uid,
                "lead_consent",
                {
                    "company_id": c["id"],
                    "ai_consent": False
                }
            )

            send(
                chat_id,
                f"📥 Заявка в компанию «{c['name']}»\n\n"
                "Перед отправкой заявки ознакомьтесь с информацией:\n\n"
                "Если вы согласитесь, текст вашего обращения может "
                "передаваться Google Gemini для AI-анализа.\n"
                "Ваше имя и телефон в Gemini не передаются.\n\n"
                "Вы можете отказаться. Это никак не помешает отправить заявку.",
                ik([
                    [
                        {
                            "text": "✅ Согласен",
                            "callback_data": "lead_consent_yes"
                        },
                        {
                            "text": "❌ Отказываюсь",
                            "callback_data": "lead_consent_no"
                        }
                    ]
                ])
            )
            return

        if c["owner_id"] == uid:
            send(chat_id, "Это ваша собственная компания.")
            return

        with db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (c["id"],)
                )

                cur.execute(
                    """SELECT id FROM employees
                       WHERE company_id=%s AND user_id=%s""",
                    (c["id"], uid)
                )

                if cur.fetchone():
                    send(chat_id, "Вы уже состоите в этой компании.")
                    return

                s = subscription(c["id"], cur)

                cur.execute(
                    """SELECT COUNT(*) AS n
                       FROM employees
                       WHERE company_id=%s""",
                    (c["id"],)
                )

                count = cur.fetchone()["n"] + 1

                if count > s["employee_limit"]:
                    send(chat_id, "❌ Достигнут лимит пользователей тарифа.")
                    return

                cur.execute(
                    """INSERT INTO employees(company_id,user_id)
                       VALUES(%s,%s)
                       ON CONFLICT(company_id,user_id) DO NOTHING""",
                    (c["id"], uid)
                )

        send(
            chat_id,
            f"✅ Вы присоединились к компании «{c['name']}»!",
            keyboard()
        )

        notify(c["id"], f"👤 Новый сотрудник присоединился: {uid}")
        return

    c, role = company_for(uid)

    if c:
        send(
            chat_id,
            f"Добро пожаловать в LEADPULSE!\n\n{company_text(c, role)}",
            keyboard()
        )
    else:
        send(
            chat_id,
            "Добро пожаловать в LEADPULSE! 🚀\n\n"
            "У вас пока нет компании.\n"
            "Создайте свою компанию командой /createcompany "
            "или присоединитесь по пригласительной ссылке.",
            keyboard()
        )


def revoke_ai_consent(chat_id, uid):
    updated = run(
        """UPDATE leads
           SET ai_consent=FALSE,
               ai_consent_at=NULL
           WHERE client_telegram_id=%s
             AND ai_consent=TRUE
           RETURNING id""",
        (uid,),
        returning=True
    )

    if not updated:
        send(
            chat_id,
            "ℹ️ У вас нет активных согласий на AI-анализ."
        )
        return

    send(
        chat_id,
        "🔒 Согласие отозвано. Новые AI-анализы ваших заявок запрещены.\n\n"
        "Отзыв согласия не удаляет данные или результаты, "
        "которые могли быть переданы Google Gemini ранее."
    )


def handle_command(chat_id, uid, command, args):
    if command == "/start":
        start_user(chat_id, uid, args)
        return

    if command == "/cancel":
        clear_state(uid)
        send(chat_id, "Действие отменено.", keyboard())
        return

    if command == "/aiconsent":
        if args.strip().lower() == "revoke":
            revoke_ai_consent(chat_id, uid)
        else:
            send(
                chat_id,
                "Чтобы отозвать согласие на AI-анализ, отправьте:\n"
                "/aiconsent revoke"
            )
        return

    if command == "/help":
        send(
            chat_id,
            "📚 Команды LEADPULSE\n\n"
            "/start — главное меню\n"
            "/createcompany — создать компанию\n"
            "/company — информация о компании\n"
            "/leads — список заявок\n"
            "/stats — статистика\n"
            "/employees — сотрудники\n"
            "/export — экспорт заявок в CSV (PRO+)\n"
            "/note ID текст — заметка к заявке (PRO+)\n"
            "/ai ID — AI-анализ заявки\n"
            "/aitest — проверить подключение Gemini (администратор)\n"
            "/aiconsent revoke — отозвать согласие на AI-анализ\n"
            "/subscription — подписка\n"
            "/plans — тарифы\n"
            "/buy start — купить START\n"
            "/buy pro — купить PRO\n"
            "/buy business — купить BUSINESS\n"
            "/promo CODE — применить промокод\n"
            "/profile — мой профиль\n"
            "/editprofile — изменить имя\n"
            "/cancel — отменить действие",
            keyboard()
        )
        return

    if command == "/createcompany":
        if company_for(uid)[0]:
            send(chat_id, "У вас уже есть компания.")
            return

        set_state(uid, "company_name", {})
        send(chat_id, "🏢 Введите название компании.")
        return

    if command == "/company":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "У вас пока нет компании.")
            return

        send(chat_id, company_text(c, role))
        return

    if command == "/leads":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        show_leads(chat_id, c["id"])
        return

    if command == "/stats":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        send(chat_id, stats_text(c["id"]))
        return

    if command == "/employees":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        send(chat_id, employees_text(c["id"]))
        return

    if command == "/export":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        send_csv(chat_id, c["id"])
        return

    if command == "/note":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        if not plan_allows(c["id"], "pro"):
            send(
                chat_id,
                "🔒 Внутренние заметки доступны на PRO и BUSINESS. Используйте /plans."
            )
            return

        parts = args.split(maxsplit=1)

        if (
            len(parts) != 2
            or not parts[0].isdigit()
            or not parts[1].strip()
        ):
            send(chat_id, "Формат: /note ID текст заметки")
            return

        lead_id = int(parts[0])
        note_text = parts[1].strip()

        if len(note_text) > 1000:
            send(chat_id, "Заметка не должна превышать 1000 символов.")
            return

        updated = run(
            """UPDATE leads SET note=%s,updated_at=NOW()
               WHERE id=%s AND company_id=%s RETURNING id""",
            (note_text, lead_id, c["id"]),
            returning=True
        )

        send(
            chat_id,
            "✅ Заметка сохранена." if updated else "Заявка не найдена."
        )
        return

    if command == "/aitest":
        ai_test_command(chat_id, uid)
        return

    if command == "/ai":
        ai_analyze_command(chat_id, uid, args)
        return

    if command == "/subscription":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        send(
            chat_id,
            subscription_text(c["id"]),
            plans_markup() if role == "owner" else None
        )
        return

    if command == "/plans":
        send(chat_id, plans_text(), plans_markup())
        return

    if command == "/buy":
        c, role = company_for(uid)

        if not c:
            send(chat_id, "Сначала создайте компанию.")
            return

        if role != "owner":
            send(chat_id, "Покупать тариф может только владелец компании.")
            return

        code = args.strip().lower()

        if not code:
            send(
                chat_id,
                "Укажите тариф: /buy start, /buy pro или /buy business"
            )
            return

        invoice(chat_id, c, code, uid)
        return

    if command == "/promo":
        if not args:
            send(chat_id, "Использование: /promo CODE")
            return

        apply_promo(chat_id, uid, args)
        return

    if command == "/profile":
        send(chat_id, profile_text(uid))
        return

    if command == "/editprofile":
        ask_registration(chat_id, uid, editing=True)
        return

    if command == "/admin_stats":
        if not is_admin(uid):
            send(chat_id, "⛔ Нет доступа.")
            return

        send(chat_id, admin_stats_text())
        return

    send(chat_id, "Неизвестная команда. Используйте /help.")


# ---------------- CALLBACKS ----------------

def handle_callback(q):
    callback_id = q.get("id")
    uid = q.get("from", {}).get("id")
    data = q.get("data", "")
    chat_id = q.get("message", {}).get("chat", {}).get("id")

    if not uid or not callback_id:
        return

    # Обрабатываем согласие ДО поиска компании пользователя:
    # клиент заявки не обязан состоять в компании.
    if data in ("lead_consent_yes", "lead_consent_no"):
        state_data = get_state(uid)

        if (
            not state_data
            or state_data["state"] != "lead_consent"
        ):
            answer(callback_id, "Эта форма уже неактивна. Откройте ссылку заново.")
            return

        state = state_data["data"] or {}
        company_id = state.get("company_id")

        if not company_id:
            clear_state(uid)
            answer(callback_id, "Не удалось определить компанию. Откройте ссылку заново.")
            return

        consent = data == "lead_consent_yes"

        set_state(
            uid,
            "lead_name",
            {
                "company_id": company_id,
                "ai_consent": consent
            }
        )

        answer(
            callback_id,
            "Согласие принято." if consent else "Отказ сохранён."
        )

        if chat_id:
            send(
                chat_id,
                "👤 Введите ваше имя. Для отмены — /cancel."
            )

        return

    if not chat_id:
        answer(callback_id)
        return

    c, role = company_for(uid)

    if data.startswith("buy_"):
        code = data[4:].lower()

        if not c:
            answer(callback_id, "Сначала создайте компанию.")
            return

        if role != "owner":
            answer(callback_id, "Оплачивать может только владелец.")
            return

        answer(callback_id, "Создаю счёт...")
        invoice(chat_id, c, code, uid)
        return

    if data.startswith("lead_"):
        if not c:
            answer(callback_id, "Компания не найдена.")
            return

        lead_id = integer(data[5:])

        if not lead_id:
            answer(callback_id, "Некорректный номер заявки.")
            return

        lead = lead_for(lead_id, c["id"])

        if not lead:
            answer(callback_id, "Заявка не найдена.")
            return

        answer(callback_id)

        send(
            chat_id,
            lead_details(lead, c["id"]),
            ik(
                [
                    [
                        {
                            "text": "🆕 Новая",
                            "callback_data": f"status_{lead_id}_new"
                        },
                        {
                            "text": "🔄 В работе",
                            "callback_data": f"status_{lead_id}_in_progress"
                        }
                    ],
                    [
                        {
                            "text": "✅ Закрыть",
                            "callback_data": f"status_{lead_id}_closed"
                        }
                    ]
                ] + (
                    [[
                        {
                            "text": "⬇️ Низкий",
                            "callback_data": f"priority_{lead_id}_low"
                        },
                        {
                            "text": "➡️ Обычный",
                            "callback_data": f"priority_{lead_id}_normal"
                        },
                        {
                            "text": "⬆️ Высокий",
                            "callback_data": f"priority_{lead_id}_high"
                        }
                    ]] if plan_allows(c["id"], "start") else []
                )
            )
        )
        return

    if data.startswith("priority_"):
        if not c or not plan_allows(c["id"], "start"):
            answer(callback_id, "Приоритеты доступны на START и выше.")
            return

        parts = data.split("_", 2)

        if len(parts) != 3:
            answer(callback_id, "Некорректный запрос.")
            return

        lead_id = integer(parts[1])
        priority = parts[2]

        if not lead_id or priority not in PRIORITIES:
            answer(callback_id, "Некорректный приоритет.")
            return

        updated = run(
            """UPDATE leads SET priority=%s,updated_at=NOW()
               WHERE id=%s AND company_id=%s RETURNING id""",
            (priority, lead_id, c["id"]),
            returning=True
        )

        if not updated:
            answer(callback_id, "Заявка не найдена.")
            return

        answer(callback_id, "Приоритет обновлён.")
        lead = lead_for(lead_id, c["id"])
        send(chat_id, lead_details(lead, c["id"]))
        return

    if data.startswith("status_"):
        if not c:
            answer(callback_id, "Компания не найдена.")
            return

        parts = data.split("_", 2)

        if len(parts) != 3:
            answer(callback_id, "Некорректный запрос.")
            return

        lead_id = integer(parts[1])
        status = parts[2]

        if not lead_id or status not in STATUSES:
            answer(callback_id, "Некорректный статус.")
            return

        if role not in ("owner", "employee"):
            answer(callback_id, "Нет доступа.")
            return

        lead = lead_for(lead_id, c["id"])

        if not lead:
            answer(callback_id, "Заявка не найдена.")
            return

        run(
            """UPDATE leads
               SET status=%s,updated_at=NOW()
               WHERE id=%s AND company_id=%s""",
            (status, lead_id, c["id"])
        )

        answer(callback_id, "Статус обновлён.")

        updated = lead_for(lead_id, c["id"])
        send(chat_id, lead_details(updated, c["id"]))
        return

    answer(callback_id)


# ---------------- TEXT HANDLER ----------------

def handle_message(message):
    chat_id = message.get("chat", {}).get("id")
    uid = message.get("from", {}).get("id")
    text = message.get("text", "")

    if not chat_id or not uid:
        return

    # Платежи обрабатываем до проверки спама,
    # чтобы не потерять подтверждение оплаты.
    if message.get("successful_payment"):
        successful_payment(message)
        return

    if not spam_allowed(uid):
        send(chat_id, "⏳ Слишком много сообщений. Попробуйте чуть позже.")
        return

    if text.startswith("/"):
        command, args = parse(text)
        handle_command(chat_id, uid, command, args)
        return

    if message_wizard(chat_id, uid, text):
        return

    if text == "📥 Заявки":
        c, role = company_for(uid)

        if c:
            show_leads(chat_id, c["id"])
        else:
            send(chat_id, "Сначала создайте компанию.")
        return

    if text == "📊 Статистика":
        c, role = company_for(uid)

        if c:
            send(chat_id, stats_text(c["id"]))
        else:
            send(chat_id, "Сначала создайте компанию.")
        return

    if text == "🏢 Компания":
        c, role = company_for(uid)

        if c:
            send(chat_id, company_text(c, role))
        else:
            send(chat_id, "У вас пока нет компании.")
        return

    if text == "👥 Пользователи":
        c, role = company_for(uid)

        if c:
            send(chat_id, employees_text(c["id"]))
        else:
            send(chat_id, "Сначала создайте компанию.")
        return

    if text == "💳 Тарифы":
        send(chat_id, plans_text(), plans_markup())
        return

    if text == "👤 Мой профиль":
        send(chat_id, profile_text(uid))
        return

    if text == "⚙️ Настройки":
        c, role = company_for(uid)

        if c:
            send(chat_id, subscription_text(c["id"]))
        else:
            send(chat_id, "Сначала создайте компанию.")
        return

    if text == "❓ Помощь":
        handle_command(chat_id, uid, "/help", "")
        return

    send(chat_id, "Не понял команду. Используйте /help.")


# ---------------- FLASK WEBHOOK ----------------

@app.route("/", methods=["GET"])
def index():
    return "LEADPULSE is running", 200


@app.route("/health", methods=["GET"])
def health():
    try:
        one("SELECT 1")

        return {
            "status": "ok",
            "database": "connected"
        }, 200

    except Exception:
        log.exception("Health check failed")

        return {
            "status": "error",
            "database": "unavailable"
        }, 503


@app.route("/webhook", methods=["POST"])
def webhook():
    if WEBHOOK_SECRET:
        received = request.headers.get(
            "X-Telegram-Bot-Api-Secret-Token",
            ""
        )

        if not secrets.compare_digest(received, WEBHOOK_SECRET):
            log.warning("Rejected webhook with invalid secret")
            return "Forbidden", 403

    update = request.get_json(silent=True) or {}

    try:
        if "message" in update:
            handle_message(update["message"])

        elif "callback_query" in update:
            handle_callback(update["callback_query"])

        elif "pre_checkout_query" in update:
            precheckout(update["pre_checkout_query"])

        return "OK", 200

    except Exception:
        log.exception("Webhook processing failed")
        return "Internal Server Error", 500


# ---------------- STARTUP ----------------

try:
    init_db()
    log.info("Database initialized successfully")

except Exception:
    log.exception("Database initialization failed")
    raise


if CONTROL_BOT_TOKEN:
    try:
        register_control_bot(
            app,
            DATABASE_URL,
            CONTROL_BOT_TOKEN,
            DEV_IDS | ADMIN_IDS,
            BOT_TOKEN
        )

        log.info("Control bot registered successfully")

    except Exception:
        log.exception("Control bot registration failed")
        raise


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))

    app.run(
        host="0.0.0.0",
        port=port
    )