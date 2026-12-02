import asyncio
import unittest

from main import (
    ChannelScraper,
    ChannelPost,
    clean_post_html,
    database_dsn_and_ssl,
    health_handler,
    can_telegram_bot_post,
    extract_public_channel_title,
    is_telegram_admin,
    TelegramAPIError,
    matches_keywords,
    normalize_public_channel_input,
    parse_public_channel_html,
    plain_text,
)
from telegram_admin import AdminCommandHandler


def make_admin_handler(publisher, store):
    return AdminCommandHandler(
        publisher,
        store,
        bot_id=555,
        scraper_factory=ChannelScraper,
        telegram_api_error=TelegramAPIError,
        can_bot_post=can_telegram_bot_post,
        is_admin=is_telegram_admin,
        normalize_channel=normalize_public_channel_input,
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


if __name__ == "__main__":
    unittest.main()
