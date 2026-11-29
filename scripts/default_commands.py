import asyncio
import logging
import os
import time
from typing import Optional
from urllib.parse import urlparse

from dotenv import load_dotenv
from interactions import (
    ActionRow,
    Button,
    ButtonStyle,
    Embed,
    Extension,
    IntervalTrigger,
    OptionType,
    SlashContext,
    StringSelectMenu,
    StringSelectOption,
    Task,
    listen,
    slash_command,
    slash_option,
)
from interactions.api.events import Component

from download_tracker import (
    DownloadEvent,
    DownloadTracker,
    SearchSession,
    SearchSessionStore,
    TrackedDownload,
    format_bytes,
    format_duration,
    format_speed,
    format_status_label,
    render_progress_bar,
)
import rpa as r
from transmission import TorrentSnapshot, TransmissionClient

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = os.getenv("AUDIOBOOKBAY_BASE_URL", "https://audiobookbay.lu").rstrip("/")
POLL_INTERVAL_SECONDS = max(10, int(os.getenv("DOWNLOAD_POLL_INTERVAL_SECONDS", "30")))
STALLED_ALERT_MINUTES = max(1, int(os.getenv("STALLED_ALERT_MINUTES", "10")))
MAX_SELECT_OPTIONS = 25


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


def _accepted_domains() -> set[str]:
    domains = {"audiobookbay.lu"}
    parsed = urlparse(DEFAULT_BASE_URL)
    if parsed.netloc:
        domains.add(parsed.netloc.lower().replace("www.", ""))
    extra = os.getenv("ACCEPTED_BOOK_DOMAINS", "")
    for item in extra.split(","):
        cleaned = item.strip().lower().replace("www.", "")
        if cleaned:
            domains.add(cleaned)
    return domains


