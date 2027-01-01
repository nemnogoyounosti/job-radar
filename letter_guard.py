"""Программный стоп-фильтр честности писем (LetterGuard v2), анти-ИИ-слоп и детектор «без ИИ / кодовое слово»."""

from __future__ import annotations

import re

EDITOR_REWRITE_PROMPT = """Ты строгий редактор-чистильщик человеческих откликов на вакансии.
Тебе дали черновик письма, профиль кандидата (с Картой честности навыков) и точный список нарушений.
Перепиши черновик простым, живым языком обычного человека-практика без единого ИИ-штампа и верни СТРОГО валидный JSON:
{
  "cover_letter": "исправленный отклик в ОДНУ строку без переносов"
}

ЖЁСТКИЕ ТРЕБОВАНИЯ:
1. Письмо строго в ОДНУ строку без переносов строк, объём строго 3–4 коротких простых предложения (не больше 4), без воды и пафоса.
2. ВСЕГДА начинай ровно с фразы «Здравствуйте, прочитал вакансию» с коротким живым хуком по задаче из вакансии.
3. Последнее предложение коротко сообщает о готовности выполнить тестовое задание (например, «Готов выполнить тестовое задание.» или «Готов сделать тестовое.»), без обещаний сроков («1-2 дня», «за пару дней», «день-два»).
4. НИКОГДА не приписывай кандидату то, в чём он не спец или что убрано из резюме: запрещено писать про React, TypeScript, Vue, Angular, Node.js, Webpack, REST API, Fetch, ESLint, email-вёрстку, Pug, Twig, облачные инфраструктуры, микросервисы, DevOps, архитектуру, ML/RAG, а также запрещено врать «много работаю с вебхуками», «отлично понимаю ваш стек», «большой опыт в Python», «постоянно внедряю ИИ-инструменты и настраиваю агентов».
5. Опирайся ТОЛЬКО на реальную базу кандидата: адаптивная и Pixel Perfect вёрстка сайтов и страниц по макетам из Figma на HTML, CSS, SCSS и БЭМ, базовый UI-JavaScript (формы, модалки, слайдеры, меню), сборки Gulp и npm, правки и поддержка сайтов, а задачи на Python-ботах и парсерах подавай честно и просто (делаю с помощью нейросетей и проверяю код руками).
6. НИКАКИХ тире (—, –, пробельный дефис), двоеточий (:), точек с запятой (;), списков и ссылок. Обычный дефис допустим только внутри составных слов вроде «веб-сайты» или «HTML-вёрстка».
7. Запрещены любые названия ИИ-сервисов, WordPress, Tilda, обещания сроков («1-2 дня», «за пару дней», «день-два»), фразы про отправку портфолио/примеров работ/ссылок/кейсов («скину портфолио», «пришлю примеры работ»), дежурные концовки про связь («пишите», «на связи», «если актуально») и любой корпоративный ИИ-слоп («без лишней раскачки», «рутинных задач», «довожу продукты до релиза», «современных инструментов»).
"""

_COMMON_LLM_TYPOS = (
    (re.compile(r"\bдоводжу\b", re.IGNORECASE), "довожу"),
    (re.compile(r"\bприветсвую\b", re.IGNORECASE), "приветствую"),
    (re.compile(r"\bверстальшик", re.IGNORECASE), "верстальщик"),
    (re.compile(r"\bсо\s+стеклом\b", re.IGNORECASE), "со стеком"),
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
    ("Упомянут запрещённый ИИ-сервис", re.compile(r"\b(?:claude|cursor|chatgpt|gpt|gemini|lovable|v0|copilot|antigravity|deepseek|openai|anthropic|perplexity|windsurf|grok|mistral)\b", re.IGNORECASE)),
    ("Упомянута запрещённая CMS", re.compile(r"\b(?:wordpress|wp|вордпресс|tilda|тильд\w*)\b", re.IGNORECASE)),
)

_BANNED_PORTFOLIO_RE = re.compile(
    r"(?:портфолио|кейс\w*|покажу\s+проект\w*|готовые\s+проект\w*|скину\s+(?:пример\w*|работ\w*|ссылк\w*|проект\w*)|пришлю\s+(?:пример\w*|работ\w*|ссылк\w*|проект\w*)|отправлю\s+(?:пример\w*|работ\w*|ссылк\w*|проект\w*))",
    re.IGNORECASE,
)

_BANNED_TIMELINE_RE = re.compile(
    r"\b(?:1[\s–-]+2\s+дн\w*|один[\s–-]+два\s+дня|пар[уы]\s+дн\w*|день[\s–-]+два|за\s+сутки)\b",
    re.IGNORECASE,
)

