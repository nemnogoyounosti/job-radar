"""Загрузка настроек из .env и config.yaml."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass
class Settings:
    # Ключи из .env
    gemini_api_key: str
    gemini_model: str
    telegram_bot_token: str
    telegram_chat_id: str
    hh_access_token: str
    google_sheets_id: str
    google_credentials_json: str
    tz_offset_hours: int
    gemini_api_keys: list[str] = field(default_factory=list)
    mistral_api_key: str = ""
    mistral_model: str = "mistral-small-latest"
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"

    # Настройки из config.yaml
    queries: list[str] = field(default_factory=list)
    fulltext_queries: list[str] = field(default_factory=list)
    tg_keywords: list[str] = field(default_factory=list)
    stop_words: list[str] = field(default_factory=list)
    remote_only: bool = False
    min_salary_rub: int = 60000
    max_per_source: int = 90
    min_score: int = 55
    max_telegram_cards: int = 10
    max_ai_per_run: int = 45
    enabled_sources: dict[str, bool] = field(default_factory=dict)
    telegram_channels: list[str] = field(default_factory=list)
    profile: str = ""

    # Пути проекта
    db_path: Path = BASE_DIR / "vacancies.db"
    output_dir: Path = BASE_DIR / "output"
    logs_dir: Path = BASE_DIR / "logs"


def load_settings(config_path: Path | None = None) -> Settings:
    cfg_file = config_path or (BASE_DIR / "config.yaml")
    raw: dict[str, Any] = {}
    if cfg_file.exists():
        with cfg_file.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

    search_cfg = raw.get("search", {})
    scoring_cfg = raw.get("scoring", {})
    sources_cfg = raw.get("sources", {})

    raw_keys = os.getenv("GEMINI_API_KEYS", "") + "\n" + os.getenv("GEMINI_API_KEY", "")
    gemini_keys: list[str] = []
    for part in raw_keys.replace(",", "\n").splitlines():
        k = part.strip()
        if k and k not in gemini_keys:
            gemini_keys.append(k)

    settings = Settings(
        gemini_api_key=gemini_keys[0] if gemini_keys else "",
        gemini_api_keys=gemini_keys,
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        mistral_api_key=os.getenv("MISTRAL_API_KEY", "").strip(),
        mistral_model=os.getenv("MISTRAL_MODEL", "mistral-small-latest").strip() or "mistral-small-latest",
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile",
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        hh_access_token=os.getenv("HH_ACCESS_TOKEN", "").strip(),
        google_sheets_id=os.getenv("GOOGLE_SHEETS_ID", "").strip(),
        google_credentials_json=os.getenv("GOOGLE_CREDENTIALS_JSON", "google_credentials.json").strip(),
        tz_offset_hours=int(os.getenv("TZ_OFFSET_HOURS", "7")),
        queries=[str(q).strip() for q in search_cfg.get("queries", []) if str(q).strip()],
        fulltext_queries=[str(q).strip() for q in search_cfg.get("fulltext_queries", []) if str(q).strip()],
        tg_keywords=[str(k).strip().lower() for k in search_cfg.get("tg_keywords", []) if str(k).strip()],
        stop_words=[str(w).strip().lower() for w in search_cfg.get("stop_words", []) if str(w).strip()],
        remote_only=bool(search_cfg.get("remote_only", False)),
        min_salary_rub=int(search_cfg.get("min_salary_rub", 60000)),
        max_per_source=int(search_cfg.get("max_per_source", 90)),
        min_score=int(scoring_cfg.get("min_score", 55)),
        max_telegram_cards=int(scoring_cfg.get("max_telegram_cards", 10)),
        max_ai_per_run=int(scoring_cfg.get("max_ai_per_run", 45)),
        enabled_sources={k: bool(v) for k, v in sources_cfg.get("enabled", {}).items()},
        telegram_channels=[
            str(ch).strip().lstrip("@")
            for ch in sources_cfg.get("telegram_channels", [])
            if str(ch).strip()
        ],
        profile=str(raw.get("profile", "")).strip(),
    )

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    return settings
