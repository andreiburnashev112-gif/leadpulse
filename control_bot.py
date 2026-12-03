"""
LEADPULSE CONTROL — developer console for diagnostics and controlled administration.
Uses the existing PostgreSQL database. All administrative changes are audited.
"""

import logging
import os
import secrets
from pathlib import Path

import requests
from flask import request

logger = logging.getLogger("leadpulse.control")


def register_control_bot(app, database_url, bot_token, admin_ids, main_bot_token=None):
    """Register the developer bot webhook and its read-only diagnostics."""
    if not bot_token:
        logger.info("CONTROL_BOT_TOKEN отсутствует: CONTROL-бот отключён")
        return

    import psycopg2
    from psycopg2.extras import RealDictCursor

    control_api = f"https://api.telegram.org/bot{bot_token}"
    main_api = f"https://api.telegram.org/bot{main_bot_token}" if main_bot_token else None
    allowed_admins = {str(value).strip() for value in admin_ids if str(value).strip()}
    webhook_secret = secrets.token_urlsafe(32)

    def db_query(sql, params=(), many=False):
        """Run a strictly read-only database query."""
        conn = psycopg2.connect(
            database_url,
            sslmode="require",
            connect_timeout=10,
            cursor_factory=RealDictCursor,
        )
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor() as cur:
                cur.execute(sql, params)
                result = cur.fetchall() if many else cur.fetchone()
            conn.rollback()
            return result
        finally:
            conn.close()

    def db_write(sql, params=(), returning=False):
        """Execute a parameterized write in its own committed transaction."""
        conn = psycopg2.connect(
            database_url, sslmode="require", connect_timeout=10,
            cursor_factory=RealDictCursor,
        )
        try:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                result = cur.fetchone() if returning else None
            conn.commit()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def tg(api, method, payload=None):
        try:
            response = requests.post(
                f"{api}/{method}", json=payload or {}, timeout=15
            )
            data = response.json()
            if not data.get("ok"):
                logger.warning("CONTROL Telegram API %s returned an error", method)
            return data
        except Exception:
            logger.exception("CONTROL Telegram API request failed: %s", method)
            return {"ok": False, "description": "Telegram API request failed"}

    def send(chat_id, message):
        # Telegram message text limit is 4096 characters; leave a safety margin.
        message = str(message)
        chunks = [message[i:i + 3800] for i in range(0, len(message), 3800)] or [""]
        for chunk in chunks:
            tg(control_api, "sendMessage", {"chat_id": chat_id, "text": chunk})

    def is_admin(user_id):
        return str(user_id or "") in allowed_admins

    def dashboard():
        row = db_query(
            """SELECT
                (SELECT COUNT(*) FROM companies) AS companies,
                (SELECT COUNT(*) FROM employees) AS employees,
                (SELECT COUNT(*) FROM leads) AS leads,
                (SELECT COUNT(*) FROM payments WHERE status='paid') AS paid,
                (SELECT COUNT(*) FROM payments WHERE status='pending') AS pending,
                (SELECT COUNT(*) FROM subscriptions
                 WHERE status='active' AND plan_code <> 'free'
                   AND (ends_at IS NULL OR ends_at > NOW())) AS active_paid"""
        )
        return (
            "🛠 LEADPULSE CONTROL\n\n"
            f"🏢 Компаний: {row['companies']}\n"
            f"👥 Сотрудников: {row['employees']}\n"
            f"📥 Заявок: {row['leads']}\n"
            f"💳 Успешных платежей: {row['paid']}\n"
            f"⏳ Ожидающих платежей: {row['pending']}\n"
            f"⭐ Активных платных подписок: {row['active_paid']}"
        )

    def companies_list():
        rows = db_query(
            """SELECT c.id,c.name,c.owner_id,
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
        expiry = (
            row["ends_at"].strftime("%d.%m.%Y %H:%M UTC")
            if row["ends_at"] else "без срока"
        )
        created = row["created_at"].strftime("%d.%m.%Y %H:%M UTC")
        return (
            f"🏢 Компания #{row['id']}: {row['name']}\n"
            f"👤 Владелец: {row['owner_id']}\n"
            f"💳 Тариф: {str(row['plan_code']).upper()}\n"
            f"📌 Подписка: {row['subscription_status']}\n"
            f"🗓 До: {expiry}\n"
            f"👥 Сотрудников: {row['employees']}\n"
            f"📥 Заявок: {row['leads']}\n"
            f"📅 Создана: {created}"
        )

    def payments_list():
        rows = db_query(
            """SELECT id,company_id,plan_code,amount_rub,amount_stars,status,created_at
               FROM payments ORDER BY id DESC LIMIT 10""",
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

    def find_user(username):
        username = str(username or "").strip().lstrip("@").lower()
        if not username:
            return None
        return db_query(
            """SELECT user_id,username,first_name,last_name,updated_at
               FROM user_accounts WHERE LOWER(username)=%s
               ORDER BY updated_at DESC LIMIT 1""",
            (username,),
        )

    def user_companies(user_id):
        return db_query(
            """SELECT DISTINCT c.id,c.name,c.owner_id,
                      COALESCE(s.plan_code,'free') AS plan_code,
                      COALESCE(s.status,'unknown') AS subscription_status,
                      s.ends_at,
                      CASE WHEN c.owner_id=%s THEN 'owner' ELSE 'employee' END AS role
               FROM companies c
               LEFT JOIN subscriptions s ON s.company_id=c.id
               LEFT JOIN employees e ON e.company_id=c.id
               WHERE c.owner_id=%s OR e.user_id=%s
               ORDER BY c.id""",
            (user_id,user_id,user_id), many=True,
        )

    def user_details(username):
        user = find_user(username)
        if not user:
            return (f"Не нашёл @{str(username).lstrip('@')} в реестре. "
                    "Пользователь должен хотя бы один раз нажать /start в основном боте "
                    "после обновления LEADPULSE.")
        companies = user_companies(user["user_id"])
        lines = [
            f"👤 Пользователь @{user['username'] or username}",
            f"🆔 Telegram ID: {user['user_id']}",
            f"Имя: {(user['first_name'] or '')} {(user['last_name'] or '')}".strip(),
            f"Обновлён: {user['updated_at'].strftime('%d.%m.%Y %H:%M UTC')}",
        ]
        if not companies:
            lines.append("\n🏢 Компаний пока нет.")
        else:
            lines.append("\n🏢 Компании:")
            for c in companies:
                expiry = c['ends_at'].strftime('%d.%m.%Y %H:%M UTC') if c['ends_at'] else 'без срока'
                lines.append(
                    f"#{c['id']} {c['name']} — {str(c['plan_code']).upper()} "
                    f"({c['role']}, до {expiry})"
                )
        return "\n".join(lines)

    def grant_plan(username, plan_code, days, admin_id, company_id=None, revoke=False):
        user = find_user(username)
        if not user:
            return (False, f"Пользователь @{str(username).lstrip('@')} не найден. "
                    "Пусть сначала нажмёт /start в основном боте.")
        plan_code = "free" if revoke else str(plan_code).lower()
        valid_plans = {"free", "start", "pro", "business"}
        if plan_code not in valid_plans:
            return (False, "Тариф должен быть: free, start, pro или business.")
        if not revoke and not (1 <= int(days) <= 3650):
            return (False, "Срок должен быть от 1 до 3650 дней.")
        companies = user_companies(user["user_id"])
        if company_id is not None:
            companies = [c for c in companies if int(c["id"]) == int(company_id)]
        if not companies:
            return (False, "У пользователя нет подходящей компании. Сначала создай компанию в основном боте.")
        if len(companies) > 1:
            options = "\n".join(
                f"#{c['id']} — {c['name']} ({str(c['plan_code']).upper()})" for c in companies
            )
            return (False, "У пользователя несколько компаний. Укажи ID компании последним аргументом:\n" + options)
        company = companies[0]
        old_plan = company["plan_code"]
        conn = psycopg2.connect(
            database_url, sslmode="require", connect_timeout=10,
            cursor_factory=RealDictCursor,
        )
        try:
            with conn.cursor() as cur:
                if revoke:
                    cur.execute(
                        """UPDATE subscriptions SET plan_code='free',status='active',
                           starts_at=NOW(),ends_at=NULL,updated_at=NOW()
                           WHERE company_id=%s RETURNING company_id""",
                        (company["id"],),
                    )
                    new_plan, duration = "free", None
                else:
                    cur.execute(
                        """INSERT INTO subscriptions(company_id,plan_code,status,starts_at,ends_at,updated_at)
                           VALUES(%s,%s,'active',NOW(),NOW()+(%s * INTERVAL '1 day'),NOW())
                           ON CONFLICT(company_id) DO UPDATE SET
                             plan_code=EXCLUDED.plan_code,status='active',starts_at=NOW(),
                             ends_at=EXCLUDED.ends_at,updated_at=NOW()
                           RETURNING company_id""",
                        (company["id"],plan_code,int(days)),
                    )
                    new_plan, duration = plan_code, int(days)
                if not cur.fetchone():
                    raise RuntimeError("Subscription row was not updated")
                cur.execute(
                    """INSERT INTO control_audit(admin_id,action,target_user_id,company_id,
                       old_plan,new_plan,duration_days,details)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                    (int(admin_id), "revoke_plan" if revoke else "grant_plan", int(user["user_id"]),
                     int(company["id"]), str(old_plan), new_plan, duration,
                     '{"source":"CONTROL"}'),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        expiry = "без срока" if revoke else f"{days} дн."
        return (True,
            f"✅ Тариф {'сброшен' if revoke else 'выдан'}\n"
            f"👤 @{user['username']} (ID {user['user_id']})\n"
            f"🏢 {company['name']} · #{company['id']}\n"
            f"💳 {str(old_plan).upper()} → {new_plan.upper()}\n"
            f"🗓 Срок: {expiry}\n"
            "ℹ️ Это ручная выдача через CONTROL, платёж не создавался.")

    def promo_list():
        rows = db_query(
            """SELECT code,plan_code,discount_percent,duration_days,max_uses,
                      uses_count,expires_at,is_active FROM promo_codes ORDER BY id DESC LIMIT 20""",
            many=True,
        )
        if not rows:
            return "🎟 Промокодов пока нет."
        lines = ["🎟 Промокоды:"]
        for r in rows:
            expiry = r["expires_at"].strftime("%d.%m.%Y") if r["expires_at"] else "без срока"
            lines.append(
                f"{r['code']} · {str(r['plan_code']).upper()} · скидка {r['discount_percent']}% · "
                f"{r['duration_days']} дн. · {r['uses_count']}/{r['max_uses'] or '∞'} · "
                f"{'активен' if r['is_active'] else 'выключен'} · до {expiry}"
            )
        return "\n".join(lines)

    def code_check():
        files = [
            Path(__file__).resolve().with_name("main.py"),
            Path(__file__).resolve(),
        ]
        lines = ["🧩 Проверка целостности Python:"]
        overall = True
        for path in files:
            source_lines = []
            try:
                source = path.read_text(encoding="utf-8")
                source_lines = source.splitlines()
                compile(source, str(path), "exec")
                lines.append(f"✅ {path.name}: OK ({len(source_lines)} строк)")
            except SyntaxError as exc:
                overall = False
                code_line = (
                    source_lines[exc.lineno - 1].strip()
                    if exc.lineno and len(source_lines) >= exc.lineno else ""
                )
                lines.append(
                    f"❌ {path.name}: строка {exc.lineno}, позиция {exc.offset}: "
                    f"{exc.msg}\nКод: {code_line}"
                )
            except Exception as exc:
                overall = False
                lines.append(f"❌ {path.name}: {type(exc).__name__}: {exc}")
        lines.insert(0, "✅ Проверка кода пройдена." if overall else "⚠️ Найдены ошибки кода.")
        return "\n".join(lines), overall

    def db_check():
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
            "user_accounts": {"user_id", "username", "first_name", "last_name", "updated_at"},
            "control_audit": {"admin_id", "action", "target_user_id", "company_id", "old_plan", "new_plan"},
        }
        rows = db_query(
            """SELECT table_name,column_name
               FROM information_schema.columns
               WHERE table_schema='public'""",
            many=True,
        )
        actual = {}
        for row in rows:
            actual.setdefault(row["table_name"], set()).add(row["column_name"])
        lines = ["🗄 Проверка PostgreSQL:"]
        ok = True
        for table, columns in required.items():
            missing = columns - actual.get(table, set())
            if missing:
                ok = False
                lines.append(f"❌ {table}: нет колонок {', '.join(sorted(missing))}")
            else:
                lines.append(f"✅ {table}: структура OK")
        if ok:
            lines.insert(0, "✅ База данных и обязательные колонки в порядке.")
        else:
            lines.insert(0, "⚠️ В структуре БД обнаружены расхождения.")
        return "\n".join(lines), ok

    def payment_check():
        row = db_query(
            """SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status='pending') AS pending,
                COUNT(*) FILTER (WHERE status='paid') AS succeeded,
                COUNT(*) FILTER (WHERE status='review') AS review,
                COUNT(*) FILTER (WHERE status NOT IN ('pending','paid','review')) AS other
               FROM payments"""
        )
        events = db_query("SELECT COUNT(*) AS n FROM payment_events")["n"]
        duplicate_charges = db_query(
            """SELECT COUNT(*) AS n FROM (
                 SELECT provider_payment_id FROM payments
                 WHERE provider_payment_id IS NOT NULL
                 GROUP BY provider_payment_id HAVING COUNT(*) > 1
               ) q"""
        )["n"]
        return (
            "💳 Диагностика платежей (без списаний и тестовых оплат)\n\n"
            f"Всего записей: {row['total']}\n"
            f"Ожидают: {row['pending']}\n"
            f"Успешные: {row['succeeded']}\n"
            f"На проверке: {row['review']}\n"
            f"Другие статусы: {row['other']}\n"
            f"Событий оплаты: {events}\n"
            f"Дубликатов provider_payment_id: {duplicate_charges}\n\n"
            "ℹ️ Проверка только читает базу. Реальные платежи не создаются."
        ), duplicate_charges == 0

    def bot_check():
        lines = ["🤖 Проверка Telegram:"]
        overall = True
        for name, api, expected_path in (
            ("Основной бот", main_api, "/webhook"),
            ("CONTROL", control_api, "/control-webhook"),
        ):
            if not api:
                overall = False
                lines.append(f"⚠️ {name}: токен не передан в CONTROL")
                continue
            me = tg(api, "getMe")
            info = tg(api, "getWebhookInfo")
            if not me.get("ok"):
                overall = False
                lines.append(f"❌ {name}: getMe не прошёл")
                continue
            username = me.get("result", {}).get("username", "unknown")
            webhook = info.get("result", {}) if info.get("ok") else {}
            url = webhook.get("url", "")
            last_error = webhook.get("last_error_message")
            path_ok = url.endswith(expected_path)
            if not path_ok or last_error:
                overall = False
            lines.append(
                f"{'✅' if path_ok and not last_error else '⚠️'} {name} @{username}: "
                f"{'webhook OK' if path_ok else 'неверный webhook'}"
            )
            if last_error:
                lines.append(f"   Последняя ошибка Telegram: {last_error[:300]}")
        lines.insert(0, "✅ Telegram-проверка пройдена." if overall else "⚠️ Есть проблемы с Telegram.")
        return "\n".join(lines), overall

    def run_devtest():
        results = []
        checks = []
        try:
            message, ok = code_check()
            results.append(message)
            checks.append(ok)
        except Exception as exc:
            results.append(f"❌ Проверка кода: {type(exc).__name__}: {exc}")
            checks.append(False)
        try:
            message, ok = db_check()
            results.append(message)
            checks.append(ok)
        except Exception as exc:
            results.append(f"❌ Проверка БД: {type(exc).__name__}: {exc}")
            checks.append(False)
        try:
            message, ok = payment_check()
            results.append(message)
            checks.append(ok)
        except Exception as exc:
            results.append(f"❌ Проверка платежей: {type(exc).__name__}: {exc}")
            checks.append(False)
        try:
            message, ok = bot_check()
            results.append(message)
            checks.append(ok)
        except Exception as exc:
            results.append(f"❌ Проверка Telegram: {type(exc).__name__}: {exc}")
            checks.append(False)
        passed = sum(1 for value in checks if value)
        results.append(f"\n📊 ИТОГ: {passed}/{len(checks)} блоков без ошибок.")
        return "\n\n".join(results)

    def help_text():
        return (
            "🛠 LEADPULSE CONTROL\n\n"
            "📊 МОНИТОРИНГ\n"
            "/stats — общая статистика\n"
            "/companies — последние компании\n"
            "/company ID — карточка компании\n"
            "/payments — последние платежи\n"
            "/health — соединение с PostgreSQL\n\n"
            "👤 ПОЛЬЗОВАТЕЛИ И ТАРИФЫ\n"
            "/user @username — найти пользователя\n"
            "/grant @username PLAN DAYS — выдать тариф\n"
            "/grant @username PLAN DAYS COMPANY_ID — выбрать компанию\n"
            "/revoke @username [COMPANY_ID] — сбросить на FREE\n"
            "Тарифы: start, pro, business. Срок: 1–3650 дней.\n\n"
            "🎟 ПРОМОКОДЫ\n"
            "/promos — список промокодов\n"
            "/promo_add CODE PLAN DAYS DISCOUNT MAX_USES — создать\n"
            "/promo_off CODE — отключить\n\n"
            "🧪 ДИАГНОСТИКА\n"
            "/dbcheck — структура базы данных\n"
            "/payments_check — диагностика платежей\n"
            "/botcheck — проверка обоих Telegram-ботов\n"
            "/codecheck — проверка Python-файлов\n"
            "/devtest — полный комплекс проверок\n"
            "/help — список команд\n\n"
            "Ручная выдача тарифа не создаёт платёж. Все изменения тарифов записываются в журнал CONTROL."
        )

    def handle_update(update):
        message = update.get("message") or update.get("edited_message")
        if not message:
            return
        user = message.get("from") or {}
        chat_id = (message.get("chat") or {}).get("id")
        user_id = user.get("id")
        text_value = (message.get("text") or "").strip()
        if not chat_id or not text_value:
            return
        if not is_admin(user_id):
            send(chat_id, "⛔ Доступ запрещён. Этот бот предназначен только для разработчика.")
            logger.warning("Unauthorized CONTROL access attempt: user_id=%s", user_id)
            return

        command = text_value.split()[0].split("@")[0].lower()
        args = text_value.split()[1:]
        try:
            if command in ("/start", "/help"):
                send(chat_id, help_text())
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
            elif command == "/user":
                if len(args) != 1:
                    send(chat_id, "Использование: /user @username")
                else:
                    send(chat_id, user_details(args[0]))
            elif command == "/grant":
                if len(args) not in (3, 4):
                    send(chat_id, "Формат: /grant @username start|pro|business DAYS [COMPANY_ID]")
                elif not args[2].isdigit() or (len(args) == 4 and not args[3].isdigit()):
                    send(chat_id, "Срок и ID компании должны быть числами.")
                else:
                    ok, message = grant_plan(args[0], args[1], int(args[2]), user_id,
                                             int(args[3]) if len(args) == 4 else None)
                    send(chat_id, message)
            elif command == "/revoke":
                if len(args) not in (1, 2) or (len(args) == 2 and not args[1].isdigit()):
                    send(chat_id, "Формат: /revoke @username [COMPANY_ID]")
                else:
                    ok, message = grant_plan(args[0], "free", 0, user_id,
                                             int(args[1]) if len(args) == 2 else None, revoke=True)
                    send(chat_id, message)
            elif command == "/promos":
                send(chat_id, promo_list())
            elif command == "/promo_add":
                if len(args) != 5:
                    send(chat_id, "Формат: /promo_add CODE PLAN DAYS DISCOUNT MAX_USES\nMAX_USES: 0 = без лимита")
                else:
                    code, plan, days, discount, max_uses = args
                    if plan.lower() not in ("start", "pro", "business") or not all(x.isdigit() for x in (days, discount, max_uses)):
                        send(chat_id, "Проверь тариф и числовые параметры.")
                    elif not (1 <= int(days) <= 3650 and 0 <= int(discount) <= 90 and int(max_uses) >= 0):
                        send(chat_id, "Допустимо: дни 1–3650, скидка 0–90%, лимит 0 или больше.")
                    else:
                        db_write(
                            """INSERT INTO promo_codes(code,plan_code,duration_days,discount_percent,max_uses)
                               VALUES(%s,%s,%s,%s,%s)""",
                            (code.upper(),plan.lower(),int(days),int(discount),int(max_uses) or None),
                        )
                        send(chat_id, f"✅ Промокод {code.upper()} создан.")
            elif command == "/promo_off":
                if len(args) != 1:
                    send(chat_id, "Использование: /promo_off CODE")
                else:
                    row = db_write(
                        "UPDATE promo_codes SET is_active=FALSE WHERE code=%s RETURNING code",
                        (args[0].upper(),), returning=True,
                    )
                    send(chat_id, f"✅ Промокод {row['code']} отключён." if row else "Промокод не найден.")
            elif command == "/health":
                db_query("SELECT 1 AS ok")
                send(chat_id, "✅ CONTROL подключён. PostgreSQL доступен.")
            elif command == "/dbcheck":
                send(chat_id, db_check()[0])
            elif command == "/payments_check":
                send(chat_id, payment_check()[0])
            elif command == "/botcheck":
                send(chat_id, bot_check()[0])
            elif command == "/codecheck":
                send(chat_id, code_check()[0])
            elif command == "/devtest":
                send(chat_id, run_devtest())
            else:
                send(chat_id, "Неизвестная команда. Напиши /help.")
        except Exception:
            logger.exception("CONTROL command failed: %s", command)
            send(chat_id, "⚠️ Проверка не выполнена. Подробности записаны в журнал Render.")

    def control_webhook():
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secrets.compare_digest(supplied, webhook_secret):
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

    external_url = (os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not external_url:
        logger.warning("RENDER_EXTERNAL_URL отсутствует: webhook CONTROL не настроен")
        return

    result = tg(
        control_api,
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
