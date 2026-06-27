import asyncio
from dataclasses import dataclass, field
from datetime import date, timedelta
import json
import logging
import re
import urllib.parse
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config import (
    BRAVE_SEARCH_API_KEY,
    BRAVE_SEARCH_URL,
    FACT_LOCK_REQUIRE_ALLOWED_ENTITY,
    FACT_LOCK_REMOVE_META_REASONING,
    JINA_FREE_READ_RESULTS,
    JINA_LUX_READ_RESULTS,
    JINA_READER_ENABLED,
    JINA_READER_MAX_CHARS,
    JINA_READER_URL,
    TAVILY_API_KEY,
    TAVILY_ADVANCED_CHUNKS_PER_SOURCE,
    TAVILY_INCLUDE_ANSWER,
    TAVILY_INCLUDE_RAW_CONTENT,
    TAVILY_RECOMMENDATION_SEARCH_DEPTH,
    TAVILY_SEARCH_URL,
    TAVILY_SEARCH_DEPTH,
    WEB_SEARCH_ENABLED,
    WEB_SEARCH_MAX_RESULTS,
    WEB_SEARCH_MODE,
    WEB_SEARCH_RECOMMENDATION_EXTRA_QUERIES,
    WEB_SEARCH_RECOMMENDATION_RESULTS,
    WEB_SEARCH_TIMEOUT_SEC,
)
from search_http import SearchHTTPError, http_get_json, http_get_text, http_post_json
from utils import bot_public_username, now_local

logger = logging.getLogger(__name__)


# HTTP helpers / exceptions

MODRINTH_SEARCH_URL = "https://api.modrinth.com/v2/search"
MODRINTH_PROJECT_URL = "https://api.modrinth.com/v2/project"


class SearchProviderError(Exception):
    pass


def default_http_headers(purpose: str = "search") -> dict[str, str]:
    return {"User-Agent": f"{bot_public_username()} {purpose}"}


# Safety, classification, and extraction markers

META_REASONING_PATTERNS = (
    "в современном моддинге",
    "обычно",
    "чаще всего",
    "как правило",
    "индустр",
    "экосистем",
    "рынок",
    "тенденц",
    "концепц",
    "понятие",
    "сообществ",
    "community",
    "ecosystem",
    "industry",
    "market",
    "trend",
    "usually",
    "often",
    "in general",
)

INTERNAL_LABEL_PATTERNS = (
    "fact-locked",
    "allowed entities",
    "allowed_entities",
    "selector mode",
    "allow-list",
    "allowlist",
    "validated graph",
    "verified graph",
    "validation",
)

NO_CONFIRMATION_PATTERNS = (
    "не нашёл",
    "не нашел",
    "нет подтвержд",
    "отсутствует информац",
    "не удалось подтверд",
    "не смог подтверд",
    "недостаточно подтвержд",
    "no confirmed",
    "no verification",
    "could not verify",
    "not enough verified",
)

GENERIC_ENTITY_NAMES = {
    "minecraft",
    "mods",
    "mod",
    "mc mods",
    "mc-mods",
    "curseforge",
    "modrinth",
    "forge",
    "fabric",
    "quilt",
    "neoforge",
    "api",
    "docs",
    "documentation",
    "reference",
    "developer",
    "developers",
    "guide",
    "guides",
    "manual",
    "download",
    "downloads",
    "projects",
    "project",
    "package",
    "packages",
    "search",
    "results",
    "latest",
    "stable",
    "release",
    "releases",
    "overview",
    "pricing",
    "products",
    "product",
    "software",
    "tools",
    "tool",
}

DEFAULT_RELATED_ITEMS_PER_ENTITY = 5
MAX_RELATED_ITEMS_PER_ENTITY = 10
DEFAULT_ADDONS_PER_MOD = DEFAULT_RELATED_ITEMS_PER_ENTITY
MAX_ADDONS_PER_MOD = MAX_RELATED_ITEMS_PER_ENTITY

STRICT_SEARCH_MARKERS = (
    "строго",
    "только официальные",
    "только подтверждённые",
    "только подтвержденные",
    "exact match",
    "verified only",
    "strict",
    "official only",
    "confirmed only",
)

RECOMMENDATION_MARKERS = (
    "посовет",
    "порекомендуй",
    "подбери",
    "топ",
    "список",
    "лучшие",
    "популярн",
    "альтернатив",
    "вариант",
    "подборк",
    "моды",
    "модов",
    "аддон",
    "плагины",
    "библиотек",
    "программ",
    "инструмент",
    "сервис",
    "сервисы",
    "систем",
    "приложен",
    "товар",
    "товары",
    "продукт",
    "продукты",
    "пакет",
    "пакеты",
    "фреймворк",
    "recommend",
    "best",
    "top",
    "list",
    "popular",
    "tools",
    "services",
    "systems",
    "apps",
    "applications",
    "products",
    "packages",
    "frameworks",
    "libraries",
    "papers",
    "articles",
    "studies",
    "smartphones",
    "phones",
    "laptops",
    "devices",
    "addons",
    "plugins",
    "mods",
)

CORE_RECALL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "minecraft_mods": (
        "Mekanism",
        "Create",
        "Applied Energistics 2",
        "Thermal Series",
        "Immersive Engineering",
    ),
    "java_libraries": (
        "Guava",
        "Jackson",
        "Gson",
        "JUnit",
        "Mockito",
        "SLF4J",
        "Logback",
        "Apache Commons",
        "Spring Framework",
        "Hibernate",
    ),
    "python_http_api": (
        "requests",
        "httpx",
        "aiohttp",
        "urllib3",
        "FastAPI",
        "Flask",
        "Django REST Framework",
        "pydantic",
        "openapi-python-client",
    ),
    "js_validation": (
        "zod",
        "yup",
        "joi",
        "valibot",
        "ajv",
        "superstruct",
    ),
    "rag_search_tools": (
        "SearXNG",
        "Meilisearch",
        "Typesense",
        "OpenSearch",
        "Elasticsearch",
        "Whoogle",
        "YaCy",
    ),
}

NEGATIVE_CLAIM_MARKERS = (
    "does not exist",
    "officially does not exist",
    "does not support",
    "no official files",
    "not released for",
    "there is no package",
    "не существует",
    "официально не существует",
    "не поддерживает",
    "версию пропустили",
    "такого пакета нет",
    "не выходил",
    "официальных файлов нет",
)

CONTRADICTION_MARKERS = (
    "you are wrong",
    "wrong",
    "actually",
    "check again",
    "search again",
    "it exists",
    "ты ошибся",
    "неправильно",
    "вообще-то",
    "это не так",
    "проверь еще раз",
    "проверь ещё раз",
    "иди в поиск",
    "ищи",
    "он существует",
)

LATEST_VERSION_MARKERS = (
    "latest version",
    "last version",
    "current version",
    "последняя версия",
    "ласт версия",
    "актуальная версия",
)

DEEP_CONTEXT_EXTRA_MARKERS = (
    "сравни",
    "сравнение",
    "compare",
    "comparison",
)

CONTEXT_RESET_MESSAGES = {
    "привет",
    "привет!",
    "здравствуй",
    "здравствуйте",
    "добрый день",
    "добрый вечер",
    "доброе утро",
    "хай",
    "hello",
    "hi",
    "hey",
}


# Internal state models

@dataclass
class DomainProfile:
    name: str
    markers: tuple[str, ...]
    seed_queries: tuple[str, ...]
    trusted_domains: tuple[str, ...] = ()


@dataclass
class SearchPlan:
    profile_name: str
    queries: list[str]
    include_domains: list[str] = field(default_factory=list)
    allow_unofficial_sources: bool = False
    candidate_pool_target: int = 0
    verified_candidates: list["CandidateVerification"] = field(default_factory=list)
    latest_versions: list["VersionResolution"] = field(default_factory=list)
    legacy_freshness: list["LegacyFreshnessResult"] = field(default_factory=list)
    verification_notes: list[str] = field(default_factory=list)


@dataclass
class WebSearchAugmentation:
    text: str
    query: str = ""
    fact_locked: bool = False
    search_mode: str = "normal"
    results: list[dict[str, str]] | None = None
    allowed_entities: set[str] | None = None
    search_plan: SearchPlan | None = None
    early_exit_text: str = ""


@dataclass
class SearchConstraints:
    profile_name: str
    raw_query: str
    requested_count: int = 0
    game_version: str = ""
    loader: str = ""
    language: str = ""
    package_ecosystem: str = ""


@dataclass
class VersionResolution:
    entity_name: str
    requested_game_version: str = ""
    language_version: str = ""
    platform: str = ""
    loader: str = ""
    package_ecosystem: str = ""
    latest_matching_version: str = ""
    release_date: str = ""
    source_url: str = ""
    all_matching_versions_sample: list[str] = field(default_factory=list)
    confidence: str = "low"
    notes: str = ""


@dataclass
class LegacyFreshnessWindow:
    cutoff_date: date
    upper_date: date | None = None


@dataclass
class LegacyFreshnessResult:
    entity_name: str
    requested_game_version: str
    requested_loader: str | None
    cutoff_date: date
    status: str
    latest_matching_artifact_version: str | None
    latest_matching_artifact_date: str | None
    source_url: str | None
    evidence_label: str
    notes: list[str]


@dataclass
class CandidateVerification:
    candidate_name: str
    exists: bool = False
    supports_constraints: bool = False
    trusted_source: str = ""
    source_title: str = ""
    source_url: str = ""
    source_snippet: str = ""
    confidence: str = "low"
    caveats: str = ""
    latest_version: VersionResolution | None = None

    @property
    def include_in_answer(self) -> bool:
        return self.exists and self.supports_constraints and bool(self.source_url)


# External JSON response schemas

