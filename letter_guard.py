"""Программный стоп-фильтр честности писем (LetterGuard), очистка стиля и детектор «без ИИ / кодовое слово»."""

from __future__ import annotations

import re

EDITOR_REWRITE_PROMPT = """Ты строгий редактор-корректор откликов на вакансии.
Тебе дали черновик письма и точный список нарушений.
Исправь ВСЕ нарушения и верни СТРОГО валидный JSON-объект:
{
  "cover_letter": "исправленный отклик в ОДНУ строку без переносов"
}

ЖЁСТКИЕ ТРЕБОВАНИЯ:
1. Письмо строго в ОДНУ строку без переносов строк.
2. Объём 4-5 коротких простых предложений без воды и нейрослопа.
3. ВСЕГДА начинай ровно с фразы «Здравствуйте, прочитал вакансию».
4. Последнее предложение коротко сообщает о готовности выполнить тестовое задание (например, «Готов выполнить тестовое задание.»).
5. НИКАКИХ тире (—, –, пробельный дефис), двоеточий (:), точек с запятой (;), списков и ссылок. Обычный дефис допустим только внутри составных слов вроде «веб-сайты» или «HTML-вёрстка».
6. Не упоминай названия ИИ-сервисов, WordPress, Tilda, портфолио, кейсы, дежурные концовки про связь («пишите», «на связи», «если актуально», «обсудим детали»).
7. Не выдумывай коммерческий опыт на React, Python, Django, Vue или Angular.
"""

_COMMON_LLM_TYPOS = (
    (re.compile(r"\bдоводжу\b", re.IGNORECASE), "довожу"),
    (re.compile(r"\bприветсвую\b", re.IGNORECASE), "приветствую"),
    (re.compile(r"\bверстальшик", re.IGNORECASE), "верстальщик"),
)

_HUMAN_ANSWER_PATTERNS = (
    re.compile(r"(?:без\s+(?:ии|ai|chatgpt|gpt|нейросет\w*))", re.IGNORECASE),
    re.compile(r"(?:не\s+используй\w*\s+(?:ии|ai|нейросет\w*|chatgpt|gpt))", re.IGNORECASE),
    re.compile(r"(?:отклик\w*\s+(?:от|с)\s+(?:ии|ai|нейросет\w*))", re.IGNORECASE),
    re.compile(r"(?:кодов\w+\s+слов\w*[^.!?\n]{0,40})", re.IGNORECASE),
    re.compile(r"(?:секретн\w+\s+слов\w*[^.!?\n]{0,40})", re.IGNORECASE),
    re.compile(r"(?:начн\w+\s+отклик\s+со\s+слов\w*[^.!?\n]{0,40})", re.IGNORECASE),
    re.compile(r"(?:в\s+начале\s+отклика\s+напиш\w*[^.!?\n]{0,40})", re.IGNORECASE),
)

_BANNED_BRAND_RULES = (
    ("Упомянут запрещённый ИИ-сервис", re.compile(r"\b(?:claude|cursor|chatgpt|gpt|gemini|lovable|v0|copilot)\b", re.IGNORECASE)),
    ("Упомянута запрещённая CMS", re.compile(r"\b(?:wordpress|wp|вордпресс|tilda|тильд\w*)\b", re.IGNORECASE)),
)

_BANNED_PORTFOLIO_RE = re.compile(
    r"(?:портфолио|кейс\w*|покажу\s+проект\w*|готовые\s+проект\w*)", re.IGNORECASE
)

_BANNED_SLOP_RULES = (
    "за плечами",
    "7+ лет",
    "более 7 лет",
    "с удовольствием помогу",
    "готов помочь с масштабн",
    "глубокая экспертиза",
    "уникальный опыт",
    "усилить вашу команду",
    "прошу рассмотреть мою кандидатуру",
    "буду рад стать частью",
    "прозрачные бизнес-процессы",
)

