"""Двухфазный AI-скоринг вакансий и генерация черновиков писем с хуком через Google Gemini.

Фаза 1 (батч-скоринг по 6 вакансий за 1 запрос): быстро и экономно оценивает пачку вакансий
(0–100, суть, плюсы, нюансы), не тратя токены на письма для неподходящих вариантов.
Фаза 2 (только для score >= min_score): отдельным сфокусированным запросом пишет короткий
черновик письма (3–4 предложения) с живым хуком по полному тексту описания компании.
При сетевом сбое / лимите API помечает результат ai_error=True, чтобы вакансия не сгорела в БД.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

from sources.base import Vacancy

logger = logging.getLogger(__name__)

BATCH_SIZE = 6
RPM_DELAY_SEC = 4.2
FALLBACK_GEMINI_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash")


@dataclass
class ScoreResult:
    score: int
    summary: str
    pros: str
    cons: str
    cover_letter: str = ""
    ai_error: bool = False


BATCH_SCORING_PROMPT = """Ты — точный карьерный AI-аналитик.
Оцени КАЖДУЮ вакансию из переданного списка на совпадение с профилем кандидата.

Верни СТРОГО валидный JSON-объект следующей структуры:
{
  "items": [
    {
      "item_id": "строковый ID вакансии из входного списка",
      "score": целое число от 0 до 100,
      "summary": "1-2 коротких предложения: суть задач и реальный стек (до 240 символов)",
      "pros": "что точно совпадает с опытом кандидата (до 160 символов)",
      "cons": "нюансы или чего не хватает (до 160 символов)"
    }
  ]
}

ПРАВИЛА ОЦЕНКИ (score):
- Строго проверяй ГЕОГРАФИЮ: офис или гибрид НЕ в Новосибирске/Академгородке (Москва, СПб и др.) без возможности полной удалёнки -> сразу score <= 20! Удалёнка подходит из любого города и любой страны.
- Строго проверяй ЗАРПЛАТУ И ЗАНЯТОСТЬ: если зарплата не указана — балл НЕ снижать! Если явно указана сумма или потолок ниже 60 тыс. ₽ за месяц (включая «от 50 000 ₽» или < 650 USD / < 330 тыс. KZT) или это разовая копеечная подработка — score <= 25.
- Техспец онлайн-школ (GetCourse), чистый PHP-бэкенд (Laravel/Symfony/Yii), сеньоры/лиды/старшие/архитекторы (Senior, Lead, Старший, Middle+, Архитектор), маркетологи/SMM/менеджеры маркетплейсов/бизнес-аналитики/бизнес-ассистенты и любые ДИЗАЙНЕРЫ (графический, веб-дизайнер, UI/UX, дизайнер креативов, моушн-дизайнер) -> score <= 20.
- Если внизу передан блок «ЖИВАЯ ОБРАТНАЯ СВЯЗЬ ОТ КАНДИДАТА» (его реальные 👍 Подходит и 👎 Не подходит) — ОБЯЗАТЕЛЬНО ориентируйся на него как на главный критерий вкуса кандидата!
- НО! WordPress/PHP-вёрстка и Администратор/Контент-менеджер сайта (включая Битрикс, WordPress, Tilda) -> ХОРОШО ПОДХОДЯТ (score 60-85)!
- 75-100: отличное попадание (вёрстка HTML/CSS/SCSS, сайты под ключ, Tilda/WordPress, админ/контент сайта, веб-мастер, интегратор API/CRM/ботов/n8n, AI-автоматизатор, промпт-инженер, вайбкодинг, Telegram-боты или веб-разработка с Cursor/Claude/Lovable).
- 55-74: хорошее рабочее совпадение (Junior/младший фронтенд без жёсткого сеньорного React, смежные задачи по сайтам, интеграциям, AI-контенту и автоматизации).
- 0-35: не подходит (классический Middle/Senior React/TS/Vue/Angular без AI-инструментов, чужой город без удалёнки, другой язык разработки).

Верни ровно по одному объекту в массиве items для КАЖДОГО входного item_id без пропусков.
"""

COVER_LETTER_PROMPT = """Ты — сильный копирайтер откликов для IT/Digital-кандидата.
Напиши короткий, живой и честный черновик сопроводительного письма от первого лица под конкретную вакансию.

Верни СТРОГО валидный JSON-объект:
{
  "cover_letter": "короткое письмо от первого лица (3-4 плотных предложения, ~350-500 знаков)"
}

