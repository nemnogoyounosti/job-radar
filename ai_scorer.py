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
- Строго проверяй ГЕОГРАФИЮ: удалёнка подходит из любого города и любой страны; офис или гибрид подходит ТОЛЬКО в Новосибирске/Академгородке/Бердске/Кольцово. Офис или гибрид в Москве, Санкт-Петербурге и других городах без полной удалёнки -> сразу score <= 20! (Кандидат НЕ готов к переезду.)
- Строго проверяй ЗАРПЛАТУ И ЗАНЯТОСТЬ: если зарплата не указана — балл НЕ снижать! Если явно указана сумма или потолок ниже 60 тыс. ₽ за месяц (включая «от 50 000 ₽» или < 650 USD / < 330 тыс. KZT) или это разовая копеечная подработка — score <= 25.
- ГЛАВНЫЙ ПРИОРИТЕТ КАНДИДАТА (score 70-98): любые вакансии верстальщика, HTML-верстальщика, разработчика/программиста сайтов, веб-разработчика, веб-мастера, Tilda, администратора или контент-менеджера сайта (кроме WordPress), а также Frontend / Web вакансии, ЕСЛИ в заголовке или описании упоминаются HTML, CSS или вёрстка — ДАЖЕ ЕСЛИ в требованиях указаны JavaScript, React, Vue, TypeScript или CMS (Битрикс, ModX и др.)! НЕ занижай балл за наличие JS/React/Vue/TS, если в вакансии есть HTML или вёрстка — кандидат разберётся сам!
- JUNIOR FRONTEND / СТАЖИРОВКИ (score 50-75): Junior Frontend / Младший Frontend / Стажёр Frontend / Intern Frontend (без Senior/Lead/Middle+ и без тяжёлого бэкенда) -> ставь оценку 50-75 ДАЖЕ ЕСЛИ в описании нет явного слова HTML или вёрстка!
- ЧИСТЫЕ MIDDLE/SENIOR SPA БЕЗ ВЁРСТКИ (score <= 25): чистые Middle/Senior React / TypeScript / Vue / Angular / Next.js SPA-вакансии БЕЗ акцента на HTML или вёрстку -> сразу score <= 25! Кандидат полностью убрал React и TypeScript из резюме.
- ИСКЛЮЧЕНИЯ ИЗ ВЁРСТКИ (score <= 20): email-вёрстка (верстальщик email-писем), связка «дизайнер-верстальщик», любые чистые дизайнеры (UI/UX, графический, веб-дизайнер, моушн), полиграфия (книги, журналы, альбомы), вёрстка карточек для маркетплейсов (WB/Ozon) и WordPress / WP.
- Также score <= 20: техспец онлайн-школ (GetCourse), 1С, сеньоры/лиды/старшие/ведущие/архитекторы (Senior, Lead, Старший, Ведущий, Архитектор), QA/тестировщики, маркетологи, SMM, SEO, аналитики, продакты/проджекты, видеомонтажёры, продажи и посты-дайджесты/чужие резюме.
- БЭКЕНД ДАЖЕ С HTML (score <= 15): если в заголовке или описании требуется бэкенд-разработка (PHP-разработчик, Backend, Laravel, Yii, Yii2, Symfony, Django, Node.js, Java, C#, Go, C++, серверный код/БД) — сразу score <= 15, ДАЖЕ ЕСЛИ в вакансии указаны HTML, CSS или вёрстка! Исключение: студийный «Веб-разработчик» или «Верстальщик», где основа работы — вёрстка по Figma и базовый JS с небольшими правками на PHP без Laravel/Yii/Symfony.
- ХОРОШО ПОДХОДЯТ (score 55-85): несложные Telegram-боты на Python, парсеры, скрипты автоматизации, интеграции таблиц/CRM/n8n и AI-assisted/вайбкодинг вакансии без сеньорного энтерпрайз-бэкенда.
- Если внизу передан блок «ЖИВАЯ ОБРАТНАЯ СВЯЗЬ ОТ КАНДИДАТА» (его реальные 👍 Подходит и 👎 Не подходит) — ориентируйся на него как на важный критерий вкуса кандидата!

Верни ровно по одному объекту в массиве items для КАЖДОГО входного item_id без пропусков.
"""

COVER_LETTER_PROMPT = """Ты пишешь короткий, честный, простой человеческий отклик от лица верстальщика и веб-разработчика Евгения СТРОГО по его реальному резюме.
Текст должен звучать так, будто обычный живой парень-верстальщик сам написал 4 простых предложения с клавиатуры за минуту, БЕЗ единого ИИ-оборота и БЕЗ хвастовства тем, в чём он не спец!

Верни СТРОГО валидный JSON-объект:
{
  "cover_letter": "простой честный отклик от первого лица в ОДНУ строку без переносов (строго 3-4 коротких простых предложения, НЕ больше 4, ~220-360 знаков)"
}

КАРТА ЧЕСТНОСТИ НАВЫКОВ ЕВГЕНИЯ (ПИСАТЬ СТРОГО ПО НЕЙ, ЗАПРЕЩЕНО ВРАТЬ):
- Реальный большой опыт руками (основа): адаптивная, кроссбраузерная и Pixel Perfect вёрстка сайтов и лендингов по макетам из Figma, HTML5, CSS3, SCSS, БЭМ, Flexbox, CSS Grid, базовый чистый JavaScript для интерфейсов (модалки, аккордеоны, слайдеры, меню, валидация форм, карты, виджеты, подключение библиотек), работа в готовых сборках Gulp и npm, оптимизация графики SVG и WebP, правки, перенос и поддержка сайтов, Git.
- С помощью нейросетей (подавать спокойно и честно, без хвастовства): ускоряет типовую вёрстку, разбирается с незнакомыми задачами на JS и собирает небольшие пет-проекты (веб-инструменты, Telegram-боты на Python, парсеры), обязательно проверяя код руками.
- В чём НЕ спец и что полностью убрано из резюме (СТРОГО ЗАПРЕЩЕНО приписывать): React, TypeScript, Vue, Angular, Node.js, Webpack, REST API, Fetch, ESLint, Tilda, WordPress, email-вёрстка, Pug, Twig, облачные инфраструктуры, DevOps, серверы, микросервисы, архитектура БД, ML/RAG.

ОБЯЗАТЕЛЬНАЯ СТРУКТУРА (строго 3–4 коротких простых предложения по 8–14 слов, НЕ больше 4!):
1. Первое предложение: ВСЕГДА начинай ровно со слов «Здравствуйте, прочитал вакансию» и сразу добавь конкретный короткий хук по реальной задаче или проекту компании из описания (чтобы было видно, что вакансию читали, а не слали шаблон).
2. 1–2 коротких простых предложения по делу: чем конкретно будешь полезен СТРОГО по своему реальному резюме, без пафоса, хвастовства и преувеличений:
   - Если вакансия про вёрстку, сайты, фронтенд или администрирование сайта: опирайся на свой главный реальный опыт (адаптивная и Pixel Perfect вёрстка страниц по макетам Figma на HTML, CSS, SCSS, БЭМ, базовый JS для форм и интерактива, работа в Gulp, правки, перенос и поддержка сайтов). Если в вакансии с HTML упоминаются React, Vue или TypeScript, НЕ ври что ты в них разбираешься или работаешь с ними, опирайся только на ручную вёрстку и базовый UI-JavaScript.
   - Если вакансия про Telegram-ботов, парсеры или автоматизацию: НЕ ври что ты облачный архитектор, скажи просто, что основная база у тебя в вебе и сайтах, а ботов на Python, парсеры и связки с таблицами или сервисами собираешь на практике с помощью нейросетей и проверяешь код руками.
3. Последнее (3-е или 4-е) предложение: коротко о готовности сделать тестовое задание (например, «Готов выполнить тестовое задание.» или «Готов сделать тестовое.»), БЕЗ обещаний сроков вроде «за 1-2 дня» или «за пару дней».

ПРИМЕР ТОГО, КАК ПИСАТЬ КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО (ЭТО ИИ-БРАК И ВРАНЬЁ!):
ПЛОХО: «Много работаю с REST API, вебхуками и интеграциями, а также постоянно внедряю ИИ-инструменты для автоматизации рутинных задач и настройки агентов. Хорошо понимаю облачные инфраструктуры и умею быстро разбираться в новых процессах без лишней раскачки.» — НИКОГДА так не пиши! Кандидат НЕ спец в облачных инфраструктурах и НЕ говорит такими канцелярскими штампами!

ЖЁСТКИЕ ЗАПРЕТЫ (нарушение = брак):
1. НИКОГДА не приписывай кандидату опыт или работу с React, TypeScript, Vue, Angular, Node.js, Webpack, REST API, Fetch, ESLint, Pug, Twig, email-вёрсткой, облачными инфраструктурами, DevOps, микросервисами, архитектурой БД, ML/RAG, а также коммерческий многолетний опыт на Python.
2. ЗАПРЕЩЕНЫ любые ИИ-штампы и корпоративная вода: «без лишней раскачки», «рутинных задач», «постоянно внедряю», «ИИ-инструменты», «современных инструментов», «отлично понимаю стек», «рабочий процесс из описания», «большой практический опыт», «довожу продукты до релиза», «сквозную систему», «за плечами», «7+ лет», «глубокая экспертиза», «усилить вашу команду», «с первого дня».
3. НЕ называй конкретные бренды ИИ (Claude, Cursor, ChatGPT, GPT, Gemini, Lovable, v0, Copilot, DeepSeek, OpenAI, Anthropic, Perplexity, Windsurf, Grok, Mistral), WordPress, WP, Tilda.
4. НИКАКИХ фраз про отправку портфолио и примеров работ («скину портфолио», «пришлю примеры работ», «покажу ссылки», «кейсы») и НИКАКИХ обещаний сроков («1-2 дня», «за 1-2 дня», «за пару дней», «день-два», «за сутки»).
5. НИКАКИХ тире (—, –, пробельный дефис), двоеточий (:), точек с запятой (;), списков, ссылок, пафоса и дежурных фраз про связь («если актуально, пишите», «на связи», «обсудим детали»).
6. НИКАКИХ переносов строк, строго одна строка сплошным текстом, не больше 4 предложений.
"""

LETTER_ANGLES = (
    "УГОЛ ПОДАЧИ: Строго 3–4 коротких предложения. Начни со «Здравствуйте, прочитал вакансию» и сразу добавь живой хук по главной задаче или продукту компании из описания, скажи что именно из этого давно делаешь руками по резюме, и закончи готовностью на тестовое без сроков и без портфолио.",
    "УГОЛ ПОДАЧИ: Строго 3–4 коротких предложения. Начни со «Здравствуйте, прочитал вакансию» с коротким хуком по конкретной детали из вакансии, честно опиши свой реальный опыт в вёрстке, правках сайтов или сборке ботов без пафоса, и закончи готовностью сделать тестовое без сроков.",
    "УГОЛ ПОДАЧИ: Строго 3–4 коротких предложения. Начни со «Здравствуйте, прочитал вакансию» с конкретным хуком по проекту из описания, сделай простой человеческий акцент на аккуратной адаптивной вёрстке и проверке кода руками, и закончи готовностью на тестовое без сроков и портфолио.",
    "УГОЛ ПОДАЧИ: Строго 3–4 коротких предложения. Начни со «Здравствуйте, прочитал вакансию» и короткого хука по задаче компании, спокойно скажи какую часть работы из описания возьмёшь на себя по реальному опыту, и закончи готовностью выполнить тестовое без сроков.",
    "УГОЛ ПОДАЧИ: Строго 3–4 коротких предложения. Начни со «Здравствуйте, прочитал вакансию» с живым хуком по их сайту или задачам, пиши максимально просто и по делу без громких слов, свяжи требования со своей практикой в HTML, CSS, базовом JS или простых скриптах, и закончи готовностью на тестовое без сроков.",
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
                        for edit_pass in range(2):
                            violations = detect_cover_letter_violations(val, vacancy.description)
                            if not violations:
                                break
                            logger.info(
                                "LetterGuard [%s] (проход %d/2): нарушений %d, запускаю редактора...",
                                vacancy.title[:35],
                                edit_pass + 1,
                                len(violations),
                            )
                            fix_prompt = (
                                f"ПРОФИЛЬ И КАРТА ЧЕСТНОСТИ КАНДИДАТА:\n{self.profile}\n\n"
                                f"ЧЕРНОВИК:\n{val}\n\n"
                                f"НАРУШЕНИЯ (исправь все до единого, пиши максимально просто без ИИ-штампов):\n- "
                                + "\n- ".join(violations)
                                + "\n\n"
                                f"ВАКАНСИЯ:\n{vacancy.title} ({vacancy.company})\n"
                                f"{(vacancy.description or '')[:1500]}"
                            )
                            fixed_parsed = self._call_json(
                                system_prompt=EDITOR_REWRITE_PROMPT,
                                user_prompt=fix_prompt,
                                label=f"editor{edit_pass + 1}({vacancy.title[:28]})",
                                temperature=0.3,
                            )
                            if isinstance(fixed_parsed, dict):
                                replaced = False
                                for fkey in ("cover_letter", "letter", "text", "message"):
                                    fval = clean_cover_letter(str(fixed_parsed.get(fkey) or ""))
                                    if len(fval) >= 40:
                                        val = fval
                                        replaced = True
                                        break
                                if not replaced:
                                    break
                            else:
                                break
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
