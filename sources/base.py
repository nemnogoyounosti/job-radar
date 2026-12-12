"""Общая модель вакансии и вспомогательные функции очистки текста."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup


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


def clean_html(text: str, max_len: int = 2500) -> str:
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
