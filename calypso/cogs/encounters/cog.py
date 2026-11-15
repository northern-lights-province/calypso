"""
Random encounter tables for the NLP. These commands can only be run in the NLP server.
"""

import asyncio
import datetime
import random
import re
from bisect import bisect_left

import d20
import disnake
from disnake.ext import commands

from calypso import Calypso, constants, db, models
from calypso.errors import CalypsoError
from calypso.utils.functions import multiline_modal
from calypso.utils.typing import EmbedField
from . import ai, matcha, queries
from .ai import EncounterHelperController
from .client import EncounterClient, EncounterRepository, Tier
from .params import biome_param

UNDERDARK_BIOME = "NLPUnderdark"
# when an encounter is rolled, penalize its weight by REROLL_PENALTY for PENALTY_DECAY_DAYS, min MIN_PENALIZED_WEIGHT
REROLL_PENALTY = 1
PENALTY_DECAY_DAYS = 7
MIN_PENALIZED_WEIGHT = 1


class NoValidTier(CalypsoError):
    def __init__(self, msg):
        super().__init__(msg)
        self.msg = msg


class Encounters(commands.Cog):
    def __init__(self, bot: Calypso):
        self.bot = bot
        self.client = EncounterClient()
        self.bot.loop.create_task(self.client.refresh_encounters())

    # ==== listeners ====
    @commands.Cog.listener()
    async def on_message(self, message: disnake.Message):
        await ai.on_message(self.bot, message)

    @commands.Cog.listener()
    async def on_thread_update(self, _, after: disnake.Thread):
        await ai.on_thread_update(self.bot, after)

    # ==== commands ====
    @commands.slash_command(description="Rolls a random encounter.", guild_ids=[constants.GUILD_ID])
    async def enc(
        self,
        inter: disnake.ApplicationCommandInteraction,
        tier: str = commands.Param(desc="The encounter tier to roll."),
        biome: str = biome_param(None, desc="The biome to roll an encounter in (disables AI assist features)."),
        private: bool = commands.Param(True, desc="Whether to send the result as a private message or not."),
    ):
        await inter.response.defer(ephemeral=private)
        # get biome from channel link
        if biome is None:
            channel_id = inter.channel_id
            if isinstance(inter.channel, disnake.Thread):
                channel_id = inter.channel.parent_id
            async with db.async_session() as session:
                echannel = await queries.get_encounter_channel(session, channel_id)
                if echannel is None:
                    return await inter.send(
                        f"This channel does not have a linked encounter table. Please roll in the in-character channel,"
                        f" or supply the `biome` argument."
                    )
                biome = echannel.enc_table_name
        else:
            echannel = None

        # parse tiers
        try:
            tiers = [int(t.strip()) for t in tier.split(",")]
        except ValueError:
            return await inter.send(
                "Invalid tier - expected a number or a comma-separated list of numbers.", ephemeral=private
            )

        # create the tier obj
        tier_objs = []
        for tier in tiers:
            try:
                tier_obj = _get_biome_tier(biome, tier)
                tier_obj = await _apply_weight_adjustments(tier_obj)
                tier_objs.append(tier_obj)
            except NoValidTier as e:
                return await inter.send(e.msg, ephemeral=private)
        tier_obj = _merge_tiers(*tier_objs)

        # if we are in the underdark, also choose a random biome
        additional_embed_fields: list[EmbedField] = []
        if biome == UNDERDARK_BIOME:
            async with db.async_session() as session:
                all_echannels = await queries.get_all_encounter_channels(session)
            random_echannel = random.choice(all_echannels)
            # if we rolled underdark, output them to the city
            if random_echannel.enc_table_name == UNDERDARK_BIOME:
                additional_embed_fields.append(
                    EmbedField(
                        name="Underdark Transport",
                        value=(
                            "Following the winding tunnels, you find a passageway to the **City of Lights**. After"
                            " resolving the encounter, you may spend a travel token to:\n"
                            "- Stay in the Underdark\n"
                            "- Exit to the above listed channel\n"
                            "- Exit to the one of the pinned channels"
                        ),
                    )
                )
            # otherwise, build a new tier obj with the closest tier
            else:
                additional_tables = []
                for tier in tiers:
                    additional_table = _get_biome_tier(random_echannel.enc_table_name, tier, closest=True)
                    additional_table = await _apply_weight_adjustments(additional_table, biome=biome)
                    weight = 0.5 if additional_table.tier == tier else 0.1
                    additional_tables.append((additional_table, weight))
                weights = "; ".join(
                    f"T{additional_table.tier} @ {weight:.0%}" for additional_table, weight in additional_tables
                )
                additional_embed_fields.append(
                    EmbedField(
                        name="Underdark Transport",
                        value=(
                            f"Following the winding tunnels, you find a passageway to the **{random_echannel.name}**"
                            f" (<#{random_echannel.channel_id}>; added {random_echannel.enc_table_name} {weights})."
                            " After resolving the encounter, you may spend a travel token to:\n"
                            "- Stay in the Underdark\n"
                            "- Exit to the above listed channel\n"
                            "- Exit to the one of the pinned channels"
                        ),
                    )
                )
                # build new tier obj
                tier_obj = _merge_tiers_weighted(
                    (tier_obj, 1),
                    *((additional_table, weight) for additional_table, weight in additional_tables),
                    name=f"NLPUnderdark + {random_echannel.enc_table_name}",
                )

        # outbreaks
        if echannel:
            # only if in the channel, not a test roll
            outbreak_tables = []
            async with db.async_session() as session:
                outbreaks = await queries.get_current_outbreaks(session, echannel.channel_id)

            for outbreak in outbreaks:
                try:
                    additional_table = _get_biome_tier(outbreak.table_name, tier)
                except NoValidTier:
                    continue
                additional_table = await _apply_weight_adjustments(additional_table, biome=biome)
                outbreak_tables.append(additional_table)

            if outbreak_tables:
                tier_obj = _merge_tiers(tier_obj, *outbreak_tables, name=tier_obj.biome)

        # choose a random encounter
        # alg derived from random.randchoices
        min_nonzero_weight = min(w for w in tier_obj.encounter_weights if w > 0)
        normalized_weights = [round(w / min_nonzero_weight) for w in tier_obj.encounter_cum_weights]
        roll_result = d20.roll(f"1d{normalized_weights[-1]}")
        idx = bisect_left(normalized_weights, roll_result.total)
        encounter = tier_obj.encounters[idx]

        # render the encounter text
        encounter_text = encounter.text
        # monster links
        referenced_monsters = matcha.extract_monsters(encounter.text)
        for mon, match in sorted(referenced_monsters, key=lambda p: p[1].start(), reverse=True):
            encounter_text = (
                encounter_text[: match.start()] + f"[{match[0]}]({mon.url})" + encounter_text[match.end() :]
            )
        # rolls
        encounter_text = re.sub(r"\{(.+?)}", lambda m: d20.roll(m[1]).result, encounter_text)

        # save the encounter to db
        tiers_str = ", ".join(map(str, tiers))
        async with db.async_session() as session:
            # for logging
            rolled_encounter = models.RolledEncounter(
                channel_id=inter.channel_id,
                author_id=inter.author.id,
                table_name=biome,
                tier=tiers_str,
                rendered_text=encounter_text,
                monster_ids=",".join(map(str, (m.id for m, _ in referenced_monsters))),
                biome_name=echannel.name if echannel else None,
                biome_text=echannel.desc if echannel else None,
            )
            session.add(rolled_encounter)

            # and add an adjustment for the rolled encounter if not a manual roll
            if echannel:
                # apply to all rolled tiers since we don't know exactly which one it came from
                # if the same enc is on 2 different tier lists it gets penalized twice; otherwise it will only affect
                # the real one
                for t in tiers:
                    adjustment = models.EncounterAdjustment(
                        until=datetime.datetime.utcnow() + datetime.timedelta(days=PENALTY_DECAY_DAYS),
                        table_name=biome,
                        tier=t,
                        text=encounter.text,
                        penalty=REROLL_PENALTY,
                    )
                    session.add(adjustment)

            await session.commit()

        # send the message, with options for AI assist
        embed = disnake.Embed(
            title="Rolling for random encounter...",
            description=f"**{tier_obj.biome} - Tier {tiers_str}**\nRoll: {roll_result}\n\n{encounter_text}",
            colour=disnake.Colour.random(),
        )

        # add additional fields if necessary
        for field in additional_embed_fields:
            embed.add_field(**field, inline=False)

        # set up AI helper if in ic channel and matched monsters
        ai_helper = None
        if echannel:
            ai_helper = EncounterHelperController(
                inter.author,
                inter.channel,
                encounter=rolled_encounter,
                monsters=[m for m, _ in referenced_monsters],
                embed=embed,
            )

        # and send message
        if ai_helper:
            # message control is deferred to the ai controller here
            await inter.send(embed=embed, ephemeral=private, view=ai_helper)
        else:
            await inter.send(embed=embed, ephemeral=private)

        # if the encounter was private, send a copy to the staff log
        if private:
            log_channel = self.bot.get_channel(constants.STAFF_LOG_CHANNEL_ID)
            await log_channel.send(
                f"{inter.author.mention} rolled a hidden encounter in {inter.channel.mention}:",
                embed=embed,
                allowed_mentions=disnake.AllowedMentions.none(),
            )

    # ==== admin ====
    @commands.slash_command(description="Reload the encounter repository", guild_ids=[constants.GUILD_ID])
    @commands.default_member_permissions(manage_guild=True)
    async def reload_encounters(self, inter: disnake.ApplicationCommandInteraction):
        await inter.response.defer()
        await self.client.refresh_encounters()
        n_encounters = sum(len(t.encounters) for t in EncounterRepository.tiers)
        n_tiers = len(EncounterRepository.tiers)
        await inter.send(f"Refreshed encounters - loaded {n_encounters} encounters across {n_tiers} biome-tiers")

    @commands.slash_command(name="encadmin", description="Create/remove channel links", guild_ids=[constants.GUILD_ID])
    @commands.default_member_permissions(manage_guild=True)
    async def encadmin(self, inter: disnake.ApplicationCommandInteraction):
        pass

    # ---- channel ----
    @encadmin.sub_command_group(name="channel")
    async def encadmin_channel(self, inter: disnake.ApplicationCommandInteraction):
        pass

    @encadmin_channel.sub_command(name="setup", description="Set up an encounter channel.")
    async def encadmin_channel_setup(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(desc="The text channel for the biome"),
        name: str = commands.Param(desc="The name of the biome"),
        recommended_level: str = commands.Param(desc="The recommended level for the biome"),
        onward_travel: str = commands.Param(desc="The channels this biome links to"),
        image_url: str = commands.Param(None, desc="The image URL for the biome"),
        enc_table: str = biome_param(desc="The encounter table for this biome"),
    ):
        async with db.async_session() as session:
            existing = await queries.get_encounter_channel(session, channel.id)
            if existing:
                return await inter.send("This channel has already been set up. Use `/encadmin channel edit` instead.")
            # get the channel desc
            try:
                inter, desc = await multiline_modal(
                    inter, title=f"{name}: Channel Description", label="Description", max_length=1500, timeout=600
                )
            except asyncio.TimeoutError:
                return

            # set up obj
            new_channel = models.EncounterChannel(
                channel_id=channel.id,
                name=name,
                desc=desc,
                recommended_level=recommended_level,
                onward_travel=onward_travel,
                image_url=image_url,
                enc_table_name=enc_table,
                pinned_message_id=0,
            )

            # send the pinned message
            message = await _send_encchannel_message(channel, new_channel)

            # record to db
            new_channel.pinned_message_id = message.id
            session.add(new_channel)
            await session.commit()
        await inter.send(f"OK, created {name} in {channel.mention}.")

    @encadmin_channel.sub_command(name="list", description="List the managed encounter channels.")
    async def encadmin_channel_list(self, inter: disnake.ApplicationCommandInteraction):
        async with db.async_session() as session:
            echannels = await queries.get_all_encounter_channels(session)
        if not echannels:
            await inter.send("This server has no managed encounter channels. Make some with `/encadmin channel setup`.")
            return
        await inter.send("\n".join(f"<#{echannel.channel_id}> - {echannel.name}" for echannel in echannels))

    @encadmin_channel.sub_command(
        name="edit", description="Edit an encounter channel. To edit description use /encadmin channel edit-desc."
    )
    async def encadmin_channel_edit(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(desc="The text channel for the biome"),
        name: str = commands.Param(None, desc="The name of the biome"),
        recommended_level: str = commands.Param(None, desc="The recommended level for the biome"),
        onward_travel: str = commands.Param(None, desc="The channels this biome links to"),
        image_url: str = commands.Param(None, desc="The image URL for the biome"),
        enc_table: str = biome_param(None, desc="The encounter table for this biome"),
    ):
        async with db.async_session() as session:
            existing = await queries.get_encounter_channel(session, channel.id)
            if not existing:
                return await inter.send("This channel has not been set up. Use `/encadmin channel setup` instead.")

            if name is not None:
                existing.name = name
            if recommended_level is not None:
                existing.recommended_level = recommended_level
            if onward_travel is not None:
                existing.onward_travel = onward_travel
            if image_url is not None:
                existing.image_url = image_url
            if enc_table is not None:
                existing.enc_table_name = enc_table

            await _edit_encchannel_message(channel, existing)
            await session.commit()
        await inter.send(f"OK, edited {existing.name} in {channel.mention}.")

    @encadmin_channel.sub_command(
        name="edit-desc",
        description="Edit an encounter channel description. To edit other details use /encadmin channel edit.",
    )
    async def encadmin_channel_edit_desc(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(desc="The text channel for the biome"),
    ):
        async with db.async_session() as session:
            existing = await queries.get_encounter_channel(session, channel.id)
            if not existing:
                return await inter.send("This channel has not been set up. Use `/encadmin channel setup` instead.")

            # get the channel desc
            try:
                inter, desc = await multiline_modal(
                    inter,
                    title=f"{existing.name}: Channel Description",
                    label="Description",
                    max_length=1500,
                    timeout=600,
                )
            except asyncio.TimeoutError:
                return

            existing.desc = desc
            await _edit_encchannel_message(channel, existing)
            await session.commit()
        await inter.send(f"OK, edited {existing.name} in {channel.mention}.")

    @encadmin_channel.sub_command(name="delete", description="Stop tracking a managed encounter channel")
    async def encadmin_channel_delete(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.TextChannel = commands.Param(desc="A text channel to delete the encounter info of"),
    ):
        async with db.async_session() as session:
            enc = await queries.get_encounter_channel(session, channel.id)
            if enc is None:
                return await inter.send("This channel is not set up.")
            # unpin the pinned message
            msg = channel.get_partial_message(enc.pinned_message_id)
            try:
                await msg.unpin()
            except disnake.HTTPException:
                pass
            # and delete from db
            await queries.delete_encounter_channel(session, channel.id)
            await session.commit()
        await inter.send(f"Deleted the managed encounter channel in {channel.mention}.")

    @encadmin_channel.sub_command(
        name="add-outbreak", description="Add an outbreak (temporary additional table) to a channel."
    )
    async def encadmin_channel_add_outbreak(
        self,
        inter: disnake.ApplicationCommandInteraction,
        channel: disnake.abc.GuildChannel = commands.Param(desc="The channel (or category) for the outbreak"),
        enc_table: str = biome_param(desc="The encounter table for this biome"),
        days: int = commands.Param(desc="How many days the outbreak should last"),
    ):
        if isinstance(channel, disnake.TextChannel):
            channel_ids = [channel.id]
        elif isinstance(channel, disnake.CategoryChannel):
            channel_ids = [t.id for t in channel.channels if isinstance(t, disnake.TextChannel)]
        else:
            return await inter.send("Invalid channel.")

        ignored_channels = []
        missing_tiers = set()
        async with db.async_session() as session:
            for channel_id in channel_ids:
                existing = await queries.get_encounter_channel(session, channel_id)
                if not existing:
                    ignored_channels.append(channel_id)
                    continue

                outbreak = models.EncounterOutbreak(
                    channel_id=channel_id,
                    until=datetime.datetime.utcnow() + datetime.timedelta(days=days),
                    table_name=enc_table,
                )
                session.add(outbreak)

                # anti foot-gun: check that we have tiers for each existing tier in this biome
                biome_tiers = [t for t in EncounterRepository.tiers if t.biome == existing.enc_table_name]
                for t in biome_tiers:
                    try:
                        _get_biome_tier(enc_table, t.tier)
                    except NoValidTier:
                        missing_tiers.add(t.tier)

            await session.commit()

        msg = f"OK, added an outbreak of {enc_table} to {channel.mention} for {days} days."
        if ignored_channels:
            ignored_channels_str = ", ".join(f"<#{c}>" for c in ignored_channels)
            msg += f"\nSome channels do not have encounters configured and were ignored: {ignored_channels_str}"
        if missing_tiers:
            msg += (
                "\n**WARNING**: Some channels have tiers that do not have corresponding outbreak tables. Missing"
                f" outbreak table tiers: {sorted(list(missing_tiers))}. Use `/reload_encounters` after creating these"
                " tables and they will be used correctly."
            )
        await inter.send(msg)

    @encadmin_channel.sub_command(name="list-outbreaks", description="List all current outbreaks in any channel.")
    async def encadmin_channel_list_outbreaks(
        self, inter: disnake.ApplicationCommandInteraction, show_expired: bool = False
    ):
        async with db.async_session() as session:
            outbreaks = await queries.get_all_outbreaks(session)
        if not show_expired:
            now = datetime.datetime.utcnow()
            outbreaks = [o for o in outbreaks if o.until >= now]

        if not outbreaks:
            if show_expired:
                return await inter.send("There are no outbreaks.")
            return await inter.send("There are no current outbreaks.")
        await inter.send(
            "\n".join(
                f"`{outbreak.id}` - <#{outbreak.channel_id}> - {outbreak.table_name} (until"
                f" <t:{int(outbreak.until.timestamp())}:f>)"
                for outbreak in outbreaks
            )
        )

    @encadmin_channel.sub_command(name="delete-outbreak", description="Stop tracking a managed encounter channel")
    async def encadmin_channel_delete_outbreak(
        self,
        inter: disnake.ApplicationCommandInteraction,
        outbreak_id: int = commands.Param(
            desc="The ID of the outbreak to delete (see /encadmin channel list-outbreaks)"
        ),
    ):
        async with db.async_session() as session:
            outbreak = await queries.get_outbreak(session, outbreak_id)
            if not outbreak:
                return await inter.send("No outbreak with that ID exists.")
            await queries.delete_outbreak(session, outbreak_id)
            await session.commit()
        await inter.send(
            f"Deleted the outbreak `{outbreak.id}` - <#{outbreak.channel_id}> - {outbreak.table_name} (until"
            f" <t:{int(outbreak.until.timestamp())}:f>)"
        )


