import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from main import (
    ChannelScraper,
    ChannelPost,
    Settings,
    clean_post_html,
    database_dsn_and_ssl,
    health_handler,
    can_telegram_bot_post,
    extract_public_channel_title,
    is_telegram_admin,
    TelegramAPIError,
    html_to_rewrite_text,
    load_settings,
    matches_keywords,
    normalize_public_channel_input,
    parse_public_channel_html,
    plain_text,
    prepare_post_for_publish,
    process_post,
)
from openrouter_rewriter import (
    DEFAULT_OPENROUTER_MODEL,
    OpenRouterRewriter,
    RewriteError,
)
from telegram_admin import AdminCommandHandler


def make_admin_handler(publisher, store, *, rewrite_available=False):
    return AdminCommandHandler(
        publisher,
        store,
        bot_id=555,
        scraper_factory=ChannelScraper,
        telegram_api_error=TelegramAPIError,
        can_bot_post=can_telegram_bot_post,
        is_admin=is_telegram_admin,
        normalize_channel=normalize_public_channel_input,
        rewrite_available=rewrite_available,
        rewrite_model=DEFAULT_OPENROUTER_MODEL,
    )


class PostCleanupTests(unittest.TestCase):
    def test_removes_source_channel_mentions_and_link_but_keeps_job_links(self):
        source = (
            '<b>Software Engineer</b><br>'
            '<a href="https://t.me/jobs_in_ethio">Join @jobs_in_ethio</a><br>'
            '<a href="https://example.com/apply">Apply here</a>'
        )

        cleaned = clean_post_html(source, ("jobs_in_ethio", "ethio_job1"))
        text = plain_text(cleaned)

        self.assertIn("Software Engineer", text)
        self.assertIn("Apply here", text)
        self.assertNotIn("jobs_in_ethio", text)
        self.assertNotIn("Join", text)
        self.assertIn("https://example.com/apply", cleaned)
        self.assertNotIn("<br", cleaned.lower())

    def test_removes_promotional_block_and_appends_footer(self):
        source = (
            "<p>Job details and deadline</p>"
            "<p>Follow our channel @ethio_job1 for updates</p>"
        )

        cleaned = clean_post_html(
            source,
            ("jobs_in_ethio", "ethio_job1"),
            "More jobs: https://example.test",
        )
        text = plain_text(cleaned)

        self.assertIn("Job details and deadline", text)
        self.assertNotIn("Follow our channel", text)
        self.assertIn("More jobs: https://example.test", text)

    def test_removes_plain_text_source_link(self):
        cleaned = clean_post_html(
            "Apply before Friday: https://t.me/jobs_in_ethio/123",
            ("jobs_in_ethio",),
        )

        self.assertNotIn("t.me/jobs_in_ethio", cleaned)
        self.assertIn("Apply before Friday", plain_text(cleaned))

    def test_removes_channel_display_name_as_well_as_handle(self):
        cleaned = clean_post_html(
            "New roles today. Ethiopian Daily Jobs.",
            ("jobs_channel", "Ethiopian Daily Jobs"),
        )

        self.assertIn("New roles today.", plain_text(cleaned))
        self.assertNotIn("Ethiopian Daily Jobs", plain_text(cleaned))

    def test_keyword_filter_uses_cleaned_visible_text(self):
        self.assertTrue(matches_keywords("<b>Remote</b> developer role", ("remote",)))
        self.assertFalse(matches_keywords("Office role", ("remote",)))
        self.assertTrue(matches_keywords("Any role", ()))


class PublicPreviewParsingTests(unittest.TestCase):
    def test_extracts_public_channel_display_name(self):
        title = extract_public_channel_title(
            '<div class="tgme_channel_info_header_title">Ethiopian Daily Jobs</div>',
            "@jobs_channel",
        )

        self.assertEqual(title, "Ethiopian Daily Jobs")

    def test_parses_post_id_text_and_photo(self):
        document = """
        <div class="tgme_widget_message_wrap" data-post="jobs_in_ethio/42">
          <div class="tgme_widget_message_text"><b>New role</b><br>Apply now</div>
          <a class="tgme_widget_message_photo_wrap"
             style="background-image:url('https://cdn.example.test/photo.jpg')"></a>
        </div>
        """

        posts = parse_public_channel_html(document)

        self.assertEqual(len(posts), 1)
        self.assertEqual(
            posts[0],
            ChannelPost(
                message_id=42,
                html_text="<b>New role</b><br/>Apply now",
                photo_url="https://cdn.example.test/photo.jpg",
                video_url=None,
            ),
        )

    def test_normalizes_public_source_handles_and_links(self):
        self.assertEqual(normalize_public_channel_input("@Some_Channel"), "some_channel")
        self.assertEqual(
            normalize_public_channel_input("https://t.me/s/Some_Channel/123"),
            "some_channel",
        )
        self.assertEqual(
            normalize_public_channel_input("t.me/Some_Channel"),
            "some_channel",
        )
        self.assertIsNone(
            normalize_public_channel_input("https://example.com/some_channel")
        )


