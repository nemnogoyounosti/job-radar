"""AI-скоринг вакансий и генерация черновика сопроводительного письма через Google Gemini."""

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


SYSTEM_PROMPT = """Ты — карьерный AI-аналитик и технический рекрутер.
Твоя задача: оценить, насколько вакансия подходит кандидату по его профилю, и написать короткое, живое сопроводительное письмо без воды и штампов.

Верни СТРОГО валидный JSON со следующими полями:
{
  "score": целое число от 0 до 100 (насколько вакансия подходит кандидату),
  "summary": "1-2 коротких предложения: суть вакансии и ключевой стек",
  "pros": "что хорошо совпадает с профилем кандидата (до 150 символов)",
  "cons": "чего может не хватать или на что обратить внимание (до 150 символов)",
  "cover_letter": "персональное сопроводительное письмо от первого лица (3-5 предложений, живой честный тон без канцелярита и пафоса)"
}

ПРАВИЛА ДЛЯ СОПРОВОДИТЕЛЬНОГО ПИСЬМА (cover_letter):
- Пиши живо, по-человечески и честно, без пафосных штампов («глубокая экспертиза», «уникальный опыт», «готов усилить вашу команду», «философия разработки», «прошу рассмотреть мою кандидатуру»).
- Чётко разделяй опыт: 7+ лет коммерческого опыта — именно в вёрстке и создании сайтов (HTML/CSS/WordPress/Tilda/поддержка сайтов), а в Python, ботах и AI-автоматизациях — не «глубокая экспертиза» и не многолетний стаж, а уверенная практика: уже сам собираю, отлаживаю и довожу до стабильной работы реальные AI-инструменты и ботов.
- НЕ вставляй никаких ссылок (включая GitHub) в текст письма.
- В конце письма (если это уместно под вакансию) естественно предложи: «При желании могу показать пару готовых рабочих проектов как портфолио».

Шкала оценки (строго соблюдай ЖЁСТКИЕ ПРАВИЛА ОТБОРА из профиля кандидата!):
- 75-100: отличное попадание (вёрстка HTML/CSS/Tilda/WordPress, администратор/контент-менеджер сайта, веб-мастер, AI-автоматизация, Telegram-боты или AI-assisted/вайбкодинг разработка)
- 55-74: хорошее и смежное совпадение, стоит показать кандидату (разработка/поддержка сайтов и веб-приложений, либо вакансии с незнакомыми фреймворками, где приветствуется работа через AI-инструменты)
- 36-54: слабое совпадение
- 0-35: НЕ ПОДХОДИТ — классический React / TypeScript / Vue / Angular без упоминания AI-инструментов/вайбкодинга, строгий Senior/Lead, полиграфия/печать, другой стек (Java, C#, 1C, PHP, Go, QA, рекрутинг и т.п.)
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
            f"Описание:\n{vacancy.description[:2200]}"
        )

        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = self.client.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        temperature=0.3,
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
