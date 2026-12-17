"""What the files under DATA_DIR take on disk (Settings → Data → Storage).

Also the one place that tells a case folder from a system folder, shared with
``maintenance_service.clear_all_data``.
"""

import logging
import os
import stat
from dataclasses import dataclass, field

from app import config as cfg
from app.core.safe_error import describe_exception
from app.services import gmail_cache

logger = logging.getLogger(__name__)

# Folders under DATA_DIR that a workspace clear keeps (some are emptied). Every
# other folder is a case folder and is removed, ``email_sources`` included.
SYSTEM_DIRS = frozenset(
    {"_TRIAGE", "scans", "ai_debug", "gmail_replay", gmail_cache.CACHE_DIRNAME}
)

_MAIL_DIRS = frozenset({"email_sources", gmail_cache.CACHE_DIRNAME})


@dataclass
class GroupUsage:
    bytes: int = 0
    files: int = 0


@dataclass
class StorageUsage:
    documents: GroupUsage = field(default_factory=GroupUsage)
    mail: GroupUsage = field(default_factory=GroupUsage)
    scans: GroupUsage = field(default_factory=GroupUsage)
    other: GroupUsage = field(default_factory=GroupUsage)
    complete: bool = True


def _group(usage: StorageUsage, folder: str) -> GroupUsage:
    """The group of a top-level folder of DATA_DIR."""
    # Mail first: email_sources is not a system folder, but not a case either.
    if folder in _MAIL_DIRS:
        return usage.mail
    if folder == "scans":
        return usage.scans
    if folder == "_TRIAGE" or folder not in SYSTEM_DIRS:
        return usage.documents
    return usage.other


def storage_usage() -> StorageUsage:
    """Walk DATA_DIR once and add up file sizes per group.

    Symbolic links are neither counted nor followed, and a file with several
    hard links counts once. What disappears during the walk is skipped; what
    cannot be read is skipped with a warning and clears ``complete``.
    """
    usage = StorageUsage()
    seen: set[tuple[int, int]] = set()
    root = os.fspath(cfg.DATA_DIR)
    # (folder, its group); None for DATA_DIR itself.
    pending: list[tuple[str, GroupUsage | None]] = [(root, None)]

    def _unreadable(path: str, exc: OSError) -> None:
        usage.complete = False
        logger.warning("Could not read %s: %s", path, describe_exception(exc))

    while pending:
        folder, group = pending.pop()
        try:
            with os.scandir(folder) as entries:
                paths = [entry.path for entry in entries]
        except FileNotFoundError, NotADirectoryError:
            continue
        except OSError as exc:
            _unreadable(folder, exc)
            continue
        for path in paths:
            try:
                info = os.lstat(path)
            except FileNotFoundError, NotADirectoryError:
                continue
            except OSError as exc:
                _unreadable(path, exc)
                continue
            if stat.S_ISDIR(info.st_mode):
                child = group or _group(usage, os.path.basename(path))
                pending.append((path, child))
            elif stat.S_ISREG(info.st_mode):
                # Only a file with several links can turn up twice.
                if info.st_nlink > 1:
                    inode = (info.st_dev, info.st_ino)
                    if inode in seen:
                        continue
                    seen.add(inode)
                target = group or usage.other  # a loose file in DATA_DIR
                target.bytes += info.st_size
                target.files += 1
    return usage
