"""Выгрузка новых вакансий в Google Sheets (опционально через Service Account)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import gspread
from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

HEADERS = [
    "Дата сбора",
    "Оценка",
    "Источник",
    "Вакансия",
    "Компания",
    "Зарплата",
    "Формат / город",
    "AI-выжимка",
    "Плюсы",
    "Нюансы",
    "Черновик письма",
    "Ссылка",
]


class GoogleSheetsExporter:
    def __init__(self, sheet_id: str, credentials_source: str, base_dir: Path) -> None:
        self.sheet_id = sheet_id
        self.credentials_source = credentials_source
        self.base_dir = base_dir

    @property
    def is_configured(self) -> bool:
        return bool(self.sheet_id and self.credentials_source)

    def _load_credentials(self) -> Credentials | None:
        src = self.credentials_source.strip()
        if not src:
            return None

        # Вариант 1: сам JSON передан строкой (удобно для секретов GitHub Actions)
        if src.startswith("{"):
            info = json.loads(src)
            return Credentials.from_service_account_info(info, scopes=SCOPES)

        # Вариант 2: путь к JSON-файлу (относительно папки проекта или абсолютный)
        path = Path(src)
        if not path.is_absolute():
            path = self.base_dir / path
        if not path.exists():
            logger.info("Google Sheets: файл ключей %s не найден — пропускаем выгрузку.", path)
            return None
        return Credentials.from_service_account_file(str(path), scopes=SCOPES)

    def append_vacancies(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not self.is_configured or not items:
            return []

        try:
            creds = self._load_credentials()
            if not creds:
                return []

            client = gspread.authorize(creds)
            sheet = client.open_by_key(self.sheet_id).sheet1

            # Если таблица пустая — записываем шапку
            existing_first_row = sheet.row_values(1)
            if not existing_first_row:
                sheet.append_row(HEADERS, value_input_option="USER_ENTERED")

            rows_to_add = [
                [
                    item.get("created_at", ""),
                    int(item.get("score", 0)),
                    item.get("source", ""),
                    item.get("title", ""),
                    item.get("company", ""),
                    item.get("salary", ""),
                    item.get("location", ""),
                    item.get("summary", ""),
                    item.get("pros", ""),
                    item.get("cons", ""),
                    item.get("cover_letter", ""),
                    item.get("url", ""),
                ]
                for item in items
            ]
            sheet.append_rows(rows_to_add, value_input_option="USER_ENTERED")
            logger.info("Google Sheets: добавлено строк: %d", len(rows_to_add))
            return items
        except Exception as exc:
            logger.error("Google Sheets: ошибка выгрузки: %s", exc)
            return []
