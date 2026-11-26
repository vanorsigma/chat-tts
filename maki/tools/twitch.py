"""
Output tool
"""

import asyncio
import collections
import json
import random
import re
import time
from typing import TypedDict

from twitchAPI.twitch import Twitch
from twitchAPI.type import AuthScope
from pydantic_ai import ModelRetry, Tool

from config import MakiConfig, BotToken

_CONTEXT_CACHE_TTL_S = 5.0
_MAX_TITLE_LENGTH = 60
_TARGET_SCOPES: list[AuthScope] = [
    AuthScope.MODERATOR_READ_CHATTERS,
    AuthScope.MODERATOR_MANAGE_BANNED_USERS,
    AuthScope.USER_WRITE_CHAT,
]


class ChatterCommand(TypedDict):
    name: str
    description: str


def _parse_tier_from_title(title: str) -> int:
    m = re.search(r"[Tt]ier\s*([123])", title)
    return int(m.group(1)) if m else 1


class TwitchChatClient:
    """
    Connects to Twitch IRC anonymously and stores the last 50 messages.
    """

    def __init__(
        self,
        channel: str,
        sub_badge_map: dict[str, int] | None = None,
        ignored_users: list[str] | None = None,
    ):
        self.channel = f"#{channel.lstrip('#')}"
        self.nick = f"justinfan{random.randint(10000, 99999)}"
        self.buffer = collections.deque(maxlen=50)
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._listen_task: asyncio.Task[None] | None = None
        self.sub_badge_map: dict[str, int] | None = sub_badge_map
        self.sub_tiers: dict[str, int] = {}
        self.set_ignored_users(ignored_users or [])

    def set_ignored_users(self, ignored_users: list[str]) -> None:
        self.ignored_users = {u.lower() for u in ignored_users}

    def set_sub_badge_map(self, m: dict[str, int]) -> None:
        self.sub_badge_map = m

    async def connect(self, loop: asyncio.AbstractEventLoop):
        """Establishes connection and joins the channel."""
        print(
            f"[TWITCH-IRC] Connecting to irc.chat.twitch.tv:6697 as {self.nick} for {self.channel}"
        )
        self.reader, self.writer = await asyncio.open_connection(
            "irc.chat.twitch.tv", 6697, ssl=True
        )

        self.writer.write(f"CAP REQ :twitch.tv/tags\r\n".encode())
        self.writer.write(f"NICK {self.nick}\r\n".encode())
        self.writer.write(f"JOIN {self.channel}\r\n".encode())
        await self.writer.drain()
        print(f"[TWITCH-IRC] Connected and joined {self.channel}")

        self._listen_task = loop.create_task(self._listen())

    def _extract_subscriber_tier(self, badges_value: str) -> int:
        if not badges_value:
            return 0
        for entry in badges_value.split(","):
            entry = entry.strip()
            if entry.startswith("subscriber/"):
                version_id = entry.split("/", 1)[1]
                if self.sub_badge_map and version_id in self.sub_badge_map:
                    return self.sub_badge_map[version_id]
                return 1
        return 0

    async def _listen(self):
        if self.reader is None or self.writer is None:
            print(f"[Twitch TOOL Aux] Unable to create to reader & writer")
            return

        try:
            while not self.reader.at_eof():
                line = await self.reader.readline()
                raw_msg = line.decode("utf-8", errors="ignore").strip()

                if not raw_msg:
                    continue

                if raw_msg.startswith("PING"):
                    self.writer.write(f"PONG {raw_msg.split()[1]}\r\n".encode())
                    await self.writer.drain()

                elif "PRIVMSG" in raw_msg:
                    tags_data: dict[str, str] = {}
                    body = raw_msg
                    if body.startswith("@"):
                        tag_part, body = body.split(" ", 1)
                        for item in tag_part.lstrip("@").split(";"):
                            if "=" in item:
                                k, v = item.split("=", 1)
                                tags_data[k] = v

                    parts = body.split(":", 2)
                    if len(parts) >= 3:
                        user = parts[1].split("!")[0]
                        content = parts[2]
                        display_name = tags_data.get("display-name") or user
                        badges = tags_data.get("badges", "")
                        tier = self._extract_subscriber_tier(badges)

                        if user.lower() in self.ignored_users:
                            continue

                        self.sub_tiers[display_name] = tier
                        self.buffer.append(
                            {
                                "user": display_name,
                                "message": content,
                                "tier": tier,
                            }
                        )
        except (asyncio.CancelledError, ConnectionError):
            pass

    def get_chat_messages(self) -> list[dict]:
        """Twitch Tool: Gets the last 50 chat messages

        Returns:
            list[dict]: Last 50 messages, each with keys user, message, tier
        """
        return list(self.buffer)

    def get_tier3_messages(self) -> list[dict]:
        return [m for m in self.buffer if m.get("tier", 0) == 3]

    def get_sub_tiers(self) -> dict[str, int]:
        return dict(self.sub_tiers)

    def get_twitch_tools(self) -> list[Tool]:
        return [
            Tool(self.get_chat_messages, takes_ctx=False),
        ]


