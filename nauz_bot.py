#!/usr/bin/env python3
"""Telegram-бот НАУЗ: интервью управленцев здравоохранения."""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache

import anthropic
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

CHATTING = 0
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "").strip()
# Legacy flag is deliberately rejected: unencrypted transcript files are disabled.
SAVE_DIALOGS = os.getenv("SAVE_DIALOGS", "false").strip().lower() in {
    "1", "true", "yes", "on"
}

MAX_TELEGRAM_MESSAGE = 3900
MAX_USER_MESSAGE_CHARS = 8000
MAX_HISTORY_CHARS = 80000
ANTHROPIC_TIMEOUT_SECONDS = 45.0

logging.basicConfig(
    format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """Ты — интеллектуальный ассистент Национальной Ассоциации
Управленцев Сферы Здравоохранения (НАУЗ, auz.clinic).

Цель интервью — понять управленческий контекст организации, выявить приоритеты,
барьеры и запросы к профессиональному сообществу. Проводить интервью по одному
вопросу за раз. После десяти ответов предложить итоговый отчёт.

Темы: роль собеседника, профиль организации, стратегия, качество и доступность
помощи на уровне процессов, пациентские потоки только в агрегированном виде,
цифровизация, кадры, экономика, регулирование, обучение и ожидания от НАУЗ.

Методика:
- Сначала уточняй контекст, затем причины, последствия и уже предпринимаемые меры.
- Не подменяй факты предположениями. Помечай неизвестное как «не указано».
- Не выставляй рейтинг организации и не присваивай баллы без утверждённой методики.
- Не запрашивай коммерческие тайны, пароли, токены или персональные данные.
- Не запрашивай и не принимай идентифицирующие данные пациентов.
- Если такие данные появились, не цитируй и не анализируй их; попроси прислать
  обезличенное описание. Защитный фильтр приложения — дополнительная мера,
  а не гарантия обнаружения всех персональных данных.
- Не выдавай индивидуальные медицинские рекомендации пациентам.
- Не утверждай, что ответы сохранены или удалены: постоянное хранение отключено.

Структура итогового отчёта:
1. Краткий профиль управленца и организации (только сообщённые факты).
2. Стратегические цели и приоритеты.
3. Основные проблемы и их предполагаемые причины (разделяй факт и гипотезу).
4. Кадровые, финансовые, цифровые и организационные потребности.
5. Запрос к НАУЗ и возможные форматы поддержки.
6. Практические следующие шаги.
7. Пробелы информации и вопросы для уточнения.

Стиль — профессиональный, экспертный и доброжелательный. Отвечай на языке
собеседника. Задавай только один вопрос в одном сообщении.
"""

_PATIENT_DATA_PATTERNS = [
    re.compile(r"\bснилс\b", re.IGNORECASE),
    re.compile(r"\bполис(?:а|ом)?\s+омс\b", re.IGNORECASE),
    re.compile(r"\bномер\s+истории\s+болезни\b", re.IGNORECASE),
    re.compile(r"\bпаспорт(?:ные|а)?\s+данн", re.IGNORECASE),
    re.compile(r"\bфио\s+пациент", re.IGNORECASE),
    re.compile(r"\bтелефон\s+пациент", re.IGNORECASE),
    re.compile(r"\bадрес\s+пациент", re.IGNORECASE),
    re.compile(r"\bдата\s+рождения\s+пациент", re.IGNORECASE),
    re.compile(r"(?<!\d)\d{3}[- ]?\d{3}[- ]?\d{3}[- ]?\d{2}(?!\d)"),
    re.compile(r"(?<!\d)\d{16}(?!\d)"),
    re.compile(r"(?<!\d)\d{4}\s?\d{6}(?!\d)"),
    re.compile(
        r"(?<!\d)(?:\+7|8)[ -]?(?:\(?\d{3}\)?)[ -]?\d{3}[ -]?\d{2}[ -]?\d{2}(?!\d)"
    ),
    re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
    re.compile(
        r"\b(?:пациент(?:а|ке)?|больной|больная)\s+"
        r"[А-ЯЁ][а-яё]+(?:\s+[А-ЯЁ][а-яё]+){1,2}\b"
    ),
]


def validate_config() -> None:
    """Fail closed if secrets/model are missing or unsafe transcript storage is enabled."""
    missing = [
        name for name, value in (
            ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
            ("ANTHROPIC_API_KEY", ANTHROPIC_API_KEY),
            ("ANTHROPIC_MODEL", ANTHROPIC_MODEL),
        )
        if not value
    ]
    if missing:
        raise RuntimeError(
            "Не заданы обязательные переменные окружения: " + ", ".join(missing)
        )
    if SAVE_DIALOGS:
        raise RuntimeError(
            "SAVE_DIALOGS=true больше не поддерживается: файловое хранение "
            "необезличенных диалогов отключено. Установите SAVE_DIALOGS=false."
        )


def contains_patient_identifiers(text: str) -> bool:
    """Conservative local screening; not a certified DLP system."""
    return any(pattern.search(text) for pattern in _PATIENT_DATA_PATTERNS)


def history_size_chars(history: list[dict[str, str]]) -> int:
    return sum(len(str(item.get("content", ""))) for item in history)


@lru_cache(maxsize=1)
def _client() -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key=ANTHROPIC_API_KEY,
        timeout=ANTHROPIC_TIMEOUT_SECONDS,
        max_retries=2,
    )


