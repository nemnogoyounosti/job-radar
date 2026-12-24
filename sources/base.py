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


CURRENCY_TO_RUB = (
    (("usd", "$", "usdt"), 90.0),
    (("eur", "€"), 98.0),
    (("kzt", "тенге", "₸"), 0.18),
    (("byn", "byr", "бел"), 28.0),
    (("rur", "rub", "₽", "руб"), 1.0),
)


def is_salary_too_low(salary_text: str, min_rub: int = 60000) -> bool:
    """Отсекает вакансии с явно низкой зарплатой (< min_rub в рублёвом эквиваленте).

    Если зарплата не указана — НЕ отсекает. Иностранные валюты (USD/EUR/KZT/BYN) пересчитывает в рубли.
    """
    if not salary_text:
        return False
    norm = re.sub(r"\s+", " ", normalize_text(salary_text)).strip()
    if any(x in norm for x in ("не указан", "см.", "договор")):
        return False

    rate: float | None = None
    for markers, r_val in CURRENCY_TO_RUB:
        if any(cur in norm for cur in markers):
            rate = r_val
            break
    if rate is None:
        return False

    # Склеиваем пробелы внутри тысяч ("45 000", "200 000", "2 000")
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", norm)
    cleaned = re.sub(r"(\d)\s+(\d{3})\b", r"\1\2", cleaned)
    # Для USD/EUR/BYN числа могут быть 3-значными (например "250 USD", "500 USD")
    pattern = r"\b(\d{3,7})\b" if rate >= 10.0 else r"\b(\d{4,7})\b"
    nums = [int(n) for n in re.findall(pattern, cleaned)]
    if not nums:
        return False

    # Для диапазона берём верхнюю границу, для "от X" / фикс — само число, и переводим в рубли
    return (max(nums) * rate) < min_rub


REMOTE_MARKERS = (
    "удаленк",
    "удаленно",
    "удаленная работа",
    "удаленный формат",
    "удаленный график",
    "можно удален",
    "полностью удален",
    "remote",
    "из дома",
    "из любой точки",
    "дистанцион",
    "work from home",
    "wfh",
)

NO_REMOTE_MARKERS = (
    "без удален",
    "не удален",
    "только офис",
    "строго офис",
    "работа в офисе",
)

OFFICE_OR_HYBRID_MARKERS = (
    "на месте работодателя",
    "формат работы: гибрид",
    "формат работы: офис",
    "(офис)",
    "(гибрид)",
    "гибрид",
    "в офисе",
    "офис",
)

ALLOWED_LOCAL_MARKERS = (
    "новосибирск",
    "академгородок",
    "кольцово",
    "бердск",
)

MOSCOW_MARKERS = ("москва", "moscow")
HYBRID_MARKERS = ("гибрид", "hybrid")

NSK_SHORT_RE = re.compile(r"(?<![а-яa-z0-9])нск(?![а-яa-z0-9])")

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
    "ульяновск",
    "минск",
    "алматы",
    "астана",
    "костанай",
    "ташкент",
    "тбилиси",
    "батуми",
    "ереван",
    "баку",
    "бишкек",
    "дубай",
    "лимасол",
    "белград",
    "варшава",
    "прага",
    "берлин",
    "лондон",
    "беларусь",
    "казахстан",
    "узбекистан",
    "грузия",
    "армения",
    "кипр",
    "турция",
    "оаэ",
    "сербия",
    "польша",
)


def _has_remote_marker(text: str) -> bool:
    """Проверяет, есть ли маркер удалённой работы (и это не отрицание вида 'без удалёнки')."""
    if any(neg in text for neg in NO_REMOTE_MARKERS):
        return False
    return any(m in text for m in REMOTE_MARKERS)


