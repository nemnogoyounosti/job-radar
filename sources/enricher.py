"""Параллельная подгрузка полного текста описания вакансий перед AI-скорингом.

В поисковой выдаче hh.ru, Зарплата.ру, SuperJob, Работа.ру и Geekjob отдают
только заголовок или короткий сниппет (100–200 символов). Этот модуль параллельно
догружает полный текст со страницы вакансии для кандидатов на AI-анализ, чтобы:
1. Точно проверить наличие удалёнки / Новосибирска до траты квоты Gemini;
2. Дать нейросети все реальные требования и задачи компании для честной оценки и хука в письме.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

from sources.base import Vacancy

logger = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
}

ARCHIVED_MARKERS = (
    "вакансия убрана в архив",
    "вакансия в архиве",
    "вакансия закрыта",
    "вакансия снята с публикации",
    "вакансия неактивна",
    "вакансия перемещена в архив",
    "vacancy is archived",
)


def _clean_text(text: str, max_len: int = 3000) -> str:
    cleaned = re.sub(r"[ \t]+", " ", text or "")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:max_len]


def _enrich_single(vac: Vacancy) -> Vacancy:
    """Подгружает полное описание одной вакансии, если текущее описание короткое или шаблонное."""
    src = vac.source.split(":")[0]
    # В Telegram, Habr RSS и Getmatch JSON уже сразу лежит полный текст
    if src in ("tg", "habr", "getmatch") and len(vac.description or "") >= 300:
        return vac
    if not vac.url.startswith("http"):
        return vac

    try:
        resp = requests.get(vac.url, headers=HEADERS, timeout=10)
        if resp.status_code in (404, 410):
            vac.raw_meta["is_archived"] = True
            return vac
        if not resp.ok:
            return vac
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception as exc:
        logger.debug("Enrich (%s) не удался для %s: %s", src, vac.url, exc)
        return vac

    page_low = soup.get_text(" ", strip=True).lower()
    if any(marker in page_low for marker in ARCHIVED_MARKERS):
        vac.raw_meta["is_archived"] = True
        return vac

    for tag in soup(["script", "style", "noscript", "svg", "footer", "nav", "header"]):
        tag.decompose()

    full_desc = ""
    extra_format = ""

    if src in ("hh", "zarplata"):
        desc_el = soup.find(attrs={"data-qa": "vacancy-description"})
        if desc_el:
            full_desc = desc_el.get_text("\n", strip=True)
        fmt_parts = []
        for qa in (
            "work-formats-text",
            "vacancy-view-work-schedule",
            "vacancy-view-employment-mode",
            "vacancy-experience",
        ):
            el = soup.find(attrs={"data-qa": qa})
            if el:
                fmt_parts.append(el.get_text(" ", strip=True))
        if fmt_parts:
            extra_format = " | ".join(fmt_parts)

    elif src == "geekjob":
        desc_el = (
            soup.select_one("#vacancy-description")
            or soup.select_one(".vacancy-description")
            or soup.select_one("article")
            or soup.select_one("main")
        )
        if desc_el:
            full_desc = desc_el.get_text("\n", strip=True)

    elif src == "superjob":
        # Пытаемся достать описание и реальную компанию со страницы SuperJob
        comp_el = soup.find("a", href=re.compile(r"/clients/"))
        if comp_el:
            comp_name = comp_el.get_text(" ", strip=True)
            if len(comp_name) >= 2 and vac.company.startswith("См."):
                vac.company = comp_name[:100]
        main_el = soup.find("main") or soup.find("article") or soup.body
        if main_el:
            full_desc = main_el.get_text("\n", strip=True)

    elif src == "rabota":
        desc_el = (
            soup.find(attrs={"itemprop": "description"})
            or soup.select_one(".vacancy-card__description")
            or soup.find("article")
            or soup.find("main")
        )
        if desc_el:
            full_desc = desc_el.get_text("\n", strip=True)
        comp_el = soup.find(attrs={"itemprop": "hiringOrganization"}) or soup.find("a", href=re.compile(r"/company/"))
        if comp_el:
            comp_name = comp_el.get_text(" ", strip=True)
            if len(comp_name) >= 2 and vac.company.startswith("См."):
                vac.company = comp_name[:100]

    cleaned = _clean_text(full_desc)
    if len(cleaned) > len(vac.description or ""):
        if extra_format:
            vac.description = _clean_text(f"Условия/формат: {extra_format}\n\n{cleaned}")
            if ("удал" in extra_format.lower() or "remote" in extra_format.lower()) and "удал" not in vac.location.lower():
                vac.location = f"{vac.location} (Удалённо)"
        else:
            vac.description = cleaned

    return vac


def is_vacancy_archived(url: str) -> bool:
    """Повторно проверяет веб-страницу вакансии перед отправкой в Telegram на статус архива/удаления."""
    if not url or not url.startswith("http") or "t.me/" in url:
        return False
    try:
        resp = requests.get(url, headers=HEADERS, timeout=8)
        if resp.status_code in (404, 410):
            return True
        if not resp.ok:
            return False
        soup = BeautifulSoup(resp.text, "html.parser")
        page_low = soup.get_text(" ", strip=True).lower()
        return any(marker in page_low for marker in ARCHIVED_MARKERS)
    except Exception as exc:
        logger.debug("Проверка архива не удалась для %s: %s", url, exc)
        return False


def enrich_vacancies(vacancies: list[Vacancy], max_workers: int = 6) -> list[Vacancy]:
    """Параллельно обогащает список вакансий полными текстами со страниц источников."""
    if not vacancies:
        return vacancies

    enriched: list[Vacancy] = list(vacancies)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_idx = {pool.submit(_enrich_single, vac): idx for idx, vac in enumerate(enriched)}
        for fut in as_completed(future_to_idx):
            idx = future_to_idx[fut]
            try:
                enriched[idx] = fut.result()
            except Exception as exc:
                logger.debug("Ошибка enrich worker [%d]: %s", idx, exc)

    return enriched