class ModrinthSearchHit(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slug: str | None = None
    project_id: str | None = None
    title: str | None = None
    description: str | None = None
    downloads: int | float | None = None
    follows: int | float | None = None
    date_created: str | None = None
    score: int | float | str | None = None


class ModrinthVersion(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version_number: str | None = None
    date_published: str | None = None
    game_versions: list[str] = Field(default_factory=list)
    loaders: list[str] = Field(default_factory=list)


class NpmPackageMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    dist_tags: dict[str, str] = Field(default_factory=dict, alias="dist-tags")
    time: dict[str, str] = Field(default_factory=dict)


class PyPIReleaseFile(BaseModel):
    model_config = ConfigDict(extra="ignore")

    upload_time_iso_8601: str | None = None


class PyPIProjectInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version: str | None = None


class PyPIProjectMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")

    info: PyPIProjectInfo = Field(default_factory=PyPIProjectInfo)
    releases: dict[str, list[PyPIReleaseFile]] = Field(default_factory=dict)


# Domain profiles and search-planning configuration

DOMAIN_PROFILES: tuple[DomainProfile, ...] = (
    DomainProfile(
        name="minecraft_mods",
        markers=(
            "minecraft",
            "майнкрафт",
            "forge",
            "fabric",
            "neoforge",
            "quilt",
            "modrinth",
            "curseforge",
            "мод",
            "моды",
            "модов",
            "аддон",
            "плагин",
            "сборк",
        ),
        seed_queries=(
            "{query}",
            "{query} site:curseforge.com/minecraft/mc-mods",
            "{query} site:modrinth.com/mod",
            "{query} official CurseForge Modrinth",
            "{query} compatibility version official",
            "{query} addons extensions official CurseForge Modrinth",
            "{query} automation machinery energy logistics technology",
        ),
        trusted_domains=("curseforge.com", "modrinth.com"),
    ),
    DomainProfile(
        name="api_docs",
        markers=(
            "api",
            "апи",
            "sdk",
            "docs",
            "доки",
            "документац",
            "reference",
            "endpoint",
            "эндпоинт",
            "openapi",
            "swagger",
            "parameter",
            "параметр",
            "integration",
            "интеграц",
        ),
        seed_queries=(
            "{query}",
            "{query} official docs",
            "{query} API reference",
            "{query} developer documentation",
            "{query} OpenAPI specification",
            "{query} SDK GitHub official",
        ),
    ),
    DomainProfile(
        name="programming_packages",
        markers=(
            "python",
            "javascript",
            "typescript",
            "node",
            "npm",
            "pypi",
            "github",
            "библиотек",
            "library",
            "libraries",
            "framework",
            "фреймворк",
            "package",
            "пакет",
        ),
        seed_queries=(
            "{query}",
            "{query} official documentation",
            "{query} GitHub",
            "{query} PyPI npm package",
            "{query} compatibility version requirements",
        ),
    ),
    DomainProfile(
        name="software_tools",
        markers=(
            "программ",
            "софт",
            "software",
            "tool",
            "tools",
            "app",
            "apps",
            "extension",
            "plugin",
            "плагин",
            "приложен",
            "сервис",
            "систем",
            "crm",
            "расширен",
            "альтернатив",
            "search engine",
            "search engines",
            "self-hosted",
            "self hosted",
            "rag",
        ),
        seed_queries=(
            "{query}",
            "{query} official website",
            "{query} documentation",
            "{query} GitHub",
            "{query} alternatives comparison official",
        ),
    ),
    DomainProfile(
        name="retail_products",
        markers=(
            "купить",
            "цена",
            "стоимость",
            "price",
            "product",
            "products",
            "товар",
            "смартфон",
            "телефон",
            "ноутбук",
            "гаджет",
            "устройств",
            "модель",
            "smartphone",
            "phone",
            "laptop",
            "device",
            "gadget",
            "характеристик",
            "specs",
            "review",
            "обзор",
        ),
        seed_queries=(
            "{query}",
            "{query} official specs",
            "{query} price",
            "{query} review",
            "{query} compatibility",
        ),
    ),
    DomainProfile(
        name="research_papers",
        markers=(
            "paper",
            "papers",
            "research",
            "исследован",
            "статья",
            "публикац",
            "arxiv",
            "doi",
            "scholar",
        ),
        seed_queries=(
            "{query}",
            "{query} arXiv",
            "{query} DOI",
            "{query} official paper PDF",
            "{query} Google Scholar",
        ),
    ),
)

DEFAULT_PROFILE = DomainProfile(
    name="general_verified_entities",
    markers=(),
    seed_queries=(
        "{query}",
        "{query} official",
        "{query} documentation",
        "{query} source",
        "{query} compatibility version",
    ),
)


# Dialogue routing and query classification

def row_text(row: Any) -> str:
    try:
        return str(row["content"])
    except (KeyError, TypeError):
        return str(getattr(row, "content", ""))


def row_role(row: Any) -> str:
    try:
        return str(row["role"])
    except (KeyError, TypeError):
        return str(getattr(row, "role", ""))


def normalized_user_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower()).strip(" .,!?\t\r\n")


def is_context_reset_message(text: str) -> bool:
    normalized = normalized_user_text(text)
    return normalized in CONTEXT_RESET_MESSAGES


def should_use_web_search(text: str) -> bool:
    if not WEB_SEARCH_ENABLED:
        return False
    if is_context_reset_message(text):
        return False
    normalized = text.strip().lower()
    if not normalized:
        return False
    if normalized.startswith(("/search ", "/s ", "поиск ", "найди ", "поищи ", "загугли ")):
        return True
    if normalized.startswith("/"):
        return False
    if WEB_SEARCH_MODE in {"always", "all", "force"}:
        return True
    if WEB_SEARCH_MODE in {"off", "disabled", "manual"}:
        return False
    if looks_like_recommendation_search(normalized):
        return True
    current_markers = (
        "сегодня",
        "сейчас",
        "актуальн",
        "свеж",
        "последн",
        "новост",
        "2025",
        "2026",
        "latest",
        "today",
        "now",
        "news",
        "current",
        "recent",
    )
    factual_markers = (
        "minecraft",
        "майнкрафт",
        "forge",
        "fabric",
        "modrinth",
        "curseforge",
        "мод",
        "моды",
        "модов",
        "модификац",
        "плагин",
        "плагины",
        "сборк",
        "api",
        "апи",
        "sdk",
        "документац",
        "доки",
        "docs",
        "reference",
        "endpoint",
        "эндпоинт",
        "метод api",
        "openapi",
        "swagger",
        "библиотек",
        "фреймворк",
        "framework",
        "цена",
        "стоимость",
        "курс",
        "погода",
        "расписание",
        "адрес",
        "телефон",
        "сайт",
        "ссылка",
        "источник",
        "где купить",
        "когда выйдет",
        "кто сейчас",
        "президент",
        "ceo",
        "версия",
        "обновление",
        "характеристик",
        "закон",
        "правил",
        "price",
        "weather",
        "schedule",
        "source",
        "link",
        "version",
        "release",
    )
    return any(marker in normalized for marker in current_markers + factual_markers)


def looks_like_followup(text: str) -> bool:
    if is_context_reset_message(text):
        return False
    normalized = text.strip().lower()
    words = normalized.split()
    if len(words) <= 6:
        return True
    followup_markers = (
        "таких",
        "такого",
        "такую",
        "такие",
        "подобн",
        "похож",
        "этих",
        "этого",
        "этим",
        "ещё",
        "еще",
        "штук",
        "штучек",
        "вариант",
    )
    if any(marker in normalized for marker in followup_markers) and any(char.isdigit() for char in normalized):
        return True
    prefixes = (
        "а можно",
        "можно",
        "а можешь",
        "можешь",
        "а есть",
        "есть ли",
        "ещё",
        "еще",
        "подбери",
        "посоветуй",
        "порекомендуй",
        "тогда",
        "а что",
        "а какие",
        "какие ещё",
        "какие еще",
    )
    return normalized.startswith(prefixes)


def contextual_search_query(text: str, history_rows: list[Any] | None = None) -> str:
    query = clean_search_query(text)
    if not query or not history_rows or not looks_like_followup(query):
        return query
    previous_user_messages = [
        row_text(row).strip()
        for row in history_rows
        if row_role(row) == "user" and row_text(row).strip()
    ]
    if not previous_user_messages:
        return query
    context = " ".join(previous_user_messages[-2:])
    combined = f"{context} {query}".strip()
    return combined[:500]


def looks_like_recommendation_search(query: str) -> bool:
    normalized = query.lower()
    return requested_recommendation_count(normalized) > 0 or any(marker in normalized for marker in RECOMMENDATION_MARKERS)


def looks_like_deep_context_search(query: str) -> bool:
    normalized = query.lower()
    return any(marker in normalized for marker in RECOMMENDATION_MARKERS + DEEP_CONTEXT_EXTRA_MARKERS)


def requested_recommendation_count(query: str) -> int:
    normalized = query.lower()
    patterns = (
        r"\b(?:top|best)\s+(\d{1,2})\b",
        r"\b(\d{1,2})\s+(?:(?:popular|best|top|recommended|recent)\s+)?(?:mods?|addons?|plugins?|tools?|services?|systems?|apps?|applications|products|packages|libraries|items?|papers?|articles?|studies|smartphones?|phones?|laptops?|devices?)\b",
        r"\b(\d{1,2})\s+(?:(?:popular|best|top|recommended|recent)\s+)?(?:[\w.+#-]+\s+){1,4}(?:mods?|addons?|plugins?|tools?|services?|systems?|apps?|applications|products|packages|libraries|items?|papers?|articles?|studies|smartphones?|phones?|laptops?|devices?)\b",
        r"\b(\d{1,2})\s+(?:(?:популярн\w*|лучш\w*|топ|свеж\w*|актуальн\w*)\s+)?(?:модов|моды|аддонов|плагинов|инструментов|сервисов|систем|приложений|товаров|продуктов|пакетов|библиотек|вариантов|штук|штучек|статей|публикаций|исследований|смартфонов|телефонов|ноутбуков|устройств|моделей)\b",
        r"\b(\d{1,2})\s+(?:(?:популярн\w*|лучш\w*|топ|свеж\w*|актуальн\w*)\s+)?(?:[\w.+#-]+\s+){1,4}(?:модов|моды|аддонов|плагинов|инструментов|сервисов|систем|приложений|товаров|продуктов|пакетов|библиотек|вариантов|штук|штучек|статей|публикаций|исследований|смартфонов|телефонов|ноутбуков|устройств|моделей)\b",
        r"\b(?:штук|штучек|вариантов)\s+(\d{1,2})\b",
    )
    counts: list[int] = []
    for pattern in patterns:
        counts.extend(int(match) for match in re.findall(pattern, normalized))
    useful_counts = [count for count in counts if 2 <= count <= 50]
    return max(useful_counts, default=0)


def requested_addons_per_mod(query: str) -> int:
    normalized = query.lower()
    patterns = (
        r"\bпо\s+(\d{1,2})\s+(?:аддон\w*|плагин\w*|расширен\w*|интеграц\w*|пример\w*|шаблон\w*)\b",
        r"\b(\d{1,2})\s+(?:аддон\w*|плагин\w*|расширен\w*|интеграц\w*|пример\w*|шаблон\w*)\s+(?:к|для)\s+(?:кажд\w*|ним|них|мод\w*|инструмент\w*|библиотек\w*|сервис\w*)\b",
        r"\b(\d{1,2})\s+(?:addons?|plugins?|extensions?|integrations?|examples?|templates?)\s+(?:each|per\s+(?:mod|item|tool|library|service)|for\s+each)\b",
        r"\b(?:each|per\s+(?:mod|item|tool|library|service))\s+(\d{1,2})\s+(?:addons?|plugins?|extensions?|integrations?|examples?|templates?)\b",
    )
    counts: list[int] = []
    for pattern in patterns:
        counts.extend(int(match) for match in re.findall(pattern, normalized))
    useful_counts = [count for count in counts if count > 0]
    if not useful_counts:
        return DEFAULT_RELATED_ITEMS_PER_ENTITY
    return min(max(useful_counts), MAX_RELATED_ITEMS_PER_ENTITY)


def recommendation_result_limit(query: str) -> int:
    requested = requested_recommendation_count(query)
    if requested <= 0:
        return WEB_SEARCH_RECOMMENDATION_RESULTS
    return max(WEB_SEARCH_RECOMMENDATION_RESULTS, min(25, requested))


def candidate_pool_target(query: str) -> int:
    requested = requested_recommendation_count(query)
    if requested <= 0:
        return max(WEB_SEARCH_RECOMMENDATION_RESULTS, 30)
    return max(requested * 2, 30)


def looks_like_fact_locked_search(query: str) -> bool:
    normalized = query.lower()
    return any(marker in normalized for marker in STRICT_SEARCH_MARKERS)


def allows_unofficial_sources(query: str) -> bool:
    normalized = query.lower()
    markers = (
        "неофициаль",
        "не официаль",
        "unofficial",
        "third-party",
        "third party",
        "community",
        "сторонн",
        "пользовательск",
    )
    return any(marker in normalized for marker in markers)


def has_minecraft_addon_intent(query: str) -> bool:
    normalized = query.lower()
    return any(marker in normalized for marker in ("аддон", "addon", "addons", "extension", "расширен"))


def has_related_item_intent(query: str) -> bool:
    normalized = query.lower()
    markers = (
        "аддон",
        "addon",
        "addons",
        "плагин",
        "plugin",
        "plugins",
        "расширен",
        "extension",
        "extensions",
        "интеграц",
        "integration",
        "integrations",
        "пример",
        "example",
        "examples",
        "шаблон",
        "template",
        "templates",
    )
    return any(marker in normalized for marker in markers)


def related_item_search_label(query: str) -> str:
    normalized = query.lower()
    if any(marker in normalized for marker in ("интеграц", "integration")):
        return "integrations"
    if any(marker in normalized for marker in ("пример", "example")):
        return "examples"
    if any(marker in normalized for marker in ("шаблон", "template")):
        return "templates"
    if any(marker in normalized for marker in ("плагин", "plugin")):
        return "plugins"
    if any(marker in normalized for marker in ("расширен", "extension")):
        return "extensions"
    return "addons"


def determine_search_mode(query: str) -> str:
    return "strict" if looks_like_fact_locked_search(query) else "normal"


def select_domain_profile(query: str) -> DomainProfile:
    normalized = query.lower()
    best_profile = DEFAULT_PROFILE
    best_score = 0
    for profile in DOMAIN_PROFILES:
        score = sum(1 for marker in profile.markers if marker in normalized)
        if score > best_score:
            best_profile = profile
            best_score = score
    return best_profile


def query_constraints(query: str, profile_name: str) -> SearchConstraints:
    normalized = query.lower()
    language = ""
    ecosystem = ""
    if "python" in normalized or "pypi" in normalized:
        language = "python"
        ecosystem = "pypi"
    elif any(marker in normalized for marker in ("javascript", "typescript", "node", "npm", "js ")):
        language = "javascript"
        ecosystem = "npm"
    elif "java" in normalized:
        language = "java"
        ecosystem = "maven"
    return SearchConstraints(
        profile_name=profile_name,
        raw_query=query,
        requested_count=requested_recommendation_count(query),
        game_version=minecraft_version(query),
        loader=minecraft_loader(query),
        language=language,
        package_ecosystem=ecosystem,
    )


def recall_bucket_for_query(query: str, profile_name: str) -> str:
    normalized = query.lower()
    if profile_name == "minecraft_mods":
        return "minecraft_mods"
    if "java" in normalized and any(marker in normalized for marker in ("library", "libraries", "библиотек")):
        return "java_libraries"
    if "python" in normalized and any(marker in normalized for marker in ("http", "api", "requests", "client")):
        return "python_http_api"
    if any(marker in normalized for marker in ("javascript", "typescript", "node", "npm", "js ")):
        if any(marker in normalized for marker in ("validation", "validate", "валид")):
            return "js_validation"
    if any(marker in normalized for marker in ("rag", "self-hosted", "self hosted")):
        if any(marker in normalized for marker in ("search", "поисков", "поиск")):
            return "rag_search_tools"
    return ""


def core_recall_candidates(query: str, profile_name: str) -> tuple[str, ...]:
    return CORE_RECALL_CANDIDATES.get(recall_bucket_for_query(query, profile_name), ())


def is_contradiction_or_correction(query: str) -> bool:
    normalized = query.lower()
    return any(marker in normalized for marker in CONTRADICTION_MARKERS)


def looks_like_latest_version_lookup(query: str) -> bool:
    normalized = query.lower()
    return any(marker in normalized for marker in LATEST_VERSION_MARKERS)


def looks_like_legacy_freshness_query(query: str, constraints: SearchConstraints | None = None) -> bool:
    normalized = query.lower()
    has_legacy_target = bool(
        (constraints and constraints.game_version)
        or re.search(r"\b(?:python|node|java)\s*\d+(?:\.\d+)?\b", normalized)
        or "legacy" in normalized
        or "1.12.2" in normalized
    )
    freshness_markers = (
        "до сих пор",
        "всё ещё",
        "все еще",
        "живые",
        "живой",
        "обновля",
        "поддержива",
        "активн",
        "maintained",
        "still maintained",
        "still support",
        "updated",
        "active",
        "fresh",
        "2024",
        "2025",
    )
    return has_legacy_target and any(marker in normalized for marker in freshness_markers)


def parse_legacy_cutoff_window(query: str, today: date | None = None) -> LegacyFreshnessWindow:
    today = today or now_local().date()
    normalized = query.lower().replace("–", "-").replace("—", "-")
    range_match = re.search(r"\b(20\d{2})\s*-\s*(20\d{2})\b", normalized)
    if range_match:
        start_year = int(range_match.group(1))
        end_year = int(range_match.group(2))
        return LegacyFreshnessWindow(date(start_year, 1, 1), date(end_year, 12, 31))

    after_match = re.search(r"(?:после|after)\s+(20\d{2})\b", normalized)
    if after_match:
        return LegacyFreshnessWindow(date(int(after_match.group(1)) + 1, 1, 1))

    in_year_match = re.search(r"(?:\bв|\bin)\s+(20\d{2})\b", normalized)
    if in_year_match:
        year = int(in_year_match.group(1))
        return LegacyFreshnessWindow(date(year, 1, 1), date(year, 12, 31))

    since_match = re.search(r"(?:\bс|\bsince|from)\s+(20\d{2})\b", normalized)
    if since_match:
        return LegacyFreshnessWindow(date(int(since_match.group(1)), 1, 1))

    return LegacyFreshnessWindow(today - timedelta(days=730))


def looks_like_negative_claim(answer: str) -> bool:
    normalized = answer.lower()
    return any(marker in normalized for marker in NEGATIVE_CLAIM_MARKERS)


def minecraft_search_variants(query: str) -> list[str]:
    normalized = query.lower()
    if not any(marker in normalized for marker in ("minecraft", "майнкрафт")):
        return []
    version_match = re.search(r"\b1\.\d+(?:\.\d+)?\b", normalized)
    version = version_match.group(0) if version_match else ""
    loader = next(
        (item for item in ("forge", "neoforge", "fabric", "quilt") if item in normalized),
        "",
    )
    topic = "technology" if any(marker in normalized for marker in ("технолог", "technology", "tech")) else "popular"
    suffix = " ".join(part for part in (loader, version) if part)
    base = f"minecraft {topic} mods {suffix}".strip()
    variants = [base, f"minecraft tech mods {suffix}".strip()]
    if has_minecraft_addon_intent(query):
        variants.append(f"minecraft {topic} addons {suffix}".strip())
    if allows_unofficial_sources(query) or has_minecraft_addon_intent(query):
        variants.append(f"minecraft unofficial community mods addons {suffix}".strip())
    if looks_like_legacy_freshness_query(query, query_constraints(query, "minecraft_mods")):
        legacy_suffix = suffix or version or "1.12.2"
        variants.extend(
            [
                f"Minecraft {legacy_suffix} mods updated 2024",
                f"Minecraft {legacy_suffix} mods updated 2025",
                f"Minecraft {legacy_suffix} maintained mods",
                f"Minecraft {legacy_suffix} legacy fork",
                f"Forge {version or '1.12.2'} tech mods updated",
                f"site:curseforge.com/minecraft/mc-mods {version or '1.12.2'} updated 2024",
                f"site:modrinth.com/mod {version or '1.12.2'} Forge updated",
                f"GitHub Minecraft {version or '1.12.2'} maintained fork",
            ]
        )
    return [variant for variant in variants if variant]


def programming_search_variants(query: str) -> list[str]:
    normalized = query.lower()
    variants: list[str] = []
    if "java" in normalized and any(marker in normalized for marker in ("library", "libraries", "библиотек")):
        variants.extend(
            [
                "popular Java libraries Maven Central GitHub",
                "best Java libraries official documentation",
                "most used Java libraries Maven repository",
            ]
        )
    if "python" in normalized:
        if any(marker in normalized for marker in ("http", "api", "requests", "client")):
            variants.extend(
                [
                    "popular Python HTTP API libraries PyPI",
                    "best Python API client libraries requests httpx aiohttp",
                    "Python HTTP client frameworks PyPI GitHub",
                ]
            )
        else:
            variants.extend(["popular Python packages PyPI GitHub", "best Python libraries official docs"])
    if any(marker in normalized for marker in ("javascript", "typescript", "node", "npm", "js ")):
        if any(marker in normalized for marker in ("validation", "validate", "валид")):
            variants.extend(
                [
                    "popular JavaScript data validation libraries npm",
                    "best TypeScript validation libraries zod yup joi ajv",
                    "npm schema validation libraries GitHub",
                ]
            )
        else:
            variants.extend(["popular JavaScript libraries npm GitHub", "best TypeScript packages npm"])
    if looks_like_legacy_freshness_query(query):
        if "python" in normalized:
            version = re.search(r"python\s*(\d+(?:\.\d+)?)", normalized)
            target = f"Python {version.group(1)}" if version else "legacy Python"
            variants.extend(
                [
                    f"{target} packages still supported classifiers 2025",
                    f"{target} latest matching package version requires-python",
                    f"{target} support policy release notes",
                ]
            )
        if "java" in normalized:
            version = re.search(r"java\s*(\d+)", normalized)
            target = f"Java {version.group(1)}" if version else "legacy Java"
            variants.extend(
                [
                    f"{target} libraries still supported 2025 Maven metadata",
                    f"{target} compatibility release notes",
                    f"{target} minimum runtime supported libraries",
                ]
            )
        if any(marker in normalized for marker in ("node", "npm", "javascript", "js ")):
            version = re.search(r"node\s*(\d+)", normalized)
            target = f"Node {version.group(1)}" if version else "legacy Node"
            variants.extend(
                [
                    f"{target} npm packages still supported 2025 engines",
                    f"{target} package engines compatibility",
                    f"{target} release notes support policy",
                ]
            )
    return variants


def api_search_variants(query: str) -> list[str]:
    normalized = query.lower()
    variants = [
        f"{query} official SDKs package registry",
        f"{query} GitHub official SDK",
        f"{query} client libraries official docs",
    ]
    if "stripe" in normalized:
        variants.extend(
            [
                "Stripe official SDKs docs",
                "Stripe API client libraries GitHub official",
                "Stripe SDK package npm PyPI Maven Ruby PHP",
            ]
        )
    return variants


def software_tool_search_variants(query: str) -> list[str]:
    normalized = query.lower()
    if any(marker in normalized for marker in ("rag", "self-hosted", "self hosted")):
        return [
            "free self-hosted search engines for RAG official GitHub",
            "SearXNG Meilisearch Typesense OpenSearch Elasticsearch RAG search official",
            "self-hosted metasearch engines and search databases for RAG",
        ]
    return [f"{query} official website", f"{query} GitHub documentation"]


def minecraft_version(query: str) -> str:
    match = re.search(r"\b1\.\d+(?:\.\d+)?\b", query.lower())
    return match.group(0) if match else ""


def minecraft_loader(query: str) -> str:
    normalized = query.lower()
    return next((item for item in ("forge", "neoforge", "fabric", "quilt") if item in normalized), "")


def minecraft_topic(query: str) -> str:
    normalized = query.lower()
    if any(marker in normalized for marker in ("технолог", "technology", "tech")):
        return "technology"
    return ""


def profile_search_variants(query: str, profile: DomainProfile) -> list[str]:
    if profile.name == "minecraft_mods":
        return minecraft_search_variants(query)
    if profile.name == "programming_packages":
        return programming_search_variants(query)
    if profile.name == "api_docs":
        return api_search_variants(query)
    if profile.name == "software_tools":
        return software_tool_search_variants(query)
    return []


# Search planning

def build_search_plan(query: str) -> SearchPlan:
    profile = select_domain_profile(query)
    constraints = query_constraints(query, profile.name)
    allow_unofficial = allows_unofficial_sources(query) or (
        profile.name == "minecraft_mods"
        and has_minecraft_addon_intent(query)
        and not looks_like_fact_locked_search(query)
    )
    if looks_like_legacy_freshness_query(query, constraints):
        max_queries = 10
    else:
        max_queries = 8 if looks_like_recommendation_search(query) else max(1, 1 + WEB_SEARCH_RECOMMENDATION_EXTRA_QUERIES)
    raw_queries = [
        query,
        *profile_search_variants(query, profile),
        *[
            template.format(query=query)
            for template in profile.seed_queries
            if template != "{query}" and not (allow_unofficial and "official" in template.lower())
        ],
    ]
    queries: list[str] = []
    seen: set[str] = set()
    for item in raw_queries:
        cleaned = re.sub(r"\s+", " ", item).strip()
        key = cleaned.lower()
        if cleaned and key not in seen:
            queries.append(cleaned)
            seen.add(key)
        if len(queries) >= max_queries:
            break
    return SearchPlan(
        profile_name=profile.name,
        queries=queries or [query],
        include_domains=[] if allow_unofficial else list(profile.trusted_domains),
        allow_unofficial_sources=allow_unofficial,
        candidate_pool_target=candidate_pool_target(query) if looks_like_recommendation_search(query) else WEB_SEARCH_MAX_RESULTS,
    )


def clean_search_query(text: str) -> str:
    query = text.strip()
    prefixes = ("/search", "/s", "поиск", "найди", "поищи", "загугли")
    lowered = query.lower()
    for prefix in prefixes:
        if lowered == prefix:
            return ""
        if lowered.startswith(f"{prefix} "):
            query = query[len(prefix):].strip()
            break
    query = re.sub(r"^(?:пожалуйста|плиз|please)\s+", "", query, flags=re.IGNORECASE).strip()
    return query


# Result normalization and filtering

def unique_search_results(results: list[dict[str, str]], limit: int = WEB_SEARCH_MAX_RESULTS) -> list[dict[str, str]]:
    seen_urls: set[str] = set()
    unique: list[dict[str, str]] = []
    for result in results:
        url = result.get("url", "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        item = {
            "title": result.get("title", "").strip() or url,
            "url": url,
            "snippet": result.get("snippet", "").strip(),
            "domain": result.get("domain", "").strip(),
            "published_date": result.get("published_date", "").strip(),
            "score": result.get("score", "").strip(),
        }
        for key in ("reader_text", "verification", "latest_matching_version", "legacy_status", "evidence_label", "legacy_notes"):
            if result.get(key):
                item[key] = result.get(key, "").strip()
        unique.append(item)
        if len(unique) >= limit:
            break
    return unique


def result_domain(url: str) -> str:
    domain = urllib.parse.urlparse(url).netloc.lower()
    return domain[4:] if domain.startswith("www.") else domain


def result_matches_domains(result: dict[str, str], include_domains: list[str] | None) -> bool:
    if not include_domains:
        return True
    domain = result_domain(result.get("url", ""))
    allowed = [item.lower().lstrip(".") for item in include_domains if item.strip()]
    return any(domain == item or domain.endswith(f".{item}") for item in allowed)


def filter_results_by_domains(
    results: list[dict[str, str]],
    include_domains: list[str] | None,
) -> list[dict[str, str]]:
    if not include_domains:
        return results
    return [result for result in results if result_matches_domains(result, include_domains)]


def result_path(url: str) -> str:
    return urllib.parse.urlparse(url).path.lower()


def is_minecraft_mod_result(result: dict[str, str]) -> bool:
    url = result.get("url", "")
    title = result.get("title", "").lower()
    if "modpack" in title or title.startswith("browse mods"):
        return False
    domain = result_domain(url)
    path = result_path(url)
    if domain.endswith("curseforge.com"):
        if path.startswith("/minecraft/mc-mods/"):
            return True
        if path == "/minecraft/search":
            query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            return query.get("class") == ["mc-mods"]
        return False
    if domain.endswith("modrinth.com"):
        return path.startswith("/mod/") or path.startswith("/project/")
    return False


def filter_results_for_profile(results: list[dict[str, str]], profile_name: str) -> list[dict[str, str]]:
    if profile_name == "minecraft_mods":
        return [result for result in results if is_minecraft_mod_result(result)]
    return results


# Provider integrations: Tavily, Brave, DuckDuckGo

def tavily_topic(query: str) -> str:
    normalized = query.lower()
    news_markers = ("новост", "сегодня", "сейчас", "latest", "today", "breaking", "news")
    return "news" if any(marker in normalized for marker in news_markers) else "general"


def normalized_tavily_depth(depth: str) -> str:
    return "advanced" if depth == "advanced" else "basic"


def normalized_tavily_raw_content(value: str) -> bool | str:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"markdown", "text"}:
        return normalized
    return False


