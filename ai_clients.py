import asyncio
import base64
import json
import logging
import re
from typing import Any, Awaitable, Callable, Optional

import aiosqlite
from google import genai
from google.genai import types as genai_types
import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from config import (
    AI_PROVIDER_FREE,
    AI_PROVIDER_LUX,
    AI_PROVIDER_LUX_FALLBACK,
    FREE_AI_MIN_INTERVAL_SEC,
    GEMINI_API_KEY,
    HISTORY_CONTEXT_MAX_CHARS,
    HISTORY_CONTEXT_RECENT_MESSAGES,
    HISTORY_CONTEXT_RELEVANT_MESSAGES,
    LUX_AI_MIN_INTERVAL_SEC,
    MODEL_FREE,
    MODEL_LUX,
    NVIDIA_NIM_API_KEY,
    NVIDIA_NIM_BASE_URL,
    NVIDIA_NIM_MODEL_LUX,
)
from prompts import system_prompt
from web_search import is_context_reset_message, text_with_optional_web_search, validate_fact_locked_answer

logger = logging.getLogger(__name__)

NIM_TIMEOUT_SEC = 90.0

HISTORY_STOPWORDS = {
    "а", "без", "бы", "в", "во", "вот", "для", "до", "его", "ее", "её", "если", "же", "за",
    "и", "или", "из", "к", "как", "ко", "ли", "мне", "можно", "на", "над", "не", "но", "о",
    "об", "от", "по", "под", "при", "с", "со", "так", "то", "у", "что", "чтобы", "это", "я",
    "the", "a", "an", "and", "or", "to", "for", "of", "in", "on", "with", "is", "are",
}

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
ai_model_rate_locks = {"free": asyncio.Lock(), "lux": asyncio.Lock()}
last_ai_request_monotonic = {"free": 0.0, "lux": 0.0}

GetHistory = Callable[[int], Awaitable[list[aiosqlite.Row]]]
_get_history: Optional[GetHistory] = None


class NimTextContentPart(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: str | None = None
    text: str = ""


class NimMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content: str | list[NimTextContentPart] | None = None


class NimChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    message: NimMessage


class NimChatCompletionResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    choices: list[NimChoice] = Field(default_factory=list)


def extract_nim_content(response: NimChatCompletionResponse) -> str:
    if not response.choices:
        raise RuntimeError("NVIDIA NIM returned no choices")
    content = response.choices[0].message.content
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return "\n".join(
            part.text.strip()
            for part in content
            if part.text.strip() and part.type in {None, "text"}
        ).strip()
    return ""


def configure_ai_dependencies(get_history: GetHistory) -> None:
    global _get_history
    _get_history = get_history


async def close_ai_clients() -> None:
    if gemini_client is None:
        return
    aclient = getattr(gemini_client, "aio", None)
    close = getattr(aclient, "aclose", None)
    if close is not None:
        await close()


async def get_history_rows(user_id: int) -> list[aiosqlite.Row]:
    if _get_history is None:
        raise RuntimeError("AI dependencies are not configured")
    return await _get_history(user_id)


def selected_provider(lux: bool) -> str:
    return AI_PROVIDER_LUX if lux else AI_PROVIDER_FREE


def selected_model(lux: bool) -> str:
    if selected_provider(lux) == "nim":
        return NVIDIA_NIM_MODEL_LUX
    return MODEL_LUX if lux else MODEL_FREE


def history_content(row: aiosqlite.Row) -> str:
    return str(row["content"] or "")


def history_terms(text: str) -> set[str]:
    words = re.findall(r"[A-Za-zА-Яа-яЁё0-9_.+-]{3,}", text.lower())
    return {word for word in words if word not in HISTORY_STOPWORDS}


def compact_history_rows(history_rows: list[aiosqlite.Row], current_text: str) -> list[aiosqlite.Row]:
    if not history_rows:
        return []
    recent_count = max(0, HISTORY_CONTEXT_RECENT_MESSAGES)
    relevant_count = max(0, HISTORY_CONTEXT_RELEVANT_MESSAGES)
    selected_indexes = set(range(max(0, len(history_rows) - recent_count), len(history_rows)))
    terms = history_terms(current_text)
    if relevant_count > 0 and terms:
        scored: list[tuple[int, int]] = []
        for index, row in enumerate(history_rows[: max(0, len(history_rows) - recent_count)]):
            overlap = len(terms & history_terms(history_content(row)))
            if overlap:
                scored.append((overlap, index))
        scored.sort(reverse=True)
        selected_indexes.update(index for _, index in scored[:relevant_count])
    selected = [history_rows[index] for index in sorted(selected_indexes)]
    max_chars = max(500, HISTORY_CONTEXT_MAX_CHARS)
    kept: list[aiosqlite.Row] = []
    total_chars = 0
    for row in reversed(selected):
        row_len = len(history_content(row))
        if kept and total_chars + row_len > max_chars:
            continue
        kept.append(row)
        total_chars += row_len
    return list(reversed(kept))


async def wait_for_global_ai_slot(lux: bool) -> None:
    key = "lux" if lux else "free"
    min_interval = LUX_AI_MIN_INTERVAL_SEC if lux else FREE_AI_MIN_INTERVAL_SEC
    if min_interval <= 0:
        return
    async with ai_model_rate_locks[key]:
        loop = asyncio.get_running_loop()
        now = loop.time()
        wait_seconds = min_interval - (now - last_ai_request_monotonic[key])
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)
        last_ai_request_monotonic[key] = loop.time()


