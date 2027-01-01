"""Главный оркестратор AI-радара вакансий.

Запуск:
  python main.py                  # Полный боевой запуск
  python main.py --dry-run        # Тестовый прогон без записи в БД, Telegram и Google Sheets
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

from ai_scorer import AIScorer, ScoreResult
from config import BASE_DIR, Settings, load_settings
from db import VacancyDB, extract_canonical_job_refs, make_fingerprint
from exporters.file_exporter import export_csv, export_excel
from exporters.sheets_exporter import GoogleSheetsExporter
from exporters.telegram_notifier import TelegramNotifier
from sources.base import (
    Vacancy,
    has_stop_word,
    is_backend_vacancy,
    is_real_company,
    is_salary_too_low,
    is_wrong_city_office,
)
from sources.enricher import enrich_vacancies, is_vacancy_archived
from sources.geekjob import fetch_geekjob
from sources.getmatch import fetch_getmatch
from sources.habr import fetch_habr
from sources.hh import fetch_hh, fetch_zarplata
from sources.rabota import fetch_rabota
from sources.superjob import fetch_superjob
from sources.telegram_channels import fetch_telegram_channels
from sources.vdhl import fetch_vdhl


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
    broad_keywords = settings.tg_keywords or settings.queries

    if enabled.get("habr", True):
        all_items.extend(fetch_habr(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("geekjob", True):
        all_items.extend(fetch_geekjob(broad_keywords, max_items=80, remote_only=settings.remote_only, pages=5))
    if enabled.get("getmatch", True):
        all_items.extend(fetch_getmatch(broad_keywords, max_items=50, remote_only=settings.remote_only))
    if enabled.get("telegram", True):
        tg_limit = max(settings.max_per_source * 2, 140)
        all_items.extend(
            fetch_telegram_channels(settings.telegram_channels, broad_keywords, max_items=tg_limit)
        )
    if enabled.get("hh", True):
        all_items.extend(
            fetch_hh(
                settings.queries,
                settings.hh_access_token,
                max(settings.max_per_source, 130),
                settings.remote_only,
                fulltext_queries=settings.fulltext_queries,
                stop_words=settings.stop_words,
            )
        )
    if enabled.get("zarplata", True):
        all_items.extend(
            fetch_zarplata(
                settings.queries,
                settings.hh_access_token,
                60,
                settings.remote_only,
                stop_words=settings.stop_words,
            )
        )
    if enabled.get("superjob", True):
        all_items.extend(fetch_superjob(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("rabota", True):
        all_items.extend(fetch_rabota(settings.queries, settings.max_per_source, settings.remote_only))
    if enabled.get("vdhl", True):
        all_items.extend(
            fetch_vdhl(broad_keywords, max_items=30, pages=3, stop_words=settings.stop_words)
        )

    return all_items


def _save_prefiltered_skip(db: VacancyDB, vac: Vacancy, reason: str, now_str: str) -> None:
    """Сохраняет отсеянную до AI вакансию (score=0), чтобы не скачивать её заново в следующих запусках."""
    db.save_vacancy(
        {
            **vac.to_dict(),
            "score": 0,
            "summary": reason,
            "pros": "",
            "cons": reason,
            "cover_letter": "",
            "created_at": now_str,
        }
    )


def run_pipeline(dry_run: bool = False, limit: int | None = None, no_ai: bool = False) -> None:
    logger = logging.getLogger("pipeline")
    settings = load_settings()
    db = VacancyDB(settings.db_path, settings.tz_offset_hours)
    tz = timezone(timedelta(hours=settings.tz_offset_hours))
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M")

    logger.info("=== Старт AI-радара вакансий (%s) | dry_run=%s ===", now_str, dry_run)

    notifier = TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
    if not dry_run:
        # 0. Забираем нажатия кнопок 👍/👎 из Telegram до начала оценки новых вакансий
        notifier.sync_feedback(db)

    # 1. Сбор вакансий со всех источников
    raw_vacancies = collect_vacancies(settings)
    logger.info("Всего собрано сырых вакансий: %d", len(raw_vacancies))

    # 2. Первичная очистка: дубли, стоп-слова, явно низкая ЗП (< min_salary_rub)
    fresh_vacancies: list[Vacancy] = []
    batch_keys: set[tuple[str, str]] = set()
    batch_fps: set[str] = set()
    skipped_stop = 0
    skipped_dup = 0
    skipped_low_sal = 0

    for vac in raw_vacancies:
        key = (vac.source, vac.external_id)
        refs = extract_canonical_job_refs(vac.url, vac.description)
        real_comp = is_real_company(vac.company)
        fp = make_fingerprint(vac.title, vac.company) if real_comp else ""

        if key in batch_keys or any(ref in batch_keys for ref in refs) or (real_comp and fp in batch_fps):
            skipped_dup += 1
            continue
        if has_stop_word(vac.title, settings.stop_words):
            skipped_stop += 1
            continue
        if is_salary_too_low(vac.salary, settings.min_salary_rub):
            skipped_low_sal += 1
            continue
        if db.is_seen(vac.source, vac.external_id, vac.title, vac.company, vac.url, vac.description):
            skipped_dup += 1
            continue

        batch_keys.add(key)
        batch_keys.update(refs)
        if real_comp:
            batch_fps.add(fp)
        fresh_vacancies.append(vac)

    logger.info(
        "После первичной фильтрации: новых=%d (стоп-слова=%d, низкая ЗП=%d, дубли=%d)",
        len(fresh_vacancies),
        skipped_stop,
        skipped_low_sal,
        skipped_dup,
    )

    # 3. Балансировка с приоритетом hh.ru (весовой round-robin: 3 вакансии hh на 1 с остальных площадок,
    #    так как именно на hh больше всего целевой вёрстки, HTML, сайтов и фронтенда)
    buckets: dict[str, list[Vacancy]] = {}
    for vac in fresh_vacancies:
        bucket_key = vac.source.split(":")[0]
        buckets.setdefault(bucket_key, []).append(vac)

    balanced: list[Vacancy] = []
    while any(buckets.values()):
        for key in list(buckets.keys()):
            take = 3 if key == "hh" else 1
            for _ in range(take):
                if buckets[key]:
                    balanced.append(buckets[key].pop(0))

    max_to_analyze = limit if limit is not None else settings.max_ai_per_run
    # Берём пул с запасом (+50%), параллельно подгружаем полные описания со страниц,
    # а затем отсекаем вакансии "строго офис в чужом городе" ДО траты квоты Gemini
    pool_size = min(len(balanced), max(max_to_analyze + 15, int(max_to_analyze * 1.5)))
    enriched_pool = enrich_vacancies(balanced[:pool_size])

    to_analyze: list[Vacancy] = []
    skipped_geo = 0
    skipped_archived = 0
    skipped_backend = 0
    for vac in enriched_pool:
        if vac.raw_meta.get("is_archived"):
            skipped_archived += 1
            if not dry_run:
                _save_prefiltered_skip(db, vac, "Отсеяно до AI: вакансия в архиве / закрыта", now_str)
            continue
        if is_wrong_city_office(vac.location, vac.title, vac.description):
            skipped_geo += 1
            if not dry_run:
                _save_prefiltered_skip(db, vac, "Отсеяно до AI: офис не в Новосибирске без удалёнки", now_str)
            continue
        backend_hit = is_backend_vacancy(vac.title, vac.description)
        if backend_hit:
            skipped_backend += 1
            if not dry_run:
                _save_prefiltered_skip(db, vac, f"Отсеяно до AI: бэкенд-стек ({backend_hit})", now_str)
            continue
        if is_salary_too_low(vac.salary, settings.min_salary_rub):
            skipped_low_sal += 1
            if not dry_run:
                _save_prefiltered_skip(db, vac, f"Отсеяно до AI: зарплата ниже {settings.min_salary_rub} ₽", now_str)
            continue
        to_analyze.append(vac)
        if len(to_analyze) >= max_to_analyze:
            break

    if skipped_geo or skipped_archived or skipped_backend:
        logger.info(
            "Отсеяно после чтения полного текста: чужой офис=%d, архивные=%d, бэкенд=%d",
            skipped_geo,
            skipped_archived,
            skipped_backend,
        )

    fb_likes, fb_dislikes = db.get_feedback_examples(limit_each=15)
    scorer = AIScorer(
        api_key="" if no_ai else settings.gemini_api_key,
        api_keys=[] if no_ai else settings.gemini_api_keys,
        model=settings.gemini_model,
        profile=settings.profile,
        feedback_likes=fb_likes,
        feedback_dislikes=fb_dislikes,
        mistral_api_key="" if no_ai else settings.mistral_api_key,
        mistral_model=settings.mistral_model,
        groq_api_key="" if no_ai else settings.groq_api_key,
        groq_model=settings.groq_model,
    )

    score_results = scorer.evaluate_vacancies(to_analyze, min_score=settings.min_score)

    processed: list[dict[str, Any]] = []
    ai_errors_count = 0
    for vac, res in zip(to_analyze, score_results):
        if res.ai_error:
            # Не записываем упавшую при сбое сети/лимита вакансию в БД — она автоматически перепроверится в следующем запуске
            ai_errors_count += 1
            continue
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

    if ai_errors_count:
        logger.warning(
            "Пропущено из-за временного сбоя AI: %d шт. (не записаны в БД, перепроверятся автоматически на следующем запуске)",
            ai_errors_count,
        )

    processed.sort(key=lambda x: int(x.get("score", 0)), reverse=True)
    matched_this_run = [item for item in processed if int(item.get("score", 0)) >= settings.min_score]
    logger.info(
        "Оценено AI: %d | Новых прошли порог (>= %d): %d",
        len(processed),
        settings.min_score,
        len(matched_this_run),
    )

    # 4. Локальный Excel и CSV-отчёт (в dry_run не затираем боевые отчёты)
    all_rows = processed if dry_run else db.get_all_vacancies(limit=500)
    if all_rows:
        prefix = "dry_run_" if dry_run else ""
        export_csv(all_rows, settings.output_dir / f"{prefix}vacancies.csv")
        export_excel(all_rows, settings.output_dir / f"{prefix}vacancies.xlsx")

    # 5. Доставка без потерь: берём ВСЕ неотправленные подходящие вакансии из очереди БД
    if dry_run:
        logger.info("Режим --dry-run: отправка в Telegram и Google Sheets пропущена.")
        for item in processed[:8]:
            logger.info(
                "  [score=%d] %s | %s | %s | %s",
                item["score"],
                item["title"][:50],
                item["location"][:25],
                item["source"],
                item["url"],
            )
    else:
        delivery_queue = db.get_unsent_matched(settings.min_score, limit=60)
        # Повторная проверка веб-вакансий из очереди на архив/закрытие перед отправкой
        fresh_queue: list[dict[str, Any]] = []
        for item in delivery_queue:
            if len(fresh_queue) >= settings.max_telegram_cards:
                break
            src_prefix = str(item.get("source") or "").split(":")[0]
            if src_prefix != "tg" and is_vacancy_archived(str(item.get("url") or "")):
                db.mark_archived(int(item["id"]))
                logger.info(
                    "Пропущена архивная вакансия перед отправкой: %s (id=%s)",
                    str(item.get("title") or "")[:50],
                    item["id"],
                )
                continue
            fresh_queue.append(item)

        # Авто-догенерация отсутствующего черновика письма перед отправкой (например, для старых записей из очереди)
        if scorer.has_ai and not no_ai:
            for item in fresh_queue:
                if str(item.get("cover_letter") or "").strip():
                    continue
                vac_obj = Vacancy(
                    source=str(item["source"]),
                    external_id=str(item["external_id"]),
                    title=str(item["title"]),
                    company=str(item.get("company") or ""),
                    url=str(item.get("url") or ""),
                    salary=str(item.get("salary") or ""),
                    location=str(item.get("location") or ""),
                    published_at=str(item.get("published_at") or ""),
                    description=str(item.get("description") or ""),
                )
                score_obj = ScoreResult(
                    score=int(item.get("score") or 0),
                    summary=str(item.get("summary") or ""),
                    pros=str(item.get("pros") or ""),
                    cons=str(item.get("cons") or ""),
                )
                letter = scorer.generate_cover_letter(vac_obj, score_obj)
                if letter:
                    item["cover_letter"] = letter
                    db.update_cover_letter(int(item["id"]), letter)
                    logger.info(
                        "Догенерирован отсутствующий черновик перед отправкой: %s (id=%s)",
                        vac_obj.title[:50],
                        item["id"],
                    )
        sent = notifier.send_digest(
            total_collected=len(raw_vacancies),
            new_analyzed=len(processed),
            top_vacancies=fresh_queue,
            max_cards=settings.max_telegram_cards,
        )
        for item in sent:
            db.mark_sent_telegram(item["source"], item["external_id"], int(item.get("telegram_message_id") or 0))

        sheets = GoogleSheetsExporter(
            sheet_id=settings.google_sheets_id,
            credentials_source=settings.google_credentials_json,
            base_dir=BASE_DIR,
        )
        exported = sheets.append_vacancies(matched_this_run)
        for item in exported:
            db.mark_exported_sheets(item["source"], item["external_id"])

    stats = db.get_stats(settings.min_score)
    logger.info(
        "=== Готово! В базе: %d | Отправлено в TG: %d | В очереди на досыл: %d ===",
        stats["total"],
        stats["sent_to_telegram"],
        stats["queued"],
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
