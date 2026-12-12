"""SQLite-хранилище для дедупликации и истории обработанных вакансий."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def make_fingerprint(title: str, company: str) -> str:
    """Создаёт стабильный отпечаток (название + компания), чтобы ловить дубли между разными сайтами."""
    norm = f"{title} {company}".lower()
    norm = re.sub(r"[^a-zа-яё0-9]+", " ", norm).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


class VacancyDB:
    def __init__(self, db_path: Path, tz_offset_hours: int = 7) -> None:
        self.db_path = db_path
        self.tz = timezone(timedelta(hours=tz_offset_hours))
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vacancies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    external_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL,
                    salary TEXT DEFAULT '',
                    location TEXT DEFAULT '',
                    url TEXT NOT NULL,
                    published_at TEXT DEFAULT '',
                    description TEXT DEFAULT '',
                    score INTEGER DEFAULT 0,
                    summary TEXT DEFAULT '',
                    pros TEXT DEFAULT '',
                    cons TEXT DEFAULT '',
                    cover_letter TEXT DEFAULT '',
                    sent_to_telegram INTEGER DEFAULT 0,
                    exported_to_sheets INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(source, external_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vacancies_fingerprint ON vacancies(fingerprint)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vacancies_score ON vacancies(score DESC)"
            )

    def is_seen(self, source: str, external_id: str, title: str, company: str) -> bool:
        """Проверяет, видели ли мы уже эту вакансию (по ID в источнике или по отпечатку)."""
        fp = make_fingerprint(title, company)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM vacancies
                WHERE (source = ? AND external_id = ?)
                   OR (fingerprint = ? AND company != '' AND company != 'Не указана')
                LIMIT 1
                """,
                (source, external_id, fp),
            ).fetchone()
            return row is not None

    def save_vacancy(self, data: dict[str, Any]) -> int:
        """Сохраняет обработанную вакансию и возвращает её ID."""
        now_iso = datetime.now(self.tz).isoformat(timespec="seconds")
        fp = make_fingerprint(data.get("title", ""), data.get("company", ""))
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO vacancies (
                    source, external_id, fingerprint, title, company, salary,
                    location, url, published_at, description,
                    score, summary, pros, cons, cover_letter,
                    sent_to_telegram, exported_to_sheets, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["source"],
                    data["external_id"],
                    fp,
                    data["title"],
                    data.get("company", "Не указана"),
                    data.get("salary", "Не указана"),
                    data.get("location", "Не указан"),
                    data["url"],
                    data.get("published_at", ""),
                    data.get("description", ""),
                    int(data.get("score", 0)),
                    data.get("summary", ""),
                    data.get("pros", ""),
                    data.get("cons", ""),
                    data.get("cover_letter", ""),
                    int(data.get("sent_to_telegram", 0)),
                    int(data.get("exported_to_sheets", 0)),
                    now_iso,
                ),
            )
            return int(cur.lastrowid or 0)

    def mark_sent_telegram(self, source: str, external_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET sent_to_telegram = 1 WHERE source = ? AND external_id = ?",
                (source, external_id),
            )

    def mark_exported_sheets(self, source: str, external_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET exported_to_sheets = 1 WHERE source = ? AND external_id = ?",
                (source, external_id),
            )

    def get_all_vacancies(self, limit: int = 500) -> list[dict[str, Any]]:
        """Возвращает все сохранённые вакансии для генерации Excel/CSV отчёта."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source, title, company, salary, location, score,
                       summary, pros, cons, cover_letter, url, published_at, created_at
                FROM vacancies
                ORDER BY created_at DESC, score DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM vacancies").fetchone()[0]
            sent = conn.execute("SELECT COUNT(*) FROM vacancies WHERE sent_to_telegram = 1").fetchone()[0]
            return {"total": int(total), "sent_to_telegram": int(sent)}
