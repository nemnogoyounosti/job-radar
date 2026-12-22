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
import random
import re
import time
from dataclasses import dataclass

import requests
from google import genai
from google.genai import types

from letter_guard import (
    EDITOR_REWRITE_PROMPT,
    clean_cover_letter,
    detect_cover_letter_violations,
)
from sources.base import Vacancy

logger = logging.getLogger(__name__)

BATCH_SIZE = 6
RPM_DELAY_SEC = 4.2
FALLBACK_GEMINI_MODELS = ("gemini-3.5-flash-lite",)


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
- Техспец онлайн-школ (GetCourse), WordPress / WP, чистый PHP-бэкенд (Laravel/Symfony/Yii), сеньоры/лиды/старшие/архитекторы (Senior, Lead, Старший, Middle+, Архитектор), маркетологи/SMM/менеджеры маркетплейсов/бизнес-аналитики/бизнес-ассистенты и любые ДИЗАЙНЕРЫ (графический, веб-дизайнер, UI/UX, дизайнер креативов, моушн-дизайнер) -> score <= 20.
- Видеомонтажёры, SEO/GEO-специалисты, продакт/проджект-менеджеры (включая стажёров Product Manager, Business Analysis, Business Development, Operations Assistant), сценаристы чат-ботов без разработки, SMM/контент-менеджеры соцсетей (кросспостинг, вёрстка постов для VK/Telegram), а также посты-дайджесты/подборки из нескольких вакансий -> score <= 25.
- Если внизу передан блок «ЖИВАЯ ОБРАТНАЯ СВЯЗЬ ОТ КАНДИДАТА» (его реальные 👍 Подходит и 👎 Не подходит) — ОБЯЗАТЕЛЬНО ориентируйся на него как на главный критерий вкуса кандидата!
- НО! Администратор/Контент-менеджер сайта (кроме WordPress), HTML/CSS-вёрстка и интеграции -> ХОРОШО ПОДХОДЯТ (score 60-85)!
- 75-100: отличное попадание (вёрстка HTML/CSS/SCSS, сайты, админ/контент сайта, веб-мастер, интегратор API/CRM/ботов/n8n, AI-автоматизатор, промпт-инженер, вайбкодинг, Telegram-боты или веб-разработка с ИИ).
- 55-74: хорошее рабочее совпадение (Junior/младший фронтенд без жёсткого сеньорного React, смежные задачи по сайтам, интеграциям, AI-контенту и автоматизации).
- 0-35: не подходит (классический Middle/Senior React/TS/Vue/Angular без AI-инструментов, чужой город без удалёнки, другой язык разработки).

Верни ровно по одному объекту в массиве items для КАЖДОГО входного item_id без пропусков.
"""

COVER_LETTER_PROMPT = """Ты помогаешь реальному специалисту написать короткий, живой, человеческий отклик на вакансию.
Письмо должно читаться так, будто его за 2 минуты написал адекватный человек-практик, а НЕ нейросеть.

Верни СТРОГО валидный JSON-объект:
{
  "cover_letter": "короткий простой отклик от первого лица в ОДНУ строку без переносов (4-5 коротких предложений, ~300-480 знаков)"
}

ОБЯЗАТЕЛЬНАЯ СТРУКТУРА КАЖДОГО ПИСЬМА:
1. ВСЕГДА начинай ровно с фразы «Здравствуйте, прочитал вакансию» (после неё можно сразу продолжить первое предложение по сути роли).
2. Следующие 2–3 коротких предложения показывают, что ты реально понимаешь, о чём речь в вакансии, и спокойно, без воды объясняют, чем именно ты можешь быть полезен (опирайся на 1–2 конкретные задачи из описания и свой практический опыт простым человеческим языком).
3. Последнее предложение коротко сообщает о готовности выполнить тестовое задание (например, «Готов выполнить тестовое задание.» или «Готов на тестовое.»). Никакой воды вроде «если актуально, пишите, обсудим детали».

