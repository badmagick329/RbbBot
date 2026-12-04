"""Run real commands through a real RbbBot with Discord itself faked at the wire.

Unit tests that call cog callbacks with stand-in contexts skip everything discord.py
does around a command: prefix resolution, alias lookup, checks and converters, the
hybrid-command wrapping that turns an exception into `CommandInvokeError`, the global
`on_command_error` listener and what finally goes over HTTP. A bug in that layer (a
reply lost because an error arrived wrapped) passes those tests. This harness keeps
that layer real and fakes only what lies past it:

- Gateway: guilds, members, roles, channels and messages are built from gateway-shaped
  payloads on the bot's own `ConnectionState`, so permission maths, member caches and
  converters run on genuine discord.py objects. Members with different permissions are
  just different payloads; no Discord accounts are involved.
- REST: `HTTPClient.request` and the interaction webhook adapter's `request` are the two
  choke points every REST call passes through. `FakeDiscordApi` replaces both, records
  each call (method, route template, concrete path, JSON body, audit reason) and answers
  with plausible payloads. `FakeDiscordApi.fail` makes a route answer with an error such
  as 403 Forbidden. An unexpected route is recorded in `unhandled` and raises, so a test
  never passes on a request nobody looked at.
- Echoes: Discord follows some REST calls with gateway events (a created role, a member
  gaining a role). The fake replays those synchronously so the cache stays consistent
  with what the bot did, as it would be a moment later in production.

Commands run through `RbbBot.process_commands` and slash commands and button presses
through `ConnectionState.parse_interaction_create`, the same entry points the gateway
uses. Listener tasks the dispatch schedules are awaited by `settle`. A message goes
straight to `process_commands`, so `on_message` listeners (tag responses) stay quiet.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable
from unittest.mock import AsyncMock, patch

import discord
from discord.http import Route
from discord.webhook.async_ import async_context

from rbb_bot import rbb
from rbb_bot.settings.config import get_config

COGS_DIR = Path(rbb.__file__).parent / "cogs"

# Tasks discord.py schedules for one dispatch: event listeners (`on_command_error`
# among them), app-command invocations and view button callbacks. Long-lived tasks such
# as view timeouts and background loops carry other names and are left alone.
SETTLE_TASK_PREFIXES = (
    "discord.py: ",
    "CommandTree-invoker",
    "discord-ui-view-dispatch-",
)

TIMESTAMP = "2026-01-01T00:00:00+00:00"

DEFAULT_EVERYONE = discord.Permissions(
    view_channel=True,
    send_messages=True,
    read_message_history=True,
    add_reactions=True,
    embed_links=True,
    attach_files=True,
    use_application_commands=True,
    change_nickname=True,
    create_instant_invite=True,
)


@dataclass
class ApiCall:
    method: str
    route: str  # template, e.g. "/channels/{channel_id}/messages"
    path: str  # concrete, e.g. "/channels/123/messages"
    json: Any
    reason: str | None
    response: Any = None


class FakeDiscordApi:
    """Discord's REST API as the bot reaches it; see the module docstring."""

    def __init__(self, harness: "DispatchHarness"):
        self.harness = harness
        self.calls: list[ApiCall] = []
        self.unhandled: list[ApiCall] = []
        self.messages: dict[int, dict] = {}
        self.guild_roles: dict[int, dict[int, dict]] = {}
        # Interaction token -> message ID its "@original" response refers to.
        self.originals: dict[str, int] = {}
        # Interaction token -> (channel ID, message ID the pressed component sits on).
        self.components: dict[str, tuple[int, int]] = {}
        self.interaction_channels: dict[str, int] = {}
        self._failures: dict[tuple[str, str], tuple[int, int, str]] = {}

    def fail(
        self,
        method: str,
        path: str,
        *,
        status: int = 403,
        code: int = 50013,
        message: str = "Missing Permissions",
    ) -> None:
        """Make every `method` request to the concrete `path` answer with an error."""
        self._failures[(method, path)] = (status, code, message)

    def requests(
        self, method: str | None = None, route: str | None = None
    ) -> list[ApiCall]:
        return [
            call
            for call in self.calls
            if (method is None or call.method == method)
            and (route is None or call.route == route)
        ]

    def sent_to(self, channel_id: int) -> list[dict]:
        """Bodies of the messages the bot posted to a channel, in order."""
        path = f"/channels/{channel_id}/messages"
        return [
            call.json
            for call in self.calls
            if call.method == "POST" and call.path == path
        ]

    def touching(self, channel_id: int) -> list[ApiCall]:
        """Every request whose path names the channel."""
        return [call for call in self.calls if f"/channels/{channel_id}" in call.path]

    # --- HTTPClient.request -----------------------------------------------------------

    async def request(self, route: Route, *, files=None, form=None, **kwargs) -> Any:
        body = kwargs.get("json")
        if form is not None:
            body = _payload_json(form)
        call = self._record(route, body, kwargs.get("reason"))
        return self._answer(call, self._bot_route(call, route))

    def _bot_route(self, call: ApiCall, route: Route):
        method, template, body = call.method, call.route, call.json or {}
        if template == "/channels/{channel_id}/messages" and method == "POST":
            return lambda: self.store_message(
                int(route.channel_id), body, author=self.harness.bot_user
            )
        if template == "/channels/{channel_id}/messages" and method == "GET":
            return lambda: []
        if template == "/channels/{channel_id}/messages/{message_id}":
            message_id = int(call.path.rsplit("/", 1)[1])
            if method == "PATCH":
                return lambda: self.edit_message(message_id, body)
            if method == "DELETE":
                return lambda: self.messages.pop(message_id, None) and None
            if method == "GET":
                return lambda: self.messages[message_id]
        if template.startswith(
            "/channels/{channel_id}/messages/{message_id}/reactions"
        ):
            return lambda: None
        if template in (
            "/channels/{channel_id}/typing",
            "/channels/{channel_id}/messages/bulk-delete",
        ):
            return lambda: None
        if template == "/guilds/{guild_id}/roles":
            guild_id = int(route.guild_id)
            if method == "GET":
                return lambda: list(self.guild_roles[guild_id].values())
            if method == "POST":
                return lambda: self._create_role(guild_id, body)
            if method == "PATCH":
                return lambda: self._move_roles(guild_id, body)
        if template == "/guilds/{guild_id}/roles/{role_id}" and method == "DELETE":
            role_id = int(call.path.rsplit("/", 1)[1])
            return lambda: self._delete_role(int(route.guild_id), role_id)
        if template == "/guilds/{guild_id}/members/{user_id}/roles/{role_id}":
            *_, user_id, _, role_id = call.path.split("/")
            change = self.harness.member_update
            guild_id = int(route.guild_id)
            if method == "PUT":
                return lambda: change(guild_id, int(user_id), add_roles=[int(role_id)])
            if method == "DELETE":
                return lambda: change(
                    guild_id, int(user_id), remove_roles=[int(role_id)]
                )
        return None

    # --- AsyncWebhookAdapter.request (interaction responses) --------------------------

    async def webhook_request(
        self,
        route: Route,
        session=None,
        *,
        payload=None,
        multipart=None,
        files=None,
        reason=None,
        params=None,
        **_,
    ) -> Any:
        body = payload if payload is not None else _payload_json(multipart or [])
        call = self._record(route, body, reason)
        return self._answer(call, self._webhook_route(call, route))

    def _webhook_route(self, call: ApiCall, route: Route):
        token = route.webhook_token
        method, template, body = call.method, call.route, call.json or {}
        if template == "/interactions/{webhook_id}/{webhook_token}/callback":
            return lambda: self._callback(int(route.webhook_id), token, body)
        original = "/webhooks/{webhook_id}/{webhook_token}/messages/@original"
        if template == original and method == "PATCH":
            return lambda: self.edit_message(self.originals[token], body)
        if template == original and method == "GET":
            return lambda: self.messages[self.originals[token]]
        if template == "/webhooks/{webhook_id}/{webhook_token}" and method == "POST":
            channel_id = self.interaction_channels[token]
            return lambda: self.store_message(
                channel_id, body, author=self.harness.bot_user
            )
        return None

    def _callback(self, interaction_id: int, token: str, body: dict) -> dict:
        kind = body["type"]
        data = body.get("data") or {}
        flags = data.get("flags", 0)
        interaction = {
            "id": str(interaction_id),
            "type": 2,
            "response_message_loading": kind == 5,
            "response_message_ephemeral": bool(flags & 64),
        }
        resource = {"type": kind}
        if kind in (4, 5):
            message = self.store_message(
                self.interaction_channels[token], data, author=self.harness.bot_user
            )
            self.originals[token] = int(message["id"])
            interaction["response_message_id"] = message["id"]
            if kind == 4:
                resource["message"] = message
        elif kind in (6, 7):
            # A component interaction's original response is the message it sits on.
            _, message_id = self.components[token]
            self.originals[token] = message_id
            if kind == 7:
                resource["message"] = self.edit_message(message_id, data)
        return {"interaction": interaction, "resource": resource}

    # --- shared -----------------------------------------------------------------------

    def _record(self, route: Route, body, reason) -> ApiCall:
        call = ApiCall(
            route.method, route.path, route.url[len(Route.BASE) :], body, reason
        )
        self.calls.append(call)
        return call

    def _answer(self, call: ApiCall, handler: Callable[[], Any] | None):
        failure = self._failures.get((call.method, call.path))
        if failure is not None:
            raise _http_error(*failure)
        if handler is None:
            self.unhandled.append(call)
            raise AssertionError(f"Unhandled Discord request {call.method} {call.path}")
        call.response = handler()
        return call.response

    def store_message(self, channel_id: int, body: dict, *, author: dict) -> dict:
        channel = self.harness.bot.get_channel(channel_id)
        message = {
            "id": str(self.harness.new_id()),
            "channel_id": str(channel_id),
            "author": author,
            "content": body.get("content") or "",
            "timestamp": TIMESTAMP,
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": body.get("embeds") or [],
            "components": body.get("components") or [],
            "pinned": False,
            "type": 0,
            "flags": body.get("flags", 0),
        }
        if getattr(channel, "guild", None) is not None:
            message["guild_id"] = str(channel.guild.id)
        self.messages[int(message["id"])] = message
        return message

    def edit_message(self, message_id: int, body: dict) -> dict:
        message = self.messages[message_id]
        for key in ("content", "embeds", "components", "flags"):
            if key in body:
                message[key] = body[key] if body[key] is not None else []
        message["edited_timestamp"] = TIMESTAMP
        return message

    def _create_role(self, guild_id: int, body: dict) -> dict:
        colour = (body.get("colors") or {}).get("primary_color", body.get("color", 0))
        role = role_payload(
            self.harness.new_id(),
            body.get("name", "new role"),
            permissions=int(body.get("permissions", 0)),
            colour=colour,
            position=1,
        )
        self.guild_roles[guild_id][int(role["id"])] = role
        self.harness.state.parse_guild_role_create(
            {"guild_id": str(guild_id), "role": role}
        )
        return role

    def _move_roles(self, guild_id: int, body: list) -> list:
        roles = self.guild_roles[guild_id]
        for entry in body:
            roles[int(entry["id"])]["position"] = entry["position"]
        return list(roles.values())

    def _delete_role(self, guild_id: int, role_id: int) -> None:
        self.guild_roles[guild_id].pop(role_id, None)
        self.harness.state.parse_guild_role_delete(
            {"guild_id": str(guild_id), "role_id": str(role_id)}
        )


