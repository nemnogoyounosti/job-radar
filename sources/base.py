"""Общая модель вакансии, нормализация текста и быстрые фильтры (ключевые слова, ЗП, география)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup

PLACEHOLDER_COMPANIES = (
    "не указана",
    "см. superjob",
    "см. работа.ру",
)


@dataclass
class Vacancy:
    source: str
    external_id: str
    title: str
    company: str
    url: str
    salary: str = "Не указана"
    location: str = "Не указан"
    published_at: str = ""
    description: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "external_id": self.external_id,
            "title": self.title,
            "company": self.company,
            "url": self.url,
            "salary": self.salary,
            "location": self.location,
            "published_at": self.published_at,
            "description": self.description,
        }


def is_real_company(company: str) -> bool:
    """Проверяет, является ли название компании настоящим, а не технической заглушкой источника."""
    norm = normalize_text(company).strip()
    if not norm or norm in PLACEHOLDER_COMPANIES:
        return False
    if norm.startswith("telegram @") or norm.startswith("см. "):
        return False
    return True


def clean_html(text: str, max_len: int = 3200) -> str:
    """Убирает HTML-теги и лишние пробелы из описания вакансии."""
    if not text:
        return ""
    soup = BeautifulSoup(text, "html.parser")
    cleaned = soup.get_text(separator=" ", strip=True)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def normalize_text(text: str) -> str:
    """Приводит текст к нижнему регистру и заменяет 'ё' на 'е' для регистронезависимого поиска."""
    return (text or "").lower().replace("ё", "е")


def compile_keyword_patterns(keywords: list[str]) -> tuple[list[re.Pattern[str]], list[str]]:
    """Готовит быстрые шаблоны поиска: короткие слова (<=3) по границам, корни (4+) как подстроки."""
    word_patterns: list[re.Pattern[str]] = []
    substrings: list[str] = []
    seen: set[str] = set()

    for raw in keywords:
        kw = normalize_text(raw).strip()
        if len(kw) < 2 or kw in seen:
            continue
        seen.add(kw)
        if len(kw) <= 3 and " " not in kw:
            word_patterns.append(re.compile(rf"(?<![a-zа-я0-9]){re.escape(kw)}(?![a-zа-я0-9])"))
        else:
            substrings.append(kw)
    return word_patterns, substrings


def matches_keywords(text: str, compiled: tuple[list[re.Pattern[str]], list[str]]) -> bool:
    """Проверяет совпадение текста с ключевыми словами (любой регистр, падежи по корням)."""
    word_patterns, substrings = compiled
    if not word_patterns and not substrings:
        return True
    norm = normalize_text(text)
    if any(sub in norm for sub in substrings):
        return True
    return any(pat.search(norm) for pat in word_patterns)


def interleave_groups(groups: list[list[Vacancy]]) -> list[Vacancy]:
    """Равномерно чередует вакансии из разных поисковых запросов (round-robin)."""
    result: list[Vacancy] = []
    if not groups:
        return result
    max_len = max(len(g) for g in groups)
    for idx in range(max_len):
        for group in groups:
            if idx < len(group):
                result.append(group[idx])
    return result


def has_stop_word(title: str, stop_words: list[str]) -> bool:
    """Проверяет, есть ли стоп-слово в заголовке вакансии."""
    low = f" {normalize_text(title)} "
    for word in stop_words:
        norm_w = normalize_text(word)
        if norm_w and norm_w in low:
            return True
    return False


def is_salary_too_low(salary_text: str, min_rub: int = 60000) -> bool:
    """Отсекает вакансии с явно низкой рублёвой вилкой (потолок < min_rub).

    Если зарплата не указана или указана в иностранной валюте ($, €, USD, EUR, KZT) — НЕ отсекает.
    """
    if not salary_text:
        return False
    norm = normalize_text(salary_text)
    if any(x in norm for x in ("не указан", "см.", "договор")):
        return False
    # Иностранные валюты не трогаем рублёвым порогом
    if any(cur in norm for cur in ("usd", "eur", "$", "€", "kzt", "byn", "usdt")):
        return False
    if not any(cur in norm for cur in ("rur", "rub", "₽", "руб")):
        return False

    # Ищем числа (учитывая пробелы внутри тысяч: "45 000", "60000", "50к")
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", norm)
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", cleaned)
    nums = [int(n) for n in re.findall(r"\b(\d{4,7})\b", cleaned)]
    if not nums:
        return False

    # Если это диапазон "40000–70000" или "до 50000" — смотрим на верхнюю границу
    if "–" in cleaned or "-" in cleaned or "до " in cleaned:
        return max(nums) < min_rub

    # Если указано только "от 35000" без потолка: отсекаем только совсем низкие (< 45 000)
    if "от " in cleaned:
        return max(nums) < int(min_rub * 0.75)

    return max(nums) < min_rub


REMOTE_MARKERS = (
    "удален",
    "remote",
    "из дома",
    "из любой точки",
    "дистанцион",
    "work from home",
    "wfh",
)

ALLOWED_LOCAL_MARKERS = (
    "новосибирск",
    "академгородок",
    "нск",
    "кольцово",
    "бердск",
)

FOREIGN_OFFICE_CITIES = (
    "москва",
    "санкт-петербург",
    "петербург",
    "спб",
    "екатеринбург",
    "казань",
    "нижний новгород",
    "краснодар",
    "самара",
    "ростов",
    "воронеж",
    "пермь",
    "уфа",
    "челябинск",
    "красноярск",
    "омск",
    "томск",
    "барнаул",
    "тюмень",
    "владивосток",
    "хабаровск",
    "сочи",
    "калининград",
    "минск",
    "алматы",
    "астана",
    "ташкент",
)


def is_wrong_city_office(location: str, title: str, description: str) -> bool:
    """Возвращает True, если вакансия явно в чужом городе БЕЗ упоминания удалёнки."""
    loc_norm = normalize_text(location)
    full_norm = normalize_text(f"{location} {title} {description}")

    # Если где-либо есть маркер удалёнки или Новосибирска — вакансия подходит по географии
    if any(m in full_norm for m in REMOTE_MARKERS):
        return False
    if any(c in full_norm for c in ALLOWED_LOCAL_MARKERS):
        return False

    # Если в поле локации явно стоит другой город, а про удалёнку ни слова ни в локации, ни в полном тексте
    if any(city in loc_norm for city in FOREIGN_OFFICE_CITIES):
        # Отсекаем только тогда, когда у нас уже есть достаточное описание (>= 250 символов),
        # чтобы случайно не выкинуть короткий сниппет до подгрузки полного текста
        if len(description or "") >= 250 or "офис" in full_norm or "на месте работодателя" in full_norm:
            return True

    return False
