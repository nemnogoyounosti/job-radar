"""Главный оркестратор AI-радара вакансий.

Запуск:
  python main.py                  # Полный боевой запуск
  python main.py --dry-run        # Тестовый прогон без отправки в Telegram и Google Sheets
  python main.py --limit 3        # Ограничить AI-анализ первыми 3 новыми вакансиями
  python main.py --no-ai --dry-run # Проверка только парсеров и выгрузки в Excel/CSV
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ai_scorer import AIScorer
from config import BASE_DIR, Settings, load_settings
from db import VacancyDB, make_fingerprint
from exporters.file_exporter import export_csv, export_excel
from exporters.sheets_exporter import GoogleSheetsExporter
from exporters.telegram_notifier import TelegramNotifier
from sources.base import Vacancy, has_stop_word
from sources.geekjob import fetch_geekjob
from sources.getmatch import fetch_getmatch
from sources.habr import fetch_habr
from sources.hh import fetch_hh, fetch_zarplata
from sources.rabota import fetch_rabota
from sources.superjob import fetch_superjob
from sources.telegram_channels import fetch_telegram_channels


def setup_logging(settings: Settings, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    log_file = settings.logs_dir / "job_radar.log"
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )


def collect_vacancies(settings: Settings) -> list[Vacancy]:
    """Собирает вакансии со всех включённых в config.yaml источников."""
    all_items: list[Vacancy] = []
    enabled = settings.enabled_sources

    if enabled.get("habr", True):
        all_items.extend(fetch_habr(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("geekjob", True):
        all_items.extend(fetch_geekjob(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("getmatch", True):
        gm_queries = settings.tg_keywords or settings.queries
        all_items.extend(fetch_getmatch(gm_queries, settings.max_per_source, settings.remote_only))
    if enabled.get("telegram", True):
        tg_limit = max(settings.max_per_source * 5, 75)
        tg_queries = settings.tg_keywords or settings.queries
        all_items.extend(
            fetch_telegram_channels(settings.telegram_channels, tg_queries, max_items=tg_limit)
        )
    if enabled.get("hh", True):
        all_items.extend(
            fetch_hh(settings.queries, settings.hh_access_token, settings.max_per_source, settings.remote_only)
        )
    if enabled.get("zarplata", True):
        all_items.extend(
            fetch_zarplata(settings.queries, settings.hh_access_token, settings.max_per_source, settings.remote_only)
        )
    if enabled.get("superjob", True):
        all_items.extend(fetch_superjob(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("rabota", True):
        all_items.extend(fetch_rabota(settings.queries, settings.max_per_source, settings.remote_only))

    return all_items


def run_pipeline(dry_run: bool = False, limit: int | None = None, no_ai: bool = False) -> None:
    logger = logging.getLogger("pipeline")
    settings = load_settings()
    db = VacancyDB(settings.db_path, settings.tz_offset_hours)
    tz = timezone(timedelta(hours=settings.tz_offset_hours))
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")

    logger.info("=== Старт AI-радара вакансий (%s) | dry_run=%s ===", now_str, dry_run)

    # 1. Сбор вакансий со всех источников
    raw_vacancies = collect_vacancies(settings)
    logger.info("Всего собрано сырых вакансий: %d", len(raw_vacancies))

    # 2. Фильтр стоп-слов и дедупликация по БД (и внутри текущего прогона, включая кросс-площадочные дубли)
    fresh_vacancies: list[Vacancy] = []
    batch_keys: set[tuple[str, str]] = set()
    batch_fps: set[str] = set()
    skipped_stop = 0
    skipped_dup = 0

    for vac in raw_vacancies:
        key = (vac.source, vac.external_id)
        fp = make_fingerprint(vac.title, vac.company)
        has_company = bool(vac.company and vac.company != "Не указана")
        if key in batch_keys or (has_company and fp in batch_fps):
            skipped_dup += 1
            continue
        if has_stop_word(vac.title, settings.stop_words):
            skipped_stop += 1
            continue
        if db.is_seen(vac.source, vac.external_id, vac.title, vac.company):
            skipped_dup += 1
            continue
        batch_keys.add(key)
        if has_company:
            batch_fps.add(fp)
        fresh_vacancies.append(vac)

    logger.info(
        "После фильтрации: новых=%d (отброшено стоп-словами=%d, дубли=%d)",
        len(fresh_vacancies),
        skipped_stop,
        skipped_dup,
    )

    # 3. Равномерно перемешиваем по источникам (round-robin), чтобы в лимит AI попали все площадки
    buckets: dict[str, list[Vacancy]] = {}
    for vac in fresh_vacancies:
        bucket_key = vac.source.split(":")[0]
        buckets.setdefault(bucket_key, []).append(vac)

    balanced: list[Vacancy] = []
    while any(buckets.values()):
        for key in list(buckets.keys()):
            if buckets[key]:
                balanced.append(buckets[key].pop(0))

    max_to_analyze = limit if limit is not None else settings.max_ai_per_run
    to_analyze = balanced[:max_to_analyze]

    scorer = AIScorer(
        api_key="" if no_ai else settings.gemini_api_key,
        model=settings.gemini_model,
        profile=settings.profile,
    )

    processed: list[dict[str, Any]] = []
    for idx, vac in enumerate(to_analyze, start=1):
        logger.info("[%d/%d] Оценка: %s (%s)", idx, len(to_analyze), vac.title[:60], vac.source)
        res = scorer.score_vacancy(vac)
        record = {
            **vac.to_dict(),
            "score": res.score,
            "summary": res.summary,
            "pros": res.pros,
            "cons": res.cons,
            "cover_letter": res.cover_letter,
            "created_at": now_str,
        }
        if not dry_run:
            db.save_vacancy(record)
        processed.append(record)
        # Пауза для бесплатного лимита Gemini (15 запросов/мин)
        if not no_ai and settings.gemini_api_key and idx < len(to_analyze):
            time.sleep(4.2)

    # Сортируем по убыванию оценки
    processed.sort(key=lambda x: int(x.get("score", 0)), reverse=True)
    matched = [item for item in processed if int(item.get("score", 0)) >= settings.min_score]
    logger.info(
        "Оценено AI: %d | Прошли порог (>= %d): %d",
        len(processed),
        settings.min_score,
        len(matched),
    )

    # 4. Локальный Excel и CSV-отчёт (всегда обновляем)
    all_rows = processed if dry_run else db.get_all_vacancies(limit=500)
    if all_rows:
        export_csv(all_rows, settings.output_dir / "vacancies.csv")
        export_excel(all_rows, settings.output_dir / "vacancies.xlsx")

    # 5. Внешние доставки (Telegram + Google Sheets) — только если не dry_run
    if dry_run:
        logger.info("Режим --dry-run: отправка в Telegram и Google Sheets пропущена.")
        for item in processed[:5]:
            logger.info(
                "  [score=%d] %s | %s | %s",
                item["score"],
                item["title"][:55],
                item["source"],
                item["url"],
            )
    else:
        notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
        sent = notifier.send_digest(
            total_collected=len(raw_vacancies),
            new_analyzed=len(processed),
            top_vacancies=matched,
            max_cards=settings.max_telegram_cards,
        )
        for item in sent:
            db.mark_sent_telegram(item["source"], item["external_id"])

        sheets = GoogleSheetsExporter(
            sheet_id=settings.google_sheets_id,
            credentials_source=settings.google_credentials_json,
            base_dir=BASE_DIR,
        )
        exported = sheets.append_vacancies(matched)
        for item in exported:
            db.mark_exported_sheets(item["source"], item["external_id"])

    stats = db.get_stats()
    logger.info(
        "=== Готово! Всего в базе: %d вакансий (отправлено в Telegram: %d) ===",
        stats["total"],
        stats["sent_to_telegram"],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="AI-радар вакансий (автоматический сбор и скоринг)")
    parser.add_argument("--dry-run", action="store_true", help="Тестовый запуск без записи в БД, Telegram и Sheets")
    parser.add_argument("--limit", type=int, default=None, help="Максимум вакансий на AI-анализ за запуск")
    parser.add_argument("--no-ai", action="store_true", help="Отключить запросы к Gemini (проверить только парсеры)")
    parser.add_argument("--verbose", action="store_true", help="Подробные логи")
    args = parser.parse_args()

    settings = load_settings()
    setup_logging(settings, verbose=args.verbose)
    run_pipeline(dry_run=args.dry_run, limit=args.limit, no_ai=args.no_ai)


if __name__ == "__main__":
    main()