ЖЁСТКИЕ ЗАПРЕТЫ (нарушение = брак):
1. НИКОГДА не называй конкретные названия ИИ-сервисов и редакторов (ЗАПРЕЩЕНЫ: Claude, Cursor, ChatGPT, GPT, Gemini, Lovable, v0, Copilot), а также НИКОГДА не упоминай WordPress, WP, Вордпресс, Tilda, Тильда в тексте письма. Если нужно упомянуть нейросети, пиши просто «ИИ» или «нейросети».
2. НИ СЛОВА про портфолио, кейсы и показ проектов (ЗАПРЕЩЕНЫ: «покажу проекты», «готовые проекты», «портфолио», «кейсы», «при желании покажу»). Если спросят, кандидат сам скинет.
3. ЗАПРЕЩЕНЫ шаблонные фразы и нейрослоп:
   - «За плечами...», «7+ лет коммерческого опыта», «более 7 лет опыта»
   - «Готов помочь с масштабной...», «С удовольствием помогу...», «Готов обсудить задачу»
   - «глубоко», «глубокая экспертиза», «уникальный опыт», «философия разработки», «готов усилить вашу команду», «прошу рассмотреть мою кандидатуру», «буду рад стать частью команды», «выстроить прозрачные бизнес-процессы».
4. НИКАКИХ тире (`—`, `–`, ` - `), двоеточий (`:`), точек с запятой (`;`) и списков! Используй только обычные точки и запятые. Обычный дефис допустим лишь внутри составных слов вроде «веб-сайты» или «HTML-вёрстка».
5. НИКАКИХ переносов строк и абзацев! Весь текст строго в одну строку сплошным текстом.
6. НИКАКИХ дежурных концовок про связь («если актуально, напишите», «на связи», «го на связь», «обсудим детали», «буду рад пообщаться», «свяжитесь со мной», «жду ответа») и НИКАКИХ ссылок. В конце только простая готовность на тестовое.