class OpenRouterRewriteTests(unittest.TestCase):
    class FakeClient:
        def __init__(self, *, content=None, error=None):
            self.request = None
            self.content = content
            self.error = error
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **request):
            self.request = request
            if self.error is not None:
                raise self.error
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=self.content),
                    )
                ]
            )

    def test_rewrite_preserves_links_emails_and_numbers(self):
        source = (
            "Apply before 30 June 2026. Salary $1,250. Phone +251 911-234-567. "
            "Link https://jobs.example/apply/42 and email jobs@example.test."
        )
        client = self.FakeClient(content=source)
        rewriter = OpenRouterRewriter("test-only-key", client=client)

        rewritten = asyncio.run(rewriter.rewrite(source))

        self.assertEqual(rewritten, source)
        self.assertEqual(client.request["model"], DEFAULT_OPENROUTER_MODEL)
        self.assertEqual(client.request["max_tokens"], 8192)

    def test_rejects_rewrite_that_drops_a_protected_detail(self):
        client = self.FakeClient(content="Apply for the role.")
        rewriter = OpenRouterRewriter("test-only-key", client=client)

        with self.assertRaises(RewriteError):
            asyncio.run(
                rewriter.rewrite(
                    "Apply at https://jobs.example/apply before 2026-07-30."
                )
            )

    def test_provider_errors_do_not_expose_exception_text(self):
        client = self.FakeClient(error=RuntimeError("sensitive-provider-response"))
        rewriter = OpenRouterRewriter("test-only-key", client=client)

        with self.assertRaises(RewriteError) as raised:
            asyncio.run(rewriter.rewrite("Rewrite this vacancy."))

        self.assertNotIn("sensitive-provider-response", str(raised.exception))

    def test_model_can_be_overridden_in_runtime_environment(self):
        with patch.dict(
            "os.environ",
            {
                "BOT_TOKEN": "test-token",
                "DATABASE_URL": "postgresql://localhost/test",
                "OPENROUTER_API_KEY": "",
                "OPENROUTER_MODEL": "qwen/custom-model",
            },
            clear=True,
        ):
            settings = load_settings()

        self.assertEqual(settings.openrouter_model, "qwen/custom-model")

    def test_rewrite_input_contains_anchor_url_after_attribution_cleanup(self):
        cleaned = clean_post_html(
            '<p>New role from @source_channel. <a href="https://jobs.example/apply">Apply here</a></p>',
            ("source_channel",),
        )

        rewrite_input = html_to_rewrite_text(cleaned)

        self.assertNotIn("source_channel", rewrite_input)
        self.assertIn("Apply here", rewrite_input)
        self.assertIn("https://jobs.example/apply", rewrite_input)

    def test_rewrite_is_disabled_without_calling_provider(self):
        class FakeRewriter:
            async def rewrite(self, text):
                raise AssertionError("rewriter should not be called when disabled")

        result = asyncio.run(
            prepare_post_for_publish(
                "Original vacancy text.",
                (),
                "Channel footer",
                (),
                rewrite_enabled=False,
                rewriter=FakeRewriter(),
            )
        )

        self.assertIn("Original vacancy text.", plain_text(result))
        self.assertIn("Channel footer", plain_text(result))

    def test_rewritten_text_is_cleaned_again_and_keeps_footer(self):
        class FakeRewriter:
            def __init__(self):
                self.received = ""

            async def rewrite(self, text):
                self.received = text
                return "A new vacancy. @source_channel https://jobs.example/apply"

        rewriter = FakeRewriter()
        result = asyncio.run(
            prepare_post_for_publish(
                '<p>Hiring now. <a href="https://jobs.example/apply">Apply</a> @source_channel</p>',
                ("source_channel",),
                "Follow our updates",
                (),
                rewrite_enabled=True,
                rewriter=rewriter,
            )
        )

        self.assertIn("https://jobs.example/apply", rewriter.received)
        self.assertNotIn("source_channel", rewriter.received)
        self.assertNotIn("source_channel", plain_text(result))
        self.assertIn("https://jobs.example/apply", plain_text(result))
        self.assertIn("Follow our updates", plain_text(result))

    def test_rewrite_failure_does_not_publish_or_checkpoint_post(self):
        class FakeRewriter:
            async def rewrite(self, text):
                raise RewriteError("Provider failed.")

        class FakePublisher:
            def __init__(self):
                self.published = []

            async def publish(self, post, cleaned_html, target_channel):
                self.published.append((post, cleaned_html, target_channel))

        class FakeStore:
            def __init__(self):
                self.checkpoints = []

            async def save_last_message_id(self, message_id, source_channel):
                self.checkpoints.append((message_id, source_channel))

        settings = Settings(
            bot_token="test-token",
            source_channel="source_channel",
            database_url="postgresql://localhost/test",
            poll_interval_seconds=60,
            include_keywords=(),
            custom_footer="",
            remove_channels=("source_channel",),
            port=8080,
            database_ssl="disable",
            openrouter_api_key="",
            openrouter_model=DEFAULT_OPENROUTER_MODEL,
        )
        publisher = FakePublisher()
        store = FakeStore()
        post = ChannelPost(message_id=7, html_text="A vacancy.")

        async def run_case():
            with self.assertRaises(RewriteError):
                await process_post(
                    post,
                    "source_channel",
                    "@source_channel",
                    "@source_channel",
                    "-100123",
                    settings,
                    publisher,
                    store,
                    True,
                    FakeRewriter(),
                )

        asyncio.run(run_case())

        self.assertEqual(publisher.published, [])
        self.assertEqual(store.checkpoints, [])