def tavily_web_search(
    query: str,
    limit: int = WEB_SEARCH_MAX_RESULTS,
    *,
    search_depth: str = TAVILY_SEARCH_DEPTH,
    include_domains: list[str] | None = None,
) -> list[dict[str, str]]:
    if not TAVILY_API_KEY:
        return []
    depth = normalized_tavily_depth(search_depth)
    payload = {
        "api_key": TAVILY_API_KEY,
        "query": query,
        "search_depth": depth,
        "topic": tavily_topic(query),
        "max_results": limit,
        "include_answer": TAVILY_INCLUDE_ANSWER,
        "include_raw_content": normalized_tavily_raw_content(TAVILY_INCLUDE_RAW_CONTENT),
        "include_domains": include_domains or [],
        "include_favicon": False,
    }
    if depth == "advanced":
        payload["chunks_per_source"] = TAVILY_ADVANCED_CHUNKS_PER_SOURCE
    try:
        parsed = http_post_json(
            TAVILY_SEARCH_URL,
            json_body=payload,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
    except SearchHTTPError as exc:
        raise SearchProviderError(f"Tavily request failed: {exc}") from exc
    results = [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "snippet": str(item.get("content") or ""),
            "domain": str(item.get("domain") or "") or result_domain(str(item.get("url") or "")),
            "published_date": str(item.get("published_date") or ""),
            "score": str(item.get("score") or ""),
        }
        for item in parsed.get("results") or []
        if isinstance(item, dict)
    ]
    return unique_search_results(filter_results_by_domains(results, include_domains), limit)


