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


def has_stop_word(title: str, stop_words: list[str]) -> bool:
    """Проверяет, есть ли стоп-слово в заголовке вакансии."""
    low = f" {title.lower()} "
    for word in stop_words:
        if word and word in low:
            return True
    return False
