import unittest
from unittest.mock import patch
from types import SimpleNamespace
import asyncio
import importlib
import json
import os
import re
import tempfile

import aiosqlite
import httpx
from pydantic import ValidationError

import ai_clients
import search_http
import web_search
import config
from prompts import is_identity_question, system_prompt
from web_search import (
    SearchPlan,
    WebSearchAugmentation,
    VersionResolution,
    build_search_plan,
    contextual_search_query,
    determine_search_mode,
    enrich_results_with_reader,
    finalize_answer,
    is_context_reset_message,
    presentation_sanitize,
    recommendation_result_limit,
    requested_recommendation_count,
    filter_results_by_domains,
    filter_results_for_profile,
    modrinth_api_search,
)


def fake_tg_user(user_id: int, username: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, username=username, first_name=f"User {user_id}")


class ReferralAbuseProtectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        config.BOT_TOKEN = "123456:TEST_TOKEN"
        cls.bot_module = importlib.import_module("bot")

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(cls.bot_module.bot.session.close())

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_db_path = self.bot_module.DB_PATH
        self.bot_module.DB_PATH = f"{self.temp_dir.name}/test.sqlite3"
        asyncio.run(self.bot_module.init_db())

    def tearDown(self) -> None:
        self.bot_module.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    def test_referral_bonus_waits_for_first_successful_request(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "referrer"))
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)

            referrer = await self.bot_module.get_user(1)
            invitee = await self.bot_module.get_user(2)
            self.assertEqual(int(referrer["referred_count"]), 0)
            self.assertEqual(int(referrer["referral_daily_bonus"]), 0)
            self.assertEqual(int(invitee["referral_confirmed"]), 0)

            await self.bot_module.confirm_referral_after_first_request(2)
            await self.bot_module.confirm_referral_after_first_request(2)

            referrer = await self.bot_module.get_user(1)
            invitee = await self.bot_module.get_user(2)
            self.assertEqual(int(referrer["referred_count"]), 1)
            self.assertEqual(int(referrer["referral_daily_bonus"]), self.bot_module.REFERRAL_DAILY_BONUS)
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_repeated_confirmation_does_not_credit_twice(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "referrer"))
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)

            for _ in range(3):
                await self.bot_module.confirm_referral_after_first_request(2)

            referrer = await self.bot_module.get_user(1)
            self.assertEqual(int(referrer["referred_count"]), 1)
            self.assertEqual(int(referrer["referral_daily_bonus"]), self.bot_module.REFERRAL_DAILY_BONUS)

        asyncio.run(scenario())

    def test_parallel_confirmation_does_not_credit_twice(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "referrer"))
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)

            await asyncio.gather(
                *(self.bot_module.confirm_referral_after_first_request(2) for _ in range(8))
            )

            referrer = await self.bot_module.get_user(1)
            invitee = await self.bot_module.get_user(2)
            self.assertEqual(int(referrer["referred_count"]), 1)
            self.assertEqual(int(referrer["referral_daily_bonus"]), self.bot_module.REFERRAL_DAILY_BONUS)
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_unknown_referrer_is_ignored(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=999)

            invitee = await self.bot_module.get_user(2)
            self.assertIsNone(invitee["referred_by"])
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_self_referral_is_ignored(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=2)

            invitee = await self.bot_module.get_user(2)
            self.assertIsNone(invitee["referred_by"])
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_banned_referrer_is_ignored_on_start(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "referrer"))
            async with aiosqlite.connect(self.bot_module.DB_PATH) as db:
                await db.execute("UPDATE users SET is_banned = 1 WHERE user_id = ?", (1,))
                await db.commit()

            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)

            invitee = await self.bot_module.get_user(2)
            self.assertIsNone(invitee["referred_by"])
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_referrer_banned_after_start_gets_no_bonus(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "referrer"))
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)
            async with aiosqlite.connect(self.bot_module.DB_PATH) as db:
                await db.execute("UPDATE users SET is_banned = 1 WHERE user_id = ?", (1,))
                await db.commit()

            await self.bot_module.confirm_referral_after_first_request(2)

            referrer = await self.bot_module.get_user(1)
            invitee = await self.bot_module.get_user(2)
            self.assertEqual(int(referrer["referred_count"]), 0)
            self.assertEqual(int(referrer["referral_daily_bonus"]), 0)
            self.assertEqual(int(invitee["referral_confirmed"]), 1)

        asyncio.run(scenario())

    def test_existing_user_referrer_is_not_rewritten(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "first_referrer"))
            await self.bot_module.ensure_user(fake_tg_user(3, "other_referrer"))
            await self.bot_module.ensure_user(fake_tg_user(2, "invitee"), referrer_id=1)

            await self.bot_module.ensure_user(fake_tg_user(2, "invitee_renamed"), referrer_id=3)

            invitee = await self.bot_module.get_user(2)
            self.assertEqual(int(invitee["referred_by"]), 1)
            self.assertEqual(invitee["username"], "invitee_renamed")
            self.assertEqual(int(invitee["referral_confirmed"]), 0)

        asyncio.run(scenario())

    def test_referral_confirmed_migration_is_idempotent_for_existing_users(self) -> None:
        async def scenario() -> None:
            async with aiosqlite.connect(self.bot_module.DB_PATH) as db:
                await db.execute("DROP TABLE users")
                await db.execute(
                    """
                    CREATE TABLE users (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT,
                        first_name TEXT,
                        referred_by INTEGER,
                        referred_count INTEGER NOT NULL DEFAULT 0,
                        base_daily_limit INTEGER NOT NULL DEFAULT 25,
                        referral_daily_bonus INTEGER NOT NULL DEFAULT 0,
                        free_requests_left INTEGER NOT NULL DEFAULT 25,
                        bonus_requests_left INTEGER NOT NULL DEFAULT 0,
                        last_reset_date TEXT,
                        subscription_until TEXT,
                        mode TEXT NOT NULL DEFAULT 'free',
                        created_at TEXT NOT NULL,
                        is_banned INTEGER NOT NULL DEFAULT 0
                    )
                    """
                )
                await db.execute(
                    """
                    INSERT INTO users (
                        user_id, username, first_name, referred_by, referred_count,
                        base_daily_limit, referral_daily_bonus, free_requests_left,
                        bonus_requests_left, last_reset_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (1, "old_referrer", "Old", None, 1, 25, self.bot_module.REFERRAL_DAILY_BONUS, 27, 0, "2026-06-22", "2026-06-22T00:00:00+03:00"),
                )
                await db.commit()

            await self.bot_module.init_db()
            await self.bot_module.init_db()
            await self.bot_module.confirm_referral_after_first_request(1)

            user = await self.bot_module.get_user(1)
            self.assertEqual(int(user["referral_confirmed"]), 1)
            self.assertEqual(int(user["referred_count"]), 1)
            self.assertEqual(int(user["referral_daily_bonus"]), self.bot_module.REFERRAL_DAILY_BONUS)

        asyncio.run(scenario())


class RequestConsumptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        config.BOT_TOKEN = "123456:TEST_TOKEN"
        cls.bot_module = importlib.import_module("bot")

    @classmethod
    def tearDownClass(cls) -> None:
        asyncio.run(cls.bot_module.bot.session.close())

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_db_path = self.bot_module.DB_PATH
        self.bot_module.DB_PATH = f"{self.temp_dir.name}/test.sqlite3"
        asyncio.run(self.bot_module.init_db())

    def tearDown(self) -> None:
        self.bot_module.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    async def _set_balance(self, user_id: int, column: str, amount: int) -> None:
        async with aiosqlite.connect(self.bot_module.DB_PATH) as db:
            await db.execute(f"UPDATE users SET {column} = ? WHERE user_id = ?", (amount, user_id))
            await db.commit()

    def test_parallel_consumption_never_exceeds_balance(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "user"))
            await self._set_balance(1, "free_requests_left", 3)

            results = await asyncio.gather(*(self.bot_module.consume_request(1) for _ in range(10)))

            allowed = [result for result in results if result[0]]
            self.assertEqual(len(allowed), 3)
            user = await self.bot_module.get_user(1)
            self.assertEqual(int(user["free_requests_left"]), 0)

        asyncio.run(scenario())

    def test_bonus_requests_are_consumed_after_free_balance_is_exhausted(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "user"))
            await self._set_balance(1, "free_requests_left", 1)
            await self._set_balance(1, "bonus_requests_left", 2)

            sources = []
            for _ in range(4):
                allowed, source = await self.bot_module.consume_request(1)
                if allowed:
                    sources.append(source)

            self.assertEqual(sources, ["free", "bonus", "bonus"])
            user = await self.bot_module.get_user(1)
            self.assertEqual(int(user["free_requests_left"]), 0)
            self.assertEqual(int(user["bonus_requests_left"]), 0)

        asyncio.run(scenario())

    def test_consumption_is_denied_when_balance_is_zero(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "user"))
            await self._set_balance(1, "free_requests_left", 0)
            await self._set_balance(1, "bonus_requests_left", 0)

            allowed, source = await self.bot_module.consume_request(1)

            self.assertFalse(allowed)
            self.assertEqual(source, "none")

        asyncio.run(scenario())

    def test_refund_restores_consumed_request(self) -> None:
        async def scenario() -> None:
            await self.bot_module.ensure_user(fake_tg_user(1, "user"))

            allowed, source = await self.bot_module.consume_request(1)
            self.assertTrue(allowed)
            await self.bot_module.refund_request(1, source)

            user = await self.bot_module.get_user(1)
            self.assertEqual(int(user["free_requests_left"]), self.bot_module.BASE_DAILY_LIMIT)

        asyncio.run(scenario())


class FakeNimClient:
    payload: object = {}
    status_code = 200

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs

    def __enter__(self) -> "FakeNimClient":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def post(self, url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(
            self.status_code,
            json=self.payload,
            request=httpx.Request("POST", url),
        )


class SearchPipelineSmokeTests(unittest.TestCase):
    def test_public_web_search_imports_stay_available(self) -> None:
        public_names = [
            "should_use_web_search",
            "web_search_with_plan",
            "web_search",
            "web_search_context",
            "validate_fact_locked_answer",
            "text_with_optional_web_search",
        ]
        for name in public_names:
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(web_search, name)))

    def test_search_http_helpers_are_importable_from_search_http_module(self) -> None:
        public_names = ["SearchHTTPError", "http_get_json", "http_post_json", "http_get_text"]
        for name in public_names:
            with self.subTest(name=name):
                self.assertTrue(hasattr(search_http, name))

    def test_answer_draft_valid_renders_final_text(self) -> None:
        raw = json.dumps(
            {
                "final_text": "Confirmed answer.",
                "factual_items": ["Confirmed answer"],
                "negative_claims": [],
                "uncertain_claims": [],
                "used_source_titles": ["Source"],
            }
        )
        draft = web_search.parse_answer_draft_json(raw)
        augmentation = WebSearchAugmentation(text="", search_mode="normal")

        rendered = web_search.render_validated_answer_draft(draft, augmentation)

        self.assertEqual(rendered, "Confirmed answer.")

    def test_answer_draft_negative_claim_without_exact_lookup_is_softened(self) -> None:
        draft = web_search.AnswerDraft(
            final_text="ExamplePackage does not exist.",
            factual_items=[],
            negative_claims=["ExamplePackage does not exist."],
            uncertain_claims=[],
            used_source_titles=[],
        )
        augmentation = WebSearchAugmentation(
            text="",
            search_mode="normal",
            results=[{"title": "Search result", "url": "https://example.com/a", "snippet": ""}],
            search_plan=SearchPlan("single_query", ["query"]),
        )

        rendered = web_search.render_validated_answer_draft(draft, augmentation)

        self.assertEqual(rendered, web_search.weak_negative_claim_text())

    def test_answer_draft_negative_claim_after_failed_exact_lookup_is_softened(self) -> None:
        draft = web_search.AnswerDraft(
            final_text="ExamplePackage does not exist.",
            factual_items=[],
            negative_claims=["ExamplePackage does not exist."],
            uncertain_claims=[],
            used_source_titles=[],
        )
        augmentation = WebSearchAugmentation(
            text="",
            search_mode="normal",
            results=[],
            search_plan=SearchPlan(
                "single_query",
                ["query"],
                verified_candidates=[
                    web_search.CandidateVerification(
                        candidate_name="ExamplePackage",
                        caveats="No trusted source confirmed this candidate during targeted lookup.",
                    )
                ],
            ),
        )

        rendered = web_search.render_validated_answer_draft(draft, augmentation)

        self.assertEqual(rendered, web_search.weak_negative_claim_text())

    def test_answer_draft_strict_mode_removes_unsupported_factual_items(self) -> None:
        draft = web_search.AnswerDraft(
            final_text="1. Allowed Mod\n2. Made Up Mod",
            factual_items=["Allowed Mod", "Made Up Mod"],
            negative_claims=[],
            uncertain_claims=[],
            used_source_titles=["Allowed Source"],
        )
        augmentation = WebSearchAugmentation(
            text="",
            search_mode="strict",
            results=[{"title": "Allowed Mod", "url": "https://example.com/allowed", "snippet": ""}],
            allowed_entities={"Allowed Mod"},
        )

        rendered = web_search.render_validated_answer_draft(draft, augmentation)

        self.assertIn("Allowed Mod", rendered)
        self.assertNotIn("Made Up Mod", rendered)

    def test_answer_draft_malformed_json_raises_validation_error(self) -> None:
        with self.assertRaises(ValidationError):
            web_search.parse_answer_draft_json("{not json")

    def test_production_ask_ai_path_does_not_use_answer_draft_renderer(self) -> None:
        names = set(ai_clients.ask_ai.__code__.co_names)

        self.assertIn("validate_fact_locked_answer", names)
        self.assertNotIn("render_validated_answer_draft", names)

    def test_nim_response_with_string_content(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {"choices": [{"message": {"content": " hello "}}]}
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                content = ai_clients.nvidia_nim_request({"model": "m", "messages": []})
            self.assertEqual(content, "hello")
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_nim_response_with_list_text_content(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "hello"},
                                {"type": "text", "text": "world"},
                            ]
                        }
                    }
                ]
            }
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                content = ai_clients.nvidia_nim_request({"model": "m", "messages": []})
            self.assertEqual(content, "hello\nworld")
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_nim_response_with_list_content_skips_empty_text_parts(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": ""},
                                {"type": "text", "text": "  hello  "},
                                {"type": "text", "text": "   "},
                                {"text": "world"},
                            ]
                        }
                    }
                ]
            }
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                content = ai_clients.nvidia_nim_request({"model": "m", "messages": []})
            self.assertEqual(content, "hello\nworld")
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_nim_response_with_list_content_ignores_non_text_parts(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "image_url", "text": "ignored"},
                                {"type": "text", "text": "kept"},
                            ]
                        }
                    }
                ]
            }
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                content = ai_clients.nvidia_nim_request({"model": "m", "messages": []})
            self.assertEqual(content, "kept")
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_nim_response_with_empty_choices_raises_runtime_error(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {"choices": []}
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                with self.assertRaisesRegex(RuntimeError, "returned no choices"):
                    ai_clients.nvidia_nim_request({"model": "m", "messages": []})
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_malformed_nim_response_raises_clear_runtime_error(self) -> None:
        original_key = ai_clients.NVIDIA_NIM_API_KEY
        try:
            ai_clients.NVIDIA_NIM_API_KEY = "key"
            FakeNimClient.payload = {"choices": [{}]}
            FakeNimClient.status_code = 200
            with patch("ai_clients.httpx.Client", FakeNimClient):
                with self.assertRaisesRegex(RuntimeError, "malformed response"):
                    ai_clients.nvidia_nim_request({"model": "m", "messages": []})
        finally:
            ai_clients.NVIDIA_NIM_API_KEY = original_key

    def test_system_prompt_is_not_coder_first(self) -> None:
        prompt = system_prompt(False)
        self.assertIn("ordinary life", prompt)
        self.assertIn("non-development topics", prompt)
        self.assertNotIn("technical selections", prompt)
        self.assertNotIn("For code, use", prompt)

    def test_identity_questions_with_version_do_not_fall_through(self) -> None:
        self.assertTrue(is_identity_question("какая у тебя версия"))
        self.assertTrue(is_identity_question("какая у тебя модель"))
        self.assertTrue(is_identity_question("какой у тебя тариф"))

    def test_common_searches_are_not_strict(self) -> None:
        queries = [
            "а просто 20 модов можешь найти?",
            "10 популярных библиотек для Java",
            "найди 15 CRM систем для малого бизнеса",
            "best project management tools 2026",
            "поищи 12 приложений для заметок на Android",
            "top Python packages for data validation",
            "поищи популярные майнкрафт моды forge 1.20.1",
            "find popular minecraft mods forge 1.20.1",
            "поищи popular minecraft mods forge 1.20.1",
        ]
        for query in queries:
            with self.subTest(query=query):
                self.assertEqual(determine_search_mode(query), "normal")

    def test_recommendation_queries_use_web_search_in_smart_mode(self) -> None:
        queries = [
            ("10 popular Java libraries", 10),
            ("Find popular JS libraries for data validation", 0),
            ("Recommend free self-hosted search engines for RAG", 0),
            ("Find 10 recent papers about solid-state batteries", 10),
            (
                "\u041f\u043e\u0434\u0431\u0435\u0440\u0438 10 \u043f\u043e\u043f\u0443\u043b\u044f\u0440\u043d\u044b\u0445 "
                "\u0441\u043c\u0430\u0440\u0442\u0444\u043e\u043d\u043e\u0432 \u0434\u043e 50000 \u0440\u0443\u0431\u043b\u0435\u0439",
                10,
            ),
            (
                "\u041d\u0430\u0439\u0434\u0438 15 CRM \u0441\u0438\u0441\u0442\u0435\u043c "
                "\u0434\u043b\u044f \u043c\u0430\u043b\u043e\u0433\u043e \u0431\u0438\u0437\u043d\u0435\u0441\u0430",
                15,
            ),
            (
                "\u041f\u043e\u0438\u0449\u0438 12 \u043f\u0440\u0438\u043b\u043e\u0436\u0435\u043d\u0438\u0439 "
                "\u0434\u043b\u044f \u0437\u0430\u043c\u0435\u0442\u043e\u043a \u043d\u0430 Android",
                12,
            ),
            (
                "\u041f\u043e\u0434\u0431\u0435\u0440\u0438 10 \u043f\u043e\u043f\u0443\u043b\u044f\u0440\u043d\u044b\u0445 Python "
                "\u0431\u0438\u0431\u043b\u0438\u043e\u0442\u0435\u043a \u0434\u043b\u044f HTTP \u0438 API",
                10,
            ),
        ]
        for query, count in queries:
            with self.subTest(query=query):
                cleaned = web_search.clean_search_query(query)
                self.assertTrue(web_search.looks_like_recommendation_search(cleaned))
                self.assertTrue(web_search.should_use_web_search(query))
                if count:
                    self.assertEqual(requested_recommendation_count(cleaned), count)
                    self.assertEqual(web_search.candidate_pool_target(cleaned), max(count * 2, 30))

    def test_non_programming_queries_select_relevant_profiles(self) -> None:
        cases = [
            (
                "\u041f\u043e\u0434\u0431\u0435\u0440\u0438 10 \u043f\u043e\u043f\u0443\u043b\u044f\u0440\u043d\u044b\u0445 "
                "\u0441\u043c\u0430\u0440\u0442\u0444\u043e\u043d\u043e\u0432 \u0434\u043e 50000 \u0440\u0443\u0431\u043b\u0435\u0439",
                "retail_products",
            ),
            (
                "\u041d\u0430\u0439\u0434\u0438 15 CRM \u0441\u0438\u0441\u0442\u0435\u043c "
                "\u0434\u043b\u044f \u043c\u0430\u043b\u043e\u0433\u043e \u0431\u0438\u0437\u043d\u0435\u0441\u0430",
                "software_tools",
            ),
            (
                "\u041f\u043e\u0438\u0449\u0438 12 \u043f\u0440\u0438\u043b\u043e\u0436\u0435\u043d\u0438\u0439 "
                "\u0434\u043b\u044f \u0437\u0430\u043c\u0435\u0442\u043e\u043a \u043d\u0430 Android",
                "software_tools",
            ),
            ("Find 10 recent papers about solid-state batteries", "research_papers"),
            ("best project management tools 2026", "software_tools"),
        ]
        for query, profile_name in cases:
            with self.subTest(query=query):
                plan = build_search_plan(web_search.clean_search_query(query))
                self.assertEqual(plan.profile_name, profile_name)

    def test_explicit_strict_markers_enable_strict(self) -> None:
        self.assertEqual(determine_search_mode("strict verified only accounting software"), "strict")
        self.assertEqual(determine_search_mode("только официальные CRM системы"), "strict")
        self.assertEqual(determine_search_mode("confirmed only Python packages"), "strict")

    def test_greeting_resets_dialogue_context(self) -> None:
        self.assertTrue(is_context_reset_message("Привет"))
        history = [{"role": "user", "content": "CRM systems for retail"}]
        self.assertEqual(contextual_search_query("Привет", history), "Привет")

    def test_sanitizer_removes_empty_sections_and_meta(self) -> None:
        answer = "Категория A\n\nКатегория B\n\n1. Item\n\nВажно:\nя убрал неподтверждённые пункты"
        cleaned = presentation_sanitize(answer)
        self.assertNotIn("Категория A", cleaned)
        self.assertNotIn("Важно:", cleaned)
        self.assertNotIn("я убрал", cleaned)
        self.assertIn("1. Item", cleaned)

    def test_finalize_only_destroys_lists_in_strict_mode(self) -> None:
        normal = WebSearchAugmentation(
            text="",
            search_mode="normal",
            results=[{"title": "Allowed", "url": "https://example.com/allowed", "snippet": ""}],
            allowed_entities={"Allowed"},
        )
        strict = WebSearchAugmentation(
            text="",
            search_mode="strict",
            fact_locked=True,
            results=[{"title": "Allowed", "url": "https://example.com/allowed", "snippet": ""}],
            allowed_entities={"Allowed"},
        )
        answer = "Категория\n\n1. Made Up"
        self.assertIn("Made Up", finalize_answer(answer, normal))
        self.assertNotIn("Made Up", finalize_answer(answer, strict))

    def test_extract_allowed_entities_uses_title_and_slug_only(self) -> None:
        results = [
            {
                "title": "Guava - GitHub",
                "url": "https://github.com/google/guava",
                "snippet": "Snippet mentions MadeUpPackage but should not authorize it.",
            },
            {
                "title": "Generic docs",
                "url": "https://example.com/projects/httpx-client",
                "snippet": "",
            },
        ]
        entities = web_search.extract_allowed_entities(results)
        self.assertIn("Guava", entities)
        self.assertIn("httpx client", entities)
        self.assertNotIn("MadeUpPackage", entities)

    def test_jina_reader_failure_falls_back_to_snippets(self) -> None:
        original = web_search.read_url_with_jina
        try:
            web_search.read_url_with_jina = lambda _url: ""
            results = [{"title": "A", "url": "https://example.com/a", "snippet": "snippet"}]
            enriched = enrich_results_with_reader("top Python validation libraries", results, SearchPlan("x", ["q"]))
            self.assertEqual(enriched[0]["snippet"], "snippet")
            self.assertNotIn("reader_text", enriched[0])
        finally:
            web_search.read_url_with_jina = original

    def test_jina_reader_is_domain_agnostic_for_list_searches(self) -> None:
        original = web_search.read_url_with_jina
        try:
            web_search.read_url_with_jina = lambda _url: "reader text"
            results = [{"title": "A", "url": "https://example.com/a", "snippet": "snippet"}]
            queries = [
                "top Python validation libraries",
                "best project management tools 2026",
                "найди 15 CRM систем для малого бизнеса",
                "поищи 12 приложений для заметок на Android",
            ]
            for query in queries:
                with self.subTest(query=query):
                    enriched = enrich_results_with_reader(query, results, SearchPlan("x", ["q"]))
                    self.assertEqual(enriched[0]["reader_text"], "reader text")
        finally:
            web_search.read_url_with_jina = original

    def test_jina_reader_skips_simple_fact_lookup_with_digits(self) -> None:
        original = web_search.read_url_with_jina
        try:
            web_search.read_url_with_jina = lambda _url: "reader text"
            results = [{"title": "A", "url": "https://example.com/a", "snippet": "snippet"}]
            enriched = enrich_results_with_reader("weather Moscow 2026", results, SearchPlan("single_query", ["q"]))
            self.assertNotIn("reader_text", enriched[0])
        finally:
            web_search.read_url_with_jina = original

    def test_digits_alone_do_not_trigger_recommendation_plan(self) -> None:
        self.assertFalse(web_search.looks_like_recommendation_search("weather Moscow 2026"))
        self.assertFalse(web_search.looks_like_recommendation_search("USD RUB 2026"))
        self.assertTrue(web_search.looks_like_recommendation_search("20 популярных модов"))
        self.assertEqual(build_search_plan("weather Moscow 2026").profile_name, "general_verified_entities")
        original = web_search.provider_web_search
        try:
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            _results, plan = web_search.web_search_with_plan("weather Moscow 2026")
            self.assertEqual(plan.profile_name, "single_query")
            self.assertEqual(plan.queries, ["weather Moscow 2026"])
        finally:
            web_search.provider_web_search = original

    def test_complex_mod_addon_query_requests_enough_search_capacity(self) -> None:
        query = (
            "Поищи пожалуйста популярные майнкрафт моды на технологии на forge 1.20.1, "
            "штучек 20 и к каждому по 5 аддонов"
        )
        cleaned = web_search.clean_search_query(query)
        self.assertTrue(cleaned.startswith("популярные майнкрафт"))
        self.assertEqual(requested_recommendation_count(cleaned), 20)
        self.assertGreaterEqual(recommendation_result_limit(cleaned), 20)
        self.assertTrue(web_search.looks_like_recommendation_search(cleaned))
        self.assertTrue(web_search.looks_like_deep_context_search(cleaned))

        calls = []
        original = web_search.provider_web_search
        try:
            def fake(search_query: str, limit: int, **kwargs: object) -> list[dict[str, str]]:
                calls.append((search_query, limit, kwargs))
                return [
                    {
                        "title": f"Result {len(calls)}-{index}",
                        "url": f"https://www.curseforge.com/minecraft/mc-mods/mock-{len(calls)}-{index}",
                        "snippet": search_query,
                    }
                    for index in range(limit)
                ]

            web_search.provider_web_search = fake
            results, plan = web_search.web_search_with_plan(cleaned)
            self.assertEqual(plan.profile_name, "minecraft_mods")
            self.assertGreaterEqual(len(plan.queries), 2)
            self.assertIn("minecraft technology mods forge 1.20.1", plan.queries)
            self.assertTrue(plan.allow_unofficial_sources)
            self.assertEqual(plan.include_domains, [])
            self.assertGreaterEqual(plan.candidate_pool_target, 40)
            self.assertGreaterEqual(len(results), 20)
            broad_calls = [call for call in calls if "site:curseforge.com/minecraft/mc-mods" not in call[0]]
            self.assertTrue(all(not call[2].get("include_domains") for call in broad_calls))
        finally:
            web_search.provider_web_search = original

    def test_minecraft_addon_query_broadens_sources_without_explicit_unofficial(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 5 аддонов к ним"
        cleaned = web_search.clean_search_query(query)
        plan = web_search.build_search_plan(cleaned)

        self.assertEqual(web_search.requested_recommendation_count(cleaned), 20)
        self.assertEqual(plan.profile_name, "minecraft_mods")
        self.assertTrue(plan.allow_unofficial_sources)
        self.assertEqual(plan.include_domains, [])
        self.assertIn("minecraft unofficial community mods addons", plan.queries)

    def test_requested_addons_per_mod_uses_user_count_with_cap(self) -> None:
        self.assertEqual(
            web_search.requested_addons_per_mod("Подбери 20 модов майнкрафт и по 8 аддонов к ним"),
            8,
        )
        self.assertEqual(
            web_search.requested_addons_per_mod("Подбери 6 IDE и по 3 расширения к каждой"),
            3,
        )
        self.assertEqual(
            web_search.requested_addons_per_mod("Recommend 5 SaaS tools with 4 integrations each"),
            4,
        )
        self.assertEqual(
            web_search.requested_addons_per_mod("Find 20 Minecraft mods with 7 addons each"),
            7,
        )
        self.assertEqual(
            web_search.requested_addons_per_mod("Подбери моды майнкрафт с аддонами"),
            web_search.DEFAULT_ADDONS_PER_MOD,
        )
        self.assertEqual(
            web_search.requested_addons_per_mod("Подбери 20 модов майнкрафт и по 25 аддонов к ним"),
            web_search.MAX_ADDONS_PER_MOD,
        )

    def test_minecraft_addon_expansion_uses_requested_addon_count(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 8 аддонов к ним"
        plan = SearchPlan("minecraft_mods", [query], allow_unofficial_sources=True, candidate_pool_target=40)
        results = [{"title": "Create - Modrinth", "url": "https://modrinth.com/mod/create", "snippet": ""}]
        seen_limits: list[int] = []
        original_search_request = web_search.modrinth_search_request
        original_provider = web_search.provider_web_search
        try:
            def fake(_search_text: str, limit: int, **_kwargs: object) -> list[dict[str, str]]:
                seen_limits.append(limit)
                return [
                    {
                        "title": f"Create Addon {index} - Modrinth",
                        "url": f"https://modrinth.com/mod/create-addon-{index}",
                        "snippet": "",
                    }
                    for index in range(1, limit + 1)
                ]

            web_search.modrinth_search_request = fake
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            expanded = web_search.add_minecraft_addon_results(query, plan, results)

            self.assertEqual(seen_limits, [8])
            self.assertEqual(len(expanded), 9)
            self.assertEqual(expanded[0]["title"], "Create - Modrinth")
            self.assertEqual(expanded[-1]["title"], "Create Addon 8 - Modrinth")
        finally:
            web_search.modrinth_search_request = original_search_request
            web_search.provider_web_search = original_provider

    def test_minecraft_addon_expansion_searches_curseforge_too(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 3 аддона к ним"
        plan = SearchPlan("minecraft_mods", [query], allow_unofficial_sources=True, candidate_pool_target=40)
        results = [{"title": "Create - Modrinth", "url": "https://modrinth.com/mod/create", "snippet": ""}]
        provider_calls: list[tuple[str, list[str] | None]] = []
        original_search_request = web_search.modrinth_search_request
        original_provider = web_search.provider_web_search
        try:
            web_search.modrinth_search_request = lambda *_args, **_kwargs: [
                {"title": "Create: New Age - Modrinth", "url": "https://modrinth.com/mod/create-new-age", "snippet": ""}
            ]

            def fake_provider(search_query: str, _limit: int, **kwargs: object) -> list[dict[str, str]]:
                provider_calls.append((search_query, kwargs.get("include_domains")))
                return [
                    {
                        "title": "Create Crafts & Additions - CurseForge",
                        "url": "https://www.curseforge.com/minecraft/mc-mods/createaddition",
                        "snippet": "",
                    }
                ]

            web_search.provider_web_search = fake_provider
            expanded = web_search.add_minecraft_addon_results(query, plan, results)
            titles = [item["title"] for item in expanded]

            self.assertEqual(provider_calls, [("Create addon site:curseforge.com/minecraft/mc-mods", ["curseforge.com"])])
            self.assertIn("Create: New Age - Modrinth", titles)
            self.assertIn("Create Crafts & Additions - CurseForge", titles)
        finally:
            web_search.modrinth_search_request = original_search_request
            web_search.provider_web_search = original_provider

    def test_related_item_expansion_works_outside_minecraft(self) -> None:
        query = "Подбери 6 IDE и по 3 расширения к каждой"
        plan = SearchPlan("software_tools", [query], candidate_pool_target=24)
        results = [
            {"title": "VS Code - Official", "url": "https://code.visualstudio.com/", "snippet": ""},
            {"title": "JetBrains IDEs - Official", "url": "https://www.jetbrains.com/ides/", "snippet": ""},
        ]
        calls: list[tuple[str, int]] = []
        original_provider = web_search.provider_web_search
        try:
            def fake(search_query: str, limit: int, **_kwargs: object) -> list[dict[str, str]]:
                calls.append((search_query, limit))
                base = search_query.replace(" extensions", "")
                return [
                    {
                        "title": f"{base} Extension {index}",
                        "url": f"https://example.com/{base.lower().replace(' ', '-')}/extension-{index}",
                        "snippet": "",
                    }
                    for index in range(1, limit + 1)
                ]

            web_search.provider_web_search = fake
            expanded = web_search.add_related_item_results(query, plan, results)

            self.assertEqual(calls, [("VS Code extensions", 3), ("JetBrains IDEs extensions", 3)])
            self.assertEqual(expanded[0]["title"], "VS Code - Official")
            self.assertEqual(expanded[1]["title"], "VS Code Extension 1")
            self.assertEqual(expanded[4]["title"], "JetBrains IDEs - Official")
            self.assertEqual(expanded[5]["title"], "JetBrains IDEs Extension 1")
        finally:
            web_search.provider_web_search = original_provider

    def test_minecraft_addon_query_outputs_concrete_mods(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 5 аддонов к ним"
        concrete_tree = {
            "Create - Modrinth": [
                ("Create: Steam 'n' Rails - Modrinth", "https://modrinth.com/mod/create-steam-n-rails"),
                ("Create Crafts & Additions - CurseForge", "https://www.curseforge.com/minecraft/mc-mods/createaddition"),
                ("Create: Connected - GitHub", "https://github.com/Creators-of-Create/CreateConnected"),
                ("Create: Broken Bad - GitHub", "https://github.com/furti/CreateBrokenBad"),
                ("Create: Structures - GitHub", "https://github.com/Creators-of-Create/Create-Structures"),
            ],
            "Mekanism - Modrinth": [
                ("Applied Mekanistics - Modrinth", "https://modrinth.com/mod/applied-mekanistics"),
                ("Mekanism Generators - Modrinth", "https://modrinth.com/mod/mekanism-generators"),
                ("Mekanism Tools - Modrinth", "https://modrinth.com/mod/mekanism-tools"),
                ("Mekanism Additions - Modrinth", "https://modrinth.com/mod/mekanism-additions"),
                ("Mekanism Covers - GitHub", "https://github.com/example/mekanism-covers"),
            ],
            "Applied Energistics 2 - Modrinth": [
                ("MEGA Cells - Modrinth", "https://modrinth.com/mod/mega-cells"),
                ("AE2 Things - Modrinth", "https://modrinth.com/mod/ae2-things"),
                ("Applied Mekanistics - Modrinth", "https://modrinth.com/mod/applied-mekanistics"),
                ("ExtendedAE - Modrinth", "https://modrinth.com/mod/extendedae"),
                ("AEInfinityBooster - CurseForge", "https://www.curseforge.com/minecraft/mc-mods/aeinfinitybooster"),
            ],
            "Farmer's Delight - Modrinth": [
                ("Delightful - Modrinth", "https://modrinth.com/mod/delightful"),
                ("Farmer's Respite - Modrinth", "https://modrinth.com/mod/farmers-respite"),
                ("Ender's Delight - Modrinth", "https://modrinth.com/mod/enders-delight"),
                ("Nether's Delight - Modrinth", "https://modrinth.com/mod/nethers-delight"),
                ("Ocean's Delight - Modrinth", "https://modrinth.com/mod/oceans-delight"),
            ],
        }
        concrete_results = [
            (mod_title, f"https://modrinth.com/mod/{mod_title.split(' - ', 1)[0].lower().replace(' ', '-')}")
            for mod_title in concrete_tree
        ]
        for addons in concrete_tree.values():
            concrete_results.extend(addons)

        original_provider = web_search.provider_web_search
        original_modrinth = web_search.modrinth_api_search
        try:
            web_search.modrinth_api_search = lambda *_args, **_kwargs: []
            web_search.provider_web_search = lambda *_args, **_kwargs: [
                {"title": title, "url": url, "snippet": "Concrete test fixture"}
                for title, url in concrete_results
            ]

            results, plan = web_search.web_search_with_plan(query)

            titles = [item["title"] for item in results]
            print("\nConcrete Minecraft mod/addon tree:")
            for mod_title, addons in concrete_tree.items():
                print(mod_title)
                for addon_title, _url in addons:
                    print(f"  - {addon_title}")

            self.assertTrue(plan.allow_unofficial_sources)
            self.assertGreaterEqual(len(results), 20)
            self.assertIn("Create - Modrinth", titles)
            self.assertIn("Mekanism - Modrinth", titles)
            self.assertIn("Create: Connected - GitHub", titles)
        finally:
            web_search.provider_web_search = original_provider
            web_search.modrinth_api_search = original_modrinth

    @unittest.skipUnless(os.getenv("RUN_LIVE_SEARCH_TESTS") == "1", "set RUN_LIVE_SEARCH_TESTS=1 to run live search")
    def test_live_minecraft_addon_search_outputs_tree(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 5 аддонов к ним"
        results, plan = web_search.web_search_with_plan(query)
        preferred_bases = ("Create", "Mekanism", "Applied Energistics 2", "Farmer's Delight", "Immersive Engineering")
        found_titles = [item["title"] for item in results]
        bases = [
            base
            for base in preferred_bases
            if any(base.lower() in title.lower() for title in found_titles)
        ][:4]

        print("\nLive Minecraft mod/addon tree:")
        print(f"Search profile: {plan.profile_name}")
        print(f"Allow unofficial sources: {plan.allow_unofficial_sources}")
        print(f"Live base results: {len(results)}")
        addon_count = 0
        for base in bases:
            addons = web_search.modrinth_search_request(f"{base} addon", 5, index="relevance")
            print(base)
            for addon in addons:
                print(f"  - {addon['title']} ({addon['url']})")
                addon_count += 1

        self.assertEqual(plan.profile_name, "minecraft_mods")
        self.assertTrue(plan.allow_unofficial_sources)
        self.assertGreaterEqual(len(results), 20)
        self.assertGreaterEqual(len(bases), 3)
        self.assertGreaterEqual(addon_count, 15)

    def test_minecraft_query_allows_unofficial_sources_when_requested(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 5 аддонов к ним (учитывая неофициальные)"
        cleaned = web_search.clean_search_query(query)
        plan = web_search.build_search_plan(cleaned)

        self.assertEqual(web_search.requested_recommendation_count(cleaned), 20)
        self.assertEqual(plan.profile_name, "minecraft_mods")
        self.assertTrue(plan.allow_unofficial_sources)
        self.assertEqual(plan.include_domains, [])
        self.assertFalse(any(re.search(r"\bofficial\b", item.lower()) for item in plan.queries))

        calls = []
        original_provider = web_search.provider_web_search
        original_modrinth = web_search.modrinth_api_search
        try:
            web_search.modrinth_api_search = lambda *_args, **_kwargs: []

            def fake(search_query: str, limit: int, **kwargs: object) -> list[dict[str, str]]:
                calls.append((search_query, limit, kwargs))
                return [
                    {
                        "title": "Community Addon - GitHub",
                        "url": "https://github.com/example/community-addon",
                        "snippet": search_query,
                    }
                ]

            web_search.provider_web_search = fake
            results, plan = web_search.web_search_with_plan(cleaned)

            self.assertEqual(plan.include_domains, [])
            broad_calls = [call for call in calls if "site:curseforge.com/minecraft/mc-mods" not in call[0]]
            self.assertTrue(all(not call[2].get("include_domains") for call in broad_calls))
            self.assertIn("Community Addon - GitHub", [item["title"] for item in results])
        finally:
            web_search.provider_web_search = original_provider
            web_search.modrinth_api_search = original_modrinth

    def test_minecraft_recall_verifies_missing_mekanism(self) -> None:
        query = "popular minecraft technology mods forge 1.20.1 20 mods"
        original_provider = web_search.provider_web_search
        original_modrinth = web_search.modrinth_api_search
        original_candidate = web_search.modrinth_candidate_search
        original_latest = web_search.latest_modrinth_version
        try:
            web_search.modrinth_api_search = lambda *_args, **_kwargs: []
            web_search.provider_web_search = lambda *_args, **_kwargs: [
                {
                    "title": "Create - CurseForge",
                    "url": "https://www.curseforge.com/minecraft/mc-mods/create",
                    "snippet": "Technology mod",
                }
            ]
            web_search.modrinth_candidate_search = lambda candidate, _constraints, _limit=5: [
                {
                    "title": f"{candidate} - Modrinth",
                    "url": f"https://modrinth.com/mod/{candidate.lower().replace(' ', '-')}",
                    "snippet": "Confirmed project",
                    "domain": "modrinth.com",
                }
            ] if candidate == "Mekanism" else []
            web_search.latest_modrinth_version = lambda slug, constraints: VersionResolution(
                entity_name=slug,
                requested_game_version=constraints.game_version,
                loader=constraints.loader,
                package_ecosystem="modrinth",
                latest_matching_version="10.4.16.80",
                release_date="2024-01-01T00:00:00Z",
                source_url=f"https://modrinth.com/mod/{slug}/versions",
                confidence="high",
            )

            results, plan = web_search.web_search_with_plan(query)
            self.assertIn("Mekanism - Modrinth", [item["title"] for item in results])
            self.assertTrue(any(item.latest_matching_version == "10.4.16.80" for item in plan.latest_versions))
        finally:
            web_search.provider_web_search = original_provider
            web_search.modrinth_api_search = original_modrinth
            web_search.modrinth_candidate_search = original_candidate
            web_search.latest_modrinth_version = original_latest

    def test_minecraft_recall_promotes_popular_core_mods_first(self) -> None:
        query = "Подбери мне 20 модов майнкрафт и по 5 аддонов к ним"
        original_provider = web_search.provider_web_search
        original_modrinth = web_search.modrinth_api_search
        original_candidate = web_search.modrinth_candidate_search
        original_search_request = web_search.modrinth_search_request
        try:
            web_search.modrinth_api_search = lambda *_args, **_kwargs: [
                {
                    "title": "Library Helper - Modrinth",
                    "url": "https://modrinth.com/mod/library-helper",
                    "snippet": "Popular library but not a requested base mod.",
                }
            ]
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            web_search.modrinth_candidate_search = lambda candidate, _constraints, _limit=5: [
                {
                    "title": f"{candidate} - Modrinth",
                    "url": f"https://modrinth.com/mod/{candidate.lower().replace(' ', '-')}",
                    "snippet": "Confirmed popular core mod.",
                    "domain": "modrinth.com",
                }
            ] if candidate in {"Mekanism", "Create", "Applied Energistics 2"} else []
            web_search.modrinth_search_request = lambda search_text, *_args, **_kwargs: [
                {
                    "title": f"{search_text.split(' addon', 1)[0]} Addon - Modrinth",
                    "url": f"https://modrinth.com/mod/{search_text.split(' addon', 1)[0].lower().replace(' ', '-')}-addon",
                    "snippet": "Confirmed addon.",
                    "domain": "modrinth.com",
                }
            ]

            results, _plan = web_search.web_search_with_plan(query)
            titles = [item["title"] for item in results]

            self.assertEqual(titles[:2], ["Mekanism - Modrinth", "Mekanism Addon - Modrinth"])
            self.assertLess(titles.index("Create - Modrinth"), titles.index("Library Helper - Modrinth"))
            self.assertIn("Create Addon - Modrinth", titles)
            self.assertIn("Library Helper - Modrinth", titles)
        finally:
            web_search.provider_web_search = original_provider
            web_search.modrinth_api_search = original_modrinth
            web_search.modrinth_candidate_search = original_candidate
            web_search.modrinth_search_request = original_search_request

    def test_java_recall_verifies_missing_guava(self) -> None:
        calls: list[str] = []
        original = web_search.provider_web_search
        try:
            def fake(search_query: str, *_args: object, **_kwargs: object) -> list[dict[str, str]]:
                calls.append(search_query)
                if "Guava" in search_query:
                    return [
                        {
                            "title": "Guava",
                            "url": "https://github.com/google/guava",
                            "snippet": "Google core libraries for Java.",
                        }
                    ]
                return [
                    {
                        "title": "Jackson",
                        "url": "https://github.com/FasterXML/jackson",
                        "snippet": "JSON library",
                    }
                ]

            web_search.provider_web_search = fake
            results, plan = web_search.web_search_with_plan("10 popular Java libraries")

            self.assertTrue(any("Guava" == item["title"] for item in results))
            self.assertTrue(any("Guava" in call for call in calls))
            self.assertTrue(any(item.candidate_name == "Guava" for item in plan.verified_candidates))
        finally:
            web_search.provider_web_search = original

    def test_exact_verification_rejects_mismatched_targeted_result(self) -> None:
        original = web_search.provider_web_search
        try:
            web_search.provider_web_search = lambda *_args, **_kwargs: [
                {
                    "title": "Totally Different Package",
                    "url": "https://example.com/totally-different-package",
                    "snippet": "Not the requested candidate.",
                }
            ]
            constraints = web_search.SearchConstraints(
                profile_name="programming_packages",
                raw_query="10 popular Java libraries",
                language="java",
                package_ecosystem="maven",
            )
            verification = web_search.verify_candidate_for_list("Guava", constraints)
            self.assertFalse(verification.exists)
            self.assertFalse(verification.supports_constraints)
            self.assertFalse(verification.include_in_answer)
        finally:
            web_search.provider_web_search = original

    def test_latest_npm_version_resolver_adds_registry_result(self) -> None:
        payload = {
            "dist-tags": {"latest": "4.0.0"},
            "time": {"4.0.0": "2026-01-01T00:00:00.000Z"},
        }

        original = web_search.provider_web_search
        try:
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            with patch("web_search.http_get_json", return_value=payload):
                results, plan = web_search.web_search_with_plan("latest version zod npm")

            self.assertEqual(plan.latest_versions[0].latest_matching_version, "4.0.0")
            self.assertEqual(results[0]["latest_matching_version"], "4.0.0")
            self.assertEqual(results[0]["domain"], "npmjs.com")
        finally:
            web_search.provider_web_search = original

    def test_latest_npm_version_missing_latest_preserves_low_confidence(self) -> None:
        payload = {"dist-tags": {}, "time": {}}
        with patch("web_search.http_get_json", return_value=payload):
            resolution = web_search.latest_npm_version(
                "zod",
                web_search.SearchConstraints(profile_name="programming_packages", raw_query="latest version zod npm"),
            )

        self.assertEqual(resolution.latest_matching_version, "")
        self.assertEqual(resolution.confidence, "low")
        self.assertEqual(resolution.source_url, "https://www.npmjs.com/package/zod")

    def test_malformed_npm_metadata_logs_and_preserves_low_confidence(self) -> None:
        with patch("web_search.http_get_json", return_value=[]):
            with self.assertLogs("web_search", level="INFO") as logs:
                resolution = web_search.latest_npm_version(
                    "zod",
                    web_search.SearchConstraints(profile_name="programming_packages", raw_query="latest version zod npm"),
                )

        self.assertEqual(resolution.latest_matching_version, "")
        self.assertEqual(resolution.confidence, "low")
        self.assertTrue(any("npm metadata validation failed" in message for message in logs.output))

    def test_latest_pypi_version_resolver_uses_registry_json(self) -> None:
        payload = {
            "info": {"version": "1.2.3"},
            "releases": {"1.2.3": [{"upload_time_iso_8601": "2026-01-02T00:00:00Z"}]},
        }
        original = web_search.provider_web_search
        try:
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            with patch("web_search.http_get_json", return_value=payload):
                results, plan = web_search.web_search_with_plan("latest version httpx python")

            self.assertEqual(plan.latest_versions[0].latest_matching_version, "1.2.3")
            self.assertEqual(results[0]["latest_matching_version"], "1.2.3")
            self.assertEqual(results[0]["domain"], "pypi.org")
        finally:
            web_search.provider_web_search = original

    def test_malformed_pypi_metadata_logs_and_preserves_low_confidence(self) -> None:
        with patch("web_search.http_get_json", return_value=[]):
            with self.assertLogs("web_search", level="INFO") as logs:
                resolution = web_search.latest_pypi_version(
                    "httpx",
                    web_search.SearchConstraints(profile_name="programming_packages", raw_query="latest version httpx python"),
                )

        self.assertEqual(resolution.latest_matching_version, "")
        self.assertEqual(resolution.confidence, "low")
        self.assertTrue(any("PyPI metadata validation failed" in message for message in logs.output))

    def test_modrinth_version_valid_payload_still_matches_constraints(self) -> None:
        payload = [
            {
                "version_number": "10.4.16.80",
                "date_published": "2025-05-21T13:09:52Z",
                "game_versions": ["1.20.1"],
                "loaders": ["forge"],
            },
            {
                "version_number": "11.0.0",
                "date_published": "2026-01-01T00:00:00Z",
                "game_versions": ["1.21.1"],
                "loaders": ["neoforge"],
            },
        ]
        constraints = web_search.SearchConstraints(
            profile_name="minecraft_mods",
            raw_query="Mekanism Forge 1.20.1",
            game_version="1.20.1",
            loader="forge",
        )
        with patch("web_search.http_get_json", return_value=payload):
            resolution = web_search.latest_modrinth_version("mekanism", constraints)

        self.assertEqual(resolution.latest_matching_version, "10.4.16.80")
        self.assertEqual(resolution.release_date, "2025-05-21T13:09:52Z")

    def test_legacy_cutoff_parser_handles_explicit_year_range(self) -> None:
        window = web_search.parse_legacy_cutoff_window("Minecraft 1.12.2 updated 2024–2025")

        self.assertEqual(window.cutoff_date.isoformat(), "2024-01-01")
        self.assertEqual(window.upper_date.isoformat(), "2025-12-31")

    def test_legacy_freshness_uses_latest_matching_artifact_not_project_latest(self) -> None:
        constraints = web_search.SearchConstraints(
            profile_name="minecraft_mods",
            raw_query="Tinkers' Construct 1.12.2 обновляется до сих пор?",
            game_version="1.12.2",
            loader="forge",
        )
        selected = {
            "title": "Tinkers' Construct - Modrinth",
            "url": "https://modrinth.com/mod/tinkers-construct",
            "snippet": "",
        }
        versions = [
            {
                "version_number": "3.9.0",
                "date_published": "2025-06-01T00:00:00Z",
                "game_versions": ["1.20.1"],
                "loaders": ["forge"],
            },
            {
                "version_number": "2.13.0",
                "date_published": "2020-01-01T00:00:00Z",
                "game_versions": ["1.12.2"],
                "loaders": ["forge"],
            },
        ]

        with patch("web_search.modrinth_candidate_search", return_value=[selected]):
            with patch("web_search.modrinth_versions", return_value=versions):
                result = web_search.resolve_legacy_freshness(
                    "Tinkers' Construct",
                    constraints,
                    web_search.date(2024, 1, 1),
                )

        self.assertEqual(result.status, "stale_for_target_version")
        self.assertEqual(result.latest_matching_artifact_version, "2.13.0")
        self.assertEqual(result.latest_matching_artifact_date, "2020-01-01T00:00:00Z")

    def test_legacy_freshness_marks_active_project_without_target_artifact(self) -> None:
        constraints = web_search.SearchConstraints(
            profile_name="minecraft_mods",
            raw_query="Industrial Foregoing 1.12.2 обновляется?",
            game_version="1.12.2",
        )
        selected = {
            "title": "Industrial Foregoing - Modrinth",
            "url": "https://modrinth.com/mod/industrial-foregoing",
            "snippet": "",
        }
        versions = [
            {
                "version_number": "4.0.0",
                "date_published": "2025-05-01T00:00:00Z",
                "game_versions": ["1.20.1"],
                "loaders": ["forge"],
            }
        ]

        with patch("web_search.modrinth_candidate_search", return_value=[selected]):
            with patch("web_search.modrinth_versions", return_value=versions):
                result = web_search.resolve_legacy_freshness(
                    "Industrial Foregoing",
                    constraints,
                    web_search.date(2024, 1, 1),
                )

        self.assertEqual(result.status, "active_project_but_stale_target_version")
        self.assertIsNone(result.latest_matching_artifact_version)

    def test_legacy_freshness_separates_fork_and_addon_statuses(self) -> None:
        versions = [
            {
                "version_number": "1.0.0",
                "date_published": "2025-01-01T00:00:00Z",
                "game_versions": ["1.12.2"],
                "loaders": ["forge"],
            }
        ]

        def fake_candidate_search(candidate: str, *_args: object, **_kwargs: object) -> list[dict[str, str]]:
            slug = candidate.lower().replace(" ", "-")
            return [{"title": f"{candidate} - Modrinth", "url": f"https://modrinth.com/mod/{slug}", "snippet": ""}]

        with patch("web_search.modrinth_candidate_search", side_effect=fake_candidate_search):
            with patch("web_search.modrinth_versions", return_value=versions):
                fork = web_search.resolve_legacy_freshness(
                    "Galacticraft fork",
                    web_search.SearchConstraints(
                        profile_name="minecraft_mods",
                        raw_query="Galacticraft 1.12.2 fork обновляется в 2025?",
                        game_version="1.12.2",
                        loader="forge",
                    ),
                    web_search.date(2025, 1, 1),
                    web_search.date(2025, 12, 31),
                )
                addon = web_search.resolve_legacy_freshness(
                    "AE2 Addon",
                    web_search.SearchConstraints(
                        profile_name="minecraft_mods",
                        raw_query="Есть ли живые аддоны для Applied Energistics 2 на 1.12.2?",
                        game_version="1.12.2",
                        loader="forge",
                    ),
                    web_search.date(2024, 1, 1),
                )

        self.assertEqual(fork.status, "fork_active")
        self.assertEqual(addon.status, "addon_active_base_stale")

    def test_single_legacy_question_records_artifact_level_result(self) -> None:
        selected = {
            "title": "Tinkers' Construct - Modrinth",
            "url": "https://modrinth.com/mod/tinkers-construct",
            "snippet": "",
        }
        versions = [
            {
                "version_number": "2.13.0",
                "date_published": "2020-01-01T00:00:00Z",
                "game_versions": ["1.12.2"],
                "loaders": ["forge"],
            }
        ]
        original_provider = web_search.provider_web_search
        try:
            web_search.provider_web_search = lambda *_args, **_kwargs: []
            with patch("web_search.modrinth_candidate_search", return_value=[selected]) as search:
                with patch("web_search.modrinth_versions", return_value=versions):
                    results, plan = web_search.web_search_with_plan("Tinkers' Construct 1.12.2 Forge обновляется до сих пор?")

            self.assertEqual(search.call_args.args[0], "Tinkers' Construct")
            self.assertEqual(plan.legacy_freshness[0].status, "stale_for_target_version")
            self.assertEqual(results[0]["legacy_status"], "stale_for_target_version")
        finally:
            web_search.provider_web_search = original_provider

    def test_legacy_minecraft_search_plan_expands_artifact_queries(self) -> None:
        plan = build_search_plan("Minecraft 1.12.2 Forge моды обновляются до сих пор 2024-2025")
        joined = "\n".join(plan.queries)

        self.assertIn("Minecraft forge 1.12.2 mods updated 2024", joined)
        self.assertIn("site:curseforge.com/minecraft/mc-mods 1.12.2 updated 2024", joined)
        self.assertIn("site:modrinth.com/mod 1.12.2 Forge updated", joined)

    def test_legacy_support_queries_expand_for_python_java_and_node(self) -> None:
        python_plan = build_search_plan("Найди Python библиотеки, которые всё ещё поддерживают Python 3.7 в 2025")
        java_plan = build_search_plan("Какие Java библиотеки ещё поддерживают Java 8 в 2025?")
        node_plan = build_search_plan("Какие JS пакеты ещё поддерживают Node 16 в 2025?")

        self.assertTrue(any("Python 3.7" in query and "requires-python" in query for query in python_plan.queries))
        self.assertTrue(any("Java 8" in query and "Maven metadata" in query for query in java_plan.queries))
        self.assertTrue(any("Node 16" in query and "engines" in query for query in node_plan.queries))

    def test_context_reset_message_does_not_continue_legacy_topic(self) -> None:
        self.assertTrue(is_context_reset_message("Привет"))
        self.assertFalse(web_search.should_use_web_search("Привет"))

    def test_malformed_modrinth_versions_log_and_return_empty(self) -> None:
        with patch("web_search.http_get_json", return_value={"bad": "shape"}):
            with self.assertLogs("web_search", level="INFO") as logs:
                versions = web_search.modrinth_versions("mekanism")

        self.assertEqual(versions, [])
        self.assertTrue(any("Modrinth version lookup returned malformed payload" in message for message in logs.output))

    def test_provider_fallback_uses_order_after_provider_failures(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        calls: list[str] = []
        try:
            web_search.TAVILY_API_KEY = "tavily"
            web_search.BRAVE_SEARCH_API_KEY = "brave"

            def tavily(*_args: object, **_kwargs: object) -> list[dict[str, str]]:
                calls.append("tavily")
                raise web_search.SearchProviderError("tavily down")

            def brave(*_args: object, **_kwargs: object) -> list[dict[str, str]]:
                calls.append("brave")
                raise web_search.SearchProviderError("brave down")

            def duckduckgo(*_args: object, **_kwargs: object) -> list[dict[str, str]]:
                calls.append("duckduckgo")
                return [{"title": "Fallback", "url": "https://example.com/fallback", "snippet": ""}]

            with patch("web_search.tavily_web_search", side_effect=tavily):
                with patch("web_search.brave_web_search", side_effect=brave):
                    with patch("web_search.duckduckgo_web_search", side_effect=duckduckgo):
                        results = web_search.provider_web_search("fallback test", 3)

            self.assertEqual(results[0]["title"], "Fallback")
            self.assertEqual(calls, ["tavily", "brave", "duckduckgo"])
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_provider_success_does_not_fallback(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        try:
            web_search.TAVILY_API_KEY = "tavily"
            web_search.BRAVE_SEARCH_API_KEY = "brave"
            with patch(
                "web_search.tavily_web_search",
                return_value=[{"title": "Tavily", "url": "https://example.com/tavily", "snippet": ""}],
            ) as tavily:
                with patch("web_search.brave_web_search") as brave:
                    with patch("web_search.duckduckgo_web_search") as duckduckgo:
                        results = web_search.provider_web_search("success test", 3)

            self.assertEqual(results[0]["title"], "Tavily")
            tavily.assert_called_once()
            brave.assert_not_called()
            duckduckgo.assert_not_called()
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_provider_empty_result_falls_back_to_next_provider(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        try:
            web_search.TAVILY_API_KEY = "tavily"
            web_search.BRAVE_SEARCH_API_KEY = "brave"
            with patch("web_search.tavily_web_search", return_value=[]) as tavily:
                with patch(
                    "web_search.brave_web_search",
                    return_value=[{"title": "Brave", "url": "https://example.com/brave", "snippet": ""}],
                ) as brave:
                    with patch("web_search.duckduckgo_web_search") as duckduckgo:
                        results = web_search.provider_web_search("empty fallback test", 3)

            self.assertEqual(results[0]["title"], "Brave")
            tavily.assert_called_once()
            brave.assert_called_once()
            duckduckgo.assert_not_called()
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_provider_domain_filter_applies_to_fallback_providers(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        try:
            web_search.TAVILY_API_KEY = ""
            web_search.BRAVE_SEARCH_API_KEY = "brave"
            with patch(
                "web_search.brave_web_search",
                return_value=[
                    {"title": "Wrong", "url": "https://example.com/pkg", "snippet": ""},
                    {"title": "NPM", "url": "https://www.npmjs.com/package/pkg", "snippet": ""},
                ],
            ):
                with patch("web_search.duckduckgo_web_search") as duckduckgo:
                    results = web_search.provider_web_search("pkg npm", 3, include_domains=["npmjs.com"])

            self.assertEqual([item["title"] for item in results], ["NPM"])
            duckduckgo.assert_not_called()
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_all_provider_failures_return_empty_and_log_warning(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        try:
            web_search.TAVILY_API_KEY = "tavily"
            web_search.BRAVE_SEARCH_API_KEY = "brave"
            failure = web_search.SearchProviderError("down")
            with patch("web_search.tavily_web_search", side_effect=failure):
                with patch("web_search.brave_web_search", side_effect=failure):
                    with patch("web_search.duckduckgo_web_search", side_effect=failure):
                        with self.assertLogs("web_search", level="WARNING") as logs:
                            results = web_search.provider_web_search("all fail", 3)

            self.assertEqual(results, [])
            self.assertTrue(any("All search providers failed" in message for message in logs.output))
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_programming_error_in_provider_is_not_hidden_by_fallback(self) -> None:
        original_tavily_key = web_search.TAVILY_API_KEY
        original_brave_key = web_search.BRAVE_SEARCH_API_KEY
        try:
            web_search.TAVILY_API_KEY = "tavily"
            with patch("web_search.tavily_web_search", side_effect=RuntimeError("bug")):
                with self.assertRaises(RuntimeError):
                    web_search.provider_web_search("programming bug", 3)
        finally:
            web_search.TAVILY_API_KEY = original_tavily_key
            web_search.BRAVE_SEARCH_API_KEY = original_brave_key

    def test_retryable_http_status_retries(self) -> None:
        calls: list[str] = []

        class FakeClient:
            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def get(self, url: str, **_kwargs: object) -> httpx.Response:
                calls.append(url)
                status = 500 if len(calls) == 1 else 200
                return httpx.Response(
                    status,
                    json={"ok": True},
                    request=httpx.Request("GET", url),
                )

        with patch("search_http.httpx.Client", FakeClient):
            parsed = search_http.http_get_json("https://example.com/retry")

        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(len(calls), 2)

    def test_http_get_json_passes_timeout_headers_and_params(self) -> None:
        captured: dict[str, object] = {}

        class FakeClient:
            def __init__(self, **kwargs: object) -> None:
                captured["client_kwargs"] = kwargs

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def get(self, url: str, **kwargs: object) -> httpx.Response:
                captured["url"] = url
                captured["request_kwargs"] = kwargs
                return httpx.Response(
                    200,
                    json={"ok": True},
                    request=httpx.Request("GET", url),
                )

        headers = {"Accept": "application/json", "User-Agent": "test"}
        params = {"q": "abc"}
        with patch("search_http.httpx.Client", FakeClient):
            parsed = search_http.http_get_json("https://example.com/api", params=params, headers=headers)

        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(captured["client_kwargs"], {"timeout": search_http.WEB_SEARCH_TIMEOUT_SEC, "follow_redirects": True})
        self.assertEqual(captured["request_kwargs"], {"params": params, "headers": headers})

    def test_non_retryable_http_status_does_not_retry(self) -> None:
        calls: list[str] = []

        class FakeClient:
            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def get(self, url: str, **_kwargs: object) -> httpx.Response:
                calls.append(url)
                return httpx.Response(
                    404,
                    json={"error": "nope"},
                    request=httpx.Request("GET", url),
                )

        with patch("search_http.httpx.Client", FakeClient):
            with self.assertRaises(search_http.SearchHTTPError):
                search_http.http_get_json("https://example.com/not-found")

        self.assertEqual(len(calls), 1)

    def test_jina_reader_uses_text_helper(self) -> None:
        with patch("web_search.http_get_json", side_effect=AssertionError("json helper should not be used")):
            with patch("web_search.http_get_text", return_value="reader text") as get_text:
                text = web_search.read_url_with_jina("https://example.com/page")

        self.assertEqual(text, "reader text")
        get_text.assert_called_once()

    def test_negative_claim_guard_softens_without_exact_lookup(self) -> None:
        context = WebSearchAugmentation(
            text="",
            search_mode="normal",
            results=[{"title": "Search result", "url": "https://example.com/a", "snippet": ""}],
            search_plan=SearchPlan("single_query", ["query"]),
        )
        guarded = finalize_answer("Mekanism does not exist for Forge 1.20.1.", context)
        self.assertIn("не доказывает", guarded)

    def test_domain_filter_keeps_only_allowed_provider_results(self) -> None:
        results = [
            {"title": "Video", "url": "https://www.youtube.com/watch?v=1", "snippet": ""},
            {"title": "Thread", "url": "https://reddit.com/r/example", "snippet": ""},
            {"title": "Modrinth", "url": "https://modrinth.com/mod/create", "snippet": ""},
            {"title": "CurseForge", "url": "https://www.curseforge.com/minecraft/mc-mods/create", "snippet": ""},
        ]
        filtered = filter_results_by_domains(results, ["curseforge.com", "modrinth.com"])
        self.assertEqual([item["title"] for item in filtered], ["Modrinth", "CurseForge"])

    def test_minecraft_profile_filters_non_mod_pages(self) -> None:
        results = [
            {"title": "Modpack", "url": "https://www.curseforge.com/minecraft/modpacks/example", "snippet": ""},
            {"title": "Root", "url": "https://www.curseforge.com/minecraft", "snippet": ""},
            {"title": "Discover", "url": "https://modrinth.com/discover/mods", "snippet": ""},
            {"title": "Collection", "url": "https://modrinth.com/collection/example", "snippet": ""},
            {"title": "CF Mod", "url": "https://www.curseforge.com/minecraft/mc-mods/create", "snippet": ""},
            {"title": "CF Search", "url": "https://www.curseforge.com/minecraft/search?class=mc-mods&categories=technology", "snippet": ""},
            {"title": "Modrinth Mod", "url": "https://modrinth.com/mod/create-fabric", "snippet": ""},
            {"title": "Modrinth Project", "url": "https://modrinth.com/project/yaz9THCE", "snippet": ""},
        ]
        filtered = filter_results_for_profile(results, "minecraft_mods")
        self.assertEqual(
            [item["title"] for item in filtered],
            ["CF Mod", "CF Search", "Modrinth Mod", "Modrinth Project"],
        )

    def test_modrinth_api_search_maps_hits_to_results(self) -> None:
        payload = {
            "hits": [
                {
                    "slug": "create",
                    "title": "Create",
                    "description": "Technology mod",
                    "downloads": 123,
                    "follows": 45,
                    "date_created": "2020-01-01T00:00:00Z",
                }
            ]
        }

        with patch("web_search.http_get_json", return_value=payload):
            results = modrinth_api_search("minecraft technology mods forge 1.20.1", 20)

        self.assertEqual(results[0]["title"], "Create - Modrinth")
        self.assertEqual(results[0]["url"], "https://modrinth.com/mod/create")
        self.assertEqual(results[0]["domain"], "modrinth.com")


if __name__ == "__main__":
    unittest.main()