def brave_web_search(query: str, limit: int = WEB_SEARCH_MAX_RESULTS) -> list[dict[str, str]]:
    if not BRAVE_SEARCH_API_KEY:
        return []
    try:
        parsed = http_get_json(
            BRAVE_SEARCH_URL,
            params={"q": query, "count": limit, "text_decorations": "false", "search_lang": "ru"},
            headers={"Accept": "application/json", "X-Subscription-Token": BRAVE_SEARCH_API_KEY},
        )
    except SearchHTTPError as exc:
        raise SearchProviderError(f"Brave request failed: {exc}") from exc
    return unique_search_results(
        [
            {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "snippet": str(item.get("description") or ""),
            }
            for item in ((parsed.get("web") or {}).get("results") or [])
            if isinstance(item, dict)
        ],
        limit,
    )


def collect_duckduckgo_topics(topics: list[Any], results: list[dict[str, str]]) -> None:
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        nested = topic.get("Topics")
        if isinstance(nested, list):
            collect_duckduckgo_topics(nested, results)
            continue
        url = str(topic.get("FirstURL") or "")
        text = str(topic.get("Text") or "")
        if url and text:
            results.append({"title": text.split(" - ", 1)[0].strip() or url, "url": url, "snippet": text})


def duckduckgo_web_search(query: str, limit: int = WEB_SEARCH_MAX_RESULTS) -> list[dict[str, str]]:
    try:
        parsed = http_get_json(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
            headers={"Accept": "application/json", **default_http_headers("search")},
        )
    except SearchHTTPError as exc:
        raise SearchProviderError(f"DuckDuckGo request failed: {exc}") from exc
    results: list[dict[str, str]] = []
    abstract_url = str(parsed.get("AbstractURL") or "")
    abstract = str(parsed.get("AbstractText") or "")
    heading = str(parsed.get("Heading") or "")
    if abstract_url and (abstract or heading):
        results.append({"title": heading or abstract_url, "url": abstract_url, "snippet": abstract})
    if isinstance(parsed.get("RelatedTopics"), list):
        collect_duckduckgo_topics(parsed["RelatedTopics"], results)
    return unique_search_results(results, limit)


def provider_web_search(
    query: str,
    limit: int,
    *,
    search_depth: str = TAVILY_SEARCH_DEPTH,
    include_domains: list[str] | None = None,
) -> list[dict[str, str]]:
    if not query or not WEB_SEARCH_ENABLED:
        return []
    providers: list[tuple[str, Any]] = []
    if TAVILY_API_KEY:
        providers.append(("tavily", lambda: tavily_web_search(query, limit, search_depth=search_depth, include_domains=include_domains)))
    if BRAVE_SEARCH_API_KEY:
        providers.append(("brave", lambda: brave_web_search(query, limit)))
    providers.append(("duckduckgo", lambda: duckduckgo_web_search(query, limit)))
    for name, provider in providers:
        try:
            results = filter_results_by_domains(provider(), include_domains)
            if results:
                return unique_search_results(results, limit)
            logger.info("%s search provider returned no usable results for %r", name, query)
        except SearchProviderError as exc:
            logger.info("%s search provider failed for %r: %s", name, query, exc)
    logger.warning("All search providers failed or returned no usable results for query %r", query)
    return []


# Specialized registries: Modrinth