def _payload_json(form: Iterable[dict]) -> dict | None:
    for part in form:
        if part.get("name") == "payload_json":
            return json.loads(part["value"])
    return None


def _http_error(status: int, code: int, message: str) -> discord.HTTPException:
    response = SimpleNamespace(status=status, reason=message)
    error = {"code": code, "message": message}
    if status == 403:
        return discord.Forbidden(response, error)
    if status == 404:
        return discord.NotFound(response, error)
    return discord.HTTPException(response, error)


def user_payload(user_id: int, name: str, *, bot: bool = False) -> dict:
    return {
        "id": str(user_id),
        "username": name,
        "discriminator": "0",
        "global_name": None,
        "avatar": None,
        "bot": bot,
    }


def role_payload(
    role_id: int,
    name: str,
    *,
    permissions: int = 0,
    colour: int = 0,
    position: int = 1,
    managed: bool = False,
) -> dict:
    return {
        "id": str(role_id),
        "name": name,
        "color": colour,
        "colors": {
            "primary_color": colour,
            "secondary_color": None,
            "tertiary_color": None,
        },
        "hoist": False,
        "icon": None,
        "unicode_emoji": None,
        "position": position,
        "permissions": str(permissions),
        "managed": managed,
        "mentionable": False,
        "flags": 0,
    }