async def _send_encchannel_message(channel: disnake.TextChannel, encounter_channel: models.EncounterChannel):
    embed = None
    if encounter_channel.image_url:
        embed = disnake.Embed()
        embed.set_image(encounter_channel.image_url)
    quoted_desc = "\n".join(f"> {line}" for line in encounter_channel.desc.strip().splitlines())
    message = await channel.send(
        f"**__{encounter_channel.name}__**\n"
        f"{quoted_desc}\n\n"
        f"**Recommended Level**: {encounter_channel.recommended_level}\n"
        f"**Table**: {encounter_channel.enc_table_name} (`/enc <tier>`)\n"
        f"**Onward Travel**: {encounter_channel.onward_travel}",
        embed=embed,
    )
    await message.pin()
    return message


async def _edit_encchannel_message(
    channel: disnake.TextChannel, encounter_channel: models.EncounterChannel, recreate_if_missing=True
):
    msg = channel.get_partial_message(encounter_channel.pinned_message_id)
    embed = None
    if encounter_channel.image_url:
        embed = disnake.Embed()
        embed.set_image(encounter_channel.image_url)
    quoted_desc = "\n".join(f"> {line}" for line in encounter_channel.desc.strip().splitlines())
    try:
        await msg.edit(
            f"**__{encounter_channel.name}__**\n"
            f"{quoted_desc}\n\n"
            f"**Recommended Level**: {encounter_channel.recommended_level}\n"
            f"**Table**: {encounter_channel.enc_table_name} (`/enc <tier>`)\n"
            f"**Onward Travel**: {encounter_channel.onward_travel}",
            embed=embed,
        )
    except disnake.NotFound:
        if recreate_if_missing:
            new_message = await _send_encchannel_message(channel, encounter_channel)
            encounter_channel.pinned_message_id = new_message.id