ПРАВИЛА ДЛЯ ПИСЬМА:
1. ОБЪЁМ: строго 3–4 плотных предложения (350–500 знаков), один компактный абзац без воды — чтобы удобно копировать с телефона.
2. ХУК В 1-М ПРЕДЛОЖЕНИИ: начни НЕ со скучного «Здравствуйте, меня заинтересовала вакансия», а с живого захода сразу в конкретную задачу, продукт или боль компании из полного описания вакансии (покажи, что прочитал их текст).
3. ЧЕСТНЫЙ ОПЫТ БЕЗ ПАФОСА (2–3-е предложения):
   - СТРОГО ЗАПРЕЩЕНЫ слова и штампы: «глубоко», «глубокая экспертиза», «последние годы в AI», «многолетний опыт в Python/AI», «уникальный опыт», «философия разработки», «готов усилить вашу команду», «прошу рассмотреть мою кандидатуру».
   - Подбирай факты из профиля ровно под задачи ЭТОЙ вакансии:
     * если вакансия про сайты / вёрстку / CMS / администрирование / контент — опирайся на 7+ лет коммерческого опыта с сайтами под ключ (HTML5/CSS3/SCSS, адаптив, WordPress, Tilda, правка шаблонов, формы/API) и ускорение задач через нейросети;
     * если вакансия про AI / автоматизацию / ботов / интеграции / промпты — пиши скромно, но уверенно через практику: «За плечами 7+ лет коммерческой разработки сайтов (поэтому всегда проверяю и докручиваю код после ИИ руками), а сейчас активно собираю на практике рабочие AI-инструменты, ботов 24/7, парсеры и связки по API/JSON с помощью Cursor, Claude и Gemini».
