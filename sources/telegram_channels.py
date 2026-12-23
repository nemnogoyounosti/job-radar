"""Сборщик вакансий из открытых Telegram-каналов (через публичную веб-версию t.me/s/).

Опрашивает все каналы параллельно (ThreadPoolExecutor), сохраняет скрытые ссылки
из <a href="..."> внутри постов (формы отклика, ссылки на рекрутеров), а также
отсекает рекламный спам и чужие резюме соискателей до отправки в AI.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup, Tag

from sources.base import Vacancy, compile_keyword_patterns, matches_keywords, normalize_text

logger = logging.getLogger(__name__)

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# Маркеры того, что пост — именно вакансия или заказ, а не статья или реклама криптокарты
JOB_MARKERS = (
    "ваканс",
    "#вакансия",
    "#job",
    "#работа",
    "ищем",
    "требуется",
    "требуются",
    "нужен ",
    "нужна ",
    "в поиске ",
    "вилка",
    "зарплат",
    "отклик",
    "оклад",
    "удален",
    "формат работы",
    "занятость",
    "обязанности",
    "требования",
    "условия:",
)

# Анти-маркеры чужих резюме соискателей (чтобы не тратить лимит AI на анкеты кандидатов)
CANDIDATE_RESUME_MARKERS = (
    "#резюме",
    "#ищуработу",
    "#ищу_работу",
    "#cv",
    "ищу работу",
    "ищу проект",
    "меня зовут ",
    "мое портфолио",
    "мое резюме",
    "открыт к предложениям",
    "открыта к предложениям",
    "рассмотрю предложения",
    "готов к работе",
)


# Маркеры дайджестов/подборок и рекламных постов (отсекаются до AI)
DIGEST_MARKERS = (
    "подборка",
    "вакансии за ",
    "свежие вакансии",
    "обзор за ",
    "резюме за ",
    "сегодня мы нашли",
    "дайджест",
    "топ вакансий",
    "список вакансий",
    "напоминалка:",
    "гарантируем два офера",
    "закрытый канал для своих",
)

GENERIC_TITLE_HEADERS = {
    "вакансия",
    "новая вакансия",
    "свежая вакансия",
    "[свежая вакансия]",
    "вакансия дня",
    "горячая вакансия",
    "срочная вакансия",
}


def _extract_title(text: str) -> str:
    """Берёт первую содержательную строку поста с названием роли, пропуская шаблонные шапки и хэштеги."""
    fallback = ""
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", line).strip(" •-—#*🔥⚡🚀💼📌🟢")
        if len(clean) < 6:
            continue
        if not fallback:
            fallback = clean[:120]

        low = normalize_text(clean).strip(" []:()!.,")
        if low in GENERIC_TITLE_HEADERS or f"[{low}]" in GENERIC_TITLE_HEADERS:
            continue
        # Пропускаем строки, состоящие только из хэштегов (например, "#вакансия #job #работа")
        if re.fullmatch(r"(?:#[a-zа-яё0-9_]+\s*)+", normalize_text(line).strip()):
            continue
        return clean[:120]
    return fallback or text[:100].strip() or "Вакансия из Telegram"


def _extract_text_with_links(text_el: Tag) -> str:
    """Извлекает текст поста и сохраняет встроенные гиперссылки (<a href=...>), скрытые под текстом."""
    raw_text = text_el.get_text(separator="\n", strip=True)
    extra_links: list[str] = []
    seen_links: set[str] = set()

    for a_tag in text_el.find_all("a", href=True):
        href = str(a_tag.get("href") or "").strip()
        if not href or href.startswith(("?", "#")):
            continue
        if "t.me/s/" in href or href in raw_text or href in seen_links:
            continue
        seen_links.add(href)
        extra_links.append(href)

    if extra_links:
        raw_text += "\nСсылки из поста: " + " | ".join(extra_links[:6])
    return raw_text


def _fetch_single_channel(
    channel: str,
    compiled_keywords: tuple[list[re.Pattern[str]], list[str]],
    max_per_channel: int = 6,
) -> list[Vacancy]:
    url = f"https://t.me/s/{channel}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.raise_for_status()
    except Exception as exc:
        logger.debug("Telegram @%s: ошибка загрузки: %s", channel, exc)
        return []

    soup = BeautifulSoup(resp.text, "html.parser")
    wraps = soup.select(".tgme_widget_message_wrap")
    found: list[Vacancy] = []

    for wrap in reversed(wraps):
        if len(found) >= max_per_channel:
            break
        msg_el = wrap.select_one(".tgme_widget_message")
        text_el = wrap.select_one(".tgme_widget_message_text")
        if not msg_el or not text_el:
            continue

        post_id = str(msg_el.get("data-post") or "").strip()
        if not post_id:
            continue

        raw_text = _extract_text_with_links(text_el)
        if len(raw_text) < 50:
            continue

        low = normalize_text(raw_text)
        if any(dm in low[:250] for dm in DIGEST_MARKERS):
            continue
        if any(rm in low for rm in CANDIDATE_RESUME_MARKERS):
            continue
        if not any(marker in low for marker in JOB_MARKERS):
            continue
        if not matches_keywords(raw_text, compiled_keywords):
            continue

        time_el = wrap.select_one("time")
        published_at = str(time_el.get("datetime") or "") if time_el else ""
        post_url = f"https://t.me/{post_id}"
        title = _extract_title(raw_text)
        title_low = normalize_text(title).strip(" []:()!.,")
        if title_low == "резюме" or title_low.startswith(("резюме ", "резюме:", "ищу работу")):
            continue

        found.append(
            Vacancy(
                source=f"tg:@{channel}",
                external_id=post_id.replace("/", "_"),
                title=title,
                company=f"Telegram @{channel}",
                url=post_url,
                salary="См. пост",
                location="Удалённо / см. пост",
                published_at=published_at,
                description=raw_text[:2900],
            )
        )
    return found


def fetch_telegram_channels(
    channels: list[str],
    queries: list[str],
    max_items: int = 140,
    max_per_channel: int = 6,
) -> list[Vacancy]:
    """Параллельно парсит последние посты всех открытых Telegram-каналов."""
    if not channels:
        return []

    compiled_keywords = compile_keyword_patterns(queries)

    results: list[Vacancy] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(_fetch_single_channel, ch, compiled_keywords, max_per_channel): ch
            for ch in channels
        }
        for fut in as_completed(futures):
            try:
                results.extend(fut.result())
            except Exception as exc:
                logger.debug("Telegram worker error: %s", exc)

    results = results[:max_items]
    logger.info("Telegram-каналы (%d шт.): собрано %d вакансий", len(channels), len(results))
    return results
