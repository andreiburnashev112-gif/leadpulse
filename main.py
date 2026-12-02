"""
LEADPULSE — единая точка запуска.

Основная CRM-логика находится в leadpulse_core.py.
Отдельный бот разработчика подключается из control_bot.py.

Render Start Command: python main.py
Обязательные переменные:
  BOT_TOKEN
  DATABASE_URL
  CONTROL_BOT_TOKEN
  ADMIN_IDS
"""

import os
import logging

from leadpulse_core import app, DATABASE_URL, ADMIN_IDS
from control_bot import register_control_bot

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("leadpulse.bootstrap")


# Подключаем отдельного Telegram-бота разработчика к тому же Flask-приложению
# и общей PostgreSQL базе. Если CONTROL_BOT_TOKEN отсутствует, основной бот
# продолжит запускаться, а CONTROL останется отключён.
register_control_bot(
    app=app,
    database_url=DATABASE_URL,
    bot_token=os.getenv("CONTROL_BOT_TOKEN"),
    admin_ids=ADMIN_IDS,
)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    logger.info("Starting LEADPULSE + LEADPULSE CONTROL on port %s", port)
    app.run(host="0.0.0.0", port=port)
