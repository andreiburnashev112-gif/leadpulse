"""Gemini REST client for LEADPULSE.

Only the lead request text is sent by main.py. Do not pass names, phone numbers,
or other customer identifiers to this module.
"""
import os
import requests


class GeminiError(RuntimeError):
    """Safe, user-displayable Gemini API error."""


DEFAULT_MODEL = "gemini-3.8-flash"


def is_configured():
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def _model():
    return os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL


def _generate(prompt, max_output_tokens=700):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise GeminiError("Не задан GEMINI_API_KEY в настройках Render.")

    model = _model()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        response = requests.post(
            url,
            headers={"x-goog-api-key": key, "Content-Type": "application/json"},
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.3,
                    "maxOutputTokens": max_output_tokens,
                },
            },
            timeout=45,
        )
    except requests.RequestException:
        raise GeminiError("Не удалось связаться с Gemini. Проверьте соединение и повторите позже.")

    if response.status_code != 200:
        # Do not expose request headers or API key. Keep provider body bounded.
        try:
            detail = response.json().get("error", {}).get("message", "")
        except ValueError:
            detail = ""
        if response.status_code in (401, 403):
            raise GeminiError("Google отклонил API-ключ или доступ к модели. Проверьте ключ и проект в AI Studio.")
        if response.status_code == 429:
            raise GeminiError("Исчерпан лимит запросов Gemini. Попробуйте позже.")
        if response.status_code == 404:
            raise GeminiError(f"Модель Gemini «{model}» не найдена. Проверьте GEMINI_MODEL.")
        raise GeminiError(f"Gemini вернул ошибку HTTP {response.status_code}. {detail[:300]}")

    try:
        data = response.json()
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        answer = "\n".join(p.get("text", "") for p in parts if p.get("text"))
    except (ValueError, IndexError, AttributeError, TypeError):
        answer = ""

    if not answer.strip():
        raise GeminiError("Gemini вернул пустой ответ. Попробуйте ещё раз.")
    return answer.strip()


def test_connection():
    return _generate(
        "Ответь ровно одной короткой фразой на русском: «LEADPULSE AI OK». "
        "Это техническая проверка, не запрашивай персональные данные.",
        max_output_tokens=80,
    )


def analyze_lead_request(request_text):
    request_text = str(request_text or "").strip()
    if not request_text:
        raise GeminiError("В заявке нет текста для анализа.")
    if len(request_text) > 5000:
        request_text = request_text[:5000]

    prompt = (
        "Ты — AI-помощник CRM LEADPULSE. Проанализируй текст входящей заявки "
        "и дай практичную рекомендацию менеджеру. Не выдумывай факты и не обещай продажу. "
        "Ответь на русском, структурированно: "
        "1) краткая суть; 2) потребность клиента; 3) насколько срочно (низкая/средняя/высокая) "
        "и почему; 4) какие уточняющие вопросы задать (до 3); "
        "5) предложенный следующий шаг; 6) пример короткого ответа клиенту.\n\n"
        "Текст заявки:\n"
        f"{request_text}"
    )
    return _generate(prompt, max_output_tokens=700)