# Корпоративный нейрослоп и канцелярские штампы, которые сразу выдают ИИ
_BANNED_SLOP_PHRASES = (
    "за плечами",
    "7+ лет",
    "более 7 лет",
    "более 8 лет",
    "с удовольствием помогу",
    "готов помочь с масштабн",
    "глубокая экспертиза",
    "глубоко понимаю",
    "уникальный опыт",
    "усилить вашу команду",
    "внести вклад",
    "прошу рассмотреть мою кандидатуру",
    "буду рад стать частью",
    "прозрачные бизнес-процессы",
    "без лишней раскачки",
    "рутинных задач",
    "рутинные задачи",
    "постоянно внедряю",
    "ии-инструмент",
    "ai-инструмент",
    "современных инструментов",
    "современные инструменты",
    "отлично понимаю стек",
    "рабочий процесс из описания",
    "большой практический опыт",
    "довожу продукты до релиза",
    "доводить продукты до релиза",
    "сквозную систему",
    "сквозные процессы",
    "быстро итерировать",
    "в совершенстве",
    "на гребне волны",
    "гарант качества",
    "с первого дня",
    "философия разработки",
    "меня заинтересовала",
)

# Ложные заявления об экспертизе, которой нет в резюме Евгения
_FAKE_EXPERTISE_PATTERNS = (
    (
        "Ложное заявление про облачные инфраструктуры / DevOps",
        re.compile(r"(?:облачн\w+\s+инфраструктур\w*|devops|kubernetes|k8s|микросервис\w*)", re.IGNORECASE),
    ),
    (
        "Преувеличение «много работаю с API / вебхуками / агентами»",
        re.compile(
            r"(?:много|давно|постоянно)\s+(?:работаю|занимаюсь|собираю|внедряю)[^.]{0,45}"
            r"(?:rest\s*api|вебхук\w*|webhook\w*|агент\w*|пайплайн\w*|интеграци\w*|автоматизаци\w*)",
            re.IGNORECASE,
        ),
    ),
    (
        "Преувеличение «уверенно владею / сильная база / коммерческий опыт» в чужом стеке",
        re.compile(
            r"(?:коммерческ\w+\s+опыт\w*|уверенн\w+\s+(?:владе\w*|опыт\w*|знани\w*)|сильн\w+\s+баз\w*|большой\s+опыт)"
            r"[^.]{0,45}\b(?:react|vue|angular|typescript|ts|python|fastapi|django|node\.?js|sql|rag|llm)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Ложная роль «проектирую архитектуру / архитектор»",
        re.compile(r"\b(?:архитектор\w*|проектир\w+\s+(?:всю\s+|сложн\w+\s+)?архитектур\w*)", re.IGNORECASE),
    ),
    (
        "ИИ-штамп «настройка/запуск агентов» как основной профессии",
        re.compile(r"(?:настройк\w+\s+агент\w*|запускаю\s+(?:ai|ии)[\s-]?агент\w*)", re.IGNORECASE),
    ),
    (
        "Упоминание вычищенного из резюме стека (React/TS/Vue/Node/Webpack/REST API и т.д.)",
        re.compile(
            r"(?:работаю|пишу|собираю|делаю|верстаю|владею|опыт|знаком|использую|разрабатываю|внедряю)"
            r"[^.]{0,45}\b(?:react|typescript|vue|angular|node\.?js|webpack|rest\s*api|fetch|eslint|pug|twig)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Упоминание email-вёрстки / вёрстки писем (убрано из резюме)",
        re.compile(r"(?:email[\s-]*в[её]рстк\w*|email[\s-]*пис\w*|в[её]рстк\w*\s+писем|html[\s-]*пис\w*)", re.IGNORECASE),
    ),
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
    """Детерминированно проверяет отклик на формат, ИИ-слоп, запрещённые бренды и выдуманный опыт."""
    del vacancy_description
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
    if not (3 <= len(sentences) <= 4):
        violations.append(f"Нужно строго 3–4 коротких простых предложения (не больше 4; сейчас {len(sentences)})")

    for label, pat in _BANNED_BRAND_RULES:
        m = pat.search(text)
        if m:
            violations.append(f"{label}: «{m.group(0)}»")

    m_port = _BANNED_PORTFOLIO_RE.search(text)
    if m_port:
        violations.append(f"Запрещено упоминать портфолио или примеры работ: «{m_port.group(0)}»")

    m_time = _BANNED_TIMELINE_RE.search(text)
    if m_time:
        violations.append(f"Запрещены обещания быстрых сроков: «{m_time.group(0)}»")

    for phrase in _BANNED_SLOP_PHRASES:
        if phrase in low:
            violations.append(f"ИИ-штамп/нейрослоп (перепиши простыми словами): «{phrase}»")

    for label, pat in _FAKE_EXPERTISE_PATTERNS:
        m = pat.search(text)
        if m:
            violations.append(f"{label} (найдено: «{m.group(0)}» — пиши строго по реальному резюме верстальщика!)")

    for phrase in _BANNED_CTA_PHRASES:
        if phrase in low:
            violations.append(f"Запрещённая дежурная концовка про связь: «{phrase}»")

    if _URL_RE.search(text):
        violations.append("Запрещены любые ссылки в тексте отклика")

    return violations
