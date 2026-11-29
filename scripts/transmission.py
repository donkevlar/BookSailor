from dataclasses import dataclass
from datetime import timedelta
import logging
import os
from typing import Optional

from dotenv import load_dotenv
from transmission_rpc import Client, error

load_dotenv()

logger = logging.getLogger(__name__)

COMPLETED_STATUSES = {"seeding", "seed pending"}


def _safe_attr(obj, name: str, default=None):
    try:
        return getattr(obj, name, default)
    except (KeyError, AttributeError, ValueError, TypeError):
        return default


@dataclass(frozen=True)
class TorrentSnapshot:
    id: int
    hash_string: str
    name: str
    status: str
    progress: float
    total_size: int
    left_until_done: int
    rate_download: int
    eta_seconds: Optional[int]
    peers_connected: int
    peers_sending: int
    error: int
    error_string: str

    @property
    def is_complete(self) -> bool:
        status_lower = (self.status or "").lower()
        if status_lower in COMPLETED_STATUSES:
            return True
        if self.progress >= 100.0 and self.total_size > 0 and self.left_until_done == 0:
            return True
        return False

    @property
    def has_error(self) -> bool:
        return bool(self.error) or bool((self.error_string or "").strip())

    @classmethod
    def from_torrent(cls, tor) -> "TorrentSnapshot":
        raw_progress = _safe_attr(tor, "progress", None)
        if raw_progress is None:
            percent_done = _safe_attr(tor, "percent_done", 0.0) or 0.0
            raw_progress = float(percent_done) * 100.0
        progress = max(0.0, min(100.0, float(raw_progress)))

        eta_seconds: Optional[int] = None
        raw_eta = _safe_attr(tor, "eta", None)
        if isinstance(raw_eta, timedelta):
            seconds = int(raw_eta.total_seconds())
            if seconds >= 0:
                eta_seconds = seconds
        elif isinstance(raw_eta, (int, float)) and raw_eta >= 0:
            eta_seconds = int(raw_eta)

        raw_status = _safe_attr(tor, "status", "download pending")
        status_str = str(raw_status.value if hasattr(raw_status, "value") else raw_status)

        hash_val = _safe_attr(tor, "hash_string", None)
        if not hash_val:
            hash_val = _safe_attr(tor, "hashString", "")

        return cls(
            id=int(_safe_attr(tor, "id", 0) or 0),
            hash_string=str(hash_val or ""),
            name=str(_safe_attr(tor, "name", "") or "Unknown Torrent"),
            status=status_str,
            progress=progress,
            total_size=int(_safe_attr(tor, "total_size", 0) or 0),
            left_until_done=int(_safe_attr(tor, "left_until_done", 0) or 0),
            rate_download=int(_safe_attr(tor, "rate_download", 0) or 0),
            eta_seconds=eta_seconds,
            peers_connected=int(_safe_attr(tor, "peers_connected", 0) or 0),
            peers_sending=int(_safe_attr(tor, "peers_sending_to_us", 0) or 0),
            error=int(_safe_attr(tor, "error", 0) or 0),
            error_string=str(_safe_attr(tor, "error_string", "") or ""),
        )


# Transmission Client
class TransmissionClient:
    def __init__(self):
        self.host = os.getenv('TRANSMISSION_HOST', 'localhost')
        self.port = int(os.getenv('TRANSMISSION_PORT', '9091'))
        self.username = os.getenv('TRANSMISSION_USERNAME', 'user')
        self.password = os.getenv('TRANSMISSION_PASS')
        self.client = Client(
            host=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
        )

    @property
    def web_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def get_torrents(self) -> list:
        try:
            logger.debug("Retrieving Torrents...")
            return self.client.get_torrents()
        except Exception as e:
            logger.error(f"Could not retrieve the list of torrents. {e}")
            return []

    def get_torrent_snapshots(self) -> Optional[dict[int, TorrentSnapshot]]:
        """Return a mapping of torrent_id -> TorrentSnapshot, or None if Transmission is unreachable."""
        try:
            logger.debug("Retrieving torrent snapshots...")
            torrents = self.client.get_torrents()
            snapshots: dict[int, TorrentSnapshot] = {}
            for tor in torrents:
                snap = TorrentSnapshot.from_torrent(tor)
                snapshots[snap.id] = snap
            return snapshots
        except Exception as e:
            logger.error(f"Could not retrieve torrent snapshots from Transmission: {e}")
            return None

    def load_torrent(self, file_path: str):
        if not file_path:
            logger.error("Cannot add torrent: empty magnet link or file path.")
            return None

        logger.info(f"Attempting to add torrent with path {file_path}")
        try:
            session = self.client.get_session()
            if session:
                torrent = self.client.add_torrent(
                    torrent=file_path,
                    download_dir=os.getenv('TRANSMISSION_DOWNLOAD', '/downloads'),
                )
                return torrent
        except error.TransmissionError as e:
            logger.error(f"Failed to add torrent: {e}")
        except Exception as e:
            logger.error(f"Unexpected error while adding torrent: {e}")
        return None


if __name__ == "__main__":
    pass
