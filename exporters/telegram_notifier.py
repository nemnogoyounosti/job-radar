"""Отправка сводки и карточек лучших вакансий в Telegram с очередью без потерь,
безопасной HTML-обрезкой, retry на 429 и универсальным извлечением контактов."""

from __future__ import annotations

import html
import logging
import re
import time
from typing import Any

import requests

from letter_guard import vacancy_requires_human_answer

logger = logging.getLogger(__name__)

TG_RESERVED_PATHS = {
    "s", "share", "iv", "joinchat", "addstickers", "addlist", "proxy", "socks", "login", "contact",
}


def _esc(text: str, max_len: int | None = None) -> str:
    """Безопасно обрезает сырой текст ДО HTML-экранирования, чтобы никогда не порвать HTML-сущности и теги."""
    raw = str(text or "").strip()
    if max_len is not None and len(raw) > max_len:
        raw = raw[: max_len - 1].rstrip() + "…"
    return html.escape(raw, quote=True)


def _detect_category(title: str, summary: str) -> str:
    """Определяет наглядную рубрику карточки для быстрого чтения с экрана телефона."""
    low = f"{title} {summary}".lower().replace("ё", "е")
    ai_markers = (
        "ai", "ии", "нейросет", "llm", "gpt", "claude", "cursor", "lovable",
        "вайбкод", "vibe", "промт", "промпт", "prompt", "бот", "telegram",
        "автоматизат", "автоматизац", "n8n", "make", "zapier", "агент",
    )
    admin_markers = (
        "администратор", "контент", "интегратор", "интеграц", "crm", "веб-мастер", "вебмастер",
    )
    if any(m in low for m in ai_markers):
        return "🤖 AI / Боты / Автоматизация"
    if any(m in low for m in admin_markers):
        return "🛠 Админ / Контент / Интеграции"
    return "🌐 Сайты / Вёрстка / Frontend"


def extract_contacts(description: str, source: str) -> list[str]:
    """Универсально вытаскивает @контакты, ссылки t.me/username и email рекрутеров с ЛЮБЫХ площадок."""
    text = str(description or "")
    if not text:
        return []

    own_channel = str(source).replace("tg:", "").lstrip("@").lower() if str(source).startswith("tg:") else ""
    contacts: list[str] = []
    seen_low: set[str] = set()

    # 1. Ищем email-адреса ПЕРВЫМИ и временно вырезаем их из текста,
    #    чтобы домен почты (например, hr@company.ru -> @company) не принимался за Telegram-ник!
    emails = re.findall(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,10})\b", text)
    text_without_emails = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,10}\b", " ", text)

    # 2. Прямые @username в тексте (без доменов почты)
    for handle in re.findall(r"(?<![A-Za-z0-9._%+-])@([A-Za-z][A-Za-z0-9_]{3,31})\b", text_without_emails):
        low = handle.lower()
        if low == own_channel or low.endswith("bot") or low in TG_RESERVED_PATHS:
            continue
        if low not in seen_low:
            seen_low.add(low)
            contacts.append(f"@{handle}")

    # 3. Скрытые ссылки вида https://t.me/username (не посты канала вида t.me/channel/1234)
    for handle in re.findall(r"(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})(?![/\dA-Za-z_])", text_without_emails):
        low = handle.lower()
        if low == own_channel or low.endswith("bot") or low in TG_RESERVED_PATHS:
            continue
        if low not in seen_low:
            seen_low.add(low)
            contacts.append(f"@{handle}")

    # 4. Добавляем найденные email-адреса
    for mail in emails:
        low_mail = mail.lower()
        if low_mail.endswith((".png", ".jpg", ".svg", ".webp")) or "noreply" in low_mail or "example." in low_mail:
            continue
        if low_mail not in seen_low:
            seen_low.add(low_mail)
            contacts.append(mail)

    # 5. Внешние формы отклика (Google Forms / Yandex Forms), извлечённые из ссылок поста
    for form_url in re.findall(r"(https?://(?:forms\.gle|docs\.google\.com/forms|forms\.yandex\.[a-z]+)/[^\s|<>\"]+)", text):
        low_f = form_url.lower()
        if low_f not in seen_low:
            seen_low.add(low_f)
            contacts.append(form_url)

    return contacts[:4]


