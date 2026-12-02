import os
import json
import secrets
import logging
from datetime import datetime, timezone
from contextlib import contextmanager

import requests
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, request

from control_bot import register_control_bot

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("leadpulse")

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
CONTROL_BOT_TOKEN = os.getenv("CONTROL_BOT_TOKEN")
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
if not BOT_TOKEN or not DATABASE_URL:
    raise RuntimeError("BOT_TOKEN and DATABASE_URL must be configured")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
app = Flask(__name__)

PLANS = {
    "free": {"name": "FREE", "rub": 0, "stars": 0, "leads": 20, "users": 1},
    "start": {"name": "START", "rub": 199, "stars": 120, "leads": 100, "users": 3},
    "pro": {"name": "PRO", "rub": 499, "stars": 300, "leads": 500, "users": 10},
    "business": {"name": "BUSINESS", "rub": 999, "stars": 600, "leads": None, "users": 30},
}
STATUSES = {"new": "Новая", "in_progress": "В работе", "closed": "Закрыта"}
PRIORITIES = {"low": "Низкий", "normal": "Обычный", "high": "Высокий"}


# ---------------- DATABASE ----------------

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
        id BIGSERIAL PRIMARY KEY,name TEXT NOT NULL,description TEXT DEFAULT '',
        phone TEXT DEFAULT '',owner_id BIGINT NOT NULL,invite_code TEXT UNIQUE NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS employees(
        id BIGSERIAL PRIMARY KEY,company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        user_id BIGINT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),UNIQUE(company_id,user_id))""",
        """CREATE TABLE IF NOT EXISTS leads(
        id BIGSERIAL PRIMARY KEY,company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        client_name TEXT NOT NULL,phone TEXT NOT NULL,request TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'new',priority TEXT NOT NULL DEFAULT 'normal',
        note TEXT DEFAULT '',created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS user_profiles(
        user_id BIGINT PRIMARY KEY,first_name TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS user_states(
        user_id BIGINT PRIMARY KEY,state TEXT NOT NULL,data JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS plans(
        code TEXT PRIMARY KEY,name TEXT NOT NULL,price_rub INTEGER NOT NULL,
        monthly_lead_limit INTEGER,employee_limit INTEGER NOT NULL,
        features JSONB NOT NULL DEFAULT '{}'::jsonb,is_active BOOLEAN NOT NULL DEFAULT TRUE)""",
        """CREATE TABLE IF NOT EXISTS subscriptions(
        id BIGSERIAL PRIMARY KEY,company_id BIGINT NOT NULL UNIQUE REFERENCES companies(id) ON DELETE CASCADE,
        plan_code TEXT NOT NULL REFERENCES plans(code),status TEXT NOT NULL DEFAULT 'active',
        starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),ends_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS payments(
        id BIGSERIAL PRIMARY KEY,company_id BIGINT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
        plan_code TEXT NOT NULL REFERENCES plans(code),provider TEXT NOT NULL DEFAULT 'telegram_stars',
        provider_payment_id TEXT UNIQUE,idempotency_key TEXT NOT NULL UNIQUE,
        amount_rub INTEGER NOT NULL,amount_stars INTEGER,currency TEXT NOT NULL DEFAULT 'XTR',
        status TEXT NOT NULL DEFAULT 'pending',created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        paid_at TIMESTAMPTZ,raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb)""",
        """CREATE TABLE IF NOT EXISTS payment_events(
        id BIGSERIAL PRIMARY KEY,provider TEXT NOT NULL,provider_event_id TEXT NOT NULL,
        payment_id BIGINT REFERENCES payments(id),event_type TEXT NOT NULL,
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,processed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),UNIQUE(provider,provider_event_id))""",
        """CREATE TABLE IF NOT EXISTS promo_codes(
        id BIGSERIAL PRIMARY KEY,code TEXT NOT NULL UNIQUE,plan_code TEXT NOT NULL REFERENCES plans(code),
        discount_percent INTEGER NOT NULL DEFAULT 0,duration_days INTEGER NOT NULL DEFAULT 30,
        max_uses INTEGER,uses_count INTEGER NOT NULL DEFAULT 0,expires_at TIMESTAMPTZ,
        is_active BOOLEAN NOT NULL DEFAULT TRUE)""",
        """ALTER TABLE promo_codes
        ADD COLUMN IF NOT EXISTS reserved_uses INTEGER NOT NULL DEFAULT 0
        CHECK(reserved_uses >= 0)""",
        """CREATE TABLE IF NOT EXISTS discount_settings(
        plan_code TEXT PRIMARY KEY REFERENCES plans(code),
        discount_percent INTEGER NOT NULL DEFAULT 0
            CHECK(discount_percent BETWEEN 0 AND 90),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
        """CREATE TABLE IF NOT EXISTS user_rate_limits(
        user_id BIGINT PRIMARY KEY,window_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        message_count INTEGER NOT NULL DEFAULT 0,blocked_until TIMESTAMPTZ)""",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_created ON leads(company_id,created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_leads_company_status ON leads(company_id,status)",
        "CREATE INDEX IF NOT EXISTS idx_employees_user ON employees(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_payments_company ON payments(company_id,created_at DESC)",
    ]
    with db() as conn:
        with conn.cursor() as cur:
            for stmt in ddl:
                cur.execute(stmt)
            for code, p in PLANS.items():
                cur.execute("""INSERT INTO plans(code,name,price_rub,monthly_lead_limit,employee_limit)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT(code) DO UPDATE SET
                name=EXCLUDED.name,price_rub=EXCLUDED.price_rub,
                monthly_lead_limit=EXCLUDED.monthly_lead_limit,
                employee_limit=EXCLUDED.employee_limit,is_active=TRUE""",
                (code,p["name"],p["rub"],p["leads"],p["users"]))
            cur.execute("""INSERT INTO subscriptions(company_id,plan_code,status)
            SELECT id,'free','active' FROM companies ON CONFLICT(company_id) DO NOTHING""")


# ---------------- TELEGRAM / COMMON ----------------

def tg(method, payload=None):
    try:
        r = requests.post(f"{TG}/{method}", json=payload or {}, timeout=25)
        data = r.json()
        if not data.get("ok"):
            log.warning("Telegram %s failed: %s", method, data)
        return data
    except Exception:
        log.exception("Telegram API failure: %s", method)
        return {"ok": False}


def send(chat_id, text, markup=None):
    p = {"chat_id": chat_id, "text": str(text)[:4000]}
    if markup:
        p["reply_markup"] = markup
    return tg("sendMessage", p)


def answer(callback_id, text=""):
    tg("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def keyboard():
    return {"keyboard": [
        [{"text": "📥 Заявки"}, {"text": "📊 Статистика"}],
        [{"text": "🏢 Компания"}, {"text": "⚙️ Настройки"}],
        [{"text": "👥 Пользователи"}, {"text": "💳 Тарифы"}],
        [{"text": "👤 Мой профиль"}, {"text": "❓ Помощь"}]], "resize_keyboard": True}


def ik(rows):
    return {"inline_keyboard": rows}


def parse(text):
    p = text.split(maxsplit=1)
    return p[0].split("@")[0].lower(), p[1].strip() if len(p) > 1 else ""


def integer(v):
    try:
        return int(v)
    except (ValueError, TypeError):
        return None


def datefmt(v):
    return v.strftime("%d.%m.%Y %H:%M") if v else "—"


def set_state(uid, state, data=None):
    run("""INSERT INTO user_states(user_id,state,data,updated_at) VALUES(%s,%s,%s::jsonb,NOW())
    ON CONFLICT(user_id) DO UPDATE SET state=EXCLUDED.state,data=EXCLUDED.data,updated_at=NOW()""",
    (uid,state,json.dumps(data or {},ensure_ascii=False)))


def get_state(uid):
    return one("SELECT state,data FROM user_states WHERE user_id=%s", (uid,))


def clear_state(uid):
    run("DELETE FROM user_states WHERE user_id=%s", (uid,))


# ---------------- USER PROFILES / REGISTRATION ----------------

def get_profile(uid):
    return one("SELECT user_id,first_name FROM user_profiles WHERE user_id=%s", (uid,))


def save_profile(uid, first_name):
    run("""INSERT INTO user_profiles(user_id,first_name,updated_at)
    VALUES(%s,%s,NOW()) ON CONFLICT(user_id) DO UPDATE
    SET first_name=EXCLUDED.first_name,updated_at=NOW()""", (uid, first_name))


def ask_registration(chat_id, uid, editing=False):
    set_state(uid, "registration_name", {"editing": editing})
    if editing:
        send(chat_id, "✏️ Введите новое имя (от 2 до 50 символов). Для отмены — /cancel.")
    else:
        send(chat_id,
             "👋 Добро пожаловать в LEADPULSE!\n\n"
             "Давайте познакомимся. Как вас зовут?\n"
             "Введите имя, которым к вам обращаться.")


def profile_text(uid):
    p = get_profile(uid)
    if not p:
        return "Профиль ещё не создан."
    return f"👤 Ваш профиль LEADPULSE\n\nИмя: {p['first_name']}\n\nИзменить имя: /editprofile"


# ---------------- COMPANIES / SUBSCRIPTIONS ----------------

def company_for(uid):
    c = one("SELECT * FROM companies WHERE owner_id=%s ORDER BY id LIMIT 1", (uid,))
    if c:
        return c, "owner"
    c = one("""SELECT c.* FROM companies c JOIN employees e ON e.company_id=c.id
    WHERE e.user_id=%s ORDER BY c.id LIMIT 1""", (uid,))
    return (c, "employee") if c else (None, None)


def company_code(code):
    return one("SELECT * FROM companies WHERE invite_code=%s", (code,))


def company_url(c):
    return f"https://t.me/LeadPulseSystemBot?start={c['invite_code']}"


def create_company(uid, name, desc="", phone=""):
    code = secrets.token_urlsafe(9)
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO companies(name,description,phone,owner_id,invite_code)
            VALUES(%s,%s,%s,%s,%s) RETURNING *""", (name,desc,phone,uid,code))
            c = cur.fetchone()
            cur.execute("INSERT INTO subscriptions(company_id,plan_code,status) VALUES(%s,'free','active')", (c["id"],))
            return c


def subscription(company_id, cur=None):
    if cur is None:
        with db() as conn:
            with conn.cursor() as c:
                return subscription(company_id,c)
    cur.execute("""SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,p.employee_limit
    FROM subscriptions s JOIN plans p ON p.code=s.plan_code WHERE s.company_id=%s FOR UPDATE OF s""",
    (company_id,))
    s = cur.fetchone()
    if not s:
        cur.execute("INSERT INTO subscriptions(company_id,plan_code,status) VALUES(%s,'free','active') ON CONFLICT DO NOTHING",(company_id,))
        cur.execute("""SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,p.employee_limit
        FROM subscriptions s JOIN plans p ON p.code=s.plan_code WHERE s.company_id=%s FOR UPDATE OF s""",(company_id,))
        s = cur.fetchone()
    if s and s["plan_code"] != "free" and s["ends_at"] and s["ends_at"] <= datetime.now(timezone.utc):
        cur.execute("UPDATE subscriptions SET plan_code='free',status='active',starts_at=NOW(),ends_at=NULL,updated_at=NOW() WHERE company_id=%s",(company_id,))
        cur.execute("""SELECT s.*,p.name AS plan_name,p.price_rub,p.monthly_lead_limit,p.employee_limit
        FROM subscriptions s JOIN plans p ON p.code=s.plan_code WHERE s.company_id=%s""",(company_id,))
        s = cur.fetchone()
    return s


def usage(company_id):
    return one("""SELECT COUNT(*) AS n FROM leads WHERE company_id=%s
    AND created_at>=date_trunc('month',NOW()) AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""",(company_id,))["n"]


def user_count(company_id):
    return one("SELECT COUNT(*)+1 AS n FROM employees WHERE company_id=%s",(company_id,))["n"]


def subscription_text(company_id):
    s = subscription(company_id)
    if not s:
        return "Подписка не найдена."
    limit = "∞" if s["monthly_lead_limit"] is None else s["monthly_lead_limit"]
    until = datefmt(s["ends_at"]) if s["ends_at"] else "без срока (FREE)"
    return (f"💳 Тариф: {s['plan_name']}\n💰 Стоимость: {s['price_rub']} ₽ / 30 дней\n"
            f"📥 Заявки за месяц: {usage(company_id)} / {limit}\n"
            f"👥 Пользователи: {user_count(company_id)} / {s['employee_limit']}\n"
            f"📌 Статус: {s['status']}\n🗓 До: {until}")


def company_text(c, role):
    return (f"🏢 {c['name']}\n🆔 Компания №{c['id']}\n"
            f"👤 Роль: {'Владелец' if role == 'owner' else 'Сотрудник'}\n"
            f"📝 {c.get('description') or 'Описание не указано'}\n"
            f"📞 {c.get('phone') or 'Телефон не указан'}\n\n🔗 Ссылка для заявок:\n{company_url(c)}")


def notify(company_id, message):
    c = one("SELECT owner_id FROM companies WHERE id=%s",(company_id,))
    if c:
        recipients = {c["owner_id"]}
        recipients.update(x["user_id"] for x in all_rows("SELECT user_id FROM employees WHERE company_id=%s",(company_id,)))
        for uid in recipients:
            send(uid,message)


# ---------------- LEADS ----------------

def lead_for(lead_id, company_id):
    return one("SELECT * FROM leads WHERE id=%s AND company_id=%s",(lead_id,company_id))


def create_lead(company_id, name, phone, request_text):
    with db() as conn:
        with conn.cursor() as cur:
            s = subscription(company_id,cur)
            cur.execute("""SELECT COUNT(*) AS n FROM leads WHERE company_id=%s
            AND created_at>=date_trunc('month',NOW()) AND created_at<date_trunc('month',NOW())+INTERVAL '1 month'""",(company_id,))
            used = cur.fetchone()["n"]
            if s["monthly_lead_limit"] is not None and used >= s["monthly_lead_limit"]:
                return None, f"Достигнут лимит заявок тарифа {s['plan_name']} ({used}/{s['monthly_lead_limit']})."
            cur.execute("INSERT INTO leads(company_id,client_name,phone,request) VALUES(%s,%s,%s,%s) RETURNING *",
                        (company_id,name,phone,request_text))
            return cur.fetchone(), None


def lead_wizard(chat_id, uid, state, data, value):
    if state == "lead_name":
        if not 2 <= len(value) <= 100:
            send(chat_id,"Имя должно содержать 2–100 символов."); return True
        data["name"] = value
        set_state(uid,"lead_phone",data); send(chat_id,"📞 Укажите номер телефона."); return True
    if state == "lead_phone":
        if not 5 <= len(value) <= 40:
            send(chat_id,"Проверьте номер телефона."); return True
        data["phone"] = value
        set_state(uid,"lead_request",data); send(chat_id,"📝 Опишите, что вам требуется."); return True
    if state == "lead_request":
        if not 2 <= len(value) <= 2000:
            send(chat_id,"Опишите запрос (2–2000 символов)."); return True
        lead, err = create_lead(data["company_id"],data["name"],data["phone"],value)
        clear_state(uid)
        if err:
            send(chat_id,"⚠️ "+err); return True
        send(chat_id,"✅ Заявка отправлена компании.")
        notify(data["company_id"],f"🔔 Новая заявка №{lead['id']}\n👤 {lead['client_name']}\n📞 {lead['phone']}\n📝 {lead['request']}")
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
             AND (max_uses IS NULL OR uses_count + reserved_uses < max_uses)""",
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

    # Скидки не суммируются.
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
        """SELECT * FROM promo_codes
           WHERE UPPER(code)=UPPER(%s)
             AND is_active=TRUE
             AND (expires_at IS NULL OR expires_at>NOW())
             AND (max_uses IS NULL OR uses_count + reserved_uses < max_uses)""",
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
    return ("💳 Тарифы LEADPULSE\n\n🆓 FREE — 0 ₽: 20 заявок, 1 пользователь\n"
            "🚀 START — 199 ₽ / 120 ⭐: 100 заявок, 3 пользователя\n"
            "⚡ PRO — 499 ₽ / 300 ⭐: 500 заявок, 10 пользователей\n"
            "🏢 BUSINESS — 999 ₽ / 600 ⭐: безлимит заявок, 30 пользователей\n\n"
            "Оплата Telegram Stars. Срок подписки — 30 дней.")


def plans_markup():
    return ik([[{"text":"🚀 START — 120 ⭐","callback_data":"buy_start"}],
               [{"text":"⚡ PRO — 300 ⭐","callback_data":"buy_pro"}],
               [{"text":"🏢 BUSINESS — 600 ⭐","callback_data":"buy_business"}],
               [{"text":"📊 Моя подписка","callback_data":"my_subscription"}]])



def invoice(chat_id, company, code):
    expire_pending_payments()
    p = PLANS.get(code)

    if not p or code == "free":
        send(chat_id, "Неизвестный тариф.")
        return

    s = subscription(company["id"])

    if (
        s and s["plan_code"] == code
        and s["ends_at"]
        and s["ends_at"] > datetime.now(timezone.utc)
    ):
        send(chat_id, "Этот тариф уже активен.")
        return

    state = get_state(company["owner_id"])
    promo_code = None

    if state and state["state"] == "promo_applied":
        data = state["data"] or {}

        if data.get("plan_code") == code:
            promo_code = data.get("code")

    pricing = calculate_price(code, promo_code)

    if not pricing:
        send(chat_id, "Не удалось рассчитать стоимость.")
        return

    promo_row = pricing["promo"]
    promo_id = promo_row["id"] if promo_row else None

    duration_days = (
        int(promo_row["duration_days"] or 30)
        if promo_row else 30
    )
    duration_days = max(1, min(duration_days, 3650))

    payload = f"lp:{company['id']}:{code}:{secrets.token_urlsafe(12)}"

    raw = {
        "owner_id": company["owner_id"],
        "base_amount_stars": pricing["base"],
        "discount_percent": pricing["discount"],
        "promo_code": promo_code,
        "promo_code_id": promo_id,
        "duration_days": duration_days,
        "promo_reserved": bool(promo_id)
    }

    try:
        with db() as conn:
            with conn.cursor() as cur:

                # Резервируем использование промокода.
                if promo_id:
                    cur.execute(
                        """UPDATE promo_codes
                           SET reserved_uses = reserved_uses + 1
                           WHERE id = %s
                             AND plan_code = %s
                             AND is_active = TRUE
                             AND (expires_at IS NULL OR expires_at > NOW())
                             AND (
                                 max_uses IS NULL
                                 OR uses_count + reserved_uses < max_uses
                             )
                           RETURNING id""",
                        (promo_id, code)
                    )

                    if not cur.fetchone():
                        send(
                            chat_id,
                            "❌ Лимит использований промокода уже исчерпан."
                        )
                        return

                # Создаём платёж в той же транзакции.
                cur.execute(
                    """INSERT INTO payments(
                        company_id,plan_code,provider,idempotency_key,
                        amount_rub,amount_stars,currency,status,raw_payload
                    )
                    VALUES(
                        %s,%s,'telegram_stars',%s,%s,%s,
                        'XTR','pending',%s::jsonb
                    )""",
                    (
                        company["id"],
                        code,
                        payload,
                        p["rub"],
                        pricing["amount"],
                        json.dumps(raw, ensure_ascii=False)
                    )
                )

    except Exception:
        log.exception("Payment record creation failed")
        send(chat_id, "Не удалось создать счёт.")
        return

    description = f"Подписка на {duration_days} дней: {p['name']}"

    if pricing["discount"]:
        description += f". Скидка {pricing['discount']}%"

    try:
        result = tg(
            "sendInvoice",
            {
                "chat_id": chat_id,
                "title": f"LEADPULSE — {p['name']}",
                "description": description,
                "payload": payload,
                "provider_token": "",
                "currency": "XTR",
                "prices": [{
                    "label": f"{p['name']} на {duration_days} дней",
                    "amount": pricing["amount"]
                }]
            }
        )
    except Exception:
        log.exception("Telegram invoice request failed")

        # Результат неизвестен: не освобождаем резерв,
        # поскольку Telegram мог успеть создать счёт.
        send(
            chat_id,
            "⚠️ Не удалось подтвердить создание счёта.\n\n"
            "Возможно, Telegram уже получил запрос. "
            "Не создавайте повторный счёт прямо сейчас. "
            "Резерв промокода будет сохранён до завершения "
            "срока ожидания."
        )
        return

    if not result.get("ok"):
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """UPDATE payments
                           SET status='failed'
                           WHERE idempotency_key=%s
                             AND status='pending'""",
                        (payload,)
                    )

                    if cur.rowcount == 1 and promo_id:
                        cur.execute(
                            """UPDATE promo_codes
                               SET reserved_uses = GREATEST(reserved_uses - 1, 0)
                               WHERE id = %s""",
                            (promo_id,)
                        )

        except Exception:
            log.exception("Failed to release promo reservation")

        send(
            chat_id,
            "Telegram не смог выставить счёт. Попробуйте позже."
        )
        return

    if promo_code:
        clear_state(company["owner_id"])

    send(
        chat_id,
        f"💳 Счёт создан!\n\n"
        f"Тариф: {p['name']}\n"
        f"Срок: {duration_days} дней\n"
        f"Обычная стоимость: {pricing['base']} ⭐\n"
        f"Скидка: {pricing['discount']}%\n"
        f"К оплате: {pricing['amount']} ⭐"
    )


def expire_pending_payments():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, raw_payload
                   FROM payments
                   WHERE status = 'pending'
                     AND created_at <= NOW() - INTERVAL '24 hours'
                   FOR UPDATE"""
            )

            expired = cur.fetchall()

            for payment in expired:
                raw = payment.get("raw_payload") or {}

                if isinstance(raw, str):
                    raw = json.loads(raw)

                cur.execute(
                    """UPDATE payments
                       SET status = 'failed'
                       WHERE id = %s AND status = 'pending'""",
                    (payment["id"],)
                )

                if cur.rowcount == 1 and raw.get("promo_reserved"):
                    promo_id = raw.get("promo_code_id")

                    if promo_id:
                        cur.execute(
                            """UPDATE promo_codes
                               SET reserved_uses = GREATEST(reserved_uses - 1, 0)
                               WHERE id = %s""",
                            (promo_id,)
                        )


def precheckout(q):
    try:
        expire_pending_payments()

        p = one(
            """SELECT * FROM payments
               WHERE idempotency_key = %s
                 AND status = 'pending'
                 AND created_at > NOW() - INTERVAL '24 hours'""",
            (q.get("invoice_payload", ""),)
        )

        ok = bool(
            p
            and q.get("currency") == "XTR"
            and q.get("total_amount") == p["amount_stars"]
        )

        payload = {
            "pre_checkout_query_id": q["id"],
            "ok": ok
        }

        if not ok:
            payload["error_message"] = (
                "Счёт недействителен или просрочен. "
                "Создайте новый через /plans."
            )

        tg("answerPreCheckoutQuery", payload)

    except Exception:
        log.exception("Pre-checkout validation failed")
        tg(
            "answerPreCheckoutQuery",
            {
                "pre_checkout_query_id": q["id"],
                "ok": False,
                "error_message": "Ошибка проверки счёта. Попробуйте позже."
            }
        )


def successful_payment(message):
    sp = message.get("successful_payment") or {}
    payload = sp.get("invoice_payload")
    charge = sp.get("telegram_payment_charge_id")

    if not payload or not charge:
        log.error("Successful payment missing identifiers")
        return

    chat_id = message.get("chat", {}).get("id")
    company_id = None
    activated = False
    duration_days = 30

    try:
        with db() as conn:
            with conn.cursor() as cur:
                                cur.execute(
                    "SELECT * FROM payments WHERE idempotency_key=%s FOR UPDATE",
                    (payload,)
                )
                p = cur.fetchone()

                if not p:
                    log.error(
                        "Payment not found. Payload: %s",
                        payload
                    )
                    return

                if p["status"] == "succeeded":
                    log.info(
                        "Duplicate successful payment ignored. Payment ID: %s",
                        p["id"]
                    )
                    return

                if p["status"] != "pending":
                    return

                if (
                    sp.get("currency") != "XTR"
                    or sp.get("total_amount") != p["amount_stars"]
                ):
                    cur.execute(
                        "UPDATE payments SET status='review' WHERE id=%s",
                        (p["id"],)
                    )
                    return

                cur.execute(
                    """SELECT id
                       FROM payments
                       WHERE provider_payment_id = %s
                         AND id != %s
                       LIMIT 1
                       FOR UPDATE""",
                    (charge, p["id"])
                )

                duplicate_charge = cur.fetchone()

                if duplicate_charge:
                    log.critical(
                        "Duplicate Telegram charge ID detected. "
                        "Payment ID: %s, existing payment ID: %s",
                        p["id"],
                        duplicate_charge["id"]
                    )

                    cur.execute(
                        """UPDATE payments
                           SET status = 'review'
                           WHERE id = %s""",
                        (p["id"],)
                    )
                    return
                    
                raw = p.get("raw_payload") or {}

                if isinstance(raw, str):
                    raw = json.loads(raw)

                duration_days = int(raw.get("duration_days") or 30)
                duration_days = max(1, min(duration_days, 3650))

                company_id = p["company_id"]
                code = p["plan_code"]
                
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
                    log.critical(
                        "Duplicate payment event detected. "
                        "Payment ID: %s, charge: %s",
                        p["id"],
                        charge
                    )

                    cur.execute(
                        """UPDATE payments
                           SET status = 'review'
                           WHERE id = %s""",
                        (p["id"],)
                    )
                    return

                cur.execute(
                    """UPDATE payments
                       SET status='succeeded',
                           provider_payment_id=%s,
                           paid_at=NOW()
                       WHERE id=%s AND status='pending'""",
                    (charge, p["id"])
                )

                if cur.rowcount != 1:
                    return

                # Учитываем промокод только после успешной оплаты.
                promo_id = raw.get("promo_code_id")

                if promo_id:
                    cur.execute(
                        """UPDATE promo_codes
                           SET uses_count = uses_count + 1,
                               reserved_uses = reserved_uses - 1
                           WHERE id = %s
                             AND reserved_uses > 0
                             AND (
                                 max_uses IS NULL
                                 OR uses_count < max_uses
                             )
                           RETURNING id""",
                        (promo_id,)
                    )

                    promo_updated = cur.fetchone()

                    if not promo_updated:
                        log.critical(
                            "Promo usage accounting failed. "
                            "Payment ID: %s, promo ID: %s",
                            p["id"],
                            promo_id
                        )

                cur.execute(
                    """INSERT INTO subscriptions(
                           company_id,plan_code,status,
                           starts_at,ends_at,updated_at
                       )
                       VALUES(
                           %s,%s,'active',
                           NOW(),
                           NOW() + (%s * INTERVAL '1 day'),
                           NOW()
                       )
                       ON CONFLICT(company_id) DO UPDATE SET
                           plan_code=EXCLUDED.plan_code,
                           status='active',
                           starts_at=NOW(),
                           ends_at=EXCLUDED.ends_at,
                           updated_at=NOW()""",
                    (company_id, code, duration_days)
                )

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
                       DO NOTHING""",
                    (
                        charge,
                        p["id"],
                        json.dumps(sp, ensure_ascii=False)
                    )
                )

                activated = True

    except Exception:
        log.exception("Payment activation failed")

        if chat_id:
            send(
                chat_id,
                "Платёж получен, но активация не завершилась. "
                "Напишите в поддержку; повторно не оплачивайте."
            )
        return

    if activated and chat_id:
        send(
            chat_id,
            f"🎉 Оплата прошла!\n"
            f"Тариф активирован на {duration_days} дней.\n\n"
            + subscription_text(company_id),
            keyboard()
        )


# ---------------- SPAM GUARD ----------------

def spam_allowed(uid):
    if not uid or str(uid) in ADMIN_IDS:
        return True
    try:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO user_rate_limits(user_id,window_started_at,message_count,blocked_until)
                VALUES(%s,NOW(),1,NULL) ON CONFLICT(user_id) DO UPDATE SET
                window_started_at=CASE WHEN user_rate_limits.blocked_until>NOW() THEN user_rate_limits.window_started_at
                WHEN user_rate_limits.window_started_at<=NOW()-INTERVAL '10 seconds' THEN NOW()
                ELSE user_rate_limits.window_started_at END,
                message_count=CASE WHEN user_rate_limits.blocked_until>NOW() THEN user_rate_limits.message_count
                WHEN user_rate_limits.window_started_at<=NOW()-INTERVAL '10 seconds' THEN 1
                ELSE user_rate_limits.message_count+1 END,
                blocked_until=CASE WHEN user_rate_limits.blocked_until>NOW() THEN user_rate_limits.blocked_until
                WHEN user_rate_limits.window_started_at<=NOW()-INTERVAL '10 seconds' THEN NULL
                WHEN user_rate_limits.message_count+1>12 THEN NOW()+INTERVAL '60 seconds'
                ELSE NULL END RETURNING blocked_until,(blocked_until>NOW()) AS blocked""",(uid,))
                return not bool(cur.fetchone()["blocked"])
    except Exception:
        log.exception("Rate limiter error")
        return True


# ---------------- COMPANY / MESSAGE WIZARDS ----------------

def begin_company(chat_id, uid):
    c, _ = company_for(uid)
    if c:
        send(chat_id,"У вас уже есть компания. Откройте /company.",keyboard()); return
    set_state(uid,"company_name",{})
    send(chat_id,"🏢 Как называется ваша компания?")


def message_wizard(chat_id, uid, state, data, value):
    if state == "registration_name":
        name = " ".join(value.strip().split())
        if value.startswith("/") or not 2 <= len(name) <= 50:
            send(chat_id,"Имя должно содержать от 2 до 50 символов. Попробуйте ещё раз или /cancel.")
            return True
        save_profile(uid,name)
        clear_state(uid)
        send(chat_id,f"🎉 Приятно познакомиться, {name}!\n\nПрофиль создан. Теперь можно пользоваться LEADPULSE.",keyboard())
        return True
    if state.startswith("lead_"):
        return lead_wizard(chat_id,uid,state,data,value)
    if state == "company_name":
        if not 2 <= len(value) <= 80:
            send(chat_id,"Название: от 2 до 80 символов."); return True
        data["name"] = value
        set_state(uid,"company_description",data); send(chat_id,"📝 Описание или /skip."); return True
    if state == "company_description":
        data["description"] = "" if value.lower() == "/skip" else value[:500]
        set_state(uid,"company_phone",data); send(chat_id,"📞 Телефон или /skip."); return True
    if state == "company_phone":
        phone = "" if value.lower() == "/skip" else value[:40]
        c = create_company(uid,data["name"],data.get("description",""),phone)
        clear_state(uid)
        p = get_profile(uid)
        who = p["first_name"] if p else "!"
        send(chat_id,f"✅ {who}, компания создана!\n\n"+company_text(c,"owner")+"\n\n"+subscription_text(c["id"]),keyboard())
        return True
    if state.startswith("edit_"):
        c, role = company_for(uid)
        if not c or role != "owner":
            clear_state(uid); send(chat_id,"Недостаточно прав."); return True
        field = {"edit_name":"name","edit_description":"description","edit_phone":"phone"}.get(state)
        if not field:
            clear_state(uid); return False
        val = "" if value.lower() == "/skip" else value[:500]
        if field == "name" and len(val) < 2:
            send(chat_id,"Название слишком короткое."); return True
        run(f"UPDATE companies SET {field}=%s WHERE id=%s",(val,c["id"]))
        clear_state(uid); send(chat_id,"✅ Данные компании обновлены.",keyboard()); return True
    return False


# ---------------- COMMAND HANDLER ----------------

def help_text():
    return ("📚 LEADPULSE\n\n/create — создать компанию\n/company — карточка компании\n"
    "/settings — настройки владельца\n/leads [new|in_progress|closed] — заявки\n"
    "/lead ID — карточка заявки\n/done ID — закрыть\n/reopen ID — открыть\n"
    "/priority ID high|normal|low — приоритет\n/note ID текст — заметка\n/delete ID — удалить\n"
    "/search текст — поиск\n/stats — статистика\n/employees — сотрудники\n"
    "/add_employee ID — добавить сотрудника\n/remove_employee ID — удалить\n"
    "/profile — мой профиль\n/editprofile — изменить имя\n"
    "/plans — тарифы\n/subscription — подписка\n/buy start|pro|business — оплата\n/cancel — отмена")


def handle_message(m):
    chat = m["chat"]["id"]
    user = m.get("from",{})
    uid = user.get("id")
    value = (m.get("text") or "").strip()
    if m.get("successful_payment"):
        successful_payment(m); return
    if not uid or not value:
        return
    value = {"📥 Заявки":"/leads","📊 Статистика":"/stats","🏢 Компания":"/company",
             "⚙️ Настройки":"/settings","👥 Пользователи":"/employees",
             "💳 Тарифы":"/plans","❓ Помощь":"/help",
             "👤 Мой профиль":"/profile"}.get(value,value)
    if value.startswith("/cancel"):
        clear_state(uid); send(chat,"Шаг отменён.",keyboard()); return
    if value.startswith("/start"):
        args = value.split(maxsplit=1)
        if len(args) == 2:
            c = company_code(args[1])
            if c:
                set_state(uid,"lead_name",{"company_id":c["id"]})
                send(chat,f"👋 Заявка в компанию «{c['name']}».\nКак вас зовут?"); return
        profile = get_profile(uid)
        if not profile:
            ask_registration(chat,uid)
        else:
            send(chat,f"👋 С возвращением, {profile['first_name']}!\n\nДобро пожаловать в LEADPULSE. Чем займёмся сегодня?",keyboard())
        return
    if value.startswith("/profile"):
        p = get_profile(uid)
        if p:
            send(chat,profile_text(uid),keyboard())
        else:
            ask_registration(chat,uid)
        return
    if value.startswith("/editprofile"):
        if not get_profile(uid):
            ask_registration(chat,uid)
        else:
            ask_registration(chat,uid,editing=True)
        return
    st = get_state(uid)
    if st and message_wizard(chat,uid,st["state"],st["data"] or {},value):
        return
    profile = get_profile(uid)
    if not profile:
        ask_registration(chat,uid)
        return
    if value.startswith("/create"):
        begin_company(chat,uid); return
    cmd,arg = parse(value)
    if cmd == "/help":
        send(chat,help_text(),keyboard()); return
    c, role = company_for(uid)
    if cmd == "/company":
        send(chat,company_text(c,role),keyboard()) if c else send(chat,"Сначала /create.",keyboard()); return
    if cmd == "/settings":
        if not c or role != "owner":
            send(chat,"Настройки доступны владельцу компании."); return
        send(chat,"⚙️ Настройки:",ik([[{"text":"Название","callback_data":"edit_name"}],
        [{"text":"Описание","callback_data":"edit_description"}],[{"text":"Телефон","callback_data":"edit_phone"}]])); return
    if cmd in ("/plans","/subscription"):
        if not c: send(chat,"Сначала создайте компанию: /create")
        elif cmd == "/plans": send(chat,plans_text(),plans_markup())
        else: send(chat,subscription_text(c["id"]),plans_markup())
        return
    if cmd == "/promo":
        if not c:
            send(chat, "Сначала создайте компанию: /create")
            return

        if role != "owner":
            send(chat, "Промокоды может активировать только владелец компании.")
            return

        if not arg:
            send(
                chat,
                "🎟 Использование промокода:\n\n"
                "/promo КОД\n\n"
                "Например: /promo WELCOME20"
            )
            return

        apply_promo(chat, uid, arg)
        return
    if cmd == "/buy":
        if not c: send(chat,"Сначала /create."); return
        if role != "owner": send(chat,"Оплачивать тариф может только владелец."); return
        if arg.lower() not in ("start","pro","business"): send(chat,"Формат: /buy start|pro|business"); return
        invoice(chat,c,arg.lower()); return
    if cmd == "/leads":
        if not c: send(chat,"Сначала /create."); return
        flt = arg.lower() or "all"
        if flt not in ("all","new","in_progress","closed"):
            send(chat,"Фильтр: /leads new|in_progress|closed"); return
        if flt == "all":
            rows = all_rows("SELECT * FROM leads WHERE company_id=%s ORDER BY created_at DESC LIMIT 20",(c["id"],))
        else:
            rows = all_rows("SELECT * FROM leads WHERE company_id=%s AND status=%s ORDER BY created_at DESC LIMIT 20",(c["id"],flt))
        if not rows: send(chat,"Заявок пока нет."); return
        lines = [f"📥 Заявки «{c['name']}»:"]
        for x in rows:
            lines.append(f"{'🆕' if x['status']=='new' else '🟡' if x['status']=='in_progress' else '✅'} №{x['id']} · {x['client_name']} · {PRIORITIES.get(x['priority'],'Обычный')}")
        lines.append("\nОткрыть: /lead ID"); send(chat,"\n".join(lines)); return
    if cmd == "/lead":
        lid = integer(arg); x = lead_for(lid,c["id"]) if c and lid else None
        if not x: send(chat,"Заявка не найдена."); return
        msg = (f"📄 Заявка №{x['id']}\n👤 Клиент: {x['client_name']}\n📞 Телефон: {x['phone']}\n"
        f"📝 Запрос: {x['request']}\n📌 Статус: {STATUSES.get(x['status'],x['status'])}\n"
        f"🚦 Приоритет: {PRIORITIES.get(x['priority'],x['priority'])}\n💬 Заметка: {x['note'] or '—'}\n🕒 {datefmt(x['created_at'])}")
        send(chat,msg,ik([[{"text":"В работу","callback_data":f"status_{lid}_in_progress"},
        {"text":"Закрыть","callback_data":f"status_{lid}_closed"}],
        [{"text":"Открыть","callback_data":f"status_{lid}_new"}]])); return
    if cmd in ("/done","/reopen"):
        lid = integer(arg); x = lead_for(lid,c["id"]) if c and lid else None
        if not x: send(chat,"Заявка не найдена."); return
        run("UPDATE leads SET status=%s,updated_at=NOW() WHERE id=%s AND company_id=%s",
            ("closed" if cmd=="/done" else "new",lid,c["id"]))
        send(chat,"✅ Статус обновлён."); return
    if cmd == "/delete":
        lid = integer(arg)
        if not c or role != "owner": send(chat,"Удалять заявки может только владелец."); return
        if not lid or not lead_for(lid,c["id"]): send(chat,"Заявка не найдена."); return
        run("DELETE FROM leads WHERE id=%s AND company_id=%s",(lid,c["id"]))
        send(chat,"🗑 Заявка удалена."); return
    if cmd == "/priority":
        p = arg.split(maxsplit=1)
        if not c or len(p)!=2 or not integer(p[0]) or p[1] not in PRIORITIES:
            send(chat,"Формат: /priority ID high|normal|low"); return
        if not lead_for(int(p[0]),c["id"]): send(chat,"Заявка не найдена."); return
        run("UPDATE leads SET priority=%s,updated_at=NOW() WHERE id=%s AND company_id=%s",(p[1],int(p[0]),c["id"]))
        send(chat,"🚦 Приоритет обновлён."); return
    if cmd == "/note":
        p = arg.split(maxsplit=1)
        if not c or len(p)!=2 or not integer(p[0]) or not lead_for(int(p[0]),c["id"]):
            send(chat,"Формат: /note ID текст"); return
        run("UPDATE leads SET note=%s,updated_at=NOW() WHERE id=%s AND company_id=%s",(p[1][:1000],int(p[0]),c["id"]))
        send(chat,"💬 Заметка сохранена."); return
    if cmd == "/search":
        if not c or not arg: send(chat,"Формат: /search текст"); return
        pat = f"%{arg}%"
        rows = all_rows("""SELECT * FROM leads WHERE company_id=%s AND
        (client_name ILIKE %s OR phone ILIKE %s OR request ILIKE %s)
        ORDER BY created_at DESC LIMIT 20""",(c["id"],pat,pat,pat))
        send(chat,"🔎 Ничего не найдено." if not rows else "🔎 Результаты:\n"+"\n".join(f"№{x['id']} — {x['client_name']} — {x['phone']}" for x in rows)); return
    if cmd == "/stats":
        if not c: send(chat,"Сначала /create."); return
        s = one("""SELECT COUNT(*) total,COUNT(*) FILTER(WHERE status='new') fresh,
        COUNT(*) FILTER(WHERE status='in_progress') progress,COUNT(*) FILTER(WHERE status='closed') closed
        FROM leads WHERE company_id=%s""",(c["id"],))
        send(chat,f"📊 {c['name']}\n\nВсего: {s['total']}\n🆕 Новых: {s['fresh']}\n🟡 В работе: {s['progress']}\n✅ Закрытых: {s['closed']}\n👥 Пользователей: {user_count(c['id'])}"); return
    if cmd in ("/employees","/users"):
        if not c: send(chat,"Сначала /create."); return
        rows = all_rows("SELECT user_id FROM employees WHERE company_id=%s ORDER BY created_at",(c["id"],))
        s = subscription(c["id"])
        lines = [f"👥 Пользователи ({user_count(c['id'])}/{s['employee_limit']})",f"Владелец: {c['owner_id']}"]
        lines += [f"Сотрудник: {x['user_id']}" for x in rows]
        send(chat,"\n".join(lines)); return
    if cmd == "/add_employee":
        uid2 = integer(arg)
        if not c or role != "owner": send(chat,"Добавлять сотрудников может только владелец."); return
        if not uid2 or uid2 == uid: send(chat,"Укажите корректный Telegram ID."); return
        s = subscription(c["id"])
        if one("SELECT id FROM employees WHERE company_id=%s AND user_id=%s",(c["id"],uid2)):
            send(chat,"Пользователь уже добавлен."); return
        if user_count(c["id"]) >= s["employee_limit"]: send(chat,"Лимит пользователей тарифа исчерпан."); return
        run("INSERT INTO employees(company_id,user_id) VALUES(%s,%s) ON CONFLICT DO NOTHING",(c["id"],uid2))
        send(chat,f"✅ Сотрудник {uid2} добавлен.")
        send(uid2,f"Вас добавили в компанию «{c['name']}» LEADPULSE."); return
    if cmd == "/remove_employee":
        uid2 = integer(arg)
        if not c or role != "owner": send(chat,"Удалять сотрудников может только владелец."); return
        if not uid2: send(chat,"Формат: /remove_employee TELEGRAM_ID"); return
        run("DELETE FROM employees WHERE company_id=%s AND user_id=%s",(c["id"],uid2))
        send(chat,"✅ Сотрудник удалён."); send(uid2,f"Ваш доступ к компании «{c['name']}» закрыт."); return
    if cmd == "/admin_stats":
        if str(uid) not in ADMIN_IDS: send(chat,"Нет доступа."); return
        s = one("SELECT (SELECT COUNT(*) FROM companies) companies,(SELECT COUNT(*) FROM leads) leads,(SELECT COUNT(*) FROM payments) payments")
        send(chat,f"🛠 LEADPULSE\nКомпаний: {s['companies']}\nЗаявок: {s['leads']}\nПлатежей: {s['payments']}"); return
    send(chat,"Неизвестная команда. Напишите /help." if value.startswith("/") else "Используйте меню или /help.")


# ---------------- CALLBACKS / WEBHOOK ----------------

def handle_callback(q):
    cid = q["id"]
    data = q.get("data","")
    msg = q.get("message",{})
    chat = msg.get("chat",{}).get("id")
    uid = q.get("from",{}).get("id")
    c, role = company_for(uid) if uid else (None,None)
    if data.startswith("buy_"):
        if not c or role != "owner": answer(cid,"Покупать тариф может только владелец."); return
        code = data[4:]
        if code not in ("start","pro","business"): answer(cid,"Неизвестный тариф."); return
        answer(cid); invoice(chat,c,code); return
    if data == "my_subscription":
        answer(cid)
        if c: send(chat,subscription_text(c["id"]),plans_markup())
        else: send(chat,"Сначала /create.")
        return
    if data.startswith("edit_"):
        if not c or role != "owner": answer(cid,"Нет доступа."); return
        state = data
        set_state(uid,state,{})
        answer(cid)
        prompt = {"edit_name":"Введите новое название.","edit_description":"Введите описание или /skip.","edit_phone":"Введите телефон или /skip."}.get(state,"Введите значение.")
        send(chat,prompt); return
    if data.startswith("status_"):
        if not c: answer(cid,"Компания не найдена."); return
        try:
            _, lid, status = data.split("_",2)
            lid = int(lid)
        except Exception:
            answer(cid,"Некорректная команда."); return
        if status not in STATUSES or not lead_for(lid,c["id"]):
            answer(cid,"Заявка не найдена."); return
        run("UPDATE leads SET status=%s,updated_at=NOW() WHERE id=%s AND company_id=%s",(status,lid,c["id"]))
        answer(cid,"Статус изменён.")
        send(chat,f"✅ Статус заявки №{lid}: {STATUSES[status]}."); return
    answer(cid)


@app.route("/", methods=["GET"])
def home():
    return "LEADPULSE is running", 200


@app.route("/health", methods=["GET"])
def health():
    try:
        one("SELECT 1 AS ok")
        return {"status":"ok","database":"connected"},200
    except Exception:
        log.exception("Health check failed")
        return {"status":"error","database":"unavailable"},500


@app.route("/webhook", methods=["POST"])
def webhook():
    try:
        update = request.get_json(force=True,silent=True) or {}
        if "pre_checkout_query" in update:
            precheckout(update["pre_checkout_query"])
        elif "message" in update:
            m = update["message"]
            uid = m.get("from",{}).get("id")
            value = (m.get("text") or "").strip()
            if m.get("successful_payment"):
                successful_payment(m)
            elif uid and value and spam_allowed(uid):
                st = get_state(uid)
                if st and st["state"].startswith("edit_"):
                    if value.startswith("/cancel"):
                        clear_state(uid); send(m["chat"]["id"],"Изменение отменено.",keyboard())
                    else:
                        message_wizard(m["chat"]["id"],uid,st["state"],st["data"] or {},value)
                else:
                    handle_message(m)
            elif uid and value:
                send(m["chat"]["id"],"⏳ Слишком много сообщений. Подождите минуту.")
        elif "callback_query" in update:
            q = update["callback_query"]
            if spam_allowed(q.get("from",{}).get("id")):
                handle_callback(q)
            else:
                answer(q["id"],"Слишком много действий. Подождите минуту.")
    except Exception:
        log.exception("Webhook processing error")
    return "OK",200


# ---------------- STARTUP ----------------

init_db()
register_control_bot(
    app,
    DATABASE_URL,
    CONTROL_BOT_TOKEN,
    ADMIN_IDS,
    main_bot_token=BOT_TOKEN,
)

if __name__ == "__main__":
    port = int(os.getenv("PORT","10000"))
    app.run(host="0.0.0.0",port=port)
