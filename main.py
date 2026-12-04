"""Copy new posts from a public Telegram channel into a destination channel."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg
import httpx
from aiohttp import web
from bs4 import BeautifulSoup, NavigableString
from dotenv import load_dotenv

from openrouter_rewriter import (
    DEFAULT_OPENROUTER_MODEL,
    OpenRouterRewriter,
    RewriteError,
)

LOGGER = logging.getLogger("channel_copier")
TELEGRAM_MESSAGE_LIMIT = 4096
TELEGRAM_CAPTION_LIMIT = 1024
PROMOTIONAL_WORDS = re.compile(
    r"\b(join|follow|subscribe|channel|telegram|updates|news)\b|"
    r"ተከታተሉ|አባል",
    re.IGNORECASE,
)
ALLOWED_TELEGRAM_TAGS = {
    "a",
    "b",
    "blockquote",
    "br",
    "code",
    "del",
    "em",
    "i",
    "ins",
    "pre",
    "s",
    "strong",
    "u",
}
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


class ConfigurationError(ValueError):
    """Raised when a required environment variable is missing or invalid."""


class TelegramAPIError(RuntimeError):
    """Raised when Telegram rejects a Bot API request."""


@dataclass(frozen=True)
class Settings:
    bot_token: str
    source_channel: str
    database_url: str
    poll_interval_seconds: int
    include_keywords: tuple[str, ...]
    custom_footer: str
    remove_channels: tuple[str, ...]
    port: int
    database_ssl: str
    openrouter_api_key: str
    openrouter_model: str


@dataclass(frozen=True)
class ChannelPost:
    message_id: int
    html_text: str
    photo_url: str | None = None
    video_url: str | None = None


def load_settings() -> Settings:
    """Read and validate runtime configuration without printing secrets."""
    load_dotenv()

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not bot_token:
        raise ConfigurationError("BOT_TOKEN is required.")
    if not database_url:
        raise ConfigurationError("DATABASE_URL is required.")

    source_channel = (
        os.getenv("SOURCE_CHANNEL", "jobs_in_ethio").strip().lstrip("@").casefold()
    )
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", source_channel):
        raise ConfigurationError(
            "SOURCE_CHANNEL must be a public Telegram username with 5 to 32 letters, digits, or underscores."
        )
    try:
        poll_interval = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
        port = int(os.getenv("PORT", "8080"))
    except ValueError as exc:
        raise ConfigurationError("PORT and POLL_INTERVAL_SECONDS must be integers.") from exc
    if poll_interval < 5:
        raise ConfigurationError("POLL_INTERVAL_SECONDS must be at least 5.")
    if not 1 <= port <= 65535:
        raise ConfigurationError("PORT must be between 1 and 65535.")

    configured_remove_channels = os.getenv("REMOVE_CHANNELS")
    if configured_remove_channels is None:
        remove_channels = (source_channel, "ethio_job1")
    else:
        remove_channels = tuple(
            value.strip().lstrip("@")
            for value in configured_remove_channels.split(",")
            if value.strip()
        )
        if source_channel not in remove_channels:
            remove_channels = (source_channel, *remove_channels)

    parsed_db = urlsplit(database_url)
    ssl_mode = os.getenv("DATABASE_SSL", "").strip().lower()
    if not ssl_mode:
        ssl_mode = "disable" if parsed_db.hostname in {"localhost", "127.0.0.1"} else "require"
    if ssl_mode not in {"require", "prefer", "allow", "disable"}:
        raise ConfigurationError("DATABASE_SSL must be require, prefer, allow, or disable.")

    return Settings(
        bot_token=bot_token,
        source_channel=source_channel,
        database_url=database_url,
        poll_interval_seconds=poll_interval,
        include_keywords=tuple(
            keyword.strip().casefold()
            for keyword in os.getenv("INCLUDE_KEYWORDS", "").split(",")
            if keyword.strip()
        ),
        custom_footer=os.getenv("CUSTOM_FOOTER", "").strip(),
        remove_channels=remove_channels,
        port=port,
        database_ssl=ssl_mode,
        openrouter_api_key=os.getenv("OPENROUTER_API_KEY", "").strip(),
        openrouter_model=os.getenv(
            "OPENROUTER_MODEL",
            DEFAULT_OPENROUTER_MODEL,
        ).strip()
        or DEFAULT_OPENROUTER_MODEL,
    )


def database_dsn_and_ssl(database_url: str, configured_ssl: str) -> tuple[str, str | bool]:
    """Convert common libpq URLs to asyncpg's DSN and SSL options."""
    parts = urlsplit(database_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    url_ssl_mode = query.pop("sslmode", "")
    query.pop("ssl", None)
    dsn = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )
    ssl_mode = url_ssl_mode or configured_ssl
    return dsn, False if ssl_mode == "disable" else ssl_mode


