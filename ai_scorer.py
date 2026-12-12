"""AI-скоринг вакансий и генерация короткого черновика письма с хуком через Google Gemini."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from google import genai
from google.genai import types

from sources.base import Vacancy

logger = logging.getLogger(__name__)


@dataclass
class ScoreResult:
    score: int
    summary: str
    pros: str
    cons: str
    cover_letter: str


SYSTEM_PROMPT = """Ты — точный карьерный AI-аналитик и копирайтер откликов.
Твоя задача: внимательно прочитать ПОЛНОЕ описание вакансии, строго оценить совпадение с профилем кандидата и (если оценка >= 55) написать короткий, бьющий в цель черновик сопроводительного письма с хуком в первой фразе.

Верни СТРОГО валидный JSON со следующими полями:
{
  "score": целое число от 0 до 100,
  "summary": "1-2 коротких предложения: конкретная суть задач и ключевой стек",
  "pros": "что точно совпадает с опытом кандидата (до 160 символов)",
  "cons": "нюансы или чего может не хватать (до 160 символов)",
  "cover_letter": "короткое письмо от первого лица (3-4 предложения, ~350-500 знаков) с хуком в начале; для score < 55 верни пустую строку"
}

ПРАВИЛА ОЦЕНКИ (score):
- Строго проверяй ГЕОГРАФИЮ: офис/гибрид НЕ в Новосибирске (Москва, СПб и др.) без удалёнки -> сразу score <= 20! Удалёнка подходит из любого города/страны.
- Строго проверяй ЗАРПЛАТУ И ЗАНЯТОСТЬ: если зарплата не указана — балл НЕ снижать! Если явно указан потолок ниже 55-60 тыс. ₽ за месяц или это разовая копеечная подработка — score <= 25.
- Техспец онлайн-школ (GetCourse) и чистый PHP-бэкенд (Laravel/Symfony) -> score <= 25.
- НО! WordPress/PHP-вёрстка и Администратор/Контент-менеджер сайта (включая Битрикс, WordPress, Tilda) -> ХОРОШО ПОДХОДЯТ (score 60-85)!
- 75-100: отличное попадание (вёрстка HTML/CSS/SCSS, сайты под ключ, Tilda/WordPress, админ/контент сайта, веб-мастер, интегратор API/CRM/ботов/n8n, AI-автоматизатор, промпт-инженер, вайбкодинг, Telegram-боты или веб-разработка с Cursor/Claude/Lovable).
- 55-74: хорошее рабочее совпадение (Junior/младший фронтенд без жёсткого сеньорного React, смежные задачи по сайтам, интеграциям, AI-контенту и автоматизации).
- 0-35: не подходит (классический Middle/Senior React/TS/Vue/Angular без AI-инструментов, чужой город без удалёнки, другой язык разработки).

ПРАВИЛА ДЛЯ ЧЕРНОВИКА ПИСЬМА (cover_letter):
1. ОБЪЁМ И СТРУКТУРА: строго 3–4 плотных предложения (350–500 знаков), один компактный текст без воды, удобно копировать с телефона.
2. ХУК В 1-М ПРЕДЛОЖЕНИИ: начни НЕ со скучного «Здравствуйте, меня заинтересовала вакансия», а с живого, цепляющего хука прямо по конкретной задаче, продукту или боли компании из текста этой вакансии (покажи с первой секунды, что прочитал их описание).
3. ЧЕСТНЫЙ ОПЫТ ПО ДЕЛУ (2–3-е предложения):
   - Никакого пафоса, хвастовства и преувеличений! СТРОГО ЗАПРЕЩЕНЫ слова и фразы: «глубоко», «глубокая экспертиза», «последние годы в AI», «многолетний опыт в Python/AI», «уникальный опыт», «философия разработки», «готов усилить вашу команду», «прошу рассмотреть мою кандидатуру».
   - Подбирай факты из резюме ровно под задачи ЭТОЙ вакансии:
     * если вакансия про сайты / вёрстку / CMS / администрирование / контент — опирайся на 7+ лет коммерческого опыта с сайтами под ключ (HTML5/CSS3/SCSS, адаптив, WordPress, Tilda, правка шаблонов, формы/API) и ускорение работы через нейросети;
     * если вакансия про AI / автоматизацию / ботов / интеграции / промпты — пиши скромно, но уверенно через практику: «За плечами 7+ лет коммерческой разработки сайтов (поэтому всегда проверяю и докручиваю код после ИИ руками), а сейчас активно собираю на практике рабочие AI-инструменты, ботов 24/7, парсеры и связки по API/JSON с помощью Cursor, Claude и Gemini».
4. КОНЦОВКА (последнее короткое предложение): готов обсудить задачу + «При желании покажу пару готовых рабочих проектов». НИКАКИХ ссылок в тексте письма!
"""


class AIScorer:
    def __init__(self, api_key: str, model: str, profile: str) -> None:
        self.api_key = api_key
        self.model = model
        self.profile = profile
        self.client = genai.Client(api_key=api_key) if api_key else None

    def score_vacancy(self, vacancy: Vacancy) -> ScoreResult:
        if not self.client:
            return ScoreResult(
                score=50,
                summary="AI отключён (не задан GEMINI_API_KEY).",
                pros="—",
                cons="Требуется ключ GEMINI_API_KEY для оценки.",
                cover_letter="",
            )

        user_prompt = (
            f"ПРОФИЛЬ КАНДИДАТА:\n{self.profile}\n\n"
            f"ВАКАНСИЯ:\n"
            f"Источник: {vacancy.source}\n"
            f"Название: {vacancy.title}\n"
            f"Компания: {vacancy.company}\n"
            f"Зарплата: {vacancy.salary}\n"
            f"Формат/локация: {vacancy.location}\n"
            f"Полное описание:\n{vacancy.description[:3000]}"
        )

        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        temperature=0.35,
                        response_mime_type="application/json",
                    ),
                )
                raw = (response.text or "").strip()
                parsed = json.loads(raw)
                score = max(0, min(100, int(parsed.get("score", 0))))
                return ScoreResult(
                    score=score,
                    summary=str(parsed.get("summary") or "").strip()[:400],
                    pros=str(parsed.get("pros") or "").strip()[:250],
                    cons=str(parsed.get("cons") or "").strip()[:250],
                    cover_letter=str(parsed.get("cover_letter") or "").strip()[:1200],
                )
            except Exception as exc:
                last_err = exc
                is_rate_limit = "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc)
                wait = 20 if is_rate_limit else attempt * 3
                logger.warning(
                    "Gemini ошибка (попытка %d/3) для '%s': %s. Пауза %dс...",
                    attempt,
                    vacancy.title[:50],
                    "лимит запросов (429)" if is_rate_limit else exc,
                    wait,
                )
                time.sleep(wait)

        logger.error("Не удалось оценить вакансию '%s': %s", vacancy.title[:50], last_err)
        return ScoreResult(
            score=0,
            summary=f"Ошибка AI-анализа: {last_err}",
            pros="",
            cons="",
            cover_letter="",
        )