class RuntimeUtilityTests(unittest.TestCase):
    def test_database_sslmode_is_removed_from_asyncpg_dsn(self):
        dsn, ssl = database_dsn_and_ssl(
            "postgresql://user:pass@db.example/app?sslmode=require",
            "disable",
        )

        self.assertEqual(dsn, "postgresql://user:pass@db.example/app")
        self.assertEqual(ssl, "require")

    def test_health_handler_is_database_independent(self):
        response = asyncio.run(health_handler(None))

        self.assertEqual(response.status, 200)
        self.assertEqual(response.text, "ok")

    def test_destination_requires_bot_posting_permission(self):
        self.assertTrue(can_telegram_bot_post({"status": "creator"}))
        self.assertTrue(
            can_telegram_bot_post(
                {"status": "administrator", "can_post_messages": True}
            )
        )
        self.assertFalse(
            can_telegram_bot_post(
                {"status": "administrator", "can_post_messages": False}
            )
        )
        self.assertFalse(is_telegram_admin({"status": "member"}))


class AdminCommandTests(unittest.TestCase):
    def test_non_admin_cannot_set_destination(self):
        class FakePublisher:
            def __init__(self):
                self.calls = []
                self.replies = []

            async def _call(self, method, data):
                self.calls.append((method, data))
                if method == "getChat":
                    return {"id": -10012345, "type": "channel", "title": "Jobs"}
                if data["user_id"] == 555:
                    return {"status": "administrator", "can_post_messages": True}
                return {"status": "member"}

            async def send_admin_reply(self, chat_id, text, keyboard=None):
                self.replies.append((chat_id, text, keyboard))

        class FakeStore:
            def __init__(self):
                self.saved_target = None

            async def set_target_channel(self, channel_id, title):
                self.saved_target = (channel_id, title)

            async def clear_pending_action(self, user_id):
                return None

        async def run_case():
            publisher = FakePublisher()
            store = FakeStore()
            handler = make_admin_handler(publisher, store)
            await handler.handle_update(
                {
                    "message": {
                        "chat": {"id": 777, "type": "private"},
                        "from": {"id": 888},
                        "text": "/settarget @jobs_channel",
                    }
                }
            )
            return publisher, store

        publisher, store = asyncio.run(run_case())

        self.assertIsNone(store.saved_target)
        self.assertIn("Only an administrator", publisher.replies[0][1])

    def test_admin_can_set_destination_when_bot_can_post(self):
        class FakePublisher:
            def __init__(self):
                self.replies = []

            async def _call(self, method, data):
                if method == "getChat":
                    return {"id": -10012345, "type": "channel", "title": "Jobs"}
                if data["user_id"] == 555:
                    return {"status": "administrator", "can_post_messages": True}
                return {"status": "administrator"}

            async def send_admin_reply(self, chat_id, text, keyboard=None):
                self.replies.append((chat_id, text, keyboard))

        class FakeStore:
            def __init__(self):
                self.saved_target = None

            async def set_target_channel(self, channel_id, title):
                self.saved_target = (channel_id, title)

            async def clear_pending_action(self, user_id):
                return None

        async def run_case():
            publisher = FakePublisher()
            store = FakeStore()
            handler = make_admin_handler(publisher, store)
            await handler.handle_update(
                {
                    "message": {
                        "chat": {"id": 777, "type": "private"},
                        "from": {"id": 888},
                        "text": "/settarget @jobs_channel",
                    }
                }
            )
            return publisher, store

        publisher, store = asyncio.run(run_case())

        self.assertEqual(store.saved_target, ("-10012345", "Jobs"))
        self.assertIn("Destination set to Jobs", publisher.replies[0][1])
        self.assertIsNotNone(publisher.replies[0][2])

    def test_start_displays_inline_button_menu(self):
        class FakePublisher:
            def __init__(self):
                self.replies = []

            async def send_admin_reply(self, chat_id, text, keyboard=None):
                self.replies.append((chat_id, text, keyboard))

        class FakeStore:
            async def clear_pending_action(self, user_id):
                return None

        async def run_case():
            publisher = FakePublisher()
            handler = make_admin_handler(publisher, FakeStore())
            await handler.handle_update(
                {
                    "message": {
                        "chat": {"id": 777, "type": "private"},
                        "from": {"id": 888},
                        "text": "/start",
                    }
                }
            )
            return publisher

        publisher = asyncio.run(run_case())

        buttons = publisher.replies[0][2]["inline_keyboard"]
        callback_data = [
            button["callback_data"]
            for row in buttons
            for button in row
        ]
        self.assertIn("destination:open", callback_data)
        self.assertIn("sources:open", callback_data)
        self.assertIn("rewrite:open", callback_data)

    def test_destination_admin_can_enable_ai_rewriting_from_buttons(self):
        class FakePublisher:
            def __init__(self):
                self.edited = []

            async def answer_callback(self, callback_query_id):
                return None

            async def _call(self, method, data):
                return {"status": "administrator"}

            async def edit_admin_message(self, chat_id, message_id, text, keyboard=None):
                self.edited.append((text, keyboard))

        class FakeStore:
            def __init__(self):
                self.enabled = False

            async def get_target_channel(self):
                return ("-100123", "Destination")

            async def get_ai_rewrite_enabled(self):
                return self.enabled

            async def set_ai_rewrite_enabled(self, enabled):
                self.enabled = enabled

        async def run_case():
            publisher = FakePublisher()
            store = FakeStore()
            handler = make_admin_handler(
                publisher,
                store,
                rewrite_available=True,
            )
            await handler.handle_update(
                {
                    "callback_query": {
                        "id": "query",
                        "message": {
                            "chat": {"id": 777, "type": "private"},
                            "message_id": 3,
                        },
                        "from": {"id": 888},
                        "data": "rewrite:toggle",
                    }
                }
            )
            return publisher, store

        publisher, store = asyncio.run(run_case())

        self.assertTrue(store.enabled)
        self.assertIn("currently ON", publisher.edited[-1][0])

    def test_rewrite_cannot_be_enabled_without_openrouter_secret(self):
        class FakePublisher:
            def __init__(self):
                self.edited = []

            async def answer_callback(self, callback_query_id):
                return None

            async def _call(self, method, data):
                return {"status": "administrator"}

            async def edit_admin_message(self, chat_id, message_id, text, keyboard=None):
                self.edited.append(text)

        class FakeStore:
            enabled = False

            async def get_target_channel(self):
                return ("-100123", "Destination")

            async def get_ai_rewrite_enabled(self):
                return self.enabled

            async def set_ai_rewrite_enabled(self, enabled):
                self.enabled = enabled

        async def run_case():
            publisher = FakePublisher()
            store = FakeStore()
            handler = make_admin_handler(publisher, store, rewrite_available=False)
            await handler.handle_update(
                {
                    "callback_query": {
                        "id": "query",
                        "message": {
                            "chat": {"id": 777, "type": "private"},
                            "message_id": 3,
                        },
                        "from": {"id": 888},
                        "data": "rewrite:toggle",
                    }
                }
            )
            return publisher, store

        publisher, store = asyncio.run(run_case())

        self.assertFalse(store.enabled)
        self.assertIn("OPENROUTER_API_KEY", publisher.edited[-1])

    def test_non_admin_cannot_toggle_rewriting(self):
        class FakePublisher:
            async def answer_callback(self, callback_query_id):
                return None

            async def _call(self, method, data):
                return {"status": "member"}

            async def edit_admin_message(self, chat_id, message_id, text, keyboard=None):
                return None

            async def send_admin_reply(self, chat_id, text, keyboard=None):
                return None

        class FakeStore:
            enabled = False

            async def get_target_channel(self):
                return ("-100123", "Destination")

            async def get_ai_rewrite_enabled(self):
                return self.enabled

            async def set_ai_rewrite_enabled(self, enabled):
                self.enabled = enabled

        async def run_case():
            store = FakeStore()
            handler = make_admin_handler(
                FakePublisher(),
                store,
                rewrite_available=True,
            )
            await handler.handle_update(
                {
                    "callback_query": {
                        "id": "query",
                        "message": {
                            "chat": {"id": 777, "type": "private"},
                            "message_id": 3,
                        },
                        "from": {"id": 888},
                        "data": "rewrite:toggle",
                    }
                }
            )
            return store

        store = asyncio.run(run_case())

        self.assertFalse(store.enabled)


if __name__ == "__main__":
    unittest.main()
