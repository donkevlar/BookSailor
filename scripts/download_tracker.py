from dataclasses import dataclass, field
import time
from typing import Any, Optional


def render_progress_bar(progress: float, width: int = 16) -> str:
    clamped = max(0.0, min(100.0, float(progress)))
    filled = int(round((clamped / 100.0) * width))
    empty = width - filled
    return f"`[{'█' * filled}{'░' * empty}]` **{clamped:.1f}%**"


def format_bytes(num_bytes: int) -> str:
    size = float(max(0, num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def format_speed(bytes_per_sec: int) -> str:
    return f"{format_bytes(bytes_per_sec)}/s"


def format_duration(seconds: Optional[int]) -> str:
    if seconds is None or seconds < 0:
        return "Calculating..."
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_status_label(status: str) -> str:
    mapping = {
        "stopped": "Paused / Stopped",
        "check pending": "Queued for Verification",
        "checking": "Verifying Files",
        "download pending": "Queued for Download",
        "downloading": "Downloading",
        "seed pending": "Completed (Queued to Seed)",
        "seeding": "Completed (Seeding)",
    }
    key = (status or "").lower().strip()
    return mapping.get(key, status.title() if status else "Unknown")


@dataclass
class TrackedDownload:
    torrent_id: int
    torrent_hash: str
    title: str
    requester_id: int
    requester_name: str
    author: Optional[str] = None
    channel_id: Optional[int] = None
    status_message_id: Optional[int] = None
    owner_dm_channel_id: Optional[int] = None
    owner_status_message_id: Optional[int] = None
    started_at: float = field(default_factory=time.time)
    last_progress_at: float = field(default_factory=time.time)
    last_progress: float = 0.0
    last_status: str = ""
    last_rendered_progress: float = -1.0
    last_rendered_status: str = ""
    stalled_notified: bool = False
    last_error_notified: str = ""
    missing_checks: int = 0


@dataclass(frozen=True)
class DownloadEvent:
    kind: str  # "progress" | "completed" | "stalled" | "error" | "removed"
    download: TrackedDownload
    snapshot: Optional[Any] = None
    detail: str = ""


class DownloadTracker:
    def __init__(
        self,
        stalled_threshold_seconds: int = 600,
        progress_step_percent: float = 1.0,
        missing_checks_before_removed: int = 2,
    ):
        self.stalled_threshold_seconds = max(30, int(stalled_threshold_seconds))
        self.progress_step_percent = max(0.1, float(progress_step_percent))
        self.missing_checks_before_removed = max(1, int(missing_checks_before_removed))
        self._tracked: dict[int, TrackedDownload] = {}

    def add(self, download: TrackedDownload) -> None:
        self._tracked[download.torrent_id] = download

    def remove(self, torrent_id: int) -> Optional[TrackedDownload]:
        return self._tracked.pop(torrent_id, None)

    def get(self, torrent_id: int) -> Optional[TrackedDownload]:
        return self._tracked.get(torrent_id)

    def active_downloads(self) -> list[TrackedDownload]:
        return list(self._tracked.values())

    def has_active(self) -> bool:
        return bool(self._tracked)

    def _find_snapshot(self, dl: TrackedDownload, snapshots: dict[int, Any]) -> Optional[Any]:
        snap = snapshots.get(dl.torrent_id)
        if snap is not None:
            return snap
        if dl.torrent_hash:
            for candidate in snapshots.values():
                if getattr(candidate, "hash_string", "") == dl.torrent_hash:
                    return candidate
        return None

    def evaluate(self, snapshots: dict[int, Any], now: Optional[float] = None) -> list[DownloadEvent]:
        current_time = time.time() if now is None else now
        events: list[DownloadEvent] = []
        to_remove: list[int] = []

        for tracked_id, dl in list(self._tracked.items()):
            snap = self._find_snapshot(dl, snapshots)
            if snap is None:
                dl.missing_checks += 1
                if dl.missing_checks >= self.missing_checks_before_removed:
                    to_remove.append(tracked_id)
                    events.append(
                        DownloadEvent(
                            kind="removed",
                            download=dl,
                            snapshot=None,
                            detail="Torrent is no longer present in Transmission.",
                        )
                    )
                continue

            dl.missing_checks = 0
            if not dl.torrent_hash and getattr(snap, "hash_string", ""):
                dl.torrent_hash = snap.hash_string

            if snap.is_complete:
                to_remove.append(tracked_id)
                dl.last_progress = 100.0
                dl.last_status = snap.status
                dl.last_rendered_progress = 100.0
                dl.last_rendered_status = snap.status
                events.append(DownloadEvent(kind="completed", download=dl, snapshot=snap))
                continue

            primary_emitted = False

            if snap.has_error:
                error_key = f"{snap.error}:{snap.error_string}".strip(":")
                if error_key != dl.last_error_notified:
                    dl.last_error_notified = error_key
                    dl.last_rendered_progress = snap.progress
                    dl.last_rendered_status = snap.status
                    events.append(
                        DownloadEvent(
                            kind="error",
                            download=dl,
                            snapshot=snap,
                            detail=snap.error_string or f"Transmission error code {snap.error}",
                        )
                    )
                    primary_emitted = True
            else:
                dl.last_error_notified = ""

            made_progress = (
                snap.progress > dl.last_progress
                or snap.rate_download > 0
                or snap.status.lower() in {"checking", "check pending"}
            )
            if made_progress:
                dl.last_progress_at = current_time
                if dl.stalled_notified:
                    dl.stalled_notified = False
            elif (
                not primary_emitted
                and not dl.stalled_notified
                and (current_time - dl.last_progress_at) >= self.stalled_threshold_seconds
            ):
                dl.stalled_notified = True
                dl.last_rendered_progress = snap.progress
                dl.last_rendered_status = snap.status
                events.append(
                    DownloadEvent(
                        kind="stalled",
                        download=dl,
                        snapshot=snap,
                        detail="No download progress or peers sending data recently.",
                    )
                )
                primary_emitted = True

            if not primary_emitted:
                status_changed = snap.status != dl.last_rendered_status
                progress_changed = (
                    dl.last_rendered_progress < 0
                    or abs(snap.progress - dl.last_rendered_progress) >= self.progress_step_percent
                )
                if status_changed or progress_changed:
                    dl.last_rendered_progress = snap.progress
                    dl.last_rendered_status = snap.status
                    events.append(DownloadEvent(kind="progress", download=dl, snapshot=snap))

            dl.last_progress = snap.progress
            dl.last_status = snap.status

        for torrent_id in to_remove:
            self._tracked.pop(torrent_id, None)

        return events


@dataclass
class SearchSession:
    requester_id: int
    query: str
    results: dict[str, dict[str, str]]
    created_at: float = field(default_factory=time.time)


class SearchSessionStore:
    def __init__(self, ttl_seconds: int = 900):
        self.ttl_seconds = ttl_seconds
        self._sessions: dict[int, SearchSession] = {}

    def prune(self, now: Optional[float] = None) -> None:
        current_time = time.time() if now is None else now
        expired = [
            msg_id
            for msg_id, session in self._sessions.items()
            if (current_time - session.created_at) > self.ttl_seconds
        ]
        for msg_id in expired:
            self._sessions.pop(msg_id, None)

    def put(self, message_id: int, session: SearchSession, now: Optional[float] = None) -> None:
        self.prune(now=now)
        self._sessions[message_id] = session

    def get(self, message_id: int, now: Optional[float] = None) -> Optional[SearchSession]:
        self.prune(now=now)
        return self._sessions.get(message_id)

    def pop(self, message_id: int, now: Optional[float] = None) -> Optional[SearchSession]:
        self.prune(now=now)
        return self._sessions.pop(message_id, None)