КАК ПИСАТЬ (4–5 коротких простых предложений без воды):
- Тон спокойный, простой и человеческий, без канцелярита, официоза и тяжёлых конструкций.
- Следуй заданному ниже УГЛУ ПОДАЧИ, чтобы формулировки в середине не звучали под копирку.
- Опирайся на конкретику из описания вакансии, своими словами покажи понимание задач.
- Про свой опыт говори естественно и коротко («давно работаю с вебом и вёрсткой», «на практике собираю сайты, ботов и автоматизации», «умею руками проверять и доводить код до рабочего состояния»).
"""

LETTER_ANGLES = (
    "УГОЛ ПОДАЧИ: Начни с «Здравствуйте, прочитал вакансию», в следующем предложении своими словами назови главную задачу роли, затем в 1–2 предложениях объясни свой полезный опыт и закончи фразой о готовности на тестовое.",
    "УГОЛ ПОДАЧИ: Начни с «Здравствуйте, прочитал вакансию», сразу по делу отметь, что понимаешь стек и рабочий процесс из описания, коротко скажи, какие похожие задачи уже закрывал руками, и закончи готовностью выполнить тестовое.",
    "УГОЛ ПОДАЧИ: Начни с «Здравствуйте, прочитал вакансию», сделай акцент на аккуратности и том, что руками проверяешь результат и доводишь его до ума, свяжи это с конкретной задачей компании и закончи готовностью на тестовое.",
    "УГОЛ ПОДАЧИ: Начни с «Здравствуйте, прочитал вакансию», зайди через снятие конкретной рутины или технической задачи для команды, коротко укажи чем можешь быть полезен с первого дня, и закончи готовностью пройти тестовое.",
    "УГОЛ ПОДАЧИ: Начни с «Здравствуйте, прочитал вакансию», в простом разговорном тоне подтверди понимание требований по сайтам, ботам или автоматизации, упомяни как подключаешь нейросети для скорости без потери качества, и закончи готовностью на тестовое.",
)


def _parse_json_lenient(raw: str) -> dict | None:
    """Парсит JSON, снимая возможную markdown-обёртку ```json ... ``` от резервных моделей."""
    text = (raw or "").strip()
    if not text:
        return None
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if m:
        text = m.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


_clean_cover_letter = clean_cover_letter


class AIScorer:
    def __init__(
        self,
        api_key: str = "",
        model: str = "gemini-3.5-flash-lite",
        profile: str = "",
        feedback_likes: list[dict] | None = None,
        feedback_dislikes: list[dict] | None = None,
        api_keys: list[str] | None = None,
        mistral_api_key: str = "",
        mistral_model: str = "mistral-small-latest",
        groq_api_key: str = "",
        groq_model: str = "llama-3.3-70b-versatile",
    ) -> None:
        keys: list[str] = []
        for raw in list(api_keys or []) + ([api_key] if api_key else []):
            for part in str(raw or "").replace(",", "\n").splitlines():
                k = part.strip()
                if k and k not in keys:
                    keys.append(k)
        self.api_keys = keys
        self.api_key = keys[0] if keys else ""
        self.model = model
        self.profile = profile
        self.feedback_likes = feedback_likes or []
        self.feedback_dislikes = feedback_dislikes or []
        self._clients = [genai.Client(api_key=k) for k in keys]
        self._key_idx = 0
        self._last_call_ts: float = 0.0

        self._fallback_providers: list[dict[str, str]] = []
        if mistral_api_key.strip():
            self._fallback_providers.append(
                {
                    "name": "Mistral",
                    "url": "https://api.mistral.ai/v1/chat/completions",
                    "api_key": mistral_api_key.strip(),
                    "model": mistral_model or "mistral-small-latest",
                }
            )
        if groq_api_key.strip():
            self._fallback_providers.append(
                {
                    "name": "Groq",
                    "url": "https://api.groq.com/openai/v1/chat/completions",
                    "api_key": groq_api_key.strip(),
                    "model": groq_model or "llama-3.3-70b-versatile",
                }
            )
        self._disabled_providers: set[str] = set()

    @property
    def client(self) -> genai.Client | None:
        if not self._clients:
            return None
        return self._clients[self._key_idx]

    @property
    def has_ai(self) -> bool:
        return bool(self._clients or self._fallback_providers)

    def _build_feedback_block(self) -> str:
        """Формирует компактный блок реальных оценок 👍/👎 кандидата для самообучения ИИ."""
        if not self.feedback_likes and not self.feedback_dislikes:
            return ""
        lines = ["ЖИВАЯ ОБРАТНАЯ СВЯЗЬ ОТ КАНДИДАТА (главный ориентир вкуса):"]
        if self.feedback_likes:
            lines.append("👍 ПОДХОДИТ (такие вакансии оценивай выше):")
            for item in self.feedback_likes[:15]:
                summary = str(item.get("summary") or "").strip()[:140]
                company = str(item.get("company") or "").strip()
                comp_part = f" ({company})" if company else ""
                sum_part = f" — {summary}" if summary else ""
                lines.append(
                    f"- {item.get('title', '')}{comp_part} | {item.get('location', '')} | {item.get('salary', '')}{sum_part}"
                )
        if self.feedback_dislikes:
            lines.append("👎 НЕ ПОДХОДИТ (похожие роли, уровни или форматы оценивай <= 25):")
            for item in self.feedback_dislikes[:15]:
                summary = str(item.get("summary") or "").strip()[:140]
                company = str(item.get("company") or "").strip()
                comp_part = f" ({company})" if company else ""
                sum_part = f" — {summary}" if summary else ""
                lines.append(
                    f"- {item.get('title', '')}{comp_part} | {item.get('location', '')} | {item.get('salary', '')}{sum_part}"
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

    def _call_openai_compat_json(
        self,
        provider: dict[str, str],
        system_prompt: str,
        user_prompt: str,
        label: str,
        temperature: float = 0.3,
    ) -> dict | None:
        """Вызывает резервный OpenAI-совместимый API (Mistral / Groq) со строгим JSON-ответом."""
        name = provider["name"]
        payload = {
            "model": provider["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json",
        }

        for attempt in range(1, 3):
            try:
                resp = requests.post(provider["url"], json=payload, headers=headers, timeout=45)
                if resp.status_code in (401, 402, 403):
                    logger.warning(
                        "%s [%s]: HTTP %d — отключаю провайдера на этот запуск.",
                        name,
                        label,
                        resp.status_code,
                    )
                    self._disabled_providers.add(name)
                    return None
                if resp.status_code in (429, 503):
                    wait = 4 * attempt
                    logger.warning(
                        "%s [%s]: HTTP %d (попытка %d/2). Пауза %dс...",
                        name,
                        label,
                        resp.status_code,
                        attempt,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                if not resp.ok:
                    logger.warning("%s [%s]: HTTP %d: %s", name, label, resp.status_code, resp.text[:160])
                    return None
                data = resp.json()
                content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
                parsed = _parse_json_lenient(content)
                if parsed is not None:
                    return parsed
                logger.warning("%s [%s]: не удалось распарсить JSON-ответ.", name, label)
                return None
            except Exception as exc:
                logger.warning("%s [%s] сетевой сбой (попытка %d/2): %s", name, label, attempt, exc)
                if attempt < 2:
                    time.sleep(3)
        return None

    def _call_json(self, system_prompt: str, user_prompt: str, label: str, temperature: float = 0.3) -> dict | None:
        """Каскадный запрос JSON: Gemini (с ротацией ключей) -> резервный Mistral -> резервный Groq."""
        if not self.has_ai:
            return None

        # 1. Основной провайдер: Gemini (3 попытки, ротация ключей при 429/401/403)
        if self._clients:
            attempts_chain = [self.model, self.model, self.model]
            last_err: Exception | None = None
            for attempt, active_model in enumerate(attempts_chain, start=1):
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
                    parsed = _parse_json_lenient(response.text or "")
                    if parsed is not None:
                        return parsed
                    raise ValueError("Пустой или невалидный JSON от Gemini")
                except Exception as exc:
                    last_err = exc
                    err_str = str(exc)
                    is_overload = "503" in err_str or "UNAVAILABLE" in err_str
                    is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str
                    is_auth_err = "401" in err_str or "403" in err_str
                    if (is_rate_limit or is_auth_err) and len(self._clients) > 1:
                        self._key_idx = (self._key_idx + 1) % len(self._clients)
                        logger.warning(
                            "Gemini [%s]: ошибка %s — переключаюсь на резервный ключ #%d/%d...",
                            label,
                            "429" if is_rate_limit else "401/403",
                            self._key_idx + 1,
                            len(self._clients),
                        )
                        time.sleep(1.5)
                        continue
                    wait = (3 * attempt) if is_overload else ((6 * attempt) if is_rate_limit else (2 * attempt))
                    logger.warning(
                        "Gemini сбой [%s | %s] (попытка %d/%d): %s. Пауза %dс...",
                        label,
                        active_model,
                        attempt,
                        len(attempts_chain),
                        "перегрузка сервера (503)" if is_overload else ("лимит (429)" if is_rate_limit else exc),
                        wait,
                    )
                    time.sleep(wait)

            logger.error("Gemini недоступен после %d попыток [%s]: %s", len(attempts_chain), label, last_err)

        # 2. Резервные провайдеры: Mistral -> Groq
        for provider in self._fallback_providers:
            name = provider["name"]
            if name in self._disabled_providers:
                continue
            logger.info("Переключаюсь на резервный LLM-провайдер %s (%s) [%s]...", name, provider["model"], label)
            parsed = self._call_openai_compat_json(provider, system_prompt, user_prompt, label, temperature)
            if parsed is not None:
                return parsed

        return None

    def score_batch(self, batch: list[Vacancy]) -> list[ScoreResult]:
        """Фаза 1: пакетно оценивает до 6 вакансий за 1 запрос к Gemini."""
        if not batch:
            return []
        if not self.has_ai:
            return [
                ScoreResult(
                    score=50,
                    summary="AI отключён (не заданы ключи Gemini/Mistral/Groq).",
                    pros="—",
                    cons="Требуется GEMINI_API_KEY, MISTRAL_API_KEY или GROQ_API_KEY.",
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
        """Фаза 2: генерирует живой, неповторяющийся черновик письма для каждой подходящей вакансии."""
        if not self.has_ai:
            return ""

        angle = random.choice(LETTER_ANGLES)
        user_prompt = (
            f"{angle}\n\n"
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
        for retry in range(2):
            parsed = self._call_json(
                system_prompt=COVER_LETTER_PROMPT,
                user_prompt=user_prompt,
                label=f"letter({vacancy.title[:35]})",
                temperature=0.72,
            )
            if isinstance(parsed, dict):
                for key in ("cover_letter", "letter", "text", "message"):
                    val = clean_cover_letter(str(parsed.get(key) or ""))
                    if len(val) >= 40:
                        violations = detect_cover_letter_violations(val, vacancy.description)
                        if violations:
                            logger.info(
                                "LetterGuard [%s]: найдено нарушений (%d), запускаю редактора...",
                                vacancy.title[:35],
                                len(violations),
                            )
                            fix_prompt = (
                                f"ЧЕРНОВИК:\n{val}\n\n"
                                f"НАРУШЕНИЯ (исправь все):\n- " + "\n- ".join(violations) + "\n\n"
                                f"ВАКАНСИЯ:\n{vacancy.title} ({vacancy.company})\n"
                                f"{(vacancy.description or '')[:1500]}"
                            )
                            fixed_parsed = self._call_json(
                                system_prompt=EDITOR_REWRITE_PROMPT,
                                user_prompt=fix_prompt,
                                label=f"editor({vacancy.title[:30]})",
                                temperature=0.35,
                            )
                            if isinstance(fixed_parsed, dict):
                                for fkey in ("cover_letter", "letter", "text", "message"):
                                    fval = clean_cover_letter(str(fixed_parsed.get(fkey) or ""))
                                    if len(fval) >= 40:
                                        return fval[:1100]
                        return val[:1100]
            if retry == 0:
                time.sleep(3)
        return ""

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
        if matched_indices and self.has_ai:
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