def _channel_patterns(channels: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    patterns: list[re.Pattern[str]] = []
    seen: set[str] = set()
    for channel in channels:
        value = channel.strip().lstrip("@").strip("/")
        if not value:
            continue
        variants = {value}
        if "_" in value or "-" in value:
            variants.add(re.sub(r"[_-]+", " ", value))
        for variant in variants:
            key = variant.casefold()
            if key in seen:
                continue
            seen.add(key)
            separator_flexible = re.escape(variant).replace(r"\_", r"[_\s-]+").replace(
                r"\-", r"[-_\s]+"
            )
            patterns.append(
                re.compile(rf"(?<![\w])@?{separator_flexible}(?![\w])", re.IGNORECASE)
            )
    return tuple(patterns)


def _matches_removed_channel(value: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    return any(pattern.search(value) for pattern in patterns)


def _remove_channel_links(value: str, channels: tuple[str, ...]) -> str:
    for channel in channels:
        name = channel.strip().lstrip("@").strip("/")
        if not name:
            continue
        name_pattern = re.escape(name).replace(r"\_", r"[_-]")
        value = re.sub(
            rf"https?://(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?{name_pattern}"
            r"(?:[/?#][^\s<]*)?",
            "",
            value,
            flags=re.IGNORECASE,
        )
    return value


def _telegram_channel_url_is_removed(
    url: str, patterns: tuple[re.Pattern[str], ...]
) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.hostname not in {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}:
        return False
    path_parts = [part for part in parsed.path.split("/") if part]
    if path_parts and path_parts[0].casefold() == "s":
        path_parts = path_parts[1:]
    if not path_parts or path_parts[0].startswith("+"):
        return False
    return _matches_removed_channel(path_parts[0], patterns)


def clean_post_html(
    source_html: str,
    remove_channels: tuple[str, ...],
    custom_footer: str = "",
) -> str:
    """Remove configured channel identities while preserving safe Telegram HTML."""
    soup = BeautifulSoup(source_html or "", "lxml")
    patterns = _channel_patterns(remove_channels)

    # Remove whole promotional blocks before deleting the handle/link that
    # identifies which channel the promotion is for.
    for block in list(soup.select("p, li, blockquote")):
        block_text = block.get_text(" ", strip=True)
        has_removed_link = any(
            _telegram_channel_url_is_removed(str(anchor.get("href", "")), patterns)
            for anchor in block.select("a[href]")
        )
        if (
            PROMOTIONAL_WORDS.search(block_text)
            and (_matches_removed_channel(block_text, patterns) or has_removed_link)
        ):
            block.decompose()

    for anchor in list(soup.select("a[href]")):
        href = str(anchor.get("href", "")).strip()
        anchor_text = anchor.get_text(" ", strip=True)
        if (
            _telegram_channel_url_is_removed(href, patterns)
            or _matches_removed_channel(anchor_text, patterns)
        ):
            anchor.decompose()
            continue
        parsed = urlsplit(href)
        if parsed.scheme not in {"http", "https", "tg"}:
            anchor.unwrap()
            continue
        anchor.attrs = {"href": href}

    for node in list(soup.find_all(string=True)):
        if not isinstance(node, NavigableString):
            continue
        value = str(node)
        if not value.strip():
            continue
        if PROMOTIONAL_WORDS.search(value) and _matches_removed_channel(value, patterns):
            node.extract()
            continue
        value = _remove_channel_links(value, remove_channels)
        for pattern in patterns:
            value = pattern.sub("", value)
        node.replace_with(value)

    for tag in list(soup.find_all(True)):
        if tag.name not in ALLOWED_TELEGRAM_TAGS:
            tag.unwrap()
        elif tag.name != "a":
            tag.attrs = {}
        elif not tag.get("href"):
            tag.unwrap()

    for line_break in list(soup.find_all("br")):
        line_break.replace_with("\n")

    cleaned = soup.decode_contents().strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    if custom_footer:
        footer_html = html.escape(custom_footer, quote=False)
        cleaned = f"{cleaned}\n\n{footer_html}" if cleaned else footer_html
    return cleaned.strip()


def plain_text(html_text: str) -> str:
    return BeautifulSoup(html_text or "", "lxml").get_text(" ", strip=True)


def matches_keywords(html_text: str, keywords: tuple[str, ...]) -> bool:
    if not keywords:
        return True
    text = plain_text(html_text).casefold()
    return any(keyword in text for keyword in keywords)


def html_to_rewrite_text(html_text: str) -> str:
    """Convert sanitized Telegram HTML to plain text while exposing link targets."""
    soup = BeautifulSoup(html_text or "", "lxml")
    for line_break in list(soup.find_all("br")):
        line_break.replace_with("\n")

    for anchor in list(soup.select("a[href]")):
        href = str(anchor.get("href", "")).strip()
        if not href.startswith(("http://", "https://")):
            continue
        label = anchor.get_text(" ", strip=True)
        if href not in label:
            anchor.replace_with(f"{label} ({href})" if label else href)

    lines = [
        re.sub(r"[ \t]+", " ", line).strip()
        for line in soup.get_text("\n", strip=True).splitlines()
    ]
    return "\n".join(line for line in lines if line)


async def prepare_post_for_publish(
    source_html: str,
    remove_channels: tuple[str, ...],
    custom_footer: str,
    include_keywords: tuple[str, ...],
    *,
    rewrite_enabled: bool,
    rewriter: OpenRouterRewriter | None,
) -> str | None:
    """Clean, optionally rewrite, then clean again before publishing."""
    original_html = clean_post_html(source_html, remove_channels)
    filtered_html = clean_post_html(source_html, remove_channels, custom_footer)
    if not matches_keywords(filtered_html, include_keywords):
        return None
    if not rewrite_enabled or not plain_text(original_html):
        return filtered_html
    if rewriter is None:
        raise RewriteError(
            "AI rewriting is enabled but OPENROUTER_API_KEY is not configured."
        )

    rewritten_text = await rewriter.rewrite(html_to_rewrite_text(original_html))
    return clean_post_html(
        html.escape(rewritten_text, quote=False),
        remove_channels,
        custom_footer,
    )


def telegram_text_length(html_text: str) -> int:
    text = plain_text(html_text)
    return len(text.encode("utf-16-le")) // 2


def split_html_as_plain_text(html_text: str, limit: int) -> list[str]:
    """Split oversized HTML safely; long messages fall back to escaped plain text."""
    text = plain_text(html_text)
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and len(candidate.encode("utf-16-le")) // 2 > limit:
            chunks.append(html.escape(current, quote=False))
            current = word
        else:
            current = candidate
        while len(current.encode("utf-16-le")) // 2 > limit:
            piece = current[:limit]
            chunks.append(html.escape(piece, quote=False))
            current = current[limit:]
    if current:
        chunks.append(html.escape(current, quote=False))
    return chunks


def parse_public_channel_html(document: str) -> list[ChannelPost]:
    soup = BeautifulSoup(document, "lxml")
    posts: dict[int, ChannelPost] = {}
    wrappers = soup.select(".tgme_widget_message_wrap")
    if not wrappers:
        wrappers = [
            element
            for element in soup.select("[data-post]")
            if element.select_one(".tgme_widget_message_text")
        ]

    for wrapper in wrappers:
        post_reference = wrapper.get("data-post")
        if not post_reference:
            nested = wrapper.select_one("[data-post]")
            post_reference = nested.get("data-post") if nested else None
        if not isinstance(post_reference, str):
            continue
        try:
            message_id = int(post_reference.rsplit("/", 1)[-1])
        except ValueError:
            continue

        text_node = wrapper.select_one(".tgme_widget_message_text")
        html_text = text_node.decode_contents() if text_node else ""

        photo_url = None
        for photo in wrapper.select(".tgme_widget_message_photo_wrap[style]"):
            style = str(photo.get("style", ""))
            match = re.search(r"background-image\s*:\s*url\((['\"]?)(.*?)\1\)", style, re.I)
            if match:
                photo_url = match.group(2).strip()
                break

        video_node = wrapper.select_one("video[src], video source[src]")
        video_url = str(video_node.get("src")) if video_node else None
        posts[message_id] = ChannelPost(
            message_id=message_id,
            html_text=html_text,
            photo_url=photo_url,
            video_url=video_url,
        )

    return [posts[message_id] for message_id in sorted(posts)]


def extract_public_channel_title(document: str, fallback: str) -> str:
    soup = BeautifulSoup(document, "lxml")
    for selector in (
        ".tgme_channel_info_header_title",
        ".tgme_page_title",
        'meta[property="og:title"]',
    ):
        node = soup.select_one(selector)
        if node is None:
            continue
        value = (
            str(node.get("content", "")).strip()
            if node.name == "meta"
            else node.get_text(" ", strip=True)
        )
        if value and not value.casefold().startswith("telegram:"):
            return value
    return fallback


def normalize_public_channel_input(value: str) -> str | None:
    candidate = value.strip()
    if not candidate:
        return None

    if candidate.startswith("@"):
        channel = candidate[1:]
    elif re.match(r"^(?:t\.me|telegram\.me)/", candidate, re.IGNORECASE):
        parsed = urlsplit(f"https://{candidate}")
        path_parts = [part for part in parsed.path.split("/") if part]
        if path_parts and path_parts[0].casefold() == "s":
            path_parts = path_parts[1:]
        if not path_parts:
            return None
        channel = path_parts[0]
    elif "://" in candidate:
        parsed = urlsplit(candidate)
        if parsed.hostname not in {"t.me", "telegram.me", "www.t.me", "www.telegram.me"}:
            return None
        path_parts = [part for part in parsed.path.split("/") if part]
        if path_parts and path_parts[0].casefold() == "s":
            path_parts = path_parts[1:]
        if not path_parts:
            return None
        channel = path_parts[0]
    else:
        channel = candidate

    if channel.casefold() == "s":
        return None
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", channel):
        return None
    return channel.casefold()


class ChannelScraper:
    def __init__(self, client: httpx.AsyncClient, source_channel: str) -> None:
        self.client = client
        self.source_channel = source_channel
        self.channel_title = f"@{source_channel}"

    async def fetch_latest(self) -> list[ChannelPost]:
        url = f"https://t.me/s/{self.source_channel}"
        try:
            response = await self.client.get(url)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Telegram public preview returned HTTP {exc.response.status_code}."
            ) from None
        except httpx.HTTPError:
            raise RuntimeError("Could not reach the Telegram public preview.") from None

        self.channel_title = extract_public_channel_title(
            response.text,
            f"@{self.source_channel}",
        )
        posts = parse_public_channel_html(response.text)
        if not posts:
            raise RuntimeError(
                "No channel posts were found in Telegram's public preview. "
                "Confirm SOURCE_CHANNEL is public and the preview is available."
            )
        return posts


class StateStore:
    def __init__(self, pool: asyncpg.Pool, source_channel: str) -> None:
        self.pool = pool
        self.source_channel = source_channel

    async def initialize(self) -> None:
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_copy_state (
                        source_channel TEXT PRIMARY KEY,
                        last_message_id BIGINT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_copy_settings (
                        source_channel TEXT PRIMARY KEY,
                        target_channel TEXT NOT NULL,
                        target_title TEXT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_copy_sources (
                        source_channel TEXT PRIMARY KEY,
                        source_title TEXT NOT NULL,
                        added_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_copy_destination (
                        id SMALLINT PRIMARY KEY CHECK (id = 1),
                        target_channel TEXT NOT NULL,
                        target_title TEXT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS channel_copy_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                await connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS bot_pending_actions (
                        user_id BIGINT PRIMARY KEY,
                        action TEXT NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )

                sources_initialized = await connection.fetchval(
                    "SELECT value FROM channel_copy_metadata WHERE key = 'sources_initialized'"
                )
                if sources_initialized is None:
                    await connection.execute(
                        """
                        INSERT INTO channel_copy_sources (source_channel, source_title)
                        VALUES ($1, $2)
                        ON CONFLICT (source_channel) DO NOTHING
                        """,
                        self.source_channel,
                        f"@{self.source_channel}",
                    )
                    await connection.execute(
                        """
                        INSERT INTO channel_copy_metadata (key, value)
                        VALUES ('sources_initialized', 'true')
                        """
                    )

                # Preserve a destination selected by the earlier single-source
                # version when upgrading an existing installation.
                await connection.execute(
                    """
                    INSERT INTO channel_copy_destination
                        (id, target_channel, target_title, updated_at)
                    SELECT 1, target_channel, target_title, updated_at
                    FROM channel_copy_settings
                    WHERE TRUE
                    ORDER BY updated_at DESC
                    LIMIT 1
                    ON CONFLICT (id) DO NOTHING
                    """
                )

    async def get_last_message_id(self, source_channel: str | None = None) -> int | None:
        async with self.pool.acquire() as connection:
            value = await connection.fetchval(
                "SELECT last_message_id FROM channel_copy_state WHERE source_channel = $1",
                source_channel or self.source_channel,
            )
        return int(value) if value is not None else None

    async def save_last_message_id(
        self,
        message_id: int,
        source_channel: str | None = None,
    ) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO channel_copy_state (source_channel, last_message_id, updated_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (source_channel)
                DO UPDATE SET last_message_id = EXCLUDED.last_message_id,
                              updated_at = EXCLUDED.updated_at
                """,
                source_channel or self.source_channel,
                message_id,
                datetime.now(timezone.utc),
            )

    async def get_source_channels(self) -> list[tuple[str, str]]:
        async with self.pool.acquire() as connection:
            rows = await connection.fetch(
                """
                SELECT source_channel, source_title
                FROM channel_copy_sources
                ORDER BY added_at, source_channel
                """
            )
        return [(str(row["source_channel"]), str(row["source_title"])) for row in rows]

    async def update_source_title(self, source_channel: str, source_title: str) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE channel_copy_sources
                SET source_title = $2
                WHERE source_channel = $1 AND source_title <> $2
                """,
                source_channel,
                source_title,
            )

    async def add_source_channel(
        self,
        source_channel: str,
        source_title: str,
        first_message_id: int,
    ) -> bool:
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                inserted = await connection.fetchval(
                    """
                    INSERT INTO channel_copy_sources (source_channel, source_title)
                    VALUES ($1, $2)
                    ON CONFLICT (source_channel) DO NOTHING
                    RETURNING source_channel
                    """,
                    source_channel,
                    source_title,
                )
                if inserted is None:
                    return False
                await connection.execute(
                    """
                    INSERT INTO channel_copy_state
                        (source_channel, last_message_id, updated_at)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (source_channel) DO NOTHING
                    """,
                    source_channel,
                    first_message_id,
                    datetime.now(timezone.utc),
                )
        return True

    async def remove_source_channel(self, source_channel: str) -> bool:
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                deleted = await connection.fetchval(
                    """
                    DELETE FROM channel_copy_sources
                    WHERE source_channel = $1
                    RETURNING source_channel
                    """,
                    source_channel,
                )
                if deleted is None:
                    return False
                await connection.execute(
                    "DELETE FROM channel_copy_state WHERE source_channel = $1",
                    source_channel,
                )
        return True

    async def get_target_channel(self) -> tuple[str, str] | None:
        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                """
                SELECT target_channel, target_title
                FROM channel_copy_destination
                WHERE id = 1
                """,
            )
        if row is None:
            return None
        return str(row["target_channel"]), str(row["target_title"])

    async def set_target_channel(self, channel_id: str, title: str) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO channel_copy_destination
                    (id, target_channel, target_title, updated_at)
                VALUES (1, $1, $2, $3)
                ON CONFLICT (id)
                DO UPDATE SET target_channel = EXCLUDED.target_channel,
                              target_title = EXCLUDED.target_title,
                              updated_at = EXCLUDED.updated_at
                """,
                channel_id,
                title,
                datetime.now(timezone.utc),
            )

    async def set_pending_action(self, user_id: int, action: str) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO bot_pending_actions (user_id, action, updated_at)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id)
                DO UPDATE SET action = EXCLUDED.action, updated_at = EXCLUDED.updated_at
                """,
                user_id,
                action,
                datetime.now(timezone.utc),
            )

    async def get_pending_action(self, user_id: int) -> str | None:
        async with self.pool.acquire() as connection:
            action = await connection.fetchval(
                """
                SELECT action
                FROM bot_pending_actions
                WHERE user_id = $1 AND updated_at > NOW() - INTERVAL '30 minutes'
                """,
                user_id,
            )
            if action is None:
                await connection.execute(
                    "DELETE FROM bot_pending_actions WHERE user_id = $1",
                    user_id,
                )
        return str(action) if action is not None else None

    async def clear_pending_action(self, user_id: int) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                "DELETE FROM bot_pending_actions WHERE user_id = $1",
                user_id,
            )

    async def get_ai_rewrite_enabled(self) -> bool:
        async with self.pool.acquire() as connection:
            value = await connection.fetchval(
                "SELECT value FROM channel_copy_metadata WHERE key = 'ai_rewrite_enabled'"
            )
        return str(value).casefold() == "true" if value is not None else False

    async def set_ai_rewrite_enabled(self, enabled: bool) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO channel_copy_metadata (key, value)
                VALUES ('ai_rewrite_enabled', $1)
                ON CONFLICT (key)
                DO UPDATE SET value = EXCLUDED.value
                """,
                "true" if enabled else "false",
            )


class TelegramPublisher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        bot_token: str,
    ) -> None:
        self.client = client
        self.api_base = f"https://api.telegram.org/bot{bot_token}"

    async def _call(
        self,
        method: str,
        data: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> Any:
        url = f"{self.api_base}/{method}"
        for attempt in range(1, 9):
            try:
                response = await self.client.post(url, data=data, files=files)
            except httpx.HTTPError:
                if attempt == 8:
                    raise RuntimeError("Network error while contacting the Telegram Bot API.") from None
                await asyncio.sleep(min(2**attempt, 30))
                continue

            try:
                payload = response.json()
            except ValueError:
                payload = {}

            if response.status_code == 429:
                parameters = payload.get("parameters") or {}
                retry_after = parameters.get("retry_after", 5)
                try:
                    delay = max(1, min(int(retry_after), 300))
                except (TypeError, ValueError):
                    delay = 5
                LOGGER.warning("Telegram rate limit reached; retrying in %s seconds.", delay)
                await asyncio.sleep(delay)
                continue

            if response.status_code >= 500 and attempt < 4:
                await asyncio.sleep(min(2**attempt, 30))
                continue

            if not response.is_success or not payload.get("ok"):
                description = str(payload.get("description", "Telegram request failed"))
                description = description.replace(self.api_base, "[Telegram Bot API]")
                raise TelegramAPIError(f"{method} failed: {description}")
            return payload.get("result")

        raise TelegramAPIError(f"{method} exceeded the retry limit.")

    async def verify_polling_ready(self) -> int:
        bot = await self._call("getMe", {})
        if not isinstance(bot, dict) or not isinstance(bot.get("id"), int):
            raise RuntimeError("Telegram did not return the bot account details.")

        webhook = await self._call("getWebhookInfo", {})
        if isinstance(webhook, dict) and webhook.get("url"):
            raise RuntimeError(
                "This bot token already has a webhook configured. Disable that webhook "
                "before running this long-polling bot."
            )
        return bot["id"]

    async def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        data: dict[str, Any] = {
            "timeout": 25,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        if offset is not None:
            data["offset"] = offset
        result = await self._call("getUpdates", data)
        if not isinstance(result, list):
            raise TelegramAPIError("getUpdates returned an unexpected response.")
        return [update for update in result if isinstance(update, dict)]

    async def _download_media(self, url: str, max_bytes: int = 50 * 1024 * 1024) -> tuple[bytes, str]:
        try:
            async with self.client.stream("GET", url, follow_redirects=True) as response:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "application/octet-stream")
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("Source media exceeds the 50 MB upload limit.")
                    chunks.append(chunk)
        except httpx.HTTPError:
            raise RuntimeError("Could not download media from the source post.") from None
        return b"".join(chunks), content_type.split(";", 1)[0]

    async def _send_message(self, chat_id: str | int, html_text: str) -> None:
        if not html_text:
            return
        chunks = (
            [html_text]
            if telegram_text_length(html_text) <= TELEGRAM_MESSAGE_LIMIT
            else split_html_as_plain_text(html_text, TELEGRAM_MESSAGE_LIMIT)
        )
        for chunk in chunks:
            await self._call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                },
            )

    async def send_admin_reply(
        self,
        chat_id: int,
        text: str,
        keyboard: dict[str, Any] | None = None,
    ) -> None:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "disable_web_page_preview": "true",
        }
        if keyboard is not None:
            data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        await self._call(
            "sendMessage",
            data,
        )

    async def edit_admin_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        keyboard: dict[str, Any] | None = None,
    ) -> None:
        data: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "disable_web_page_preview": "true",
        }
        if keyboard is not None:
            data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        await self._call("editMessageText", data)

    async def answer_callback(self, callback_query_id: str) -> None:
        await self._call("answerCallbackQuery", {"callback_query_id": callback_query_id})

    async def publish(
        self,
        post: ChannelPost,
        cleaned_html: str,
        target_channel: str,
    ) -> None:
        media_kind = "photo" if post.photo_url else "video" if post.video_url else None
        media_url = post.photo_url or post.video_url
        if not media_kind or not media_url:
            await self._send_message(target_channel, cleaned_html)
            return

        try:
            media_limit = 10 * 1024 * 1024 if media_kind == "photo" else 50 * 1024 * 1024
            content, content_type = await self._download_media(media_url, media_limit)
            caption = (
                cleaned_html
                if telegram_text_length(cleaned_html) <= TELEGRAM_CAPTION_LIMIT
                else ""
            )
            extension = "mp4" if media_kind == "video" else "jpg"
            await self._call(
                "sendPhoto" if media_kind == "photo" else "sendVideo",
                {
                    "chat_id": target_channel,
                    **({"caption": caption, "parse_mode": "HTML"} if caption else {}),
                },
                files={
                    media_kind: (
                        f"post-{post.message_id}.{extension}",
                        content,
                        content_type,
                    )
                },
            )
        except (RuntimeError, TelegramAPIError) as exc:
            LOGGER.warning(
                "Media for source post %s could not be copied (%s); sending its text instead.",
                post.message_id,
                exc,
            )
            await self._send_message(target_channel, cleaned_html)
            return

        if caption == "":
            await self._send_message(target_channel, cleaned_html)


def is_telegram_admin(member: dict[str, Any]) -> bool:
    return member.get("status") in {"administrator", "creator"}


def can_telegram_bot_post(member: dict[str, Any]) -> bool:
    return is_telegram_admin(member) and (
        member.get("status") == "creator" or member.get("can_post_messages") is True
    )


async def poll_forever(
    settings: Settings,
    publisher: TelegramPublisher,
    store: StateStore,
    rewriter: OpenRouterRewriter | None,
) -> None:
    while True:
        try:
            sources = await store.get_source_channels()
            configured_target = await store.get_target_channel()
            rewrite_enabled = await store.get_ai_rewrite_enabled()
            for source_channel, source_title in sources:
                try:
                    scraper = ChannelScraper(
                        publisher.client,
                        source_channel,
                    )
                    posts = await scraper.fetch_latest()
                    await store.update_source_title(
                        source_channel,
                        scraper.channel_title,
                    )
                    last_message_id = await store.get_last_message_id(source_channel)
                    if last_message_id is None:
                        latest_id = max(post.message_id for post in posts)
                        await store.save_last_message_id(latest_id, source_channel)
                        LOGGER.info(
                            "Initialized %s at post %s without copying its backlog.",
                            source_title,
                            latest_id,
                        )
                        continue

                    for post in posts:
                        if post.message_id <= last_message_id:
                            continue
                        if configured_target is None:
                            LOGGER.info(
                                "Destination is not set; waiting for a channel administrator."
                            )
                            break

                        await process_post(
                            post,
                            source_channel,
                            source_title,
                            scraper.channel_title,
                            configured_target[0],
                            settings,
                            publisher,
                            store,
                            rewrite_enabled,
                            rewriter,
                        )
                        last_message_id = post.message_id
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.error("Polling %s failed: %s", source_title, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.error("Polling cycle failed: %s", exc)

        await asyncio.sleep(settings.poll_interval_seconds)


async def process_post(
    post: ChannelPost,
    source_channel: str,
    source_title: str,
    discovered_title: str,
    target_channel: str,
    settings: Settings,
    publisher: TelegramPublisher,
    store: StateStore,
    rewrite_enabled: bool,
    rewriter: OpenRouterRewriter | None,
) -> None:
    cleanup_values = [*settings.remove_channels, source_channel]
    if (
        discovered_title != f"@{source_channel}"
        and (len(discovered_title) >= 8 or " " in discovered_title.strip())
    ):
        cleanup_values.append(discovered_title)
    cleanup_channels = tuple(dict.fromkeys(cleanup_values))

    cleaned_html = await prepare_post_for_publish(
        post.html_text,
        cleanup_channels,
        settings.custom_footer,
        settings.include_keywords,
        rewrite_enabled=rewrite_enabled,
        rewriter=rewriter,
    )
    if cleaned_html is None:
        LOGGER.info(
            "Skipped post %s from %s because it did not match filters.",
            post.message_id,
            source_title,
        )
    else:
        await publisher.publish(post, cleaned_html, target_channel)
        LOGGER.info("Copied post %s from %s.", post.message_id, source_title)

    # Advance only after the post is sent or intentionally filtered. Rewrite
    # failures raise before this checkpoint, so the post is retried next cycle.
    await store.save_last_message_id(post.message_id, source_channel)


async def health_handler(_: web.Request) -> web.Response:
    # This endpoint deliberately does not inspect the database or bot state.
    return web.Response(text="ok", status=200, content_type="text/plain")


async def serve() -> None:
    from telegram_admin import AdminCommandHandler

    # HTTPX logs complete request URLs at INFO, and Telegram bot URLs contain
    # the token. Keep transport loggers disabled to prevent credential leakage.
    logging.getLogger("httpx").disabled = True
    logging.getLogger("httpcore").disabled = True
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()

    app = web.Application()
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=settings.port)
    await site.start()
    LOGGER.info("Health endpoint is listening on port %s.", settings.port)

    dsn, ssl = database_dsn_and_ssl(settings.database_url, settings.database_ssl)
    timeout = httpx.Timeout(30.0, connect=15.0)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as http_client:
            pool = await asyncpg.create_pool(dsn=dsn, ssl=ssl, min_size=1, max_size=5)
            try:
                store = StateStore(pool, settings.source_channel)
                await store.initialize()
                publisher = TelegramPublisher(
                    http_client,
                    settings.bot_token,
                )
                bot_id = await publisher.verify_polling_ready()
                rewriter = (
                    OpenRouterRewriter(
                        settings.openrouter_api_key,
                        settings.openrouter_model,
                    )
                    if settings.openrouter_api_key
                    else None
                )
                try:
                    commands = AdminCommandHandler(
                        publisher,
                        store,
                        bot_id,
                        scraper_factory=ChannelScraper,
                        telegram_api_error=TelegramAPIError,
                        can_bot_post=can_telegram_bot_post,
                        is_admin=is_telegram_admin,
                        normalize_channel=normalize_public_channel_input,
                        rewrite_available=rewriter is not None,
                        rewrite_model=settings.openrouter_model,
                    )
                    async with asyncio.TaskGroup() as task_group:
                        task_group.create_task(
                            poll_forever(settings, publisher, store, rewriter),
                            name="source-channel-poller",
                        )
                        task_group.create_task(
                            commands.run(),
                            name="telegram-admin-command-poller",
                        )
                finally:
                    if rewriter is not None:
                        await rewriter.aclose()
            finally:
                await pool.close()
    finally:
        await runner.cleanup()


def main() -> None:
    try:
        asyncio.run(serve())
    except ConfigurationError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    except KeyboardInterrupt:
        LOGGER.info("Bot stopped.")


if __name__ == "__main__":
    main()