def nvidia_nim_request(payload: dict[str, Any]) -> str:
    if not NVIDIA_NIM_API_KEY:
        raise RuntimeError("Set NVIDIA_NIM_API_KEY in .env")
    headers = {
        "Authorization": f"Bearer {NVIDIA_NIM_API_KEY}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=NIM_TIMEOUT_SEC, follow_redirects=True) as client:
            response = client.post(NVIDIA_NIM_BASE_URL, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"NVIDIA NIM request failed: {exc}") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"NVIDIA NIM HTTP {response.status_code}: {response.text[:1000]}")
    try:
        parsed = response.json()
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"NVIDIA NIM returned invalid JSON: {response.text[:1000]}") from exc
    try:
        parsed_response = NimChatCompletionResponse.model_validate(parsed)
    except ValidationError as exc:
        raise RuntimeError(f"NVIDIA NIM malformed response: {exc}") from exc
    try:
        return extract_nim_content(parsed_response)
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}: {response.text[:1000]}") from exc


def build_chat_messages(history_rows: list[aiosqlite.Row], lux: bool) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt(lux)}]
    for row in history_rows:
        role = row["role"] if row["role"] in {"user", "assistant"} else "user"
        messages.append({"role": role, "content": row["content"]})
    return messages


async def ask_nvidia_nim_text(user_id: int, text: str, lux: bool, history_rows: Optional[list[aiosqlite.Row]] = None) -> str:
    messages = build_chat_messages(history_rows if history_rows is not None else await get_history_rows(user_id), lux)
    messages.append({"role": "user", "content": text})
    await wait_for_global_ai_slot(lux)
    return await asyncio.to_thread(nvidia_nim_request, {"model": selected_model(lux), "messages": messages})


async def ask_nvidia_nim_photo(user_id: int, prompt: str, image_bytes: bytes, lux: bool) -> str:
    messages = build_chat_messages(compact_history_rows(await get_history_rows(user_id), prompt), lux)
    user_prompt = prompt.strip() or "Рассмотри фото подробно и дай полезные выводы."
    image_data = base64.b64encode(image_bytes).decode("ascii")
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_data}"}},
            ],
        }
    )
    await wait_for_global_ai_slot(lux)
    return await asyncio.to_thread(nvidia_nim_request, {"model": selected_model(lux), "messages": messages})


async def ask_gemini_text(user_id: int, text: str, lux: bool, history_rows: Optional[list[aiosqlite.Row]] = None) -> str:
    if gemini_client is None:
        raise RuntimeError("Set GEMINI_API_KEY in .env")
    rows = history_rows if history_rows is not None else await get_history_rows(user_id)
    history = "\n".join(f"{r['role']}: {r['content']}" for r in rows)
    prompt_input = f"Previous dialogue:\n{history}\n\nCurrent user message:\n{text}"
    await wait_for_global_ai_slot(lux)
    response = await gemini_client.aio.models.generate_content(
        model=MODEL_LUX if lux else MODEL_FREE,
        contents=prompt_input,
        config=genai_types.GenerateContentConfig(system_instruction=system_prompt(lux)),
    )
    return (response.text or "").strip()


async def ask_gemini_photo(user_id: int, prompt: str, image_bytes: bytes, lux: bool) -> str:
    if gemini_client is None:
        raise RuntimeError("Set GEMINI_API_KEY in .env")
    rows = compact_history_rows(await get_history_rows(user_id), prompt)
    history = "\n".join(f"{r['role']}: {r['content']}" for r in rows)
    user_prompt = prompt.strip() or "Рассмотри фото подробно и дай полезные выводы."
    await wait_for_global_ai_slot(lux)
    response = await gemini_client.aio.models.generate_content(
        model=MODEL_LUX if lux else MODEL_FREE,
        contents=[
            f"Previous dialogue:\n{history}\n\nCurrent user asks about an image:\n{user_prompt}",
            genai_types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
        ],
        config=genai_types.GenerateContentConfig(system_instruction=system_prompt(lux)),
    )
    return (response.text or "").strip()


async def ask_ai(user_id: int, text: str, lux: bool) -> str:
    provider = selected_provider(lux)
    history_rows = await get_history_rows(user_id)
    compact_rows = [] if is_context_reset_message(text) else compact_history_rows(history_rows, text)
    augmentation = await text_with_optional_web_search(text, compact_rows, lux=lux)
    text_for_model = augmentation.text
    try:
        if provider == "nim":
            answer = await ask_nvidia_nim_text(user_id, text_for_model, lux, compact_rows)
        else:
            answer = await ask_gemini_text(user_id, text_for_model, lux, compact_rows)
        return validate_fact_locked_answer(answer, augmentation)
    except Exception as exc:
        if lux and provider == "nim" and AI_PROVIDER_LUX_FALLBACK == "gemini":
            logger.warning("NVIDIA NIM text failed, falling back to Gemini: %s", exc)
            answer = await ask_gemini_text(user_id, text_for_model, lux, compact_rows)
            return validate_fact_locked_answer(answer, augmentation)
        raise


async def ask_ai_photo(user_id: int, prompt: str, image_bytes: bytes, lux: bool) -> str:
    provider = selected_provider(lux)
    try:
        if provider == "nim":
            return await ask_nvidia_nim_photo(user_id, prompt, image_bytes, lux)
        return await ask_gemini_photo(user_id, prompt, image_bytes, lux)
    except Exception as exc:
        if lux and provider == "nim" and AI_PROVIDER_LUX_FALLBACK == "gemini":
            logger.warning("NVIDIA NIM photo failed, falling back to Gemini: %s", exc)
            return await ask_gemini_photo(user_id, prompt, image_bytes, lux)
        raise