class GuildBuilder:
    """Collect one guild's gateway payload; `build` puts it in the bot's cache.

    The bot is always a member. Pass the role IDs it should hold to `build`; its
    permissions, like every member's, come from those roles plus channel overwrites.
    """

    def __init__(self, harness: "DispatchHarness", name: str):
        self.harness = harness
        self.id = harness.new_id()
        self.name = name
        self.owner_id = harness.new_id()
        self.roles = [
            role_payload(
                self.id, "@everyone", permissions=DEFAULT_EVERYONE.value, position=0
            )
        ]
        self.channels: list[dict] = []
        self.members: list[dict] = []
        self.emojis: list[dict] = []

    def role(
        self,
        name: str,
        *,
        permissions: discord.Permissions = discord.Permissions.none(),
        colour: int = 0,
    ) -> int:
        role_id = self.harness.new_id()
        self.roles.append(
            role_payload(
                role_id,
                name,
                permissions=permissions.value,
                colour=colour,
                position=len(self.roles),
            )
        )
        return role_id

    def text_channel(
        self,
        name: str,
        *,
        deny: dict[int, discord.Permissions] | None = None,
    ) -> int:
        """`deny` maps a role or member ID to the permissions its overwrite removes."""
        role_ids = {int(role["id"]) for role in self.roles}
        channel_id = self.harness.new_id()
        self.channels.append(
            {
                "id": str(channel_id),
                "type": 0,
                "guild_id": str(self.id),
                "name": name,
                "position": len(self.channels),
                "permission_overwrites": [
                    {
                        "id": str(target),
                        "type": 0 if target in role_ids else 1,
                        "allow": "0",
                        "deny": str(permissions.value),
                    }
                    for target, permissions in (deny or {}).items()
                ],
                "nsfw": False,
                "parent_id": None,
                "topic": None,
                "rate_limit_per_user": 0,
                "last_message_id": None,
            }
        )
        return channel_id

    def member(self, name: str, *, roles: Iterable[int] = ()) -> int:
        user_id = self.harness.new_id()
        self.harness.users[user_id] = user_payload(user_id, name)
        self._add_member(user_id, roles)
        return user_id

    def emoji(self, name: str, *, animated: bool = False) -> int:
        emoji_id = self.harness.new_id()
        self.emojis.append(
            {
                "id": str(emoji_id),
                "name": name,
                "animated": animated,
                "roles": [],
                "require_colons": True,
                "managed": False,
                "available": True,
            }
        )
        return emoji_id

    def _add_member(self, user_id: int, roles: Iterable[int]) -> None:
        self.members.append(member_payload(self.harness.users[user_id], roles))

    def build(self, *, bot_roles: Iterable[int] = ()) -> discord.Guild:
        self._add_member(self.harness.bot_user_id, bot_roles)
        payload = {
            "id": str(self.id),
            "name": self.name,
            "icon": None,
            "owner_id": str(self.owner_id),
            "roles": self.roles,
            "channels": self.channels,
            "members": self.members,
            # Matching the cached members marks the guild chunked, so nothing asks the
            # gateway for a member list.
            "member_count": len(self.members),
            "emojis": self.emojis,
            "stickers": [],
            "features": [],
            "verification_level": 0,
            "default_message_notifications": 0,
            "explicit_content_filter": 0,
            "mfa_level": 0,
            "premium_tier": 0,
            "preferred_locale": "en-US",
            "large": False,
            "afk_timeout": 300,
            "system_channel_flags": 0,
            "nsfw_level": 0,
            "threads": [],
            "voice_states": [],
            "presences": [],
        }
        self.harness.api.guild_roles[self.id] = {
            int(role["id"]): role for role in self.roles
        }
        return self.harness.state._add_guild_from_data(payload)