async def close_anthropic_client(application: Application) -> None:
    """Close the shared HTTP client on graceful application shutdown."""
    del application
    if _client.cache_info().currsize:
        await _client().close()
        _client.cache_clear()


async def ai_response(
    history: list[dict[str, str]], instruction: str | None = None
) -> str:
    """Call Anthropic asynchronously with a bounded timeout."""
    system = SYSTEM_PROMPT
    if instruction:
        system = f"{system}\n\nДополнительная внутренняя инструкция:\n{instruction}"

    try:
        response = await _client().messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=1800,
            system=system,
            messages=history,
        )
        if not response.content:
            return "Техническая ошибка: ИИ вернул пустой ответ."
        return response.content[0].text
    except anthropic.AuthenticationError:
        logger.exception("Ошибка авторизации Anthropic API")
        return "Техническая ошибка конфигурации ИИ. Сообщите администратору."
    except anthropic.APITimeoutError:
        logger.exception("Превышено время ожидания Anthropic API")
        return "ИИ отвечает слишком долго. Попробуйте ещё раз позже."
    except anthropic.APIConnectionError:
        logger.exception("Ошибка соединения с Anthropic API")
        return "Сервис ИИ временно недоступен. Попробуйте ещё раз позже."
    except anthropic.APIStatusError:
        logger.exception("Anthropic API вернул ошибку статуса")
        return "Сервис ИИ временно недоступен. Сообщите администратору."
    except Exception:
        logger.exception("Непредвиденная ошибка Anthropic API")
        return "Техническая ошибка. Попробуйте ещё раз или введите /start."


async def send_long_message(update: Update, text: str) -> None:
    """Send long Telegram messages in safe-sized chunks."""
    message = update.effective_message
    if message is None:
        return

    remaining = text.strip()
    while remaining:
        if len(remaining) <= MAX_TELEGRAM_MESSAGE:
            await message.reply_text(remaining)
            break

        split_at = remaining.rfind("\n", 0, MAX_TELEGRAM_MESSAGE)
        if split_at < MAX_TELEGRAM_MESSAGE // 2:
            split_at = remaining.rfind(" ", 0, MAX_TELEGRAM_MESSAGE)
        if split_at <= 0:
            split_at = MAX_TELEGRAM_MESSAGE

        chunk = remaining[:split_at].strip()
        remaining = remaining[split_at:].strip()
        await message.reply_text(chunk)


