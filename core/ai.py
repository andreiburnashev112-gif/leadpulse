
import os
import requests


class GeminiError(Exception):
    """Ошибка при обращении к Gemini API."""


API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def is_configured():
    """Проверяет, добавлен ли API-ключ Gemini."""
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def _generate_content(prompt):
    """Отправляет запрос в Gemini и возвращает текст ответа."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise GeminiError(
            "Не задан GEMINI_API_KEY. Добавьте ключ в переменные окружения Render."
        )

    model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash").strip()
    if not model:
        model = "gemini-3.8-flash"

    url = API_URL.format(model=model)

    try:
        response = requests.post(
            url,
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            json={
                "contents": [
                    {
                        "parts": [
                            {"text": prompt}
                        ]
                    }
                ],
                "generationConfig": {
                    "temperature": 0.4,
                    "maxOutputTokens": 1200,
                },
            },
            timeout=45,
        )
    except requests.Timeout:
        raise GeminiError("Gemini не ответил вовремя. Попробуйте ещё раз.")
    except requests.RequestException:
        raise GeminiError("Не удалось подключиться к Gemini API.")

    if not response.ok:
        try:
            error_data = response.json()
            message = error_data.get("error", {}).get("message", "")
        except (ValueError, AttributeError):
            message = ""

        if response.status_code == 400:
            raise GeminiError("Gemini отклонил запрос. Проверьте настройки модели.")
        if response.status_code in (401, 403):
            raise GeminiError("Ключ Gemini недействителен или не имеет доступа к API.")
        if response.status_code == 404:
            raise GeminiError(
                "Модель Gemini не найдена. Проверьте переменную GEMINI_MODEL."
            )
        if response.status_code == 429:
            raise GeminiError(
                "Превышен лимит запросов Gemini. Попробуйте позже."
            )

        detail = f" Детали: {message[:300]}" if message else ""
        raise GeminiError(
            f"Ошибка Gemini API: HTTP {response.status_code}.{detail}"
        )

    try:
        data = response.json()
        candidates = data.get("candidates", [])
        parts = candidates[0]["content"]["parts"]
        result = "\n".join(
            part.get("text", "")
            for part in parts
            if part.get("text")
        ).strip()
    except (ValueError, KeyError, IndexError, TypeError):
        raise GeminiError("Gemini вернул ответ в неизвестном формате.")

    if not result:
        raise GeminiError("Gemini вернул пустой ответ. Попробуйте изменить запрос.")

    return result


def test_connection():
    """Проверяет подключение к Gemini на тестовом запросе."""
    return _generate_content(
        "Ответь одним коротким предложением на русском языке: "
        "соединение с LEADPULSE успешно."
    )


def analyze_lead_request(request_text, *, consent=False):
    """Анализирует заявку только при явно подтверждённом согласии."""
    if consent is not True:
        raise GeminiError(
            "AI-анализ запрещён: для этой заявки нет подтверждённого согласия клиента."
        )

    request_text = str(request_text or "").strip()

    if not request_text:
        raise GeminiError("Текст заявки пустой.")

    request_text = request_text[:5000]

    prompt = f"""
Ты — AI-помощник CRM-системы LEADPULSE.
Твоя задача — помочь менеджеру качественно обработать заявку клиента.

Проанализируй текст заявки и дай ответ на русском языке.

Структура ответа:
1. Краткое содержание заявки.
2. Потребность клиента.
3. Насколько клиент заинтересован: низкий, средний или высокий интерес.
4. Какие вопросы стоит задать клиенту.
5. Рекомендуемый следующий шаг менеджера.
6. Пример короткого сообщения клиенту.

Не придумывай факты, которых нет в заявке.
Если информации недостаточно, прямо укажи это.
Не обещай гарантированную продажу.

ТЕКСТ ЗАЯВКИ:
{request_text}
"""

    return _generate_content(prompt)