def member_payload(user: dict, roles: Iterable[int]) -> dict:
    return {
        "user": user,
        "roles": [str(role_id) for role_id in roles],
        "joined_at": TIMESTAMP,
        "nick": None,
        "avatar": None,
        "premium_since": None,
        "pending": False,
        "deaf": False,
        "mute": False,
        "flags": 0,
        "communication_disabled_until": None,
    }


class _ErrorRecords(logging.Handler):
    def __init__(self):
        super().__init__(logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


class DispatchHarness:
    """A loaded RbbBot plus the fake Discord around it; built by `running_bot`."""

    def __init__(self, bot: rbb.RbbBot):
        self.bot = bot
        self.api = FakeDiscordApi(self)
        # IDs are snowflakes for the current time: discord.py reads creation times
        # from them, and an interaction "created" long ago counts as expired.
        self._ids = itertools.count(
            discord.utils.time_snowflake(discord.utils.utcnow())
        )
        self.users: dict[int, dict] = {}
        self.bot_user_id = self.new_id()
        self.application_id = self.bot_user_id
        self.bot_user = user_payload(self.bot_user_id, "RBB", bot=True)
        self.users[self.bot_user_id] = self.bot_user
        self.errors = _ErrorRecords()

    @property
    def state(self):
        return self.bot._connection

    def new_id(self) -> int:
        return next(self._ids)

    @property
    def logged_errors(self) -> list[str]:
        """ERROR records from the bot logger and discord.py: swallowed exceptions."""
        return [record.getMessage() for record in self.errors.records]

    def guild(self, name: str = "Test Server") -> GuildBuilder:
        return GuildBuilder(self, name)

    def dm_channel(self, user_id: int) -> discord.DMChannel:
        if user_id not in self.users:
            self.users[user_id] = user_payload(user_id, f"user{user_id}")
        return self.state.add_dm_channel(
            {
                "id": str(self.new_id()),
                "type": 1,
                "recipients": [self.users[user_id]],
                "last_message_id": None,
            }
        )

    def user(self, name: str) -> int:
        user_id = self.new_id()
        self.users[user_id] = user_payload(user_id, name)
        return user_id

    # --- prefix commands --------------------------------------------------------------

    def message(self, channel, author_id: int, content: str) -> discord.Message:
        payload = {
            "id": str(self.new_id()),
            "channel_id": str(channel.id),
            "author": self.users[author_id],
            "content": content,
            "timestamp": TIMESTAMP,
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
        }
        guild = getattr(channel, "guild", None)
        if guild is not None:
            member = guild.get_member(author_id)
            payload["guild_id"] = str(guild.id)
            payload["member"] = {
                "roles": [str(role_id) for role_id in member._roles],
                "joined_at": TIMESTAMP,
                "deaf": False,
                "mute": False,
                "flags": 0,
            }
        return discord.Message(state=self.state, channel=channel, data=payload)

    def start(self, channel, author_id: int, content: str) -> asyncio.Task:
        """Begin a command that will wait on the user (a confirmation button)."""
        message = self.message(channel, author_id, content)
        return asyncio.create_task(self.bot.process_commands(message))

    async def run(self, channel, author_id: int, content: str) -> list[str]:
        """Send a message as `author_id`; return the contents the bot posted back there.

        Replies include those from error listeners, which run after the command returns.
        """
        before = len(self.api.calls)
        await self.bot.process_commands(self.message(channel, author_id, content))
        await self.settle()
        path = f"/channels/{channel.id}/messages"
        return [
            call.json.get("content")
            for call in self.api.calls[before:]
            if call.method == "POST" and call.path == path
        ]

    async def wait_for_request(
        self, matches: Callable[[ApiCall], bool], since: int = 0, timeout: float = 5
    ) -> ApiCall:
        """Wait for the first call from index `since` on that `matches`."""

        async def poll():
            while True:
                for call in self.api.calls[since:]:
                    if matches(call):
                        return call
                await asyncio.sleep(0.01)

        return await asyncio.wait_for(poll(), timeout)

    # --- interactions -----------------------------------------------------------------

    def _interaction(self, kind: int, channel, member_id: int, data: dict, **extra):
        guild = channel.guild
        member = guild.get_member(member_id)
        interaction_id = self.new_id()
        token = f"token-{interaction_id}"
        self.api.interaction_channels[token] = channel.id
        payload = {
            "id": str(interaction_id),
            "application_id": str(self.application_id),
            "type": kind,
            "data": data,
            "guild_id": str(guild.id),
            "channel": {"id": str(channel.id), "type": 0, "guild_id": str(guild.id)},
            "channel_id": str(channel.id),
            "member": {
                **member_payload(self.users[member_id], member._roles),
                "permissions": str(channel.permissions_for(member).value),
            },
            "token": token,
            "version": 1,
            "app_permissions": str(channel.permissions_for(guild.me).value),
            "locale": "en-US",
            "guild_locale": "en-US",
            "attachment_size_limit": 10 * 1024 * 1024,
            "entitlements": [],
            "authorizing_integration_owners": {},
            "context": 0,
            **extra,
        }
        return token, payload

    async def slash(
        self, channel, member_id: int, name: str, options: list[dict] | None = None
    ) -> str:
        """Invoke a slash command; return the interaction token."""
        token, payload = self._interaction(
            2,
            channel,
            member_id,
            {
                "id": str(self.new_id()),
                "name": name,
                "type": 1,
                "options": options or [],
            },
        )
        self.state.parse_interaction_create(payload)
        await self.settle()
        return token

    async def press(self, channel, member_id: int, message_id: int, label: str) -> str:
        """Press the button labelled `label` on a message the bot sent."""
        message = self.api.messages[message_id]
        custom_id = next(
            button["custom_id"]
            for row in message["components"]
            for button in row["components"]
            if button.get("label") == label
        )
        token, payload = self._interaction(
            3,
            channel,
            member_id,
            {"custom_id": custom_id, "component_type": 2},
            message=message,
        )
        self.api.components[token] = (channel.id, message_id)
        self.state.parse_interaction_create(payload)
        await self.settle()
        return token

    # --- gateway events ---------------------------------------------------------------

    def member_update(
        self,
        guild_id: int,
        user_id: int,
        *,
        username: str | None = None,
        add_roles: Iterable[int] = (),
        remove_roles: Iterable[int] = (),
    ) -> None:
        """Deliver GUILD_MEMBER_UPDATE, as Discord does after a rename or role change."""
        if username is not None:
            self.users[user_id] = {**self.users[user_id], "username": username}
        member = self.bot.get_guild(guild_id).get_member(user_id)
        roles = [r for r in member._roles if r not in set(remove_roles)]
        roles += [r for r in add_roles if r not in roles]
        self.state.parse_guild_member_update(
            {"guild_id": str(guild_id), **member_payload(self.users[user_id], roles)}
        )

    async def settle(self, timeout: float = 5) -> None:
        """Wait for the listener, app-command and view tasks a dispatch scheduled."""
        current = asyncio.current_task()
        while True:
            pending = [
                task
                for task in asyncio.all_tasks()
                if task is not current
                and not task.done()
                and task.get_name().startswith(SETTLE_TASK_PREFIXES)
            ]
            if not pending:
                return
            _, still = await asyncio.wait(pending, timeout=timeout)
            if still:
                raise AssertionError(f"Dispatch tasks did not finish: {still}")


class FakeWebResponse:
    def __init__(self, status: int):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeWebClient:
    """Answers the bot's own aiohttp requests (e.g. the emote CDN check) with 200."""

    def __init__(self, status: int = 200):
        self.status = status
        self.urls: list[str] = []

    def get(self, url, **_):
        self.urls.append(url)
        return FakeWebResponse(self.status)

    async def close(self):
        pass


@asynccontextmanager
async def running_bot(monkeypatch):
    """Yield a `DispatchHarness` with every cog loaded; needs the test database.

    The release scraper is replaced because constructing it opens a Reddit client;
    everything else is the production bot class and cogs.
    """
    for name, value in {
        "RBB_OWNER_ID": "1",
        "RBB_LOGGER_CHANNEL_ID": "2",
        "RBB_CONFIRMATION_CHANNEL_ID": "3",
        "RBB_CONFIRMATION_GUILD_ID": "4",
    }.items():
        monkeypatch.setenv(name, value)
    logger = logging.getLogger("rbb-dispatch-test")
    logger.setLevel(logging.DEBUG)
    creds = SimpleNamespace(
        db_url="unused",
        search_key="unused",
        reddit_id="unused",
        reddit_secret="unused",
        reddit_agent="unused",
    )
    bot = rbb.RbbBot(get_config(), creds, logger, FakeWebClient())
    harness = DispatchHarness(bot)
    bot.http.request = harness.api.request
    monkeypatch.setattr(async_context.get(), "request", harness.api.webhook_request)
    logger.addHandler(harness.errors)
    logging.getLogger("discord").addHandler(harness.errors)

    # Loading an extension swaps a fresh cog module into sys.modules; restore the
    # originals so later tests patch the modules their imports point at.
    original_cog_modules = {
        name: module
        for name, module in sys.modules.items()
        if name.startswith("rbb_bot.cogs.")
    }
    scraper = SimpleNamespace(
        scrape=AsyncMock(), reddit=SimpleNamespace(close=AsyncMock()), updating=False
    )
    try:
        with patch(
            "rbb_bot.infrastructure.releases.scraper.Scraper", return_value=scraper
        ):
            async with bot:
                bot._connection.user = discord.ClientUser(
                    state=bot._connection, data=harness.bot_user
                )
                bot._connection.application_id = harness.application_id
                for path in sorted(COGS_DIR.glob("*.py")):
                    if not path.stem.startswith("_"):
                        await bot.load_extension(f"rbb_bot.cogs.{path.stem}")
                try:
                    yield harness
                finally:
                    await harness.settle()
                    # Stop waiting views so their timeout tasks do not outlive the loop.
                    views = {
                        item.view
                        for items in bot._connection._view_store._views.values()
                        for item in items.values()
                        if item.view is not None
                    }
                    for view in views:
                        view.stop()
    finally:
        logger.removeHandler(harness.errors)
        logging.getLogger("discord").removeHandler(harness.errors)
        for name in [n for n in sys.modules if n.startswith("rbb_bot.cogs.")]:
            del sys.modules[name]
        sys.modules.update(original_cog_modules)