4. КОНЦОВКА (последнее короткое предложение): готов обсудить задачу + «При желании покажу пару готовых рабочих проектов». НИКАКИХ ссылок в тексте письма!
"""


class AIScorer:
    def __init__(
        self,
        api_key: str,
        model: str,
        profile: str,
        feedback_likes: list[dict] | None = None,
        feedback_dislikes: list[dict] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.profile = profile
        self.feedback_likes = feedback_likes or []
        self.feedback_dislikes = feedback_dislikes or []
        self.client = genai.Client(api_key=api_key) if api_key else None
        self._last_call_ts: float = 0.0

    def _build_feedback_block(self) -> str:
        """Формирует компактный блок реальных оценок 👍/👎 кандидата для самообучения ИИ."""
        if not self.feedback_likes and not self.feedback_dislikes:
            return ""
        lines = ["ЖИВАЯ ОБРАТНАЯ СВЯЗЬ ОТ КАНДИДАТА (главный ориентир вкуса):"]
        if self.feedback_likes:
            lines.append("👍 ПОДХОДИТ (такие вакансии оценивай выше):")
            for item in self.feedback_likes[:8]:
                lines.append(
                    f"- {item.get('title', '')} | {item.get('location', '')} | {item.get('salary', '')}"
                )
        if self.feedback_dislikes:
            lines.append("👎 НЕ ПОДХОДИТ (похожие роли, уровни или форматы оценивай <= 25):")
            for item in self.feedback_dislikes[:8]:
                lines.append(
                    f"- {item.get('title', '')} | {item.get('location', '')} | {item.get('salary', '')}"
                )
        return "\n".join(lines)

    def _respect_rate_limit(self) -> None:
        """Держит вежливую паузу между запросами к бесплатному тарифу Gemini (15 RPM)."""
        if not self.client:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if self._last_call_ts > 0 and elapsed < RPM_DELAY_SEC:
            time.sleep(RPM_DELAY_SEC - elapsed)

    def _candidate_models(self) -> list[str]:
        """Возвращает цепочку моделей (основная + бесплатные fallback-модели Gemini на случай 503/429)."""
        chain = [self.model]
        for fb in FALLBACK_GEMINI_MODELS:
            if fb not in chain:
                chain.append(fb)
        return chain

    def _call_json(self, system_prompt: str, user_prompt: str, label: str, temperature: float = 0.3) -> dict | None:
        """Выполняет запрос к Gemini со строгим JSON-ответом и автопереключением на fallback-модель при 503/429."""
        if not self.client:
            return None

        models_chain = self._candidate_models()
        last_err: Exception | None = None
        for attempt, active_model in enumerate(models_chain[:3], start=1):
            self._respect_rate_limit()
            try:
                self._last_call_ts = time.monotonic()
                response = self.client.models.generate_content(
                    model=active_model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=temperature,
                        response_mime_type="application/json",
                    ),
                )
                raw = (response.text or "").strip()
                return json.loads(raw)
            except Exception as exc:
                last_err = exc
                err_str = str(exc)
                is_overload = "503" in err_str or "UNAVAILABLE" in err_str
                is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str
                next_hint = f" -> переключение на {models_chain[attempt]}" if attempt < min(3, len(models_chain)) else ""
                wait = 2 if is_overload else (6 if is_rate_limit else attempt * 2)
                logger.warning(
                    "Gemini сбой [%s | %s] (попытка %d/3): %s%s. Пауза %dс...",
                    label,
                    active_model,
                    attempt,
                    "перегрузка сервера (503)" if is_overload else ("лимит (429)" if is_rate_limit else exc),
                    next_hint,
                    wait,
                )
                time.sleep(wait)

        logger.error("Все модели Gemini недоступны после 3 попыток [%s]: %s", label, last_err)
        return None

    def score_batch(self, batch: list[Vacancy]) -> list[ScoreResult]:
        """Фаза 1: пакетно оценивает до 6 вакансий за 1 запрос к Gemini."""
        if not batch:
            return []
        if not self.client:
            return [
                ScoreResult(
                    score=50,
                    summary="AI отключён (не задан GEMINI_API_KEY).",
                    pros="—",
                    cons="Требуется ключ GEMINI_API_KEY для оценки.",
                )
                for _ in batch
            ]

        blocks = [f"ПРОФИЛЬ КАНДИДАТА:\n{self.profile}"]
        fb_block = self._build_feedback_block()
        if fb_block:
            blocks.append(fb_block)
        blocks.append("СПИСОК ВАКАНСИЙ ДЛЯ ОЦЕНКИ:")
        for idx, vac in enumerate(batch):
            blocks.append(
                f"=== ITEM_ID: {idx} ===\n"
                f"Источник: {vac.source}\n"
                f"Название: {vac.title}\n"
                f"Компания: {vac.company}\n"
                f"Зарплата: {vac.salary}\n"
                f"Формат/локация: {vac.location}\n"
                f"Описание:\n{(vac.description or '')[:1900]}"
            )

        parsed = self._call_json(
            system_prompt=BATCH_SCORING_PROMPT,
            user_prompt="\n\n".join(blocks),
            label=f"batch({len(batch)})",
            temperature=0.25,
        )
        if not parsed or not isinstance(parsed.get("items"), list):
            return [
                ScoreResult(score=0, summary="", pros="", cons="", ai_error=True)
                for _ in batch
            ]

        by_id: dict[str, dict] = {}
        for item in parsed["items"]:
            if isinstance(item, dict) and "item_id" in item:
                by_id[str(item["item_id"]).strip()] = item

        results: list[ScoreResult] = []
        for idx in range(len(batch)):
            item = by_id.get(str(idx))
            if not item:
                results.append(ScoreResult(score=0, summary="", pros="", cons="", ai_error=True))
                continue
            score = max(0, min(100, int(item.get("score", 0))))
            results.append(
                ScoreResult(
                    score=score,
                    summary=str(item.get("summary") or "").strip()[:400],
                    pros=str(item.get("pros") or "").strip()[:250],
                    cons=str(item.get("cons") or "").strip()[:250],
                )
            )
        return results

    def generate_cover_letter(self, vacancy: Vacancy, scored: ScoreResult) -> str:
        """Фаза 2: генерирует короткий черновик письма с хуком только для подходящей вакансии."""
        if not self.client:
            return ""

        user_prompt = (
            f"ПРОФИЛЬ КАНДИДАТА:\n{self.profile}\n\n"
            f"ВАКАНСИЯ (оценка совпадения {scored.score}/100):\n"
            f"Название: {vacancy.title}\n"
            f"Компания: {vacancy.company}\n"
            f"Зарплата: {vacancy.salary}\n"
            f"Формат/локация: {vacancy.location}\n"
            f"Краткая суть: {scored.summary}\n"
            f"Сильные совпадения: {scored.pros}\n"
            f"Полное описание вакансии:\n{(vacancy.description or '')[:3000]}"
        )
        parsed = self._call_json(
            system_prompt=COVER_LETTER_PROMPT,
            user_prompt=user_prompt,
            label=f"letter({vacancy.title[:35]})",
            temperature=0.35,
        )
        if not parsed:
            return ""
        return str(parsed.get("cover_letter") or "").strip()[:1100]

    def evaluate_vacancies(self, vacancies: list[Vacancy], min_score: int = 55) -> list[ScoreResult]:
        """Полный 2-фазный конвейер: батч-оценка всех -> генерация писем только для score >= min_score."""
        if not vacancies:
            return []

        all_results: list[ScoreResult] = []
        total_batches = (len(vacancies) + BATCH_SIZE - 1) // BATCH_SIZE

        for b_idx in range(total_batches):
            chunk = vacancies[b_idx * BATCH_SIZE : (b_idx + 1) * BATCH_SIZE]
            logger.info(
                "Фаза 1 (батч %d/%d, %d шт.): оценка совпадения...",
                b_idx + 1,
                total_batches,
                len(chunk),
            )
            all_results.extend(self.score_batch(chunk))

        matched_indices = [
            i for i, res in enumerate(all_results) if not res.ai_error and res.score >= min_score
        ]
        if matched_indices and self.client:
            logger.info(
                "Фаза 2: генерация персональных черновиков с хуком для %d подходящих вакансий...",
                len(matched_indices),
            )
            for pos, idx in enumerate(matched_indices, start=1):
                vac = vacancies[idx]
                logger.info("  [письмо %d/%d] %s (%s, %d/100)", pos, len(matched_indices), vac.title[:50], vac.source, all_results[idx].score)
                all_results[idx].cover_letter = self.generate_cover_letter(vac, all_results[idx])

        return all_results

    def score_vacancy(self, vacancy: Vacancy, min_score: int = 55) -> ScoreResult:
        """Оценка одной вакансии (удобно для точечных тестов)."""
        return self.evaluate_vacancies([vacancy], min_score=min_score)[0]