def map_modrinth_hits(hits: Any, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    for item in hits or []:
        try:
            hit = ModrinthSearchHit.model_validate(item)
        except ValidationError as exc:
            logger.info("Modrinth search hit validation failed: %s", exc)
            continue
        slug = str(hit.slug or hit.project_id or "").strip()
        if not slug:
            continue
        title = str(hit.title or slug)
        description = str(hit.description or "")
        downloads = hit.downloads
        follows = hit.follows
        stats = []
        if downloads is not None:
            stats.append(f"downloads: {downloads}")
        if follows is not None:
            stats.append(f"follows: {follows}")
        snippet = description
        if stats:
            snippet = f"{snippet} ({', '.join(stats)})".strip()
        results.append(
            {
                "title": f"{title} - Modrinth",
                "url": f"https://modrinth.com/mod/{slug}",
                "snippet": snippet,
                "domain": "modrinth.com",
                "published_date": str(hit.date_created or ""),
                "score": str(downloads or hit.score or ""),
            }
        )
    return unique_search_results(results, limit)


def modrinth_search_request(
    search_text: str,
    limit: int,
    *,
    version: str = "",
    loader: str = "",
    topic: str = "",
    index: str = "relevance",
) -> list[dict[str, str]]:
    facets = [["project_type:mod"]]
    if version:
        facets.append([f"versions:{version}"])
    if loader:
        facets.append([f"categories:{loader}"])
    if topic:
        facets.append([f"categories:{topic}"])
    params = {
        "query": search_text or topic or "minecraft mods",
        "limit": str(max(1, min(25, limit))),
        "index": index,
        "facets": json.dumps(facets, ensure_ascii=False),
    }
    try:
        parsed = http_get_json(
            MODRINTH_SEARCH_URL,
            params=params,
            headers={"Accept": "application/json", **default_http_headers("search")},
        )
    except SearchHTTPError as exc:
        logger.info("Modrinth API search failed for %r: %s", search_text, exc)
        return []
    if not isinstance(parsed, dict):
        logger.info("Modrinth API search returned malformed payload for %r", search_text)
        return []
    return map_modrinth_hits(parsed.get("hits"), limit)


def modrinth_api_search(query: str, limit: int) -> list[dict[str, str]]:
    version = minecraft_version(query)
    loader = minecraft_loader(query)
    topic = minecraft_topic(query)
    search_text = topic or "minecraft mods"
    index = "downloads" if looks_like_recommendation_search(query) else "relevance"
    return modrinth_search_request(search_text, limit, version=version, loader=loader, topic=topic, index=index)


def modrinth_candidate_search(candidate_name: str, constraints: SearchConstraints, limit: int = 5) -> list[dict[str, str]]:
    return modrinth_search_request(
        candidate_name,
        limit,
        version=constraints.game_version,
        loader=constraints.loader,
        index="relevance",
    )


def modrinth_versions(project_slug: str) -> list[dict[str, Any]]:
    if not project_slug:
        return []
    safe_slug = urllib.parse.quote(project_slug, safe="")
    try:
        parsed = http_get_json(
            f"{MODRINTH_PROJECT_URL}/{safe_slug}/version",
            headers={"Accept": "application/json", **default_http_headers("search")},
        )
    except SearchHTTPError as exc:
        logger.info("Modrinth version lookup failed for %s: %s", project_slug, exc)
        return []
    if not isinstance(parsed, list):
        logger.info("Modrinth version lookup returned malformed payload for %s", project_slug)
        return []
    versions: list[dict[str, Any]] = []
    for item in parsed:
        try:
            versions.append(ModrinthVersion.model_validate(item).model_dump())
        except ValidationError as exc:
            logger.info("Modrinth version validation failed for %s: %s", project_slug, exc)
    return versions


def slug_from_modrinth_result(result: dict[str, str]) -> str:
    parsed = urllib.parse.urlparse(result.get("url", ""))
    parts = [part for part in parsed.path.split("/") if part]
    return parts[-1] if parts else ""


def version_matches_constraints(item: dict[str, Any], constraints: SearchConstraints) -> bool:
    game_versions = [str(value).lower() for value in item.get("game_versions") or []]
    loaders = [str(value).lower() for value in item.get("loaders") or []]
    if constraints.game_version and constraints.game_version.lower() not in game_versions:
        return False
    if constraints.loader and constraints.loader.lower() not in loaders:
        return False
    return True


def latest_modrinth_version(project_slug: str, constraints: SearchConstraints) -> VersionResolution:
    versions = [item for item in modrinth_versions(project_slug) if version_matches_constraints(item, constraints)]
    versions.sort(key=lambda item: str(item.get("date_published") or ""), reverse=True)
    if not versions:
        return VersionResolution(
            entity_name=project_slug,
            requested_game_version=constraints.game_version,
            loader=constraints.loader,
            package_ecosystem="modrinth",
            source_url=f"https://modrinth.com/mod/{project_slug}/versions",
            notes="No matching Modrinth version was confirmed for the requested constraints.",
        )
    latest = versions[0]
    samples = [str(item.get("version_number") or "") for item in versions[:5] if item.get("version_number")]
    return VersionResolution(
        entity_name=project_slug,
        requested_game_version=constraints.game_version,
        loader=constraints.loader,
        package_ecosystem="modrinth",
        latest_matching_version=str(latest.get("version_number") or ""),
        release_date=str(latest.get("date_published") or ""),
        source_url=f"https://modrinth.com/mod/{project_slug}/versions",
        all_matching_versions_sample=samples,
        confidence="high",
        notes="Latest matching Modrinth version for the requested constraints.",
    )


LEGACY_FRESHNESS_LABELS = {
    "active_for_target_version": "[Активно для target version]",
    "stale_for_target_version": "[Устарело для target version]",
    "active_project_but_stale_target_version": "[Проект живой, но target version не подтверждена]",
    "fork_active": "[Активный форк]",
    "addon_active_base_stale": "[Аддон активен, база не подтверждена]",
    "unknown": "[Не подтверждено]",
}


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def artifact_in_window(value: str | None, window: LegacyFreshnessWindow) -> bool:
    parsed = parse_iso_date(value)
    if not parsed or parsed < window.cutoff_date:
        return False
    if window.upper_date and parsed > window.upper_date:
        return False
    return True


def legacy_label(status: str, game_version: str) -> str:
    label = LEGACY_FRESHNESS_LABELS.get(status, LEGACY_FRESHNESS_LABELS["unknown"])
    return label.replace("target version", game_version or "target version")


def version_source_url(project_slug: str, version_number: str | None) -> str:
    if version_number:
        return f"https://modrinth.com/mod/{project_slug}/version/{urllib.parse.quote(version_number, safe='')}"
    return f"https://modrinth.com/mod/{project_slug}/versions"


def legacy_entity_from_query(query: str, constraints: SearchConstraints) -> str:
    cleaned = re.sub(r"\b1\.\d+(?:\.\d+)?\b", " ", query, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:minecraft|майнкрафт|forge|fabric|neoforge|quilt)\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b20\d{2}(?:\s*[-–—]\s*20\d{2})?\b", " ", cleaned)
    cleaned = re.sub(
        r"\b(?:latest|current|last|version|updated|maintained|active|still|support|supports|supported|in|after|since)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"(?:до сих пор|всё ещё|все еще|обновля\w*|поддержива\w*|активн\w*|жив\w*|после|есть ли|ли)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[?!.+():;,/\\]+", " ", cleaned)
    cleaned = normalize_entity_name(cleaned)
    if is_generic_entity_name(cleaned):
        return ""
    return cleaned


def classify_legacy_relation(entity_name: str, query: str) -> str:
    normalized = " ".join((entity_name, query)).lower()
    if any(marker in normalized for marker in ("fork", "port", "continuation", "форк", "порт")):
        return "fork"
    if any(marker in normalized for marker in ("addon", "addons", "аддон", "extension", "расширен")):
        return "addon"
    return "original"


def resolve_legacy_freshness(
    entity_name: str,
    constraints: SearchConstraints,
    cutoff_date: date,
    upper_date: date | None = None,
) -> LegacyFreshnessResult:
    window = LegacyFreshnessWindow(cutoff_date, upper_date)
    requested_loader = constraints.loader or None
    target_version = constraints.game_version
    relation = classify_legacy_relation(entity_name, constraints.raw_query)
    notes: list[str] = []

    hits = modrinth_candidate_search(entity_name, constraints, 5)
    selected = next((item for item in hits if normalized_name_contains(item, entity_name)), None)
    if not selected:
        curseforge = provider_web_search(
            f"{entity_name} CurseForge {target_version} files latest",
            WEB_SEARCH_MAX_RESULTS,
            search_depth=TAVILY_SEARCH_DEPTH,
            include_domains=["curseforge.com"],
        )
        selected_cf = next((item for item in curseforge if normalized_name_contains(item, entity_name)), None)
        if selected_cf:
            candidate_date = selected_cf.get("published_date") or ""
            status = "active_for_target_version" if artifact_in_window(candidate_date, window) else "unknown"
            if status == "unknown":
                notes.append("CurseForge result was found, but no artifact date was confirmed from the search payload.")
            return LegacyFreshnessResult(
                entity_name=entity_name,
                requested_game_version=target_version,
                requested_loader=requested_loader,
                cutoff_date=cutoff_date,
                status=status,
                latest_matching_artifact_version=None,
                latest_matching_artifact_date=candidate_date or None,
                source_url=selected_cf.get("url") or None,
                evidence_label=legacy_label(status, target_version),
                notes=notes,
            )
        return LegacyFreshnessResult(
            entity_name=entity_name,
            requested_game_version=target_version,
            requested_loader=requested_loader,
            cutoff_date=cutoff_date,
            status="unknown",
            latest_matching_artifact_version=None,
            latest_matching_artifact_date=None,
            source_url=None,
            evidence_label=legacy_label("unknown", target_version),
            notes=["No Modrinth or CurseForge artifact page was confirmed for the requested target version."],
        )

    slug = slug_from_modrinth_result(selected)
    versions = modrinth_versions(slug)
    matching = [item for item in versions if version_matches_constraints(item, constraints)]
    matching.sort(key=lambda item: str(item.get("date_published") or ""), reverse=True)
    in_window = [item for item in matching if artifact_in_window(str(item.get("date_published") or ""), window)]
    all_versions = list(versions)
    all_versions.sort(key=lambda item: str(item.get("date_published") or ""), reverse=True)

    if in_window:
        latest = in_window[0]
        status = "active_for_target_version"
    elif matching:
        latest = matching[0]
        status = "stale_for_target_version"
        notes.append("A target-version artifact exists, but its date is outside the requested freshness window.")
    else:
        latest = None
        project_latest_date = str(all_versions[0].get("date_published") or "") if all_versions else ""
        if artifact_in_window(project_latest_date, window):
            status = "active_project_but_stale_target_version"
            notes.append("The project has recent versions, but none matched the requested game version/loader.")
        else:
            status = "unknown"
            notes.append("No artifact matched the requested game version/loader.")

    if relation == "fork" and status == "active_for_target_version":
        status = "fork_active"
        notes.append("The fresh artifact belongs to a fork/port/continuation, not necessarily the original project.")
    elif relation == "addon" and status == "active_for_target_version":
        status = "addon_active_base_stale"
        notes.append("The addon artifact is fresh; this does not prove freshness of the base mod.")

    version_number = str(latest.get("version_number") or "") if latest else ""
    artifact_date = str(latest.get("date_published") or "") if latest else None
    return LegacyFreshnessResult(
        entity_name=entity_name,
        requested_game_version=target_version,
        requested_loader=requested_loader,
        cutoff_date=cutoff_date,
        status=status,
        latest_matching_artifact_version=version_number or None,
        latest_matching_artifact_date=artifact_date,
        source_url=version_source_url(slug, version_number) if slug else None,
        evidence_label=legacy_label(status, target_version),
        notes=notes,
    )


def result_from_legacy_freshness(result: LegacyFreshnessResult) -> dict[str, str]:
    artifact = result.latest_matching_artifact_version or "none confirmed"
    artifact_date = result.latest_matching_artifact_date or "not confirmed"
    notes = " ".join(result.notes)
    snippet = (
        f"Legacy freshness status: {result.status}. Evidence label: {result.evidence_label}. "
        f"Latest matching artifact for {result.requested_game_version}: {artifact}. "
        f"Artifact date: {artifact_date}. Cutoff: {result.cutoff_date.isoformat()}. {notes}"
    ).strip()
    return {
        "title": f"{result.entity_name} legacy freshness",
        "url": result.source_url or "",
        "snippet": snippet,
        "domain": result_domain(result.source_url or ""),
        "published_date": result.latest_matching_artifact_date or "",
        "score": "",
        "latest_matching_version": result.latest_matching_artifact_version or "",
        "legacy_status": result.status,
        "evidence_label": result.evidence_label,
        "legacy_notes": notes,
    }


# Result enrichment: Jina Reader

def jina_reader_endpoint(url: str) -> str:
    base = JINA_READER_URL.rstrip("/") + "/"
    return f"{base}{url}"


def compact_reader_markdown(markdown: str, limit: int = JINA_READER_MAX_CHARS) -> str:
    lines: list[str] = []
    for raw_line in markdown.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        if line.lower().startswith(("image:", "images:", "links/references:")):
            continue
        lines.append(line)
        if sum(len(item) for item in lines) >= limit:
            break
    compacted = "\n".join(lines)
    return compacted[:limit].strip()


def read_url_with_jina(url: str) -> str:
    if not JINA_READER_ENABLED or not url:
        return ""
    try:
        text = http_get_text(
            jina_reader_endpoint(url),
            headers={
            "Accept": "text/plain",
            **default_http_headers("search-reader"),
            "X-Respond-With": "markdown",
            },
        )
        return compact_reader_markdown(text)
    except SearchHTTPError as exc:
        logger.info("Jina Reader failed for %s: %s", url, exc)
        return ""


def should_read_search_pages(query: str, plan: SearchPlan | None) -> bool:
    return looks_like_deep_context_search(query)


def enrich_results_with_reader(
    query: str,
    results: list[dict[str, str]],
    plan: SearchPlan | None,
    *,
    lux: bool = False,
) -> list[dict[str, str]]:
    if not results or not should_read_search_pages(query, plan):
        return results
    read_limit = JINA_LUX_READ_RESULTS if lux else JINA_FREE_READ_RESULTS
    if read_limit <= 0:
        return results
    enriched: list[dict[str, str]] = []
    for index, result in enumerate(results):
        item = dict(result)
        if index < read_limit:
            reader_text = read_url_with_jina(item.get("url", ""))
            if reader_text:
                item["reader_text"] = reader_text
        enriched.append(item)
    return enriched


# Entity extraction and candidate verification

def result_to_candidate_verification(
    candidate_name: str,
    result: dict[str, str],
    constraints: SearchConstraints,
    *,
    confidence: str = "medium",
) -> CandidateVerification:
    return CandidateVerification(
        candidate_name=candidate_name,
        exists=True,
        supports_constraints=True,
        trusted_source=result_domain(result.get("url", "")),
        source_title=result.get("title", ""),
        source_url=result.get("url", ""),
        source_snippet=result.get("snippet", ""),
        confidence=confidence,
    )


def result_from_candidate_verification(verification: CandidateVerification) -> dict[str, str]:
    snippet_parts = [verification.source_snippet]
    if verification.latest_version and verification.latest_version.latest_matching_version:
        snippet_parts.append(
            "Latest matching version: "
            f"{verification.latest_version.latest_matching_version}"
            f" ({verification.latest_version.release_date})"
        )
    if verification.caveats:
        snippet_parts.append(verification.caveats)
    result = {
        "title": verification.source_title or verification.candidate_name,
        "url": verification.source_url,
        "snippet": " ".join(part for part in snippet_parts if part).strip(),
        "domain": verification.trusted_source,
        "published_date": verification.latest_version.release_date if verification.latest_version else "",
        "score": "",
        "verification": verification.confidence,
    }
    if verification.latest_version and verification.latest_version.latest_matching_version:
        result["latest_matching_version"] = verification.latest_version.latest_matching_version
    return result


def normalized_name_contains(result: dict[str, str], candidate_name: str) -> bool:
    candidate = normalize_entity_name(candidate_name).lower()
    haystack = " ".join(
        [
            normalize_entity_name(result.get("title", "")).lower(),
            slug_entity_from_url(result.get("url", "")).lower(),
        ]
    )
    return candidate in haystack or haystack in candidate


def trusted_domains_for_constraints(constraints: SearchConstraints) -> list[str]:
    if constraints.profile_name == "minecraft_mods":
        return ["modrinth.com", "curseforge.com"]
    if constraints.package_ecosystem == "npm":
        return ["npmjs.com", "github.com"]
    if constraints.package_ecosystem == "pypi":
        return ["pypi.org", "github.com"]
    if constraints.package_ecosystem == "maven":
        return ["central.sonatype.com", "mvnrepository.com", "github.com"]
    return []


def verify_minecraft_candidate(candidate_name: str, constraints: SearchConstraints) -> CandidateVerification:
    hits = modrinth_candidate_search(candidate_name, constraints, 5)
    selected = next((item for item in hits if normalized_name_contains(item, candidate_name)), None)
    if not selected:
        return CandidateVerification(
            candidate_name=candidate_name,
            caveats="No Modrinth project/file was confirmed for the requested constraints.",
        )
    verification = result_to_candidate_verification(candidate_name, selected, constraints, confidence="high")
    slug = slug_from_modrinth_result(selected)
    if constraints.game_version or constraints.loader:
        version = latest_modrinth_version(slug, constraints)
        verification.latest_version = version
        verification.supports_constraints = bool(version.latest_matching_version)
        if not verification.supports_constraints:
            verification.caveats = version.notes
    return verification


def verify_candidate_for_list(
    candidate_name: str,
    constraints: SearchConstraints,
    domain_context: str = "",
) -> CandidateVerification:
    if constraints.profile_name == "minecraft_mods":
        return verify_minecraft_candidate(candidate_name, constraints)
    exact_query = " ".join(
        part
        for part in (
            candidate_name,
            constraints.language,
            constraints.package_ecosystem,
            "official documentation package registry GitHub",
            domain_context,
        )
        if part
    )
    results = provider_web_search(
        exact_query,
        WEB_SEARCH_MAX_RESULTS,
        search_depth=TAVILY_SEARCH_DEPTH,
        include_domains=trusted_domains_for_constraints(constraints),
    )
    selected = next((item for item in results if normalized_name_contains(item, candidate_name)), None)
    if not selected:
        return CandidateVerification(
            candidate_name=candidate_name,
            caveats="No trusted source confirmed this candidate during targeted lookup.",
        )
    return result_to_candidate_verification(candidate_name, selected, constraints)


def add_missing_core_candidate_verifications(
    query: str,
    plan: SearchPlan,
    results: list[dict[str, str]],
) -> list[dict[str, str]]:
    candidates = core_recall_candidates(query, plan.profile_name)
    if not candidates:
        return results
    constraints = query_constraints(query, plan.profile_name)
    known_entities = extract_allowed_entities(results)
    verified_priority_results: list[dict[str, str]] = []
    for candidate in candidates:
        if candidate_in_allowed_entities(candidate, known_entities):
            continue
        verification = verify_candidate_for_list(candidate, constraints, query)
        plan.verified_candidates.append(verification)
        if verification.latest_version:
            plan.latest_versions.append(verification.latest_version)
        if verification.include_in_answer:
            verified_priority_results.append(result_from_candidate_verification(verification))
            known_entities.add(candidate)
        else:
            plan.verification_notes.append(f"{candidate}: {verification.caveats or 'not confirmed'}")
    return [*verified_priority_results, *results]


def add_minecraft_addon_results(
    query: str,
    plan: SearchPlan,
    results: list[dict[str, str]],
) -> list[dict[str, str]]:
    if plan.profile_name != "minecraft_mods" or not has_minecraft_addon_intent(query):
        return results
    candidates = core_recall_candidates(query, plan.profile_name)
    if not candidates:
        return results
    addons_per_base = requested_addons_per_mod(query)
    result_limit = plan.candidate_pool_target or candidate_pool_target(query)
    base_limit = max(1, min(4, result_limit // (addons_per_base + 1)))
    addon_bases = [
        candidate
        for candidate in candidates
        if any(normalized_name_contains(result, candidate) for result in results)
    ][:base_limit]
    if not addon_bases:
        return results

    addons_by_base: dict[str, list[dict[str, str]]] = {}
    for base in addon_bases:
        modrinth_addons = modrinth_search_request(f"{base} addon", addons_per_base, index="relevance")
        curseforge_addons = provider_web_search(
            f"{base} addon site:curseforge.com/minecraft/mc-mods",
            addons_per_base,
            search_depth=TAVILY_SEARCH_DEPTH,
            include_domains=["curseforge.com"],
        )
        addons_by_base[base] = unique_search_results([*modrinth_addons, *curseforge_addons], addons_per_base)
    expanded: list[dict[str, str]] = []
    inserted_bases: set[str] = set()
    for result in results:
        expanded.append(result)
        base = next(
            (
                candidate
                for candidate in addon_bases
                if candidate not in inserted_bases and normalized_name_contains(result, candidate)
            ),
            "",
        )
        if base:
            inserted_bases.add(base)
            expanded.extend(addons_by_base.get(base, []))
    return expanded


def add_related_item_results(
    query: str,
    plan: SearchPlan,
    results: list[dict[str, str]],
) -> list[dict[str, str]]:
    if plan.profile_name == "minecraft_mods":
        return add_minecraft_addon_results(query, plan, results)
    if looks_like_fact_locked_search(query) or not has_related_item_intent(query):
        return results
    related_limit = requested_addons_per_mod(query)
    result_limit = plan.candidate_pool_target or candidate_pool_target(query)
    base_limit = max(1, min(4, result_limit // (related_limit + 1)))
    label = related_item_search_label(query)
    bases: list[tuple[str, dict[str, str]]] = []
    seen: set[str] = set()
    for result in results:
        base = title_entity(result.get("title", "")) or slug_entity_from_url(result.get("url", ""))
        key = base.lower()
        if not base or key in seen:
            continue
        bases.append((base, result))
        seen.add(key)
        if len(bases) >= base_limit:
            break
    if not bases:
        return results

    expanded: list[dict[str, str]] = []
    inserted_urls: set[str] = set()
    base_urls = {result.get("url", "") for _base, result in bases}
    for base, result in bases:
        expanded.append(result)
        inserted_urls.add(result.get("url", ""))
        related_results = provider_web_search(
            f"{base} {label}",
            related_limit,
            search_depth=TAVILY_SEARCH_DEPTH,
            include_domains=plan.include_domains,
        )
        for related in related_results:
            url = related.get("url", "")
            if url in inserted_urls or url in base_urls:
                continue
            expanded.append(related)
            inserted_urls.add(url)
    for result in results:
        url = result.get("url", "")
        if url and url not in inserted_urls:
            expanded.append(result)
            inserted_urls.add(url)
    return expanded


def add_legacy_freshness_results(
    query: str,
    plan: SearchPlan,
    results: list[dict[str, str]],
) -> list[dict[str, str]]:
    constraints = query_constraints(query, plan.profile_name)
    if constraints.profile_name != "minecraft_mods" or not constraints.game_version:
        return results
    window = parse_legacy_cutoff_window(query)
    seen: set[str] = set()
    candidates: list[str] = []
    for result in results:
        for entity in (title_entity(result.get("title", "")), slug_entity_from_url(result.get("url", ""))):
            if not entity or entity.lower() in seen:
                continue
            seen.add(entity.lower())
            candidates.append(entity)
            if len(candidates) >= 10:
                break
        if len(candidates) >= 10:
            break
    if not candidates:
        plan.verification_notes.append("Legacy freshness check found no stable candidate names to verify.")
        return results

    verified_results: list[dict[str, str]] = []
    for candidate in candidates:
        freshness = resolve_legacy_freshness(candidate, constraints, window.cutoff_date, window.upper_date)
        plan.legacy_freshness.append(freshness)
        if freshness.source_url:
            verified_results.append(result_from_legacy_freshness(freshness))
        else:
            plan.verification_notes.append(f"{candidate}: {freshness.status}")
    return [*verified_results, *results]


def package_name_from_latest_query(query: str) -> str:
    cleaned = re.sub(r"[?!.]+$", "", query.strip())
    patterns = (
        r"(?:latest|current|last)\s+version\s+(?:of\s+)?([@\w./-]+)",
        r"([@\w./-]+)\s+(?:latest|current|last)\s+version",
        r"(?:последняя|актуальная|ласт)\s+версия\s+([@\w./-]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, cleaned, flags=re.IGNORECASE)
        if match:
            return match.group(1).strip()
    tokens = re.findall(r"[@A-Za-z0-9][@A-Za-z0-9._/-]*", cleaned)
    ignored = {"latest", "current", "last", "version", "what", "is", "the"}
    useful = [token for token in tokens if token.lower() not in ignored]
    return useful[-1] if useful else ""


# Specialized registries: npm and PyPI

def latest_npm_version(package_name: str, constraints: SearchConstraints) -> VersionResolution:
    safe_name = urllib.parse.quote(package_name, safe="@")
    source_url = f"https://www.npmjs.com/package/{package_name}"
    try:
        parsed = http_get_json(
            f"https://registry.npmjs.org/{safe_name}",
            headers={"Accept": "application/json", **default_http_headers("search")},
        )
    except SearchHTTPError as exc:
        logger.info("npm latest lookup failed for %s: %s", package_name, exc)
        return VersionResolution(entity_name=package_name, package_ecosystem="npm", source_url=source_url)
    try:
        metadata = NpmPackageMetadata.model_validate(parsed)
    except ValidationError as exc:
        logger.info("npm metadata validation failed for %s: %s", package_name, exc)
        return VersionResolution(entity_name=package_name, package_ecosystem="npm", source_url=source_url)
    latest = str(metadata.dist_tags.get("latest") or "")
    release_date = str(metadata.time.get(latest) or "")
    return VersionResolution(
        entity_name=package_name,
        package_ecosystem="npm",
        latest_matching_version=latest,
        release_date=release_date,
        source_url=source_url,
        confidence="high" if latest else "low",
        notes="Latest npm dist-tag matching package registry data." if latest else "No npm latest dist-tag was confirmed.",
    )


def latest_pypi_version(package_name: str, constraints: SearchConstraints) -> VersionResolution:
    source_url = f"https://pypi.org/project/{package_name}/"
    safe_name = urllib.parse.quote(package_name, safe="")
    try:
        parsed = http_get_json(
            f"https://pypi.org/pypi/{safe_name}/json",
            headers={"Accept": "application/json", **default_http_headers("search")},
        )
    except SearchHTTPError as exc:
        logger.info("PyPI latest lookup failed for %s: %s", package_name, exc)
        return VersionResolution(entity_name=package_name, package_ecosystem="pypi", source_url=source_url)
    try:
        metadata = PyPIProjectMetadata.model_validate(parsed)
    except ValidationError as exc:
        logger.info("PyPI metadata validation failed for %s: %s", package_name, exc)
        return VersionResolution(entity_name=package_name, package_ecosystem="pypi", source_url=source_url)
    latest = str(metadata.info.version or "")
    release_files = metadata.releases.get(latest) or []
    release_date = ""
    if release_files:
        release_date = str(release_files[0].upload_time_iso_8601 or "")
    return VersionResolution(
        entity_name=package_name,
        package_ecosystem="pypi",
        latest_matching_version=latest,
        release_date=release_date,
        source_url=source_url,
        confidence="high" if latest else "low",
        notes="Latest PyPI version matching package registry data." if latest else "No PyPI version was confirmed.",
    )


def latest_version_for_constraints(entity: str, constraints: SearchConstraints) -> VersionResolution:
    ecosystem = constraints.package_ecosystem
    if not ecosystem:
        lowered = constraints.raw_query.lower()
        if "npm" in lowered or any(marker in lowered for marker in ("javascript", "typescript", "node", "js ")):
            ecosystem = "npm"
        elif "pypi" in lowered or "python" in lowered:
            ecosystem = "pypi"
    if ecosystem == "npm":
        return latest_npm_version(entity, constraints)
    if ecosystem == "pypi":
        return latest_pypi_version(entity, constraints)
    if constraints.profile_name == "minecraft_mods":
        verification = verify_minecraft_candidate(entity, constraints)
        if verification.latest_version:
            return verification.latest_version
    return VersionResolution(entity_name=entity, package_ecosystem=ecosystem, notes="No registry resolver matched this query.")


def result_from_version_resolution(version: VersionResolution) -> dict[str, str]:
    snippet = version.notes
    if version.latest_matching_version:
        snippet = (
            f"Latest matching version: {version.latest_matching_version}. "
            f"Release date: {version.release_date or 'not provided'}. {version.notes}"
        )
    return {
        "title": f"{version.entity_name} latest version",
        "url": version.source_url,
        "snippet": snippet,
        "domain": result_domain(version.source_url),
        "published_date": version.release_date,
        "score": "",
        "latest_matching_version": version.latest_matching_version,
    }


# Public search orchestration and context assembly

def web_search_with_plan(query: str) -> tuple[list[dict[str, str]], SearchPlan]:
    if not looks_like_recommendation_search(query):
        profile = select_domain_profile(query)
        plan = SearchPlan(profile_name="single_query", queries=[query], candidate_pool_target=WEB_SEARCH_MAX_RESULTS)
        results = provider_web_search(query, WEB_SEARCH_MAX_RESULTS, search_depth=TAVILY_SEARCH_DEPTH)
        constraints = query_constraints(query, profile.name)
        if looks_like_legacy_freshness_query(query, constraints):
            entity = legacy_entity_from_query(query, constraints)
            if entity and constraints.profile_name == "minecraft_mods" and constraints.game_version:
                window = parse_legacy_cutoff_window(query)
                freshness = resolve_legacy_freshness(entity, constraints, window.cutoff_date, window.upper_date)
                plan.legacy_freshness.append(freshness)
                if freshness.source_url:
                    results.append(result_from_legacy_freshness(freshness))
                else:
                    plan.verification_notes.append(f"{entity}: {freshness.status}")
        focus_entity = package_name_from_latest_query(query) if looks_like_latest_version_lookup(query) else ""
        if focus_entity:
            version = latest_version_for_constraints(focus_entity, constraints)
            plan.latest_versions.append(version)
            if version.source_url:
                results.append(result_from_version_resolution(version))
        elif is_contradiction_or_correction(query):
            candidate = next((item for item in core_recall_candidates(query, profile.name) if item.lower() in query.lower()), "")
            if candidate:
                verification = verify_candidate_for_list(candidate, constraints, query)
                plan.verified_candidates.append(verification)
                if verification.include_in_answer:
                    results.append(result_from_candidate_verification(verification))
        return unique_search_results(results, WEB_SEARCH_MAX_RESULTS), plan

    plan = build_search_plan(query)
    results: list[dict[str, str]] = []
    result_limit = plan.candidate_pool_target or candidate_pool_target(query)
    if plan.profile_name == "minecraft_mods":
        results.extend(modrinth_api_search(query, result_limit))
    per_query_limit = (
        result_limit
        if len(plan.queries) == 1
        else max(WEB_SEARCH_MAX_RESULTS, (result_limit + len(plan.queries) - 1) // len(plan.queries))
    )
    for search_query in plan.queries:
        fetched = provider_web_search(
            search_query,
            per_query_limit,
            search_depth=TAVILY_RECOMMENDATION_SEARCH_DEPTH,
            include_domains=plan.include_domains,
        )
        if plan.allow_unofficial_sources:
            results.extend(fetched)
        else:
            results.extend(filter_results_for_profile(fetched, plan.profile_name))
    results = unique_search_results(results, result_limit)
    constraints = query_constraints(query, plan.profile_name)
    if looks_like_legacy_freshness_query(query, constraints):
        results = add_legacy_freshness_results(query, plan, results)
    else:
        results = add_missing_core_candidate_verifications(query, plan, results)
    results = add_related_item_results(query, plan, results)
    return unique_search_results(results, result_limit), plan


def web_search(query: str) -> list[dict[str, str]]:
    results, _plan = web_search_with_plan(query)
    return results


def web_search_context(
    query: str,
    results: list[dict[str, str]],
    plan: SearchPlan | None = None,
    search_mode: str = "normal",
) -> str:
    checked_at = now_local().strftime("%d.%m.%Y %H:%M")
    if not results:
        return (
            f"WEB SEARCH CONTEXT\nQuery: {query}\nChecked at: {checked_at}\n"
            "No search results were available. HARD STOP: do not create a factual list, do not infer entities, "
            "and do not replace missing facts with theory. Say that there is no confirmed information."
        )
    lines = [
        "WEB SEARCH CONTEXT",
        f"Query: {query}",
        f"Checked at: {checked_at}",
    ]
    if plan:
        lines.extend(
            [
                f"Search profile: {plan.profile_name}",
                "Search plan used multiple targeted queries. Treat search results as candidate evidence, not as a final answer.",
                f"Candidate pool target: {plan.candidate_pool_target or len(results)}",
            ]
        )
        if plan.verified_candidates:
            lines.append(
                "Core recall check ran targeted lookup for obvious candidates that were missing from the first result pool. "
                "Use only candidates confirmed by a trusted source."
            )
        if plan.latest_versions:
            lines.append(
                "Latest-version resolver ran for constrained version questions. Treat latest as latest matching the requested constraints, not latest overall."
            )
        if plan.legacy_freshness:
            lines.append(
                "Legacy freshness resolver ran. For legacy-version recency, artifact/file/version rows are authoritative; "
                "do not treat project-level activity, newer Minecraft branches, forks, addons, dependencies, or GitHub main-branch commits "
                "as proof that the requested target version is still updated."
            )
        if plan.verification_notes:
            lines.append("Unconfirmed candidate notes: " + "; ".join(plan.verification_notes[:8]))
    lines.extend(
        [
            "Use these results only when relevant. When mentioning sources, write source names or URLs naturally.",
            "Search is a source of facts, not a basis for speculative reasoning. Do not infer new entities or claims from weak snippets.",
            "Use directly supported facts from the results. If evidence is weak or missing, say that clearly.",
            "For recommendation lists, prefer names, platform/version compatibility, and popularity supported by the results.",
            "If the user requested many items, group them by category only when those categories have actual items.",
            "Absence from the first search results is not evidence that an entity does not exist.",
            "Do not write strong negative claims such as 'does not exist', 'does not support this version', or 'no official files' unless an exact entity lookup for the requested constraints was performed and the checked sources support that negative.",
            "If exact lookup is weak or missing, say that the current check did not confirm it and that a targeted project/registry page check is needed.",
            "For user corrections or contradictions, discard the old weak context for that entity and answer only after the fresh targeted lookup.",
            "For legacy-version freshness questions, verify concrete artifacts/files/versions for the requested target version and cutoff date. "
            "Separate original projects, forks/ports, addons, integrations, dependencies, and modpack-only patches.",
            "Never say a legacy target version is still updated unless a matching artifact row has a source URL and freshness status. "
            "If only a newer branch or project-wide update is found, say the target version was not confirmed by the checked artifacts.",
            "Never expose internal retrieval labels such as fact-locked, ALLOWED ENTITIES, selector mode, allow-list, validation, or graph.",
            "Do not use bracketed numeric citations like [1], [1, 4], or [1, 4, 5] in the final answer.",
        ]
    )
    if search_mode == "strict":
        lines.extend(
            [
                "Strict mode is active because the user explicitly requested verified/official/exact results.",
                "The model may only select and render facts from this search context and the provided entity list.",
                "After search, allowed outputs are directly supported facts or 'no confirmation'. Do not add interpretation after weak or missing evidence.",
                "Hard stop: if confirmed data is missing, end that branch of the answer. Do not replace missing facts with theory or industry explanations.",
                "Avoid unsupported generalizations such as 'обычно', 'чаще всего', 'как правило', 'in the ecosystem', 'usually', or 'often'.",
                "Concrete named items in factual lists must be exact selections from VERIFIED ENTITY SET.",
            ]
        )
    for index, result in enumerate(results, start=1):
        meta = []
        if result.get("domain"):
            meta.append(f"Domain: {result['domain']}")
        if result.get("published_date"):
            meta.append(f"Published: {result['published_date']}")
        if result.get("score"):
            meta.append(f"Score: {result['score']}")
        if result.get("verification"):
            meta.append(f"Verification: {result['verification']}")
        if result.get("latest_matching_version"):
            meta.append(f"Latest matching version: {result['latest_matching_version']}")
        if result.get("legacy_status"):
            meta.append(f"Legacy freshness status: {result['legacy_status']}")
        if result.get("evidence_label"):
            meta.append(f"Evidence label: {result['evidence_label']}")
        if result.get("legacy_notes"):
            meta.append(f"Legacy notes: {result['legacy_notes']}")
        meta_text = "\n".join(meta)
        if meta_text:
            meta_text = f"\n{meta_text}"
        reader_text = result.get("reader_text", "")
        reader_block = f"\nReader excerpt:\n{reader_text}" if reader_text else ""
        lines.append(f"[{index}] {result['title']}\nURL: {result['url']}{meta_text}\nSnippet: {result['snippet']}{reader_block}")
    return "\n\n".join(lines)


# Entity extraction / allow-list helpers

def normalize_entity_name(value: str) -> str:
    cleaned = re.sub(r"\s+", " ", value).strip(" \t\n\r-_|/\\")
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = re.sub(r"\*\*|__", "", cleaned)
    return cleaned[:80].strip()


def is_generic_entity_name(value: str) -> bool:
    normalized = normalize_entity_name(value).lower()
    if not normalized or len(normalized) < 3:
        return True
    if normalized in GENERIC_ENTITY_NAMES:
        return True
    if re.fullmatch(r"\d+(?:\.\d+)*", normalized):
        return True
    if len(normalized.split()) > 8:
        return True
    return False


def title_entity(title: str) -> str:
    cleaned = re.sub(r"\s*[-|–—]\s*.*$", "", title).strip()
    cleaned = re.sub(r"\s+(minecraft|mods?|mod|curseforge|modrinth)\b.*$", "", cleaned, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\([^)]*\)", "", cleaned).strip()
    cleaned = normalize_entity_name(cleaned)
    return "" if is_generic_entity_name(cleaned) else cleaned


def slug_entity_from_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    path_parts = [part for part in parsed.path.split("/") if part]
    if not path_parts:
        return ""
    slug = urllib.parse.unquote(path_parts[-1]).replace("-", " ").replace("_", " ")
    slug = normalize_entity_name(slug)
    return "" if is_generic_entity_name(slug) else slug


def extract_allowed_entities(results: list[dict[str, str]] | None) -> set[str]:
    """Extract hard allowed entities only from stable fields: title and URL slug.

    Snippet regex extraction is intentionally forbidden. Snippets are noisy evidence,
    not a safe source of entity names for strict selection.
    """
    entities: set[str] = set()
    if not results:
        return entities
    for result in results:
        title = title_entity(result.get("title", ""))
        if title:
            entities.add(title)
        slug = slug_entity_from_url(result.get("url", ""))
        if slug:
            entities.add(slug)
    return entities


def allowed_entities_context(entities: set[str] | None) -> str:
    if not entities:
        return (
            "VERIFIED ENTITY SET\n"
            "No verified entities were extracted from stable source fields. In strict list answers, do not name concrete entities."
        )
    sorted_entities = sorted(entities, key=lambda item: item.lower())[:120]
    return (
        "VERIFIED ENTITY SET\n"
        "For factual lists, concrete named items must be exact selections from this set. "
        "Do not create entities outside this list:\n"
        + "\n".join(f"- {entity}" for entity in sorted_entities)
    )


def candidate_name_from_line(line: str) -> str:
    cleaned = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).strip()
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = re.sub(r"\*\*|__", "", cleaned)
    cleaned = cleaned.split(" — ", 1)[0].split(" - ", 1)[0].split(":", 1)[0].strip()
    cleaned = re.sub(r"\([^)]*\)", "", cleaned).strip()
    return normalize_entity_name(cleaned)


def is_list_item(line: str) -> bool:
    return bool(re.match(r"^\s*(?:[-*•]|\d+[.)])\s+\S+", line))


def candidate_in_allowed_entities(candidate: str, entities: set[str] | None) -> bool:
    if not entities:
        return False
    normalized = normalize_entity_name(candidate).lower()
    return any(normalized == normalize_entity_name(entity).lower() for entity in entities)


def answer_is_no_confirmation(answer: str) -> bool:
    normalized = answer.lower()
    return any(pattern in normalized for pattern in NO_CONFIRMATION_PATTERNS)


def strip_empty_tail_sections(answer: str) -> str:
    lines = answer.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    while lines:
        last = lines[-1].strip().lower().rstrip(":")
        if last in {"важно", "могу дальше", "notes", "important", "next"}:
            lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
            continue
        break
    return "\n".join(lines).strip()


def is_heading_only_block(block: str) -> bool:
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    line = re.sub(r"<[^>]+>", "", lines[0]).strip()
    line = re.sub(r"^\*\*|\*\*$", "", line).strip()
    if is_list_item(line):
        return False
    lowered = line.lower().rstrip(":")
    if lowered in {"важно", "могу дальше", "notes", "important", "next"}:
        return True
    return line.endswith(":") or (len(line) <= 90 and not re.search(r"[.!?…]$", line))


def strip_empty_sections(answer: str) -> str:
    blocks = [block.strip() for block in re.split(r"\n\s*\n", answer) if block.strip()]
    kept: list[str] = []
    for index, block in enumerate(blocks):
        if not is_heading_only_block(block):
            kept.append(block)
            continue
        following = blocks[index + 1:]
        next_block = next((item for item in following if item.strip()), "")
        if not next_block or is_heading_only_block(next_block):
            continue
        kept.append(block)
    return "\n\n".join(kept).strip()


def hide_internal_labels(answer: str) -> str:
    replacements = {
        "fact-locked режиме": "строгом режиме проверки",
        "fact-locked mode": "strict verification mode",
        "fact-locked": "строгая проверка",
        "ALLOWED ENTITIES": "подтверждённый список",
        "allowed entities": "verified list",
        "allowed_entities": "verified list",
        "selector mode": "режим выбора из подтверждённых данных",
        "allow-list": "подтверждённый список",
        "allowlist": "подтверждённый список",
    }
    cleaned = answer
    for old, new in replacements.items():
        cleaned = re.sub(re.escape(old), new, cleaned, flags=re.IGNORECASE)
    return cleaned


def strip_validator_meta_lines(answer: str) -> str:
    forbidden = (
        "я убрал неподтверждённые пункты",
        "я убрал неподтвержденные пункты",
        "удалено по базе allowed_entities",
        "allowed_entities",
    )
    kept = [
        line
        for line in answer.splitlines()
        if not any(pattern in line.lower() for pattern in forbidden)
    ]
    return "\n".join(kept).strip()


def presentation_sanitize(answer: str) -> str:
    cleaned = strip_empty_tail_sections(answer)
    cleaned = strip_validator_meta_lines(cleaned)
    cleaned = strip_empty_sections(cleaned)
    cleaned = hide_internal_labels(cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


# Final answer safety validation

class AnswerDraft(BaseModel):
    model_config = ConfigDict(extra="ignore")

    final_text: str
    factual_items: list[str]
    negative_claims: list[str]
    uncertain_claims: list[str]
    used_source_titles: list[str]
    requires_exact_lookup: bool = False


def parse_answer_draft_json(raw: str) -> AnswerDraft:
    return AnswerDraft.model_validate_json(raw)


def fact_locked_empty_entities_text() -> str:
    return (
        "Не нашёл достаточно подтверждённых источников, чтобы собрать точный список без догадок. "
        "Можно сузить запрос по версии, платформе, категории или разрешить неполный список только из подтверждённых пунктов."
    )


def exact_lookup_was_recorded(context: WebSearchAugmentation) -> bool:
    plan = context.search_plan
    if not plan:
        return False
    if any(candidate.include_in_answer for candidate in plan.verified_candidates):
        return True
    if any(item.source_url and item.status != "unknown" for item in plan.legacy_freshness):
        return True
    return any(version.confidence == "high" and bool(version.source_url) for version in plan.latest_versions)


def weak_negative_claim_text() -> str:
    return (
        "В текущей проверке я не нашёл подтверждения в источниках. "
        "Это не доказывает, что сущность не существует или не поддерживает ограничения; "
        "для сильного отрицательного вывода нужна точечная проверка страницы проекта или реестра."
    )


def render_validated_answer_draft(draft: AnswerDraft, augmentation: WebSearchAugmentation) -> str:
    if (draft.negative_claims or draft.requires_exact_lookup) and not exact_lookup_was_recorded(augmentation):
        return weak_negative_claim_text()

    answer = draft.final_text
    if getattr(augmentation, "search_mode", "normal") == "strict" and draft.factual_items:
        unsupported = {
            normalize_entity_name(item).lower()
            for item in draft.factual_items
            if not candidate_in_allowed_entities(item, augmentation.allowed_entities)
        }
        if unsupported:
            kept_lines = []
            for line in answer.splitlines():
                candidate = candidate_name_from_line(line) if is_list_item(line) else ""
                if candidate and normalize_entity_name(candidate).lower() in unsupported:
                    continue
                kept_lines.append(line)
            answer = "\n".join(kept_lines).strip()

    return finalize_answer(answer, augmentation)


def answer_has_substance(answer: str) -> bool:
    for line in answer.splitlines():
        stripped = line.strip()
        if not stripped or is_heading_only_block(stripped):
            continue
        if is_list_item(stripped) or len(stripped) > 40:
            return True
    return False


def finalize_answer(answer: str, context: WebSearchAugmentation) -> str:
    answer = presentation_sanitize(answer)
    if looks_like_negative_claim(answer) and not exact_lookup_was_recorded(context):
        return weak_negative_claim_text()
    if getattr(context, "search_mode", "normal") != "strict":
        return answer
    if context.early_exit_text:
        return context.early_exit_text
    if not context.results:
        return (
            "Не нашёл подтверждённых источников по этому запросу, поэтому не буду собирать список из памяти. "
            "Попробуй уточнить версию, платформу или конкретную категорию."
        )
    if FACT_LOCK_REQUIRE_ALLOWED_ENTITY and not context.allowed_entities:
        return fact_locked_empty_entities_text()

    removed: list[str] = []
    kept_lines: list[str] = []
    for line in answer.splitlines():
        if FACT_LOCK_REMOVE_META_REASONING and any(pattern in line.lower() for pattern in META_REASONING_PATTERNS):
            removed.append(candidate_name_from_line(line) or "meta reasoning")
            continue
        if FACT_LOCK_REQUIRE_ALLOWED_ENTITY and is_list_item(line):
            candidate = candidate_name_from_line(line)
            supported = candidate_in_allowed_entities(candidate, context.allowed_entities)
            if not supported:
                removed.append(candidate)
                continue
        kept_lines.append(line)

    cleaned = presentation_sanitize("\n".join(kept_lines).strip())
    if not removed:
        return answer
    if answer_is_no_confirmation(answer) or answer_is_no_confirmation(cleaned):
        return cleaned or fact_locked_empty_entities_text()
    return cleaned if answer_has_substance(cleaned) else (
        "Не смог подтвердить пункты списка источниками, поэтому не буду выдавать их как факт."
    )


def validate_fact_locked_answer(answer: str, augmentation: WebSearchAugmentation) -> str:
    return finalize_answer(answer, augmentation)


async def text_with_optional_web_search(
    text: str,
    history_rows: list[Any] | None = None,
    *,
    lux: bool = False,
) -> WebSearchAugmentation:
    if not should_use_web_search(text):
        return WebSearchAugmentation(text=text)
    query = contextual_search_query(text, history_rows)
    if not query:
        return WebSearchAugmentation(text=text)
    search_mode = determine_search_mode(query)
    fact_locked = search_mode == "strict"
    try:
        results, search_plan = await asyncio.to_thread(web_search_with_plan, query)
        results = await asyncio.to_thread(enrich_results_with_reader, query, results, search_plan, lux=lux)
        context = web_search_context(query, results, search_plan, search_mode)
    except Exception as exc:
        logger.warning("Web search failed for query %r: %s", query, exc)
        context = (
            f"WEB SEARCH CONTEXT\nQuery: {query}\nLive search failed. "
            "HARD STOP: do not invent facts or lists from memory."
        )
        results = []
        search_plan = SearchPlan(profile_name="failed", queries=[query])
    allowed_entities = extract_allowed_entities(results)
    early_exit_text = fact_locked_empty_entities_text() if fact_locked and results and not allowed_entities else ""
    fact_lock_instruction = ""
    if fact_locked:
        fact_lock_instruction = (
            "This is a strict factual retrieval task. Use only confirmed facts from search/context. "
            "Do not use model knowledge outside the retrieved context. "
            "Concrete named items in factual lists must be exact selections from VERIFIED ENTITY SET. "
            "Do not create list items, names, products, packages, tools, APIs, mods, addons, versions, or compatibility claims from scratch. "
            "If search did not confirm enough items, say that and provide a shorter verified answer. "
            "Do not explain the industry, concept, ecosystem, trend, or why missing data might be missing. "
            "Never expose internal labels such as fact-locked, ALLOWED ENTITIES, selector mode, allow-list, validation, or graph to the user. "
        )
    if fact_locked and not results:
        fact_lock_instruction += "No verified results are available, so do not provide a factual list. "
    if early_exit_text:
        fact_lock_instruction += "No verified entities were extracted, so do not provide concrete named items. "
    return WebSearchAugmentation(
        text=(
            f"{context}\n\n{allowed_entities_context(allowed_entities) if fact_locked else ''}\n\nUSER MESSAGE\n{text}\n\n"
            f"{fact_lock_instruction}"
            "Answer naturally from the search evidence. "
            "If search context is weak or empty, say that clearly. "
            "If a user points out a missed entity or disputes a version, rely on the fresh targeted lookup in this context; do not repeat an older weak negative. "
            "Never turn absence from broad results into 'does not exist' or 'does not support this version' unless exact lookup evidence supports that. "
            "For legacy-version freshness, check artifact/file/version evidence for the requested target version, not only project activity. "
            "Use freshness statuses and source URLs when saying whether a target version is active, stale, a fork/port, addon-only, or unknown. "
            "Do not mix original projects, forks, addons, integrations, dependencies, and modpack-only patches. "
            "For large recommendation lists, use concise categorized sections only if there are confirmed items for them; do not output empty sections. "
            "Do not include bracketed numeric source citations like [1, 4, 5]."
        ),
        query=query,
        fact_locked=fact_locked,
        search_mode=search_mode,
        results=results,
        allowed_entities=allowed_entities,
        search_plan=search_plan,
        early_exit_text=early_exit_text,
    )
