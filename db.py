"""SQLite-хранилище для дедупликации, очереди отправки без потерь и истории вакансий."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sources.base import is_real_company


CANONICAL_JOB_URL_PATTERNS = (
    ("hh", re.compile(r"hh\.ru/vacancy/(\d+)", re.IGNORECASE)),
    ("zarplata", re.compile(r"zarplata\.ru/vacancy/(\d+)", re.IGNORECASE)),
    ("habr", re.compile(r"career\.habr\.com/vacancies/(\d+)", re.IGNORECASE)),
    ("getmatch", re.compile(r"getmatch\.ru/vacancies/(\d+)", re.IGNORECASE)),
    ("geekjob", re.compile(r"geekjob\.ru/vacancy/([a-f0-9]+)", re.IGNORECASE)),
)


def extract_canonical_job_refs(url: str, description: str) -> list[tuple[str, str]]:
    """Извлекает ссылки на оригинальные вакансии (hh/zarplata/habr/getmatch/geekjob) для кросс-дедупликации."""
    blob = f"{url or ''}\n{description or ''}"
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for src, pat in CANONICAL_JOB_URL_PATTERNS:
        for job_id in pat.findall(blob):
            ref = (src, job_id)
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)
    return refs


def make_fingerprint(title: str, company: str) -> str:
    """Создаёт стабильный отпечаток (название + компания), чтобы ловить дубли между разными сайтами."""
    norm = f"{title} {company}".lower().replace("ё", "е")
    norm = re.sub(r"[^a-zа-я0-9]+", " ", norm).strip()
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
            # Автомиграция: очищаем старые записи, упавшие из-за временного сбоя AI, чтобы они могли переоцениться
            conn.execute("DELETE FROM vacancies WHERE summary LIKE 'Ошибка AI-анализа:%'")

            # Мягкая миграция старой БД: добавляем user_feedback и telegram_message_id
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(vacancies)").fetchall()}
            if "user_feedback" not in cols:
                conn.execute("ALTER TABLE vacancies ADD COLUMN user_feedback TEXT DEFAULT ''")
            if "telegram_message_id" not in cols:
                conn.execute("ALTER TABLE vacancies ADD COLUMN telegram_message_id INTEGER DEFAULT 0")

            # Служебная таблица для хранения Telegram getUpdates offset и других флагов
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

            # Одноразовая миграция rescore_html_v1: сбрасываем неотправленные веб/HTML/вёрстка/Frontend вакансии,
            # которым старый промпт занизил балл из-за JS/React/CMS, чтобы они переоценились по новым правилам
            mig = conn.execute("SELECT value FROM meta WHERE key = 'rescore_html_v1'").fetchone()
            if not mig:
                conn.execute(
                    """
                    DELETE FROM vacancies
                    WHERE sent_to_telegram = 0
                      AND COALESCE(user_feedback, '') = ''
                      AND score < 50
                      AND summary NOT LIKE 'Отсеяно до AI:%'
                      AND (
                          title LIKE '%верст%' OR title LIKE '%Верст%'
                          OR title LIKE '%html%'
                          OR title LIKE '%tilda%'
                          OR title LIKE '%тильд%' OR title LIKE '%Тильд%'
                          OR title LIKE '%сайт%' OR title LIKE '%Сайт%'
                          OR title LIKE '%frontend%'
                          OR title LIKE '%фронтенд%' OR title LIKE '%Фронтенд%'
                          OR title LIKE '%веб-разработ%' OR title LIKE '%Веб-разработ%'
                          OR title LIKE '%web-разработ%'
                          OR description LIKE '%html%'
                          OR description LIKE '%верст%' OR description LIKE '%Верст%'
                      )
                    """
                )
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('rescore_html_v1', '1')")

    def is_seen(
        self,
        source: str,
        external_id: str,
        title: str,
        company: str,
        url: str = "",
        description: str = "",
    ) -> bool:
        """Проверяет, видели ли мы уже эту вакансию (по ID, реальному отпечатку или ссылке на первоисточник)."""
        with self._connect() as conn:
            if is_real_company(company):
                fp = make_fingerprint(title, company)
                row = conn.execute(
                    """
                    SELECT 1 FROM vacancies
                    WHERE (source = ? AND external_id = ?)
                       OR fingerprint = ?
                    LIMIT 1
                    """,
                    (source, external_id, fp),
                ).fetchone()
            else:
                # Для источников с технической заглушкой компании ("См. SuperJob", "Telegram @...")
                # проверяем строго по уникальному ID, чтобы не склеивать разные компании
                row = conn.execute(
                    "SELECT 1 FROM vacancies WHERE source = ? AND external_id = ? LIMIT 1",
                    (source, external_id),
                ).fetchone()
            if row is not None:
                return True

            for ref_src, ref_id in extract_canonical_job_refs(url, description):
                ref_row = conn.execute(
                    "SELECT 1 FROM vacancies WHERE source = ? AND external_id = ? LIMIT 1",
                    (ref_src, ref_id),
                ).fetchone()
                if ref_row is not None:
                    return True
            return False

    def save_vacancy(self, data: dict[str, Any]) -> int:
        """Сохраняет обработанную вакансию и возвращает её ID."""
        now_iso = datetime.now(self.tz).isoformat(timespec="seconds")
        comp = data.get("company", "Не указана")
        fp = (
            make_fingerprint(data.get("title", ""), comp)
            if is_real_company(comp)
            else f"id:{data['source']}:{data['external_id']}"
        )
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
                    comp,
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

    def get_unsent_matched(self, min_score: int, limit: int = 50, max_age_days: int = 5) -> list[dict[str, Any]]:
        """Возвращает свежие подходящие вакансии (>= min_score, не старше max_age_days дней), не отправленные в Telegram."""
        cutoff = (datetime.now(self.tz) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, source, external_id, title, company, salary, location, url,
                       published_at, description, score, summary, pros, cons, cover_letter, created_at
                FROM vacancies
                WHERE score >= ? AND sent_to_telegram = 0 AND created_at >= ?
                ORDER BY score DESC, id DESC
                LIMIT ?
                """,
                (min_score, cutoff, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_archived(self, vacancy_id: int) -> None:
        """Помечает вакансию как архивную, чтобы она больше не попадала в очередь отправки."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET score = 0, sent_to_telegram = 1, summary = 'Отсеяно перед отправкой: вакансия в архиве' WHERE id = ?",
                (int(vacancy_id),),
            )

    def set_feedback(self, vacancy_id: int, feedback: str) -> dict[str, Any] | None:
        """Сохраняет оценку пользователя ('like' / 'dislike') для вакансии по её ID."""
        if feedback not in ("like", "dislike", ""):
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, company, location, salary, score, telegram_message_id FROM vacancies WHERE id = ?",
                (vacancy_id,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE vacancies SET user_feedback = ? WHERE id = ?",
                (feedback, vacancy_id),
            )
            return dict(row)

    def get_feedback_examples(self, limit_each: int = 8) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Возвращает последние оценки пользователя (likes, dislikes) для дообучения промпта AI."""
        with self._connect() as conn:
            likes = conn.execute(
                """
                SELECT title, company, location, salary, summary
                FROM vacancies
                WHERE user_feedback = 'like'
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit_each,),
            ).fetchall()
            dislikes = conn.execute(
                """
                SELECT title, company, location, salary, summary
                FROM vacancies
                WHERE user_feedback = 'dislike'
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit_each,),
            ).fetchall()
            return [dict(r) for r in likes], [dict(r) for r in dislikes]

    def get_meta(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (key, str(value)),
            )

    def mark_sent_telegram(self, source: str, external_id: str, message_id: int = 0) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET sent_to_telegram = 1, telegram_message_id = ? WHERE source = ? AND external_id = ?",
                (int(message_id or 0), source, external_id),
            )

    def update_cover_letter(self, vacancy_id: int, cover_letter: str) -> None:
        """Обновляет текст черновика отклика для существующей вакансии (авто-догенерация перед отправкой)."""
        if not vacancy_id or not cover_letter:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET cover_letter = ? WHERE id = ?",
                (cover_letter, int(vacancy_id)),
            )

    def mark_exported_sheets(self, source: str, external_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE vacancies SET exported_to_sheets = 1 WHERE source = ? AND external_id = ?",
                (source, external_id),
            )

    def get_all_vacancies(self, limit: int = 500) -> list[dict[str, Any]]:
        """Возвращает все сохранённые вакансии с положительной оценкой для Excel/CSV отчёта."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT source, title, company, salary, location, score,
                       summary, pros, cons, cover_letter, url, published_at, created_at
                FROM vacancies
                WHERE score > 0
                ORDER BY created_at DESC, score DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self, min_score: int = 50, max_age_days: int = 5) -> dict[str, int]:
        cutoff = (datetime.now(self.tz) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM vacancies").fetchone()[0]
            sent = conn.execute("SELECT COUNT(*) FROM vacancies WHERE sent_to_telegram = 1").fetchone()[0]
            queued = conn.execute(
                "SELECT COUNT(*) FROM vacancies WHERE score >= ? AND sent_to_telegram = 0 AND created_at >= ?",
                (min_score, cutoff),
            ).fetchone()[0]
            return {"total": int(total), "sent_to_telegram": int(sent), "queued": int(queued)}