class BookSearch(Extension):
    def __init__(self, bot):
        self.bot = bot
        self.tracker = DownloadTracker(
            stalled_threshold_seconds=STALLED_ALERT_MINUTES * 60,
            progress_step_percent=1.0,
            missing_checks_before_removed=2,
        )
        self.search_sessions = SearchSessionStore(ttl_seconds=900)

    # Helpers --------------

    def _create_rpa(self) -> r.WebsiteNavigationRPA:
        return r.WebsiteNavigationRPA(
            username=os.getenv("USERNAME"),
            password=os.getenv("PASSWORD"),
            base_url=DEFAULT_BASE_URL,
            download_dir=os.getenv("DOWNLOAD_DIR"),
        )

    async def book_search_rpa(self, query: str) -> list[tuple[str, str]]:
        def _run_search():
            client = self._create_rpa()
            return client.get_search_result_titles(query)

        return await asyncio.to_thread(_run_search)

    def _ensure_monitor_running(self) -> None:
        if not getattr(self.tor_status_check, "running", False):
            try:
                self.tor_status_check.start()
                logger.info(
                    f"Started download monitor task (poll interval: {POLL_INTERVAL_SECONDS}s)."
                )
            except Exception as exc:
                logger.warning(f"Could not start download monitor task: {exc}")

    def _build_download_embed(
        self,
        dl: TrackedDownload,
        snapshot: Optional[TorrentSnapshot] = None,
        state: str = "downloading",
        detail: str = "",
    ) -> Embed:
        color_map = {
            "starting": 0x3498DB,
            "downloading": 0x3498DB,
            "completed": 0x2ECC71,
            "stalled": 0xF39C12,
            "error": 0xE74C3C,
            "removed": 0x95A5A6,
        }
        title_prefix_map = {
            "starting": "Starting Download",
            "downloading": "Downloading",
            "completed": "Download Complete",
            "stalled": "Download Stalled",
            "error": "Download Error",
            "removed": "Download Removed",
        }

        embed = Embed(
            title=f"{title_prefix_map.get(state, 'Download Update')}: {_truncate(dl.title, 200)}",
            color=color_map.get(state, 0x3498DB),
        )

        if dl.author:
            embed.add_field(name="Author", value=dl.author, inline=True)
        embed.add_field(name="Requested By", value=f"<@{dl.requester_id}>", inline=True)

        if snapshot is not None:
            progress = 100.0 if state == "completed" else snapshot.progress
            embed.add_field(
                name="Progress",
                value=render_progress_bar(progress),
                inline=False,
            )
            embed.add_field(
                name="Status",
                value=format_status_label(snapshot.status),
                inline=True,
            )

            if state == "completed":
                elapsed = int(max(0, time.time() - dl.started_at))
                embed.add_field(name="Total Size", value=format_bytes(snapshot.total_size), inline=True)
                embed.add_field(name="Elapsed Time", value=format_duration(elapsed), inline=True)
            else:
                if snapshot.total_size > 0:
                    downloaded = max(0, snapshot.total_size - snapshot.left_until_done)
                    size_text = f"{format_bytes(downloaded)} / {format_bytes(snapshot.total_size)}"
                else:
                    size_text = "Fetching metadata..."
                embed.add_field(name="Size", value=size_text, inline=True)
                embed.add_field(name="Speed", value=format_speed(snapshot.rate_download), inline=True)
                embed.add_field(name="ETA", value=format_duration(snapshot.eta_seconds), inline=True)
                embed.add_field(
                    name="Peers",
                    value=f"{snapshot.peers_sending} sending / {snapshot.peers_connected} connected",
                    inline=True,
                )
        else:
            if state == "starting":
                embed.add_field(name="Progress", value=render_progress_bar(0.0), inline=False)
                embed.add_field(name="Status", value="Queued in Transmission", inline=True)

        if detail:
            embed.add_field(name="Details", value=_truncate(detail, 1000), inline=False)

        embed.set_footer(text=f"Torrent ID: {dl.torrent_id}")
        return embed

    def _is_owner(self, user_id: int) -> bool:
        owner = getattr(self.bot, "owner", None)
        return owner is not None and int(owner.id) == int(user_id)

    async def _edit_message_embed(self, channel_id: Optional[int], message_id: Optional[int], embed: Embed) -> None:
        if not channel_id or not message_id:
            return
        try:
            channel = await self.bot.fetch_channel(channel_id)
            if channel is None:
                return
            message = await channel.fetch_message(message_id)
            if message is not None:
                await message.edit(embed=embed)
        except Exception as exc:
            logger.debug(f"Could not edit status message {message_id} in channel {channel_id}: {exc}")

    async def _update_status_message(self, dl: TrackedDownload, embed: Embed) -> None:
        await self._edit_message_embed(dl.channel_id, dl.status_message_id, embed)
        if dl.owner_dm_channel_id and dl.owner_status_message_id:
            await self._edit_message_embed(dl.owner_dm_channel_id, dl.owner_status_message_id, embed)

    async def _send_owner_progress_card(self, dl: TrackedDownload, embed: Embed) -> None:
        if self._is_owner(dl.requester_id):
            return
        try:
            owner = getattr(self.bot, "owner", None)
            if owner is None:
                return
            owner_msg = await owner.send(embed=embed)
            if owner_msg is not None:
                dl.owner_status_message_id = int(owner_msg.id)
                dm_channel = getattr(owner_msg, "channel", None)
                if dm_channel is not None:
                    dl.owner_dm_channel_id = int(dm_channel.id)
                elif getattr(owner_msg, "_channel_id", None):
                    dl.owner_dm_channel_id = int(owner_msg._channel_id)
        except Exception as exc:
            logger.warning(f"Could not send progress card DM to bot owner: {exc}")

    async def _send_channel_alert(
        self, dl: TrackedDownload, content: str, embed: Optional[Embed] = None
    ) -> None:
        if not dl.channel_id:
            return
        try:
            channel = await self.bot.fetch_channel(dl.channel_id)
            if channel is not None:
                await channel.send(content=content, embed=embed)
        except Exception as exc:
            logger.warning(f"Could not send channel notification for {dl.title}: {exc}")

    async def _notify_owner(self, message: str) -> None:
        try:
            owner = getattr(self.bot, "owner", None)
            if owner is not None:
                await owner.send(message)
        except Exception as exc:
            logger.warning(f"Could not DM bot owner: {exc}")

    async def _handle_download_event(self, event: DownloadEvent) -> None:
        dl = event.download
        snap = event.snapshot

        if event.kind == "progress":
            embed = self._build_download_embed(dl, snap, state="downloading")
            await self._update_status_message(dl, embed)

        elif event.kind == "completed":
            embed = self._build_download_embed(dl, snap, state="completed")
            await self._update_status_message(dl, embed)
            elapsed = format_duration(int(max(0, time.time() - dl.started_at)))
            size_info = f" ({format_bytes(snap.total_size)})" if snap and snap.total_size > 0 else ""
            await self._send_channel_alert(
                dl,
                content=f"<@{dl.requester_id}> Download finished for **{dl.title}**{size_info} in {elapsed}!",
            )
            if not self._is_owner(dl.requester_id):
                await self._notify_owner(
                    f"Download finished for **{dl.title}**{size_info} (requested by **{dl.requester_name}**)."
                )
            logger.info(f"Download completed for '{dl.title}' (torrent ID {dl.torrent_id}).")

        elif event.kind == "stalled":
            embed = self._build_download_embed(dl, snap, state="stalled", detail=event.detail)
            await self._update_status_message(dl, embed)
            await self._send_channel_alert(
                dl,
                content=(
                    f"<@{dl.requester_id}> Download for **{dl.title}** appears stalled "
                    f"(no progress for {STALLED_ALERT_MINUTES}+ min). It may have few or no active seeders."
                ),
            )
            if not self._is_owner(dl.requester_id):
                await self._notify_owner(
                    f"Download stalled for **{dl.title}** (requested by **{dl.requester_name}**)."
                )
            logger.warning(f"Download stalled for '{dl.title}' (torrent ID {dl.torrent_id}).")

        elif event.kind == "error":
            embed = self._build_download_embed(dl, snap, state="error", detail=event.detail)
            await self._update_status_message(dl, embed)
            await self._send_channel_alert(
                dl,
                content=f"<@{dl.requester_id}> Transmission reported an error for **{dl.title}**: {event.detail}",
            )
            if not self._is_owner(dl.requester_id):
                await self._notify_owner(
                    f"Transmission error for **{dl.title}** (requested by **{dl.requester_name}**): {event.detail}"
                )
            logger.error(f"Transmission error for '{dl.title}': {event.detail}")

        elif event.kind == "removed":
            embed = self._build_download_embed(dl, None, state="removed", detail=event.detail)
            await self._update_status_message(dl, embed)
            await self._send_channel_alert(
                dl,
                content=f"<@{dl.requester_id}> Tracking stopped for **{dl.title}**: {event.detail}",
            )
            logger.info(f"Tracked torrent '{dl.title}' (ID {dl.torrent_id}) was removed from Transmission.")

    async def _start_download_from_url(
        self,
        ctx,
        url: str,
        fallback_title: Optional[str] = None,
    ) -> bool:
        def _fetch_and_queue():
            rpa_client = self._create_rpa()
            details = rpa_client.fetch_book_download(url)
            download_target = details.get("download_target")
            if not download_target:
                return details, None, None

            tx = TransmissionClient()
            torrent = tx.load_torrent(file_path=download_target)
            return details, torrent, tx.web_url

        try:
            details, torrent, tx_web_url = await asyncio.to_thread(_fetch_and_queue)
        except Exception as exc:
            logger.error(f"Error while fetching/queuing download for {url}: {exc}", exc_info=True)
            await ctx.send(
                f"An error occurred while preparing the download for **{fallback_title or url}**. "
                "Please check the logs or try again later."
            )
            return False

        title = details.get("title") or fallback_title or "Unknown Book"
        author = details.get("author")

        if not details.get("download_target"):
            await ctx.send(
                f"Could not find a magnet link or torrent download for **{title}**. "
                "Please try another listing."
            )
            return False

        if torrent is None:
            await ctx.send(
                f"An error occurred while transferring **{title}** to Transmission. "
                "Please reach out to the server owner for more details."
            )
            return False

        snapshot = TorrentSnapshot.from_torrent(torrent)
        dl = TrackedDownload(
            torrent_id=snapshot.id,
            torrent_hash=snapshot.hash_string,
            title=title,
            author=author,
            requester_id=int(ctx.user.id),
            requester_name=getattr(ctx.user, "display_name", str(ctx.user)),
        )

        initial_embed = self._build_download_embed(dl, snapshot, state="starting")
        status_msg = await ctx.send(embed=initial_embed)
        if status_msg is not None:
            dl.status_message_id = int(status_msg.id)
            channel = getattr(status_msg, "channel", None)
            if channel is not None:
                dl.channel_id = int(channel.id)
            elif getattr(ctx, "channel_id", None):
                dl.channel_id = int(ctx.channel_id)

        await self._send_owner_progress_card(dl, initial_embed)
        self.tracker.add(dl)
        self._ensure_monitor_running()

        logger.info(f"Queued download for '{title}' (torrent ID {dl.torrent_id}).")
        return True

    # Background Monitor --------------

    @Task.create(trigger=IntervalTrigger(seconds=POLL_INTERVAL_SECONDS))
    async def tor_status_check(self):
        if not self.tracker.has_active():
            self.tor_status_check.stop()
            return

        logger.debug(
            f"Checking Transmission progress for {len(self.tracker.active_downloads())} active download(s)..."
        )
        snapshots = await asyncio.to_thread(lambda: TransmissionClient().get_torrent_snapshots())
        if snapshots is None:
            logger.warning("Skipping progress check: Transmission is currently unreachable.")
            return

        events = self.tracker.evaluate(snapshots)
        for event in events:
            await self._handle_download_event(event)

        if not self.tracker.has_active():
            logger.info("No active tracked downloads remaining; pausing monitor task.")
            self.tor_status_check.stop()

    # Commands --------------

    @slash_command(
        name="request-book",
        description="Find a book. Important! This will do its best, but can still fail.",
    )
    @slash_option(
        name="book",
        description="Book Title. Please be as accurate as possible ex: 'HWFWM 11', and not just 'HWFWM'.",
        opt_type=OptionType.STRING,
        required=True,
    )
    async def get_book(self, ctx: SlashContext, book: str):
        await ctx.defer()

        try:
            results = await self.book_search_rpa(book)
        except Exception as exc:
            logger.error(f"Search failed for query '{book}': {exc}", exc_info=True)
            await ctx.send(
                "An error occurred while searching for that book. Please try again shortly.",
                ephemeral=True,
            )
            return

        if not results:
            await ctx.send(
                f"No results found for **{book}**! Please try another title or visit the source "
                f"[website](<{DEFAULT_BASE_URL}>) for more results. "
                "If you find the desired book, use `/direct-download` and paste the URL of the book page.",
                ephemeral=True,
            )
            return

        options: list[StringSelectOption] = []
        session_results: dict[str, dict[str, str]] = {}

        for idx, (title, url) in enumerate(results[:MAX_SELECT_OPTIONS], start=1):
            key = str(idx)
            label = _truncate(title, 100)
            options.append(StringSelectOption(label=label, value=key))
            session_results[key] = {"title": title, "url": url}

        if not options:
            await ctx.send("Results were inconclusive, please try another title!", ephemeral=True)
            return

        components: list[ActionRow] = [
            ActionRow(
                StringSelectMenu(
                    options,  # NOQA
                    min_values=1,
                    max_values=1,
                    placeholder="Select a book to download...",
                    custom_id="book_select_menu",
                )
            ),
            ActionRow(
                Button(
                    style=ButtonStyle.RED,
                    label="Cancel",
                    custom_id="cancel_button",
                )
            ),
        ]

        total_note = (
            f" (showing top {len(options)} of {len(results)})"
            if len(results) > MAX_SELECT_OPTIONS
            else ""
        )
        msg = await ctx.send(
            content=f"Found results for **{book}**{total_note}. Choose one below:",
            components=components,
            delete_after=180,
        )
        if msg is not None:
            self.search_sessions.put(
                int(msg.id),
                SearchSession(
                    requester_id=int(ctx.user.id),
                    query=book,
                    results=session_results,
                ),
            )

    @slash_command(
        name="direct-download",
        description="Use an accepted url format to directly download a book.",
    )
    @slash_option(
        name="url",
        description="URL of the book you want to download.",
        opt_type=OptionType.STRING,
        required=True,
    )
    async def url_download_comm(self, ctx: SlashContext, url: str):
        await ctx.defer()
        accepted_urls = _accepted_domains()
        logger.info(f"URL Provided: {url}")

        parsed_url = urlparse(url.strip())
        domain = parsed_url.netloc.lower().replace("www.", "")

        if domain not in accepted_urls:
            allowed_display = ", ".join(sorted(accepted_urls))
            await ctx.send(
                f"Unsupported URL format provided! URL must be from: `{allowed_display}`",
                ephemeral=True,
            )
            return

        logger.info(f"URL Accepted: {url}")
        await self._start_download_from_url(ctx, url.strip())

    @slash_command(
        name="downloads",
        description="Check live progress of all active book downloads.",
    )
    async def list_downloads(self, ctx: SlashContext):
        await ctx.defer()

        snapshots = await asyncio.to_thread(lambda: TransmissionClient().get_torrent_snapshots())
        if snapshots is None:
            await ctx.send(
                "Unable to reach Transmission right now. Please try again in a moment.",
                ephemeral=True,
            )
            return

        tracked_by_id = {dl.torrent_id: dl for dl in self.tracker.active_downloads()}
        active_items: list[tuple[str, TorrentSnapshot, Optional[TrackedDownload]]] = []

        for dl in self.tracker.active_downloads():
            snap = snapshots.get(dl.torrent_id)
            if snap is not None:
                active_items.append((dl.title, snap, dl))

        for snap in snapshots.values():
            if snap.id not in tracked_by_id and not snap.is_complete:
                active_items.append((snap.name, snap, None))

        if not active_items:
            await ctx.send("No active downloads right now.", ephemeral=True)
            return

        embed = Embed(
            title=f"Active Downloads ({len(active_items)})",
            color=0x3498DB,
        )
        for display_title, snap, dl in active_items[:10]:
            requester_note = f" | Requested by <@{dl.requester_id}>" if dl else ""
            size_part = (
                f"{format_bytes(max(0, snap.total_size - snap.left_until_done))} / {format_bytes(snap.total_size)}"
                if snap.total_size > 0
                else "Fetching metadata..."
            )
            value = (
                f"{render_progress_bar(snap.progress)}\n"
                f"**Status:** {format_status_label(snap.status)} | "
                f"**Speed:** {format_speed(snap.rate_download)} | "
                f"**ETA:** {format_duration(snap.eta_seconds)}\n"
                f"**Size:** {size_part} | "
                f"**Peers:** {snap.peers_sending}/{snap.peers_connected}{requester_note}"
            )
            embed.add_field(name=_truncate(display_title, 256), value=value, inline=False)

        await ctx.send(embed=embed)

    # Callbacks ----------------

    @listen(Component)
    async def on_component(self, event: Component):
        ctx = event.ctx

        match ctx.custom_id:
            case "book_select_menu":
                message_id = int(ctx.message.id) if getattr(ctx, "message", None) else 0
                session = self.search_sessions.pop(message_id, None)
                if session is None:
                    await ctx.send(
                        "This search menu has expired. Please run `/request-book` again.",
                        ephemeral=True,
                    )
                    return

                selection = ctx.values or []
                if not selection:
                    await ctx.send("No selection received.", ephemeral=True)
                    return

                chosen = session.results.get(str(selection[0]))
                if chosen is None:
                    await ctx.send(
                        "Could not match your selection. Please run `/request-book` again.",
                        ephemeral=True,
                    )
                    return

                title = chosen["title"]
                url = chosen["url"]
                logger.info(f"Book Selected: {title} ({url})")

                await ctx.defer()
                try:
                    await ctx.message.edit(content=f"Processing download for **{title}**...", components=[])
                except Exception as exc:
                    logger.debug(f"Could not update search message components: {exc}")

                await self._start_download_from_url(ctx, url=url, fallback_title=title)

            case "cancel_button":
                message_id = int(ctx.message.id) if getattr(ctx, "message", None) else 0
                self.search_sessions.pop(message_id, None)
                try:
                    await ctx.edit_origin(content="Book search cancelled.", components=[])
                except Exception as exc:
                    logger.debug(f"Could not edit origin on cancel: {exc}")
