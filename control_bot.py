"""
LEADPULSE CONTROL — отдельный read-only бот разработчика.
Подключается к существующему Flask-приложению и общей PostgreSQL базе.
"""

import logging
import secrets
import requests
from flask import request

logger = logging.getLogger("leadpulse.control")


def register_control_bot(app, database_url, bot_token, admin_ids):
    """Регистрирует /control-webhook и настраивает webhook второго Telegram-бота."""
    if not bot_token:
        logger.info("CONTROL_BOT_TOKEN отсутствует: CONTROL-бот отключён")
        return

    import psycopg2
    from psycopg2.extras import RealDictCursor

    api = f"https://api.telegram.org/bot{bot_token}"
    allowed_admins = {str(value) for value in admin_ids}
    webhook_secret = secrets.token_urlsafe(32)

    def db_query(sql, params=(), many=False):
        conn = psycopg2.connect(
            database_url,
            sslmode="require",
            cursor_factory=RealDictCursor,
            connect_timeout=10,
        )
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                result = cur.fetchall() if many else cur.fetchone()
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def tg(method, payload=None):
        try:
            response = requests.post(
                f"{api}/{method}", json=payload or {}, timeout=15
            )
            data = response.json()
            if not data.get("ok"):
                logger.warning("CONTROL Telegram API %s: %s", method, data)
            return data
        except Exception:
            logger.exception("CONTROL Telegram API error: %s", method)
            return {"ok": False}

    def send(chat_id, text):
        return tg("sendMessage", {"chat_id": chat_id, "text": text})

    def is_admin(user_id):
        return str(user_id or "") in allowed_admins

    def dashboard():
        companies = db_query("SELECT COUNT(*) AS n FROM companies")["n"]
        leads = db_query("SELECT COUNT(*) AS n FROM leads")["n"]
        users = db_query(
            """SELECT
                (SELECT COUNT(*) FROM companies) +
                (SELECT COUNT(*) FROM employees) AS n"""
        )["n"]
        paid = db_query(
            """SELECT COUNT(*) AS n FROM payments
               WHERE status='succeeded'"""
        )["n"]
        pending = db_query(
            """SELECT COUNT(*) AS n FROM payments
               WHERE status='pending'"""
        )["n"]
        active_paid = db_query(
            """SELECT COUNT(*) AS n FROM subscriptions
               WHERE status='active' AND plan_code <> 'free'
                 AND (ends_at IS NULL OR ends_at > NOW())"""
        )["n"]
        return (
            "🛠 LEADPULSE CONTROL\n\n"
            f"🏢 Компаний: {companies}\n"
            f"👥 Владельцев и сотрудников: {users}\n"
            f"📥 Всего заявок: {leads}\n"
            f"💳 Успешных платежей: {paid}\n"
            f"⏳ Ожидающих платежей: {pending}\n"
            f"⭐ Активных платных подписок: {active_paid}"
        )

    def companies_list():
        rows = db_query(
            """SELECT c.id,c.name,c.owner_id,c.created_at,
                      COALESCE(s.plan_code,'free') AS plan_code
               FROM companies c
               LEFT JOIN subscriptions s ON s.company_id=c.id
               ORDER BY c.id DESC LIMIT 15""",
            many=True,
        )
        if not rows:
            return "🏢 Компаний пока нет."
        lines = ["🏢 Последние компании:"]
        for row in rows:
            lines.append(
                f"#{row['id']} — {row['name']} | "
                f"{str(row['plan_code']).upper()} | owner {row['owner_id']}"
            )
        lines.append("\nПодробности: /company ID")
        return "\n".join(lines)

    def company_details(company_id):
        row = db_query(
            """SELECT c.id,c.name,c.description,c.phone,c.owner_id,c.created_at,
                      COALESCE(s.plan_code,'free') AS plan_code,
                      COALESCE(s.status,'unknown') AS subscription_status,
                      s.ends_at,
                      (SELECT COUNT(*) FROM employees e WHERE e.company_id=c.id) AS employees,
                      (SELECT COUNT(*) FROM leads l WHERE l.company_id=c.id) AS leads
               FROM companies c
               LEFT JOIN subscriptions s ON s.company_id=c.id
               WHERE c.id=%s""",
            (company_id,),
        )
        if not row:
            return f"Компания #{company_id} не найдена."
        expiry = row["ends_at"].strftime("%d.%m.%Y %H:%M UTC") if row["ends_at"] else "без срока"
        return (
            f"🏢 Компания #{row['id']}: {row['name']}\n"
            f"👤 Владелец: {row['owner_id']}\n"
            f"💳 Тариф: {str(row['plan_code']).upper()}\n"
            f"📌 Статус подписки: {row['subscription_status']}\n"
            f"🗓 До: {expiry}\n"
            f"👥 Сотрудников: {row['employees']}\n"
            f"📥 Заявок: {row['leads']}\n"
            f"📅 Создана: {row['created_at'].strftime('%d.%m.%Y %H:%M UTC')}"
        )

    def payments_list():
        rows = db_query(
            """SELECT p.id,p.company_id,p.plan_code,p.amount_rub,p.amount_stars,
                      p.status,p.created_at
               FROM payments p ORDER BY p.id DESC LIMIT 10""",
            many=True,
        )
        if not rows:
            return "💳 Платежей пока нет."
        lines = ["💳 Последние платежи:"]
        for row in rows:
            lines.append(
                f"#{row['id']} | company {row['company_id']} | "
                f"{str(row['plan_code']).upper()} | {row['amount_rub']} ₽ / "
                f"{row['amount_stars'] or 0} ⭐ | {row['status']}"
            )
        return "\n".join(lines)

    def handle_update(update):
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        user = message.get("from") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = user.get("id")
        text = (message.get("text") or "").strip()
        if not chat_id or not text:
            return

        if not is_admin(user_id):
            send(chat_id, "⛔ Доступ запрещён. Этот бот предназначен только для разработчика.")
            logger.warning("Unauthorized CONTROL bot access attempt: user_id=%s", user_id)
            return

        command = text.split()[0].split("@")[0].lower()
        args = text.split()[1:]

        try:
            if command in ("/start", "/help"):
                send(
                    chat_id,
                    "🛠 LEADPULSE CONTROL\n\n"
                    "Доступ разработчика подтверждён.\n\n"
                    "/stats — общая статистика\n"
                    "/companies — последние компании\n"
                    "/company ID — карточка компании\n"
                    "/payments — последние платежи\n"
                    "/health — проверка базы данных\n"
                    "/help — список команд\n\n"
                    "Режим: просмотр данных. Изменение тарифов и удаление пока отключены.",
                )
            elif command == "/stats":
                send(chat_id, dashboard())
            elif command == "/companies":
                send(chat_id, companies_list())
            elif command == "/company":
                if not args or not args[0].isdigit():
                    send(chat_id, "Использование: /company ID")
                else:
                    send(chat_id, company_details(int(args[0])))
            elif command == "/payments":
                send(chat_id, payments_list())
            elif command == "/health":
                db_query("SELECT 1 AS ok")
                send(chat_id, "✅ CONTROL подключён. PostgreSQL доступен.")
            else:
                send(chat_id, "Неизвестная команда. Напиши /help.")
        except Exception:
            logger.exception("CONTROL command failed: %s", command)
            send(chat_id, "⚠️ Не удалось выполнить команду. Ошибка записана в журнал Render.")

    def control_webhook():
        supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secrets.compare_digest(supplied_secret, webhook_secret):
            return "Forbidden", 403
        try:
            handle_update(request.get_json(silent=True) or {})
        except Exception:
            logger.exception("CONTROL webhook processing failed")
        return "OK", 200

    app.add_url_rule(
        "/control-webhook",
        endpoint="leadpulse_control_webhook",
        view_func=control_webhook,
        methods=["POST"],
    )

    external_url = ( __import__("os").getenv("RENDER_EXTERNAL_URL") or "" ).rstrip("/")
    if not external_url:
        logger.warning("RENDER_EXTERNAL_URL отсутствует: webhook CONTROL не настроен")
        return

    result = tg(
        "setWebhook",
        {
            "url": external_url + "/control-webhook",
            "secret_token": webhook_secret,
            "allowed_updates": ["message"],
            "drop_pending_updates": False,
        },
    )
    if result.get("ok"):
        logger.info("LEADPULSE CONTROL webhook configured")
    else:
        logger.error("Could not configure LEADPULSE CONTROL webhook")