_BANNED_CTA_PHRASES = (
    "если актуально",
    "на связи",
    "го на связь",
    "обсудим детали",
    "буду рад пообщаться",
    "готов обсудить",
    "свяжитесь со мной",
    "жду ответа",
)

_URL_RE = re.compile(r"(?:https?://|github\.com|t\.me/)", re.IGNORECASE)

_COMMERCIAL_STACK_OVERCLAIM_RE = re.compile(
    r"коммерческ\w+\s+опыт\w*[^.]{0,30}\b(?:react|python|django|vue|angular)\b",
    re.IGNORECASE,
)


def vacancy_requires_human_answer(description: str) -> str:
    """Возвращает найденный фрагмент требования «без ИИ» или кодового слова, либо пустую строку."""
    text = re.sub(r"\s+", " ", str(description or "")).strip()
    if not text:
        return ""
    for pat in _HUMAN_ANSWER_PATTERNS:
        m = pat.search(text)
        if m:
            start = max(0, m.start() - 15)
            end = min(len(text), m.end() + 25)
            snippet = text[start:end].strip(" .,;:-")
            return snippet[:100]
    return ""


def clean_cover_letter(text: str) -> str:
    """Нормализует отклик: исправляет частые опечатки LLM, одна строка без тире, двоеточий и точек с запятой."""
    cleaned = str(text or "")
    for pat, repl in _COMMON_LLM_TYPOS:
        cleaned = pat.sub(repl, cleaned)
    cleaned = re.sub(r"[\r\n]+", " ", cleaned)
    cleaned = re.sub(r"\s*[—–]\s*", ", ", cleaned)
    cleaned = re.sub(r"\s+-\s+", ", ", cleaned)
    cleaned = re.sub(r"\s*[:;]\s*", ", ", cleaned)
    cleaned = re.sub(r"\s+([,.!?])", r"\1", cleaned)
    cleaned = re.sub(r",\s*,+", ", ", cleaned)
    cleaned = re.sub(r"\.\s*,", ". ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def detect_cover_letter_violations(letter: str, vacancy_description: str = "") -> list[str]:
    """Детерминированно проверяет отклик на формат, штампы, запрещённые бренды, ссылки и выдуманный опыт."""
    del vacancy_description  # зарезервировано для контекстных проверок
    text = str(letter or "").strip()
    if not text:
        return ["Пустой текст отклика"]

    low = text.lower().replace("ё", "е")
    violations: list[str] = []

    if not low.startswith("здравствуйте, прочитал вакансию"):
        violations.append("Отклик обязан начинаться ровно с фразы «Здравствуйте, прочитал вакансию»")

    if "тестов" not in low:
        violations.append("В конце должно быть короткое упоминание готовности выполнить тестовое задание")

    sentences = [s.strip() for s in re.split(r"[.!?]+", text) if s.strip()]
    if not (3 <= len(sentences) <= 6):
        violations.append(f"Нужно 4–5 коротких предложений (сейчас {len(sentences)})")

    for label, pat in _BANNED_BRAND_RULES:
        m = pat.search(text)
        if m:
            violations.append(f"{label}: «{m.group(0)}»")

    m_port = _BANNED_PORTFOLIO_RE.search(text)
    if m_port:
        violations.append(f"Запрещено упоминать портфолио или кейсы: «{m_port.group(0)}»")

    for phrase in _BANNED_SLOP_RULES:
        if phrase in low:
            violations.append(f"Запрещённый штамп/нейрослоп: «{phrase}»")

    for phrase in _BANNED_CTA_PHRASES:
        if phrase in low:
            violations.append(f"Запрещённая дежурная концовка про связь: «{phrase}»")

    if _URL_RE.search(text):
        violations.append("Запрещены любые ссылки в тексте отклика")

    m_over = _COMMERCIAL_STACK_OVERCLAIM_RE.search(text)
    if m_over:
        violations.append(f"Ложное заявление о коммерческом опыте в чужом стеке: «{m_over.group(0)}»")

    return violations
