"""Отправка сводки и карточек лучших вакансий в Telegram с защитой от спама."""

from __future__ import annotations

import html
import logging
import re
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)


def _esc(text: str) -> str:
    return html.escape(str(text or ""), quote=False)


def _extract_tg_contacts(description: str, source: str) -> list[str]:
    """Вытаскивает @контакты рекрутеров из текста Telegram-поста (исключая сам канал)."""
    if not str(source).startswith("tg:"):
        return []
    own_channel = str(source).replace("tg:", "").lstrip("@").lower()
    found = re.findall(r"@([A-Za-z][A-Za-z0-9_]{3,31})", str(description or ""))
    contacts: list[str] = []
    for handle in found:
        low = handle.lower()
        if low == own_channel or low.endswith("bot"):
            continue
        tag = f"@{handle}"
        if tag not in contacts:
            contacts.append(tag)
    return contacts[:3]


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

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _send_message(self, text: str) -> bool:
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text[:4090],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if not resp.ok:
                # Никогда не логируем URL с токеном бота — только статус и текст причины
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
                return False
            return True
        except Exception as exc:
            logger.error("Сетевая ошибка отправки в Telegram: %s", type(exc).__name__)
            return False

    def send_digest(
        self,
        total_collected: int,
        new_analyzed: int,
        top_vacancies: list[dict[str, Any]],
        max_cards: int = 5,
    ) -> list[dict[str, Any]]:
        """Отправляет общую сводку и не более max_cards лучших карточек. Возвращает отправленные."""
        if not self.is_configured:
            logger.info("Telegram не настроен (нет TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID) — пропуск отправки.")
            return []

        if not top_vacancies:
            logger.info("Подходящих вакансий выше порога нет — не беспокоим Telegram.")
            return []

        to_send = top_vacancies[:max_cards]
        hidden_count = max(0, len(top_vacancies) - len(to_send))

        summary_text = (
            f"📡 <b>AI-Радар вакансий: свежий дайджест</b>\n\n"
            f"• Собрано с площадок: <b>{total_collected}</b>\n"
            f"• Новых оценено AI: <b>{new_analyzed}</b>\n"
            f"• Прошли порог совпадения: <b>{len(top_vacancies)}</b>\n"
        )
        if hidden_count > 0:
            summary_text += f"• Показываю топ-<b>{len(to_send)}</b> (ещё {hidden_count} сохранены в таблицу/Excel).\n"

        self._send_message(summary_text)
        time.sleep(0.4)

        sent_items: list[dict[str, Any]] = []
        for idx, vac in enumerate(to_send, start=1):
            badge = _score_badge(int(vac.get("score", 0)))
            card = (
                f"<b>{idx}. {_esc(vac['title'])}</b>\n"
                f"🏢 {_esc(vac['company'])} | 🔎 {_esc(vac['source'])}\n"
                f"💰 {_esc(vac['salary'])} | 📍 {_esc(vac['location'])}\n"
                f"🎯 Совпадение: <b>{badge}</b>\n\n"
                f"📝 <b>Суть:</b> {_esc(vac.get('summary', ''))}\n"
                f"✅ <b>Плюсы:</b> {_esc(vac.get('pros', '—'))}\n"
                f"⚠️ <b>Нюансы:</b> {_esc(vac.get('cons', '—'))}\n\n"
            )
            cover = str(vac.get("cover_letter") or "").strip()
            if cover:
                card += f"✉️ <b>Черновик отклика (нажми чтобы скопировать):</b>\n<code>{_esc(cover)}</code>\n\n"

            contacts = _extract_tg_contacts(str(vac.get("description") or ""), str(vac.get("source") or ""))
            if contacts:
                card += f"👤 <b>Написать рекрутеру:</b> {' '.join(_esc(c) for c in contacts)}\n"

            card += f"🔗 <a href=\"{_esc(vac['url'])}\">Открыть вакансию</a>"

            if self._send_message(card):
                sent_items.append(vac)
            time.sleep(0.5)

        logger.info("Telegram: отправлено карточек: %d", len(sent_items))
        return sent_items