def is_wrong_city_office(location: str, title: str, description: str) -> bool:
    """Возвращает True, если вакансия явно в чужом городе/стране (офис или гибрид) БЕЗ удалёнки."""
    loc_norm = re.sub(r"\s+", " ", normalize_text(location)).strip()
    title_norm = re.sub(r"\s+", " ", normalize_text(title)).strip()
    desc_norm = re.sub(r"\s+", " ", normalize_text(description)).strip()
    full_norm = f"{loc_norm} {title_norm} {desc_norm}"

    # Новосибирск / Академгородок подходит в любом формате (офис/гибрид/удалёнка)
    # Короткое "нск" проверяем строго по границам слова, чтобы "миНСК" / "бряНСК" не считались Новосибирском!
    if any(c in full_norm for c in ALLOWED_LOCAL_MARKERS) or NSK_SHORT_RE.search(full_norm):
        return False

    # Гибрид в Москве разрешён (чистый офис в Москве по-прежнему отсекается)
    if (
        any(m in full_norm for m in MOSCOW_MARKERS)
        and any(h in full_norm for h in HYBRID_MARKERS)
        and not any(neg in full_norm for neg in ("только офис", "строго офис"))
    ):
        return False

    # 1. Явный формат из локации или верхней строки "Условия/формат: ..." (hh.ru / Зарплата.ру / Getmatch)
    first_line = (description or "").split("\n", 1)[0]
    header_norm = re.sub(r"\s+", " ", normalize_text(f"{location} {first_line}")).strip()
    has_foreign_city = any(city in loc_norm or city in header_norm or city in title_norm for city in FOREIGN_OFFICE_CITIES)

    if has_foreign_city and not _has_remote_marker(header_norm):
        if any(m in header_norm for m in OFFICE_OR_HYBRID_MARKERS):
            return True

    # 2. Если где-либо в тексте есть явная удалёнка (не "удаление" и не "без удалёнки") — пропускаем
    if _has_remote_marker(full_norm):
        return False

    # 3. Чужой город в локации при загруженном описании (>= 250 символов) или упоминании офиса/гибрида
    if has_foreign_city:
        if len(description or "") >= 250 or any(w in full_norm for w in OFFICE_OR_HYBRID_MARKERS):
            return True

    return False


BACKEND_TITLE_RE = re.compile(
    r"(?<![a-zа-я0-9])(?:backend|back-end|бэкенд|бэкэнд|php[\s-]*(?:разработ\w*|программист\w*|developer|dev|инженер\w*))(?![a-zа-я0-9])"
)

WEB_STUDIO_TITLE_MARKERS: tuple[str, ...] = (
    "веб-разработ",
    "web-разработ",
    "разработчик сайт",
)

WEB_MARKUP_MARKERS: tuple[str, ...] = ("верст", "figma", "html")

BACKEND_FRAMEWORKS: tuple[str, ...] = (
    "laravel",
    "yii2",
    "yii",
    "symfony",
    "codeigniter",
    "cakephp",
    "phalcon",
    "django",
    "spring boot",
    "asp.net",
    "ruby on rails",
    "nestjs",
    "nest.js",
    "golang",
)

BACKEND_FRAMEWORK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (fw, re.compile(rf"(?<![a-zа-я0-9]){re.escape(fw)}(?![a-zа-я0-9])"))
    for fw in BACKEND_FRAMEWORKS
)

PHP_WORD_RE = re.compile(r"(?<![a-zа-я0-9])php(?![a-zа-я0-9])")

PHP_BACKEND_SERVER_MARKERS: tuple[str, ...] = (
    "mysql",
    "postgresql",
    "postgres",
    "composer",
    "mvc",
    "ооп",
    "oop",
    "бэкенд",
    "бэкэнд",
    "backend",
    "back-end",
    "sql",
    "rest api",
    "серверн",
)


def is_backend_vacancy(title: str, description: str) -> str:
    """Возвращает причину отсева для бэкенд-вакансий (Laravel/Yii2/Symfony/PHP-бэкенд и т.д.), либо ''."""
    title_norm = normalize_text(title)
    desc_norm = normalize_text(description)
    full_norm = f"{title_norm} {desc_norm}"

    # 1. Заголовок явно про бэкенд или PHP
    if BACKEND_TITLE_RE.search(title_norm):
        return "backend-title"

    # 2. Тяжёлые бэкенд-фреймворки/языки в заголовке или описании (даже если рядом указан HTML)
    for fw, pat in BACKEND_FRAMEWORK_PATTERNS:
        if pat.search(full_norm):
            return fw

    # 3. PHP-бэкенд в описании (верстальщиков и студийных веб-разработчиков с вёрсткой по Figma/HTML не трогаем)
    if PHP_WORD_RE.search(desc_norm) and "верстальщ" not in title_norm:
        is_web_studio = any(m in title_norm for m in WEB_STUDIO_TITLE_MARKERS) and any(
            m in desc_norm for m in WEB_MARKUP_MARKERS
        )
        if not is_web_studio and any(m in desc_norm for m in PHP_BACKEND_SERVER_MARKERS):
            return "php+backend"

    return ""