def _score_badge(score: int) -> str:
    if score >= 80:
        return f"🟢 {score}/100"
    if score >= 65:
        return f"🟡 {score}/100"
    return f"⚪ {score}/100"


class TelegramNotifier:
    def __init__(self, bot_token: str, chat_id: str) -> None:
        self.bot_token = bot_token
        self.chat_id = chat_id
        self._bot_username: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _get_bot_username(self) -> str:
        """Получает и кэширует username бота через getMe для deep-link кнопок /start."""
        if self._bot_username is not None:
            return self._bot_username
        if not self.bot_token:
            self._bot_username = ""
            return ""
        try:
            resp = requests.get(f"https://api.telegram.org/bot{self.bot_token}/getMe", timeout=10)
            if resp.ok:
                self._bot_username = str((resp.json().get("result") or {}).get("username") or "").strip()
                return self._bot_username
        except Exception as exc:
            logger.debug("Telegram getMe не удался: %s", type(exc).__name__)
        self._bot_username = ""
        return ""

    def _send_message(self, text: str, reply_markup: dict[str, Any] | None = None) -> int:
        """Отправляет сообщение и возвращает message_id (> 0) при успехе или 0 при ошибке."""
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        for attempt in range(1, 4):
            try:
                resp = requests.post(url, json=payload, timeout=15)
                if resp.ok:
                    try:
                        return int((resp.json().get("result") or {}).get("message_id") or 1)
                    except Exception:
                        return 1

                # Если Telegram просит подождать (HTTP 429 Too Many Requests)
                if resp.status_code == 429 and attempt < 3:
                    try:
                        retry_after = int((resp.json().get("parameters") or {}).get("retry_after", 5))
                    except Exception:
                        retry_after = 5
                    time.sleep(min(max(retry_after, 1), 30))
                    continue

                try:
                    desc = resp.json().get("description", resp.text[:200])
                except Exception:
                    desc = resp.text[:200]
                logger.error(
                    "Ошибка отправки в Telegram (HTTP %s): %s. "
                    "Подсказка: проверь TELEGRAM_CHAT_ID и убедись, что ты нажал /start у этого бота.",
                    resp.status_code,
                    desc,
                )
                return 0
            except Exception as exc:
                if attempt < 3:
                    time.sleep(2 * attempt)
                    continue
                logger.error("Сетевая ошибка отправки в Telegram: %s", type(exc).__name__)
                return 0
        return 0

    def _build_feedback_keyboard(self, vac_id: int, selected: str = "") -> dict[str, Any]:
        """Строит кнопки 👍/👎 через deep-link (/start like_<id>), которые Telegram хранит 24 часа."""
        like_text = "✅ Подходит" if selected == "like" else "👍 Подходит"
        dislike_text = "❌ Не подходит" if selected == "dislike" else "👎 Не подходит"
        username = self._get_bot_username()
        if username:
            return {
                "inline_keyboard": [
                    [
                        {"text": like_text, "url": f"https://t.me/{username}?start=like_{vac_id}"},
                        {"text": dislike_text, "url": f"https://t.me/{username}?start=dislike_{vac_id}"},
                    ]
                ]
            }
        return {
            "inline_keyboard": [
                [
                    {"text": like_text, "callback_data": f"fb:like:{vac_id}"},
                    {"text": dislike_text, "callback_data": f"fb:dislike:{vac_id}"},
                ]
            ]
        }

    def sync_feedback(self, db: Any) -> tuple[int, int]:
        """Забирает накопленные оценки 👍/👎 (/start like_<id> и callback_query) из Telegram и сохраняет в БД."""
        if not self.is_configured:
            return 0, 0

        offset = int(db.get_meta("tg_update_offset", "0") or "0")
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        try:
            resp = requests.get(
                url,
                params={"offset": offset, "timeout": 0, "allowed_updates": '["message","callback_query"]'},
                timeout=15,
            )
            if not resp.ok:
                logger.warning("Telegram getUpdates ошибка (HTTP %s)", resp.status_code)
                return 0, 0
            updates = resp.json().get("result") or []
        except Exception as exc:
            logger.warning("Telegram getUpdates сетевой сбой: %s", type(exc).__name__)
            return 0, 0

        if not updates:
            return 0, 0

        likes_cnt = 0
        dislikes_cnt = 0
        max_update_id = offset - 1

        for upd in updates:
            upd_id = int(upd.get("update_id", 0))
            if upd_id > max_update_id:
                max_update_id = upd_id

            action = ""
            vac_id = 0
            card_msg_id = 0
            user_msg_id = 0

            # 1. Надёжный путь: обычное сообщение /start like_491 или /start dislike_491 (хранится в Telegram 24 часа!)
            msg = upd.get("message")
            if isinstance(msg, dict):
                msg_chat_id = str((msg.get("chat") or {}).get("id", ""))
                if msg_chat_id and msg_chat_id != str(self.chat_id):
                    continue
                text = str(msg.get("text") or "").strip()
                m = re.match(r"^/start(?:@\w+)?\s+(like|dislike)_(\d+)$", text)
                if m:
                    action = m.group(1)
                    vac_id = int(m.group(2))
                    user_msg_id = int(msg.get("message_id") or 0)

            # 2. Резервный путь: callback_query (если нажата старая кнопка во время активного прогона)
            cb = upd.get("callback_query")
            if not action and isinstance(cb, dict):
                cb_msg = cb.get("message") or {}
                cb_chat_id = str((cb_msg.get("chat") or {}).get("id", ""))
                if cb_chat_id and cb_chat_id != str(self.chat_id):
                    continue
                m = re.fullmatch(r"fb:(like|dislike):(\d+)", str(cb.get("data") or ""))
                if m:
                    action = m.group(1)
                    vac_id = int(m.group(2))
                    card_msg_id = int(cb_msg.get("message_id") or 0)
                    cb_id = cb.get("id")
                    if cb_id:
                        toast = "✅ Записано: Подходит" if action == "like" else "❌ Записано: Не подходит"
                        try:
                            requests.post(
                                f"https://api.telegram.org/bot{self.bot_token}/answerCallbackQuery",
                                json={"callback_query_id": cb_id, "text": toast},
                                timeout=8,
                            )
                        except Exception:
                            pass

            if not action or not vac_id:
                continue

            updated = db.set_feedback(vac_id, action)
            if updated:
                if action == "like":
                    likes_cnt += 1
                else:
                    dislikes_cnt += 1
                if not card_msg_id:
                    card_msg_id = int(updated.get("telegram_message_id") or 0)
                if user_msg_id > 0:
                    try:
                        requests.post(
                            f"https://api.telegram.org/bot{self.bot_token}/deleteMessage",
                            json={
                                "chat_id": self.chat_id,
                                "message_id": user_msg_id,
                            },
                            timeout=8,
                        )
                    except Exception:
                        pass

            # Перекрашиваем кнопку на исходной карточке вакансии в ✅ Подходит / ❌ Не подходит
            if card_msg_id:
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{self.bot_token}/editMessageReplyMarkup",
                        json={
                            "chat_id": self.chat_id,
                            "message_id": card_msg_id,
                            "reply_markup": self._build_feedback_keyboard(vac_id, selected=action),
                        },
                        timeout=8,
                    )
                except Exception:
                    pass

        if max_update_id >= offset:
            db.set_meta("tg_update_offset", str(max_update_id + 1))

        if likes_cnt or dislikes_cnt:
            logger.info("Telegram feedback синхронизирован: 👍=%d, 👎=%d", likes_cnt, dislikes_cnt)
        return likes_cnt, dislikes_cnt

    def send_digest(
        self,
        total_collected: int,
        new_analyzed: int,
        top_vacancies: list[dict[str, Any]],
        max_cards: int = 10,
    ) -> list[dict[str, Any]]:
        """Отправляет сводку и до max_cards лучших карточек. Остаток очереди дошлётся через 20 минут."""
        if not self.is_configured:
            logger.info("Telegram не настроен (нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID) — пропуск отправки.")
            return []

        if not top_vacancies:
            logger.info("Подходящих вакансий для отправки сейчас нет — не спамим в Telegram.")
            return []

        to_send = top_vacancies[:max_cards]
        queued_for_next = max(0, len(top_vacancies) - len(to_send))

        summary_text = (
            f"📡 <b>AI-Радар вакансий: свежий улов</b>\n\n"
            f"• Проверено с площадок: <b>{total_collected}</b>\n"
            f"• Новых оценено AI: <b>{new_analyzed}</b>\n"
            f"• Отправляю сейчас: <b>{len(to_send)}</b>"
        )
        if queued_for_next > 0:
            summary_text += f"\n• В очереди на следующий выпуск: <b>{queued_for_next}</b> (ничего не пропадёт)"

        self._send_message(summary_text)
        time.sleep(0.4)

        sent_items: list[dict[str, Any]] = []
        for idx, vac in enumerate(to_send, start=1):
            badge = _score_badge(int(vac.get("score", 0)))
            cat = _detect_category(str(vac.get("title", "")), str(vac.get("summary", "")))
            # Безопасно ограничиваем длину каждого поля ДО вставки в HTML-теги (суммарно всегда < 3000 знаков)
            card = (
                f"{cat}\n"
                f"<b>{idx}. {_esc(vac.get('title', ''), 160)}</b>\n"
                f"🏢 {_esc(vac.get('company', ''), 100)} | 🔎 {_esc(vac.get('source', ''), 50)}\n"
                f"💰 {_esc(vac.get('salary', ''), 80)} | 📍 {_esc(vac.get('location', ''), 100)}\n"
                f"🎯 Совпадение: <b>{badge}</b>\n\n"
                f"📝 <b>Суть:</b> {_esc(vac.get('summary', ''), 380)}\n"
                f"✅ <b>Плюсы:</b> {_esc(vac.get('pros', '—'), 240)}\n"
                f"⚠️ <b>Нюансы:</b> {_esc(vac.get('cons', '—'), 240)}\n\n"
            )
            human_hint = vacancy_requires_human_answer(str(vac.get("description") or ""))
            if human_hint:
                card += f"🚨 <b>Внимание:</b> в вакансии просят ответ от руки / кодовое слово (<i>{_esc(human_hint, 100)}</i>)\n\n"

            cover = str(vac.get("cover_letter") or "").strip()
            if cover:
                card += f"✉️ <b>Черновик отклика (нажми чтобы скопировать):</b>\n<code>{_esc(cover, 1100)}</code>\n\n"

            contacts = extract_contacts(str(vac.get("description") or ""), str(vac.get("source") or ""))
            if contacts:
                card += f"👤 <b>Контакты / форма:</b> {' | '.join(_esc(c, 120) for c in contacts)}\n"

            card += f"🔗 <a href=\"{_esc(vac.get('url', ''), 400)}\">Открыть вакансию</a>"

            vac_id = vac.get("id")
            markup = self._build_feedback_keyboard(int(vac_id)) if vac_id else None

            msg_id = self._send_message(card, reply_markup=markup)
            if msg_id:
                sent_items.append({**vac, "telegram_message_id": msg_id})
            time.sleep(0.45)

        logger.info("Telegram: отправлено карточек: %d (в очереди на досыл: %d)", len(sent_items), queued_for_next)
        return sent_items
