"""Private-chat button menu and admin-only channel management."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

LOGGER = logging.getLogger("channel_copier")


class AdminCommandHandler:
    def __init__(
        self,
        publisher: Any,
        store: Any,
        bot_id: int,
        *,
        scraper_factory: Any,
        telegram_api_error: type[Exception],
        can_bot_post: Any,
        is_admin: Any,
        normalize_channel: Any,
        rewrite_available: bool = False,
        rewrite_model: str = "",
    ) -> None:
        self.publisher = publisher
        self.store = store
        self.bot_id = bot_id
        self.scraper_factory = scraper_factory
        self.telegram_api_error = telegram_api_error
        self.can_bot_post = can_bot_post
        self.is_admin = is_admin
        self.normalize_channel = normalize_channel
        self.rewrite_available = rewrite_available
        self.rewrite_model = rewrite_model

    @staticmethod
    def home_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Set destination", "callback_data": "destination:open"},
                    {"text": "Source channels", "callback_data": "sources:open"},
                ],
                [{"text": "AI Rewrite settings", "callback_data": "rewrite:open"}],
                [{"text": "Help", "callback_data": "menu:help"}],
            ]
        }

    @staticmethod
    def back_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "Back to menu", "callback_data": "menu:home"}]
            ]
        }

    @staticmethod
    def cancel_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "Cancel", "callback_data": "action:cancel"}]
            ]
        }

    async def _present(
        self,
        chat_id: int,
        message_id: int | None,
        text: str,
        keyboard: dict[str, Any] | None = None,
    ) -> None:
        if message_id is not None:
            try:
                await self.publisher.edit_admin_message(
                    chat_id,
                    message_id,
                    text,
                    keyboard,
                )
                return
            except self.telegram_api_error:
                pass
        await self.publisher.send_admin_reply(chat_id, text, keyboard)

    async def _is_target_admin(self, target_id: str, user_id: int) -> bool:
        try:
            member = await self.publisher._call(
                "getChatMember",
                {"chat_id": target_id, "user_id": user_id},
            )
        except self.telegram_api_error:
            return False
        return isinstance(member, dict) and self.is_admin(member)

    async def _require_destination_admin(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None,
    ) -> tuple[str, str] | None:
        target = await self.store.get_target_channel()
        if target is None:
            await self._present(
                chat_id,
                message_id,
                "Choose your destination channel first.",
                self.back_keyboard(),
            )
            return None
        if not await self._is_target_admin(target[0], user_id):
            await self._present(
                chat_id,
                message_id,
                "Only an administrator of the destination channel can manage sources.",
                self.back_keyboard(),
            )
            return None
        return target

    async def _set_target(
        self,
        private_chat_id: int,
        user_id: int,
        requested_channel: str,
    ) -> bool:
        source_username = self.normalize_channel(requested_channel)
        if source_username:
            chat_reference = f"@{source_username}"
        elif re.fullmatch(r"-100\d+", requested_channel):
            chat_reference = requested_channel
        else:
            await self.publisher.send_admin_reply(
                private_chat_id,
                "Send a channel @username or its -100... ID.",
            )
            return False

        try:
            target = await self.publisher._call(
                "getChat",
                {"chat_id": chat_reference},
            )
            if not isinstance(target, dict) or target.get("type") != "channel":
                await self.publisher.send_admin_reply(
                    private_chat_id,
                    "That destination could not be verified as a Telegram channel.",
                )
                return False

            target_id = str(target["id"])
            bot_member = await self.publisher._call(
                "getChatMember",
                {"chat_id": target_id, "user_id": self.bot_id},
            )
            if not isinstance(bot_member, dict) or not self.can_bot_post(bot_member):
                await self.publisher.send_admin_reply(
                    private_chat_id,
                    "Add this bot as a channel administrator with permission to post, then try again.",
                )
                return False

            if not await self._is_target_admin(target_id, user_id):
                await self.publisher.send_admin_reply(
                    private_chat_id,
                    "Only an administrator of that channel can set it as the destination.",
                )
                return False
        except (self.telegram_api_error, KeyError):
            await self.publisher.send_admin_reply(
                private_chat_id,
                "I could not verify that channel. Add the bot as an administrator and check the username or ID.",
            )
            return False

        title = str(target.get("title") or target.get("username") or target_id)
        await self.store.set_target_channel(target_id, title)
        await self.store.clear_pending_action(user_id)
        await self.publisher.send_admin_reply(
            private_chat_id,
            f"Destination set to {title}. New source posts will be sent there.",
            self.home_keyboard(),
        )
        return True

    async def _add_source(
        self,
        chat_id: int,
        user_id: int,
        value: str,
    ) -> bool:
        if await self._require_destination_admin(user_id, chat_id, None) is None:
            return False
        source_channel = self.normalize_channel(value)
        if source_channel is None:
            await self.publisher.send_admin_reply(
                chat_id,
                "Send a public channel @username or t.me link, such as @example_channel.",
                self.cancel_keyboard(),
            )
            return False

        try:
            scraper = self.scraper_factory(
                self.publisher.client,
                source_channel,
            )
            posts = await scraper.fetch_latest()
        except RuntimeError:
            await self.publisher.send_admin_reply(
                chat_id,
                "I could not read that public channel. Check its username and make sure its public preview is available.",
                self.cancel_keyboard(),
            )
            return False

        latest_id = max(post.message_id for post in posts)
        added = await self.store.add_source_channel(
            source_channel,
            scraper.channel_title,
            latest_id,
        )
        await self.store.clear_pending_action(user_id)
        message = (
            f"Added @{source_channel}. I’ll copy new posts from now on."
            if added
            else f"@{source_channel} is already in your source list."
        )
        await self.publisher.send_admin_reply(chat_id, message, self.home_keyboard())
        return True

    async def _show_destination(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None,
    ) -> None:
        target = await self.store.get_target_channel()
        if target is None:
            text = "No destination is set. Choose a channel where this bot can post."
        elif await self._is_target_admin(target[0], user_id):
            text = f"Current destination: {target[1]}."
        else:
            text = "Only an administrator of the current destination can view or change it."
        keyboard = {
            "inline_keyboard": [
                [{"text": "Choose destination", "callback_data": "destination:set"}],
                [{"text": "Back to menu", "callback_data": "menu:home"}],
            ]
        }
        await self._present(chat_id, message_id, text, keyboard)

    async def _show_sources(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None,
        offset: int = 0,
    ) -> None:
        if await self._require_destination_admin(user_id, chat_id, message_id) is None:
            return
        sources = await self.store.get_source_channels()
        page_size = 20
        if sources:
            offset = min(offset, ((len(sources) - 1) // page_size) * page_size)
        page = sources[offset : offset + page_size]
        if page:
            text = f"Tracked public channels ({len(sources)} total):\n" + "\n".join(
                f"• {title}" for _, title in page
            )
        else:
            text = "No source channels are being tracked."

        rows = [
            [
                {
                    "text": f"Remove {title[:52]}",
                    "callback_data": f"source:remove:{channel}",
                }
            ]
            for channel, title in page
        ]
        page_controls: list[dict[str, str]] = []
        if offset > 0:
            page_controls.append(
                {"text": "Previous", "callback_data": f"sources:page:{max(0, offset - page_size)}"}
            )
        if offset + page_size < len(sources):
            page_controls.append(
                {"text": "Next", "callback_data": f"sources:page:{offset + page_size}"}
            )
        if page_controls:
            rows.append(page_controls)
        rows.extend(
            [
                [{"text": "Add source channel", "callback_data": "source:add"}],
                [{"text": "Back to menu", "callback_data": "menu:home"}],
            ]
        )
        await self._present(
            chat_id,
            message_id,
            text,
            {"inline_keyboard": rows},
        )

    async def _show_rewrite(
        self,
        user_id: int,
        chat_id: int,
        message_id: int | None,
    ) -> None:
        if await self._require_destination_admin(user_id, chat_id, message_id) is None:
            return
        enabled = await self.store.get_ai_rewrite_enabled()
        if self.rewrite_available:
            text = (
                f"AI rewriting is currently {'ON' if enabled else 'OFF'}.\n"
                f"Model: {self.rewrite_model}"
            )
            action_label = "Turn off AI rewrite" if enabled else "Turn on AI rewrite"
        else:
            text = (
                f"AI rewriting is currently {'ON' if enabled else 'OFF'}, but no OpenRouter "
                "key is available to this service. Add OPENROUTER_API_KEY in Render's "
                "Environment settings, then restart the service."
            )
            action_label = "Turn off AI rewrite" if enabled else "Set up OpenRouter first"
        await self._present(
            chat_id,
            message_id,
            text,
            {
                "inline_keyboard": [
                    [{"text": action_label, "callback_data": "rewrite:toggle"}],
                    [{"text": "Back to menu", "callback_data": "menu:home"}],
                ]
            },
        )

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        query_id = callback.get("id")
        if isinstance(query_id, str):
            try:
                await self.publisher.answer_callback(query_id)
            except self.telegram_api_error:
                pass

        message = callback.get("message")
        sender = callback.get("from")
        data = callback.get("data")
        if (
            not isinstance(message, dict)
            or not isinstance(message.get("chat"), dict)
            or message["chat"].get("type") != "private"
            or not isinstance(message["chat"].get("id"), int)
            or not isinstance(message.get("message_id"), int)
            or not isinstance(sender, dict)
            or not isinstance(sender.get("id"), int)
            or not isinstance(data, str)
        ):
            return

        chat_id = message["chat"]["id"]
        message_id = message["message_id"]
        user_id = sender["id"]

        if data == "menu:home":
            await self._present(
                chat_id,
                message_id,
                "Channel copier controls",
                self.home_keyboard(),
            )
        elif data == "menu:help":
            await self._present(
                chat_id,
                message_id,
                "Choose a destination, then add the public channels you want copied. "
                "The bot removes each source channel’s name and matching links before posting.",
                self.back_keyboard(),
            )
        elif data == "destination:open":
            await self._show_destination(user_id, chat_id, message_id)
        elif data == "destination:set":
            await self.store.set_pending_action(user_id, "set_target")
            await self._present(
                chat_id,
                message_id,
                "Send the destination channel’s @username or -100... ID. "
                "You must administer that channel, and this bot must have permission to post.",
                self.cancel_keyboard(),
            )
        elif data == "sources:open":
            await self._show_sources(user_id, chat_id, message_id)
        elif data.startswith("sources:page:"):
            try:
                offset = max(0, int(data.rsplit(":", 1)[-1]))
            except ValueError:
                offset = 0
            await self._show_sources(user_id, chat_id, message_id, offset)
        elif data == "source:add":
            if await self._require_destination_admin(user_id, chat_id, message_id) is not None:
                await self.store.set_pending_action(user_id, "add_source")
                await self._present(
                    chat_id,
                    message_id,
                    "Send a public channel @username or t.me link. I’ll check that its public posts are readable.",
                    self.cancel_keyboard(),
                )
        elif data == "rewrite:open":
            await self._show_rewrite(user_id, chat_id, message_id)
        elif data == "rewrite:toggle":
            if await self._require_destination_admin(user_id, chat_id, message_id) is not None:
                enabled = await self.store.get_ai_rewrite_enabled()
                if enabled:
                    await self.store.set_ai_rewrite_enabled(False)
                elif not self.rewrite_available:
                    await self._present(
                        chat_id,
                        message_id,
                        "To enable AI rewriting, add OPENROUTER_API_KEY to Render's "
                        "Environment settings and restart the service.",
                        self.back_keyboard(),
                    )
                    return
                else:
                    await self.store.set_ai_rewrite_enabled(True)
                await self._show_rewrite(user_id, chat_id, message_id)
        elif data.startswith("source:remove:"):
            source_channel = data.removeprefix("source:remove:")
            if (
                re.fullmatch(r"[A-Za-z0-9_]{5,32}", source_channel)
                and await self._require_destination_admin(user_id, chat_id, message_id)
                is not None
            ):
                await self._present(
                    chat_id,
                    message_id,
                    f"Stop copying @{source_channel}?",
                    {
                        "inline_keyboard": [
                            [
                                {
                                    "text": "Remove channel",
                                    "callback_data": f"source:confirm:{source_channel}",
                                },
                                {"text": "Cancel", "callback_data": "sources:open"},
                            ]
                        ]
                    },
                )
        elif data.startswith("source:confirm:"):
            source_channel = data.removeprefix("source:confirm:")
            if (
                re.fullmatch(r"[A-Za-z0-9_]{5,32}", source_channel)
                and await self._require_destination_admin(user_id, chat_id, message_id)
                is not None
            ):
                removed = await self.store.remove_source_channel(source_channel)
                text = (
                    f"Stopped copying @{source_channel}."
                    if removed
                    else "That source channel is no longer in the list."
                )
                await self._present(chat_id, message_id, text, self.home_keyboard())
        elif data == "action:cancel":
            await self.store.clear_pending_action(user_id)
            await self._present(
                chat_id,
                message_id,
                "Action cancelled.",
                self.home_keyboard(),
            )

    async def handle_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            await self._handle_callback(callback)
            return

        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat")
        sender = message.get("from")
        if (
            not isinstance(chat, dict)
            or chat.get("type") != "private"
            or not isinstance(sender, dict)
            or not isinstance(sender.get("id"), int)
            or not isinstance(chat.get("id"), int)
        ):
            return

        text = message.get("text")
        if not isinstance(text, str):
            return
        private_chat_id = chat["id"]
        user_id = sender["id"]

        if text.startswith("/"):
            parts = text.split(maxsplit=1)
            command = parts[0].split("@", 1)[0].casefold()
            argument = parts[1].strip() if len(parts) == 2 else ""

            if command in {"/start", "/help"}:
                await self.store.clear_pending_action(user_id)
                await self.publisher.send_admin_reply(
                    private_chat_id,
                    "Choose your destination and manage the public channels to copy.",
                    self.home_keyboard(),
                )
                return

            if command == "/cancel":
                await self.store.clear_pending_action(user_id)
                await self.publisher.send_admin_reply(
                    private_chat_id,
                    "Action cancelled.",
                    self.home_keyboard(),
                )
                return

            if command == "/settarget":
                if not argument:
                    await self.store.set_pending_action(user_id, "set_target")
                    await self.publisher.send_admin_reply(
                        private_chat_id,
                        "Send the destination channel’s @username or -100... ID.",
                        self.cancel_keyboard(),
                    )
                    return
                await self._set_target(private_chat_id, user_id, argument)
                return

            if command == "/addsource":
                if await self._require_destination_admin(
                    user_id,
                    private_chat_id,
                    None,
                ) is not None:
                    await self.store.set_pending_action(user_id, "add_source")
                    await self.publisher.send_admin_reply(
                        private_chat_id,
                        "Send a public channel @username or t.me link.",
                        self.cancel_keyboard(),
                    )
                return

            if command == "/target":
                await self._show_destination(user_id, private_chat_id, None)
                return

            await self.publisher.send_admin_reply(
                private_chat_id,
                "Use /start to open the button menu, or /cancel to stop the current action.",
                self.home_keyboard(),
            )
            return

        pending_action = await self.store.get_pending_action(user_id)
        if pending_action == "set_target":
            await self._set_target(private_chat_id, user_id, text)
        elif pending_action == "add_source":
            await self._add_source(private_chat_id, user_id, text)

    async def run(self) -> None:
        offset: int | None = None
        while True:
            try:
                updates = await self.publisher.get_updates(offset)
                for update in updates:
                    update_id = update.get("update_id")
                    if isinstance(update_id, int):
                        offset = update_id + 1
                    try:
                        await self.handle_update(update)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOGGER.error("Could not handle a Telegram admin interaction: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.error("Admin update polling failed: %s", exc)
                await asyncio.sleep(5)