def _get_biome_tier(biome_name: str, tier: int, closest=False) -> Tier:
    """Get the encounter table for the given tier and biome.
    If the biome does not have the given tier and *closest* is True, choose the closest tier.
    """
    # get the biome
    biome_tiers = [t for t in EncounterRepository.tiers if t.biome == biome_name]
    if not biome_tiers:
        raise NoValidTier(f"I couldn't find a biome named {biome_name!r}.")
    # get the tier
    tier_obj = next((t for t in biome_tiers if t.tier == tier), None)
    if tier_obj is None:
        if closest:
            # or the closest if possible
            tiers = sorted(biome_tiers, key=lambda t: abs(t.tier - tier))
            tier_obj = tiers[0]
        else:
            available_tiers = ", ".join(str(t.tier) for t in biome_tiers)
            raise NoValidTier(
                f"I couldn't find an encounter table for {biome_name}, tier {tier} (available tiers:"
                f" {available_tiers})."
            )
    return tier_obj


def _merge_tiers_weighted(*pairs: tuple[Tier, float], name=None, tier=None):
    if len(pairs) == 1:
        return pairs[0][0]

    encounters = []
    names = []
    tiers = []
    for table, weight in pairs:
        if table.biome not in names:
            names.append(table.biome)
        if table.tier not in tiers:
            tiers.append(table.tier)

        for enc in table.encounters:
            encounters.append(enc.model_copy(update={"weight": enc.weight * weight}))

    if name is None:
        name = " + ".join(names)
    if tier is None:
        tier = max(tiers)
    return Tier(biome=name, tier=tier, encounters=encounters)


def _merge_tiers(*tiers: Tier, **kwargs):
    return _merge_tiers_weighted(*((tier, 1) for tier in tiers), **kwargs)


async def _apply_weight_adjustments(tier: Tier, *, biome=None) -> Tier:
    """
    Return a new reweighted table with adjustments applied.

    If *biome* is supplied, read adjustments for that biome instead of the one linked to the Tier object.
    """
    async with db.async_session() as session:
        adjustments = await queries.get_current_encounter_adjustments(session, biome or tier.biome, tier.tier)
    if not adjustments:
        return tier

    copied_tier = tier.model_copy()
    copied_tier.encounters = tier.encounters.copy()
    for idx, enc in enumerate(copied_tier.encounters):
        for adjustment in adjustments:
            if adjustment.text == enc.text:
                if enc.weight <= MIN_PENALIZED_WEIGHT:
                    continue
                enc = enc.model_copy(update={"weight": max(MIN_PENALIZED_WEIGHT, enc.weight - adjustment.penalty)})
                copied_tier.encounters[idx] = enc
    return copied_tier