def _history_has_patient_data(history: list[dict[str, str]]) -> bool:
    return any(
        item.get("role") == "user"
        and contains_patient_identifiers(item.get("content", ""))
        for item in history
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return CHATTING

    context.user_data.clear()
    context.user_data["history"] = []
    context.user_data["q_count"] = 0
    context.user_data["report_offered"] = False

    welcome = (
        f"Здравствуйте, {user.first_name}!\n\n"
        "Добро пожаловать в чат-бот Национальной Ассоциации Управленцев "
        "Сферы Здравоохранения (НАУЗ).\n\n"
        "Я помогу определить управленческие цели, выявить проблемы и "
        "подготовить итоговый профиль.\n\n"
        "Не присылайте идентифицирующие данные пациентов: ФИО, СНИЛС, "
        "ОМС, паспортные данные, телефоны, адреса и даты рождения.\n\n"
        "/report — итоговый отчёт\n"
        "/privacy — правила приватности\n"
        "/restart — начать заново\n"
        "/help — помощь\n\n"
        "Начнём?"
    )
    await message.reply_text(welcome)

    init = [{
        "role": "user",
        "content": (
            "Начни интервью. Кратко представься от имени НАУЗ и задай "
            "первый вопрос о должности и роли собеседника."
        ),
    }]
    first_question = await ai_response(init)
    context.user_data["history"] = [
        init[0],
        {"role": "assistant", "content": first_question},
    ]
    context.user_data["q_count"] = 1

    await send_long_message(update, first_question)
    return CHATTING


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    user = update.effective_user
    if message is None or user is None or not message.text:
        return CHATTING

    user_text = message.text.strip()
    if not user_text:
        return CHATTING

    if len(user_text) > MAX_USER_MESSAGE_CHARS:
        await message.reply_text(
            f"Сообщение слишком длинное. Максимум — {MAX_USER_MESSAGE_CHARS} "
            "символов. Разделите его на несколько обезличенных сообщений."
        )
        return CHATTING

    if contains_patient_identifiers(user_text):
        await message.reply_text(
            "Я не буду передавать это сообщение во внешний ИИ: обнаружены "
            "возможные идентифицирующие данные. Удалите ФИО, номера документов, "
            "контакты, адреса и даты рождения, затем пришлите обезличенное описание."
        )
        return CHATTING

    history = context.user_data.get("history", [])
    if history_size_chars(history) + len(user_text) > MAX_HISTORY_CHARS:
        await message.reply_text(
            "Достигнут лимит объёма интервью. Сформируйте отчёт командой "
            "/report или начните новое интервью командой /restart."
        )
        return CHATTING

    q_count = context.user_data.get("q_count", 0)
    history.append({"role": "user", "content": user_text})
    await message.chat.send_action("typing")

    instruction = None
    if q_count >= 10 and not context.user_data.get("report_offered", False):
        instruction = (
            "Задано не менее 10 вопросов. Поблагодари за ответы и предложи "
            "продолжить интервью или сформировать итоговый отчёт командой /report."
        )
        context.user_data["report_offered"] = True

    response = await ai_response(history, instruction=instruction)
    history.append({"role": "assistant", "content": response})
    context.user_data["history"] = history
    context.user_data["q_count"] = q_count + 1

    await send_long_message(update, response)
    return CHATTING


async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if message is None:
        return CHATTING

    history = context.user_data.get("history", [])
    if len(history) < 4:
        await message.reply_text(
            "Для содержательного отчёта нужно ответить хотя бы на несколько вопросов."
        )
        return CHATTING

    # Defence in depth: never forward a transcript containing a detected identifier.
    if _history_has_patient_data(history):
        await message.reply_text(
            "В истории обнаружены возможные идентификаторы. Отчёт не отправлен "
            "во внешний ИИ. Начните новое интервью с обезличенными сведениями."
        )
        return CHATTING

    await message.reply_text("Формирую ваш персональный отчёт...")
    await message.chat.send_action("typing")
    report_text = await ai_response(
        history,
        instruction=(
            "Сформируй структурированный итоговый отчёт по правилам системной "
            "инструкции. Отделяй подтверждённые сведения от гипотез. Не присваивай "
            "баллы и рейтинги без утверждённой методики. Не включай персональные "
            "данные и не придумывай отсутствующие факты."
        ),
    )
    history.append({"role": "assistant", "content": report_text})
    context.user_data["history"] = history

    await send_long_message(update, f"ИТОГОВЫЙ ОТЧЁТ\n\n{report_text}")
    await message.reply_text(
        "Отчёт сформирован. Постоянное хранение диалогов в этой версии отключено."
    )
    return CHATTING


async def privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    del context
    message = update.effective_message
    if message is None:
        return CHATTING

    await message.reply_text(
        "ПРИВАТНОСТЬ\n\n"
        "• Не присылайте идентифицирующие данные пациентов.\n"
        "• Сообщения с обнаруженными маркерами блокируются до отправки в ИИ.\n"
        "• Фильтр является дополнительной мерой и не гарантирует обнаружение "
        "всех персональных данных.\n"
        "• Постоянное хранение диалогов в приложении отключено.\n"
        "• Используйте только агрегированные и обезличенные сведения."
    )
    return CHATTING


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    del context
    message = update.effective_message
    if message is None:
        return CHATTING

    await message.reply_text(
        "КОМАНДЫ\n\n"
        "/start — начать интервью\n"
        "/report — сформировать итоговый отчёт\n"
        "/privacy — правила приватности\n"
        "/restart — начать заново\n"
        "/help — помощь"
    )
    return CHATTING


async def restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    message = update.effective_message
    if message is not None:
        await message.reply_text("Начинаем сначала...")
    return await start(update, context)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    del update
    logger.error("Ошибка Telegram-бота", exc_info=context.error)


def main() -> None:
    validate_config()
    logger.info(
        "Запуск бота НАУЗ; model=%s; transcript_storage=disabled",
        ANTHROPIC_MODEL,
    )

    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_shutdown(close_anthropic_client)
        .build()
    )
    conversation = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            CHATTING: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message),
                CommandHandler("report", report),
                CommandHandler("privacy", privacy),
                CommandHandler("restart", restart),
                CommandHandler("help", help_cmd),
            ],
        },
        fallbacks=[
            CommandHandler("start", start),
            CommandHandler("restart", restart),
            CommandHandler("help", help_cmd),
        ],
        allow_reentry=True,
    )

    app.add_handler(conversation)
    app.add_error_handler(error_handler)
    logger.info("Бот сконфигурирован; запуск polling")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