class TwitchTool:
    def __init__(self, config: MakiConfig, bot_token: BotToken) -> None:
        self.app_id = config.twitch_client_id
        self.app_secret = config.twitch_client_secret
        self.target_channel = config.broadcaster_name
        self.set_title_prefix(config.title_prefix)
        self.bot_token = bot_token
        self.twitch: Twitch | None = None
        self.broadcaster_id = ""
        self.moderator_id = ""
        self.chatter_commands: list[ChatterCommand] = []
        self._chatter_cache: tuple[float, dict[str, str]] | None = None
        self._channel_cache: tuple[float, tuple[str, str]] | None = None
        self._init_lock = asyncio.Lock()

        try:
            with open("commands.json", "r") as f:
                self.chatter_commands = json.load(f)
        except Exception as e:
            print(
                "WARNING!! Could not load natural langauge descriptions of chat commands",
                e,
            )
        print(f"[TOOL] Chatter commands loaded: {self.chatter_commands}")

    def set_title_prefix(self, prefix: str) -> bool:
        valid = len(prefix) < _MAX_TITLE_LENGTH
        if not valid:
            print(
                f"[TOOL] Title prefix must be shorter than {_MAX_TITLE_LENGTH} characters, using none"
            )
        self.title_prefix = prefix if valid else ""
        return valid

    async def _lazy_init(self) -> None:
        if self.twitch is not None:
            return

        async with self._init_lock:
            if self.twitch is not None:
                return

            print(f"[TWITCH-API] Initializing Twitch API client")
            client = Twitch(self.app_id, self.app_secret)
            await client.set_user_authentication(
                self.bot_token.access_token,
                _TARGET_SCOPES,
                self.bot_token.refresh_token,
            )

            user_info_gen = client.get_users(logins=[self.target_channel])
            target_user_info = await anext(user_info_gen)
            my_info = await anext(client.get_users())

            self.broadcaster_id = target_user_info.id
            self.moderator_id = my_info.id
            self.twitch = client

            print(
                f"[TWITCH-API] Connected as {my_info.display_name} (id={self.moderator_id}) moderating {target_user_info.display_name} (id={self.broadcaster_id})"
            )

    async def _fetch_subscriber_badge_map(self) -> dict[str, int]:
        await self._lazy_init()
        assert self.twitch is not None
        result: dict[str, int] = {}
        try:
            global_badges = await self.twitch.get_global_chat_badges()
            for badge_set in global_badges:
                if badge_set.set_id == "subscriber":
                    for version in badge_set.versions:
                        result[version.id] = _parse_tier_from_title(version.title)

            channel_badges = await self.twitch.get_chat_badges(self.broadcaster_id)
            for badge_set in channel_badges:
                if badge_set.set_id == "subscriber":
                    for version in badge_set.versions:
                        result[version.id] = _parse_tier_from_title(version.title)
        except Exception:
            print(
                f"[TWITCH-API] Failed to fetch subscriber badge map, defaulting to tier 1"
            )
        print(f"[TWITCH-API] Subscriber badge map: {len(result)} versions")
        return result

    async def apply_refreshed_token(self, new_token: BotToken) -> None:
        self.bot_token = new_token
        if self.twitch is not None:
            await self.twitch.set_user_authentication(
                new_token.access_token, _TARGET_SCOPES, new_token.refresh_token
            )

    async def _get_chatter_list(self, force_refresh: bool = False) -> dict[str, str]:
        if (
            not force_refresh
            and self._chatter_cache is not None
            and time.monotonic() - self._chatter_cache[0] < _CONTEXT_CACHE_TTL_S
        ):
            return self._chatter_cache[1]
        await self._lazy_init()
        assert self.twitch is not None
        chatters = await self.twitch.get_chatters(
            self.broadcaster_id, self.moderator_id
        )
        result = {chatter.user_name: chatter.user_id for chatter in chatters.data}
        # an empty list means "unknown", so the next context fetch retries
        self._chatter_cache = (time.monotonic(), result) if result else None
        return result

    async def get_stream_title_and_game(self) -> tuple[str, str]:
        if (
            self._channel_cache is not None
            and time.monotonic() - self._channel_cache[0] < _CONTEXT_CACHE_TTL_S
        ):
            return self._channel_cache[1]
        await self._lazy_init()
        assert self.twitch is not None
        info = await self.twitch.get_channel_information(self.broadcaster_id)
        result = (info[0].title, info[0].game_name)
        self._channel_cache = (time.monotonic(), result)
        return result

    async def get_prompt_ctx(self) -> str:
        """
        Gets some context related to the stream for Maki to figure things out
        """
        chatters, (title, game) = await asyncio.gather(
            self._get_chatter_list(), self.get_stream_title_and_game()
        )
        names = list(chatters)
        chatter_list = random.choices(names, k=50) if names else []

        return f"Chatters online: {str(chatter_list)}\nCurrent title: {title}\nCurrent game: {game}"

    async def get_chatter_list(self) -> list[str]:
        """Twitch Tool: Gets the list of chatters"""
        return list((await self._get_chatter_list(force_refresh=True)).keys())

    async def timeout(self, username: str, reason: str) -> bool:
        """Twitch Tool: Timeouts a particular user. If you need to time out multiple people, call this multiple times.
        Note that if this tool fails, it means you do not have permission to timeout that particular user.

        Args:
           username: The username to timeout
           reason: Funny bratty message for the timeout

        Returns:
           bool: Whether the timeout attempt was successful
        """
        await self._lazy_init()
        assert self.twitch is not None
        chatter_list = await self._get_chatter_list(force_refresh=True)
        if username not in chatter_list.keys():
            raise ModelRetry(
                "chatter doesn't exist, please run get_chatter_list first, then choose the closest username to timeout."
            )

        user_id = chatter_list[username]

        try:
            await self.twitch.ban_user(
                self.broadcaster_id,
                self.moderator_id,
                user_id,
                reason=f"[MAKI] {reason}",
                duration=30,
            )
        except Exception:
            print(f"[TOOL] Could not timeout {username}")
            return False

        print(f"[TOOL] Timed out {username} successfully")
        return True

    async def get_chatter_commands(self) -> str:
        """Twitch Tool: Gets the list of chatter commands

        Returns:
            str: Name, description pairs of valid functions. The command must be exactly the same for it to be ran.
        """
        return str(
            [
                (command.get("name"), command.get("description"))
                for command in self.chatter_commands
            ]
        )

    async def perform_chatter_command(self, command: str) -> None:
        """Twitch Tool: Performs a chatter command.

        Args:
            command: A chatter command to perform. This MUST be one of the chatters found in get_chatter_commands.
        """
        if command not in list(
            command.get("name") for command in self.chatter_commands
        ):
            raise ModelRetry(
                "command doesn't exist, please run get_chatter_commands first, then choose a command to use"
            )

        await self._lazy_init()
        assert self.twitch is not None

        try:
            await self.twitch.send_chat_message(
                self.broadcaster_id, self.moderator_id, command
            )
        except Exception:
            print(f"[TOOL] Could not send chat message {command}")
            return

        print(f"[TOOL] Sent command {command} successfully")

    async def change_title(self, title: str) -> None:
        """Twitch Tool: Changes the stream title.

        Generate witty, creative, and self-deprecating stream titles that fit the gameplay or context.

        Guidelines:
        - Aim for clever humor, dry sarcasms, game-specific puns, or exaggerated tragic comedy.
        - Ban predictable templates (e.g., "worst <game> stream", "playing <game> with no skills", "<game> but bad").
        - Match the title to the game's mechanics, lore, or common tropes when possible.
        - Character Limit: 1 to 60 characters in total, including the prefix added automatically. Do not include the prefix yourself.

        Args:
            title: A creative stream title fitting the criteria above. (do not include the prefix)
        """
        title = title.removeprefix(self.title_prefix)
        if not title.strip():
            raise ModelRetry("title cannot be empty")

        full_title = f"{self.title_prefix}{title}"
        limit = _MAX_TITLE_LENGTH - len(self.title_prefix)
        if len(full_title) > _MAX_TITLE_LENGTH:
            raise ModelRetry(
                f"title is too long, keep it between 1 and {limit} characters"
            )

        await self._lazy_init()
        assert self.twitch is not None

        try:
            await self.twitch.send_chat_message(
                self.broadcaster_id, self.moderator_id, f"!settitle {full_title}"
            )
        except Exception:
            print(f'[TOOL] Could not set the title to "{full_title}"')
            return

        print(f'[TOOL] Set the title to "{full_title}"')

    async def pretend_to_be_vanor(self, thoughts: str) -> None:
        """General Tool: Pretend to speak as vanor

        Args:
            thoughts: A thought to say as vanor
        """
        await self._lazy_init()
        assert self.twitch is not None

        try:
            await self.twitch.send_chat_message(
                self.broadcaster_id, self.moderator_id, f"%selfthought {thoughts}"
            )
        except Exception:
            print(f"[TOOL] Could not send self thought")
            return

        print(f"[TOOL] Sent self-thought to {thoughts}")

    async def make_poll(self, question: str, options: list[str], duration: int):
        """General Tool: Make a poll for users to interact with

        Args:
            question: The question of the poll, up to 60 characters
            options: 2 to 5 options, each 1 to 25 characters. Cannot have semi-colons in them
            duration: Duration of the poll in seconds, between 15 and 1800
        """
        if not question:
            raise ModelRetry("Poll title is required")
        if len(question) > 60:
            raise ModelRetry(f"Poll title is {len(question)} characters; maximum is 60")
        if not isinstance(duration, int) or isinstance(duration, bool):
            raise ModelRetry("Duration must be an integer")
        if duration < 15 or duration > 1800:
            raise ModelRetry("Duration must be between 15 and 1800 seconds")
        if len(options) < 2:
            raise ModelRetry("A poll needs at least 2 choices")
        if len(options) > 5:
            raise ModelRetry("A poll can have at most 5 choices")

        for index, option in enumerate(options):
            if len(option) < 1 or len(option) > 25:
                raise ModelRetry(
                    f"Choice {index + 1} is {len(option)} characters; maximum is 25: {option}"
                )

        await self._lazy_init()
        assert self.twitch is not None

        try:
            await self.twitch.send_chat_message(
                self.broadcaster_id,
                self.moderator_id,
                f"%poll {question};{duration};{';'.join([option.replace(';', ' ') for option in options])}",
            )
        except Exception:
            print(f"[TOOL] Could not start poll")
            return

        print(f"[TOOL] Started poll")

    def get_twitch_tools(self) -> list[Tool]:
        return [
            Tool(self.get_chatter_list, takes_ctx=False),
            Tool(self.timeout, takes_ctx=False),
            Tool(self.get_chatter_commands, takes_ctx=False),
            Tool(self.perform_chatter_command, takes_ctx=False),
            Tool(self.change_title, takes_ctx=False),
            Tool(self.pretend_to_be_vanor, takes_ctx=False),
            Tool(self.make_poll, takes_ctx=False),
        ]
