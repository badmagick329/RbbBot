from dataclasses import dataclass

from rbb_bot.application.custom_roles.contracts import (
    CustomRoleGuild,
    CustomRoleGuilds,
    CustomRoleRefused,
    CustomRoleRepository,
    GuildRole,
    Refusal,
    RoleDeletionFailed,
)
from rbb_bot.domain.custom_roles import ROLE_NAME_LIMIT, RoleOwnership

DELETE_REASON = "Removing recorded bot-created custom role"
UNRECORDED_REASON = "Could not record custom role ownership"
PRIVACY_REASON = "Owner deleted their data"


@dataclass(frozen=True)
class RoleCleanup:
    deleted: int
    failures: tuple[RoleDeletionFailed, ...]


@dataclass(frozen=True)
class RoleLeftBehind:
    """A role privacy deletion meant to delete but Discord refused; its record is gone."""

    guild_id: int
    failure: RoleDeletionFailed


async def live_owned_roles(
    repository: CustomRoleRepository,
    guild: CustomRoleGuild,
    owner_id: int | None = None,
) -> tuple[tuple[RoleOwnership, GuildRole], ...]:
    """Pair ownership records with their Discord roles.

    Records outlive roles deleted directly in Discord; forgetting those here keeps role
    limits and cleanup counting only roles that still exist.
    """
    records = await repository.list(guild.id, owner_id)
    roles = await guild.roles(tuple(record.role_id for record in records))
    live = []
    for record in records:
        role = roles.get(record.role_id)
        if role is None:
            await repository.forget(guild.id, record.role_id)
        else:
            live.append((record, role))
    return tuple(live)


def _deletable(record: RoleOwnership, role: GuildRole) -> bool:
    return record.permits_deletion(
        role.holder_ids, managed=role.managed, default=role.default
    )


async def _delete(repository, guild, role_id):
    await guild.delete_role(role_id, DELETE_REASON)
    await repository.forget(guild.id, role_id)


class CreateCustomRole:
    def __init__(self, repository: CustomRoleRepository, guild: CustomRoleGuild):
        self.repository = repository
        self.guild = guild

    async def execute(self, owner_id: int, name: str, color: int | None) -> int:
        """Create, record and assign a member's role, returning its ID.

        The record is written before the role is assigned and the role is deleted if
        recording fails, so the bot never hands out a role it could not later remove.
        """
        settings = await self.repository.settings(self.guild.id)
        if not settings.enabled:
            raise CustomRoleRefused(Refusal.DISABLED)
        # Only recorded roles count: privacy deletion removes a member's roles along
        # with their records, so erasing data cannot be used to get past the limit.
        owned = await live_owned_roles(self.repository, self.guild, owner_id)
        if len(owned) >= settings.max_roles:
            raise CustomRoleRefused(Refusal.LIMIT_REACHED, settings.max_roles)
        name = name.strip()
        if len(name) > ROLE_NAME_LIMIT:
            raise CustomRoleRefused(Refusal.NAME_TOO_LONG)
        if name in self.guild.role_names():
            raise CustomRoleRefused(Refusal.NAME_IN_USE)
        if color is None:
            raise CustomRoleRefused(Refusal.INVALID_COLOR)

        role_id = await self.guild.create_role(name, color)
        try:
            await self.repository.record(self.guild.id, owner_id, role_id)
        except Exception:
            await self.guild.delete_role(role_id, UNRECORDED_REASON)
            raise
        await self.guild.assign(owner_id, role_id)
        return role_id


class RemoveCustomRole:
    def __init__(self, repository: CustomRoleRepository, guild: CustomRoleGuild):
        self.repository = repository
        self.guild = guild

    async def execute(self, owner_id: int, role_id: int) -> None:
        settings = await self.repository.settings(self.guild.id)
        if not settings.enabled:
            raise CustomRoleRefused(Refusal.DISABLED)
        owned = await live_owned_roles(self.repository, self.guild, owner_id)
        match = next(
            ((record, role) for record, role in owned if role.id == role_id), None
        )
        if match is None:
            raise CustomRoleRefused(Refusal.NOT_OWNED)
        if not _deletable(*match):
            raise CustomRoleRefused(Refusal.SHARED)
        await _delete(self.repository, self.guild, role_id)


class DeleteCustomRoles:
    """Bulk cleanup that deletes only recorded roles nobody but their owner holds.

    One role Discord refuses to delete must not stop the rest; its record is kept so a
    later prune can retry.
    """

    def __init__(self, repository: CustomRoleRepository, guild: CustomRoleGuild):
        self.repository = repository
        self.guild = guild

    async def execute(
        self, owner_id: int | None = None, unused_only: bool = False
    ) -> RoleCleanup:
        deleted = 0
        failures = []
        for record, role in await live_owned_roles(
            self.repository, self.guild, owner_id
        ):
            if not _deletable(record, role):
                continue
            if unused_only and role.holder_ids:
                continue
            try:
                await _delete(self.repository, self.guild, role.id)
                deleted += 1
            except RoleDeletionFailed as failure:
                failures.append(failure)
        return RoleCleanup(deleted, tuple(failures))

    async def departed(self, member_id: int) -> RoleCleanup | None:
        """Remove a departing member's roles, only where the guild has the feature enabled."""
        settings = await self.repository.settings(self.guild.id)
        if not settings.enabled:
            return None
        return await self.execute(owner_id=member_id)


class EraseOwnerCustomRoles:
    """Privacy deletion's part for custom roles: the owner's records go in every guild.

    Roles nobody else holds are deleted in Discord too, so erasing data leaves no
    unrecorded roles that a role limit could not see. Shared roles stay; only their
    record goes. A role Discord refuses to delete still loses its record and is reported
    as left behind: a guild's role permissions are outside the requester's control and
    must not block their privacy request. Guilds the bot has left are skipped; their
    records go with the owner's user data and with the guild's own cleanup.
    """

    def __init__(self, repository: CustomRoleRepository, guilds: CustomRoleGuilds):
        self.repository = repository
        self.guilds = guilds

    async def execute(self, owner_id: int) -> tuple[RoleLeftBehind, ...]:
        left_behind = []
        for guild_id in await self.repository.owner_guild_ids(owner_id):
            guild = self.guilds.get(guild_id)
            if guild is None:
                continue
            for record, role in await live_owned_roles(
                self.repository, guild, owner_id
            ):
                if _deletable(record, role):
                    try:
                        await guild.delete_role(role.id, PRIVACY_REASON)
                    except RoleDeletionFailed as failure:
                        left_behind.append(RoleLeftBehind(guild_id, failure))
                await self.repository.forget(guild_id, role.id)
        return tuple(left_behind)
