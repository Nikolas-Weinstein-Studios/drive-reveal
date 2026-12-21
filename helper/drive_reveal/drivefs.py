"""Resolve a Google Drive item ID to its path inside the local Drive for desktop mount.

Everything here reads Drive for desktop's own local metadata, so resolution needs no
OAuth client, no API quota, and no network. The two files that matter:

  <DriveFS>/root_preference_sqlite.db        mount points (which drive letter / volume)
  <DriveFS>/<account_id>/metadata_sqlite_db  the item tree (id, name, parent)

Both are private to Drive for desktop and are opened strictly read-only. Neither is
documented by Google, so every assumption about them is validated at runtime and a
failure downgrades to a clear error rather than a wrong path.

Since Drive for desktop 135 the item tree is no longer complete in `items`: the parent
links (`stable_parents`) and ID map (`stable_ids`) still cover everything, but a large
share of folders have no `items` row, so their names are missing. Those names are read
back from the mount itself, which tags every file and folder with its Drive ID.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePath


class ResolveError(Exception):
    """Raised when an item ID cannot be turned into a local path."""


class SharedDriveUnavailable(ResolveError):
    """Raised when cached shared-drive metadata has no safe account mount."""


# --------------------------------------------------------------------------- layout


def drivefs_dir() -> Path:
    """Locate Drive for desktop's data directory for this machine and user.

    Never hardcoded to a particular home directory or drive letter: derived from the
    OS-appropriate environment variable so the same checkout works on every machine.
    """
    override = os.environ.get("DRIVE_REVEAL_DRIVEFS_DIR")
    if override:
        d = Path(override)
        if not d.is_dir():
            raise ResolveError(f"DRIVE_REVEAL_DRIVEFS_DIR is set but not a directory: {d}")
        return d

    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise ResolveError("LOCALAPPDATA is not set; cannot locate Drive for desktop data")
        d = Path(base) / "Google" / "DriveFS"
    elif sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / "Google" / "DriveFS"
    else:
        raise ResolveError(
            f"Drive for desktop does not run on {sys.platform}; "
            "set DRIVE_REVEAL_DRIVEFS_DIR to test against a copied profile"
        )

    if not d.is_dir():
        raise ResolveError(f"Drive for desktop data directory not found at {d}. Is it installed?")
    return d


def account_dirs(base: Path | None = None) -> list[Path]:
    """Account subdirectories, newest-signed-in first. Named by numeric obfuscated ID."""
    base = base or drivefs_dir()
    accounts = [
        p for p in base.iterdir()
        if p.is_dir() and p.name.isdigit() and (p / "metadata_sqlite_db").is_file()
    ]
    if not accounts:
        raise ResolveError(f"No signed-in Drive accounts with metadata found under {base}")
    return sorted(accounts, key=lambda p: p.stat().st_mtime, reverse=True)


def mount_points(base: Path | None = None) -> list[Path]:
    """Every place Drive for desktop is currently mounted, best guess first.

    There can be more than one. Drive allows several accounts signed in at once and
    gives each its own mount: a separate drive letter on Windows, a separate
    ~/Library/CloudStorage/GoogleDrive-<email> directory on macOS. Which mount belongs
    to which account comes from _mount_for_account where the platform exposes it;
    otherwise callers resolve the ambiguity by checking which mount actually contains
    the path they built.
    """
    override = os.environ.get("DRIVE_REVEAL_MOUNT")
    if override:
        return [Path(override)]

    base = base or drivefs_dir()
    found: list[Path] = []

    def add(path: Path) -> None:
        if _looks_like_mount(path) and not any(p == path for p in found):
            found.append(path)

    # Drive records its own mount points, which survives the user remapping the drive.
    # In the order Drive added them, so the first account signed in stays primary.
    for _, mount in _drive_media(base):
        add(mount)

    for candidate in _candidate_mounts():
        add(candidate)

    if not found:
        raise ResolveError(
            "Could not find the Google Drive mount point. Is Drive for desktop running? "
            "Set DRIVE_REVEAL_MOUNT to override."
        )
    return found


def mount_point(base: Path | None = None) -> Path:
    """The primary Drive mount. Use mount_points() when more than one may apply."""
    return mount_points(base)[0]


def _drive_media(base: Path) -> list[tuple[str, Path]]:
    """(name, mount) for each Drive mount recorded in root_preference_sqlite.db.

    The name was plain 'Google Drive' with one account. Drive 135 names each mount
    '<email> - Google Drive', cut to the 32-character volume-label limit with '...'
    ('jonahzburns@gmail.com - Googl...'). fs_type 10 is what Drive gives its own
    virtual volumes; USB sticks and local disks in the same table carry other values,
    and a stale USB row can share a drive letter with a live Drive mount.
    """
    try:
        with closing(_read_only(base / "root_preference_sqlite.db")) as db:
            rows = db.execute(
                "SELECT name, last_mount_point FROM media WHERE ignored = 0 AND ("
                " name = 'Google Drive' OR name LIKE '% - Google Drive'"
                " OR name LIKE '% - Googl%...' OR fs_type = 10"
                ") ORDER BY rowid"
            ).fetchall()
    except (sqlite3.Error, OSError, ResolveError):
        return []
    return [(name, Path(mount)) for name, mount in rows if mount]


_EMAIL = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _account_email(db: sqlite3.Connection) -> str | None:
    """The account's email, from the `driveway_account` property.

    That value is a serialized protobuf, so the email is a length-prefixed string: the
    byte before it is its length. Reading the length rather than trusting a regex keeps
    the next field's tag byte (often a printable letter) off the end of the address.
    """
    try:
        row = db.execute(
            "SELECT value FROM properties WHERE property = 'driveway_account'"
        ).fetchone()
    except sqlite3.Error:
        return None
    blob = row[0] if row else None
    if isinstance(blob, str):
        blob = blob.encode()
    if not blob:
        return None
    at = blob.find(b"@")
    while at != -1:
        for start in range(at - 1, max(0, at - 64), -1):
            length = blob[start - 1]
            candidate = blob[start:start + length]
            if start + length > at and _EMAIL.fullmatch(candidate):
                return candidate.decode()
        at = blob.find(b"@", at + 1)
    return None


def account_email(account: Path) -> str | None:
    """The email of a DriveFS account directory, or None if it cannot be read."""
    try:
        with closing(_read_only(account / "metadata_sqlite_db")) as db:
            return _account_email(db)
    except (sqlite3.Error, OSError, ResolveError):
        return None


def _mount_for_email(email: str, base: Path, mounts: list[Path]) -> Path | None:
    """Windows: the mount whose Drive volume name starts with this account's email."""
    full = f"{email} - Google Drive".casefold()
    matches = []
    for name, mount in _drive_media(base):
        label = name.casefold()
        truncated = label.endswith("...")
        label = label[:-3] if truncated else label
        if (label == full or (truncated and full.startswith(label))) and mount in mounts:
            matches.append(mount)
    # A label cut short inside the email could fit two accounts; refuse to guess.
    return matches[0] if len(set(matches)) == 1 else None


def _mount_for_account(
    account_id: str, mounts: list[Path], email: str | None = None
) -> Path | None:
    """Map DriveFS's account ID to its mount when the platform exposes that link.

    macOS File Provider stores the numeric DriveFS account ID in an xattr on each
    GoogleDrive-* mount. On Windows, Drive 135+ names each mount after the account's
    email, which the account's own metadata also records. Either link avoids
    same-named paths in different accounts ever being mistaken for one another. With
    neither, callers fall back to path evidence.
    """
    if sys.platform == "win32":
        if os.environ.get("DRIVE_REVEAL_MOUNT"):
            return None
        if email is None:
            try:
                email = account_email(drivefs_dir() / account_id)
            except ResolveError:
                return None
        return _mount_for_email(email, drivefs_dir(), mounts) if email else None
    if sys.platform != "darwin":
        return None
    expected = f"gdrive-{account_id}"
    for mount in mounts:
        try:
            result = subprocess.run(
                ["xattr", "-p", "com.apple.file-provider-domain-id", str(mount)],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode != 0:
            continue
        domain = result.stdout.strip()
        if domain.rsplit("/", 1)[-1] == expected:
            return mount
    return None


def _best_mount(
    relative: PurePath, mounts: list[Path], account_mount: Path | None = None
) -> Path:
    """Choose the mount that actually holds `relative`.

    With one account this is just the first mount. With several it is what keeps an item
    from the second account off the first account's mount. If nothing matches -- the item
    is real but not downloaded yet -- the primary mount is still the best answer.
    `account_mount`, when the account-to-mount link is known, settles it outright.
    """
    if account_mount is not None:
        return account_mount

    for mount in mounts:
        try:
            if (mount / relative).exists():
                return mount
        except OSError:
            continue
    return mounts[0]


def _shared_drive_is_mounted(
    relative: PurePath, mounts: list[Path], account_mount: Path | None = None
) -> bool:
    """Whether a resolved shared drive has a real top-level directory on any mount.

    Files deeper in a streamed drive may legitimately be absent until downloaded, but
    the shared drive's own directory is always present while Drive for desktop exposes
    it. Cached metadata can outlive access to a hidden or inaccessible shared drive.
    """
    parts = relative.parts
    if len(parts) < 2 or parts[0] != "Shared drives":
        return True

    candidates = [account_mount] if account_mount is not None else mounts

    matches = 0
    for mount in candidates:
        try:
            if (mount / parts[0] / parts[1]).is_dir():
                matches += 1
        except OSError:
            continue
    # With no account-to-mount mapping, duplicate display names are ambiguous. Failing
    # clearly is safer than opening the same-named drive from the wrong Google account.
    return matches == 1


def _candidate_mounts() -> list[Path]:
    if sys.platform == "win32":
        # Only ask about drives that are actually present. Probing every letter blind
        # stalls for seconds per disconnected network mapping.
        try:
            letters = os.listdrives()  # Python 3.12+
        except (AttributeError, OSError):
            letters = [f"{chr(c)}:\\" for c in range(ord("D"), ord("Z") + 1)]
        return [Path(d) for d in reversed(letters)]
    home = Path.home()
    found = sorted((home / "Library" / "CloudStorage").glob("GoogleDrive-*"))
    return [*found, Path("/Volumes/GoogleDrive")]


def _looks_like_mount(path: Path) -> bool:
    """A Drive mount always exposes 'My Drive' and/or 'Shared drives' at its top level."""
    try:
        return path.is_dir() and any(
            (path / name).is_dir() for name in ("My Drive", "Shared drives")
        )
    except OSError:
        return False


# ------------------------------------------------------------------------ db access


def _read_only(path: Path) -> sqlite3.Connection:
    """Open a live Drive database read-only, snapshotting it if Drive holds it locked.

    Drive keeps these in WAL mode while running. A WAL reader normally needs to write
    the -shm file, which a read-only open cannot do, so this falls back to copying the
    database plus its sidecars to a temp file. The copy is what makes the WAL readable,
    so recent changes are not lost.
    """
    if not path.is_file():
        raise ResolveError(f"Expected Drive database not found: {path}")

    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5)
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return db
    except sqlite3.Error:
        pass

    tmp = Path(tempfile.mkdtemp(prefix="drive-reveal-")) / path.name
    for suffix in ("", "-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if side.is_file():
            shutil.copy2(side, tmp.with_name(tmp.name + suffix))
    return sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True, timeout=5)


# ------------------------------------------------------------------------- resolving


@dataclass(frozen=True)
class Resolved:
    """A successful lookup: where the item lives, and what it is."""

    path: Path
    relative: PurePath
    name: str
    is_folder: bool
    account_id: str
    via_shortcut: bool = False

    @property
    def exists(self) -> bool:
        return self.path.exists()

    @property
    def reveal_target(self) -> Path:
        """What to hand the file manager: the item if present, else its nearest parent.

        Selective sync and Shared-with-me items can be known to the metadata but absent
        from disk. Opening the parent is more useful than failing outright.
        """
        target = self.path
        while not target.exists() and target != target.parent:
            target = target.parent
        return target


def _tree(db: sqlite3.Connection) -> tuple[dict, dict, dict, set]:
    """Load the id/parent tree. One pass beats 20 round trips up a deep path."""
    items = {}
    by_cloud_id = {}
    for stable_id, cloud_id, title, is_folder, team_drive in db.execute(
        "SELECT stable_id, id, local_title, is_folder, team_drive_stable_id "
        "FROM items WHERE is_tombstone = 0"
    ):
        items[stable_id] = (cloud_id, title, bool(is_folder), team_drive)
        by_cloud_id[cloud_id] = stable_id

    parents = {
        item: parent
        for item, parent in db.execute(
            "SELECT item_stable_id, parent_stable_id FROM stable_parents"
        )
    }
    # A shared drive's root is the one item that is its own team drive.
    shared_roots = {sid for sid, (_, _, _, td) in items.items() if td == sid}
    return items, by_cloud_id, parents, shared_roots


def _my_drive_root(db: sqlite3.Connection, by_cloud_id: dict) -> int | None:
    row = db.execute("SELECT value FROM properties WHERE property = 'root_id'").fetchone()
    if not row or not row[0]:
        return None
    root_id = row[0].decode() if isinstance(row[0], bytes) else str(row[0])
    return by_cloud_id.get(root_id) or _stable_id_for(db, root_id)


def _stable_id_for(db: sqlite3.Connection, cloud_id: str) -> int | None:
    """Look an ID up in `stable_ids`, which still covers items with no `items` row."""
    row = db.execute(
        "SELECT stable_id FROM stable_ids WHERE cloud_id = ?", (cloud_id,)
    ).fetchone()
    return row[0] if row else None


def _cloud_id_for(db: sqlite3.Connection, stable_id: int) -> str | None:
    row = db.execute(
        "SELECT cloud_id FROM stable_ids WHERE stable_id = ?", (stable_id,)
    ).fetchone()
    return row[0] if row else None


def _shortcut_target(db: sqlite3.Connection, stable_id: int) -> int | None:
    row = db.execute(
        "SELECT target_stable_id FROM shortcut_details WHERE shortcut_stable_id = ?",
        (stable_id,),
    ).fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class _Unnamed:
    """A path segment whose name the metadata no longer holds; found on disk by its ID."""

    cloud_id: str


def _walk_up(
    stable_id: int, items: dict, parents: dict, my_root, shared_roots, cloud_id_for
) -> list:
    """Climb to a known root, collecting segments top-down. Raises if the chain leaves
    local Drive.

    A link with no `items` row becomes an _Unnamed segment carrying its Drive ID, for
    _place to name from the disk. `stable_parents` still records where it sits, so the
    climb itself does not need the row.
    """
    parts: list = []
    seen: set[int] = set()
    sid = stable_id
    team_drive = None  # the shared drive this chain is in, once any item in it says so

    while True:
        if sid in seen:
            raise ResolveError("Drive metadata contains a parent cycle; cannot build a path")
        seen.add(sid)

        entry = items.get(sid)
        if entry is not None and entry[3] is not None:
            team_drive = entry[3]

        if sid == my_root:
            return ["My Drive", *reversed(parts)]
        if sid in shared_roots or (entry is None and sid == team_drive):
            return ["Shared drives", _segment(sid, entry, cloud_id_for), *reversed(parts)]

        parent = parents.get(sid)
        if parent is None:
            if entry is not None:
                raise ResolveError(
                    f"{entry[1]!r} has no local location. Items under 'Shared with me' are "
                    "not in your Drive folder until you add a shortcut to My Drive."
                )
            # A top with no row and no parent is either a shared drive whose root row
            # is missing too, or something outside local Drive. The disk decides.
            return ["Shared drives", _segment(sid, entry, cloud_id_for), *reversed(parts)]

        parts.append(_segment(sid, entry, cloud_id_for))
        sid = parent


def _segment(sid: int, entry, cloud_id_for) -> "str | _Unnamed":
    if entry is not None:
        return entry[1]
    cloud_id = cloud_id_for(sid)
    if not cloud_id:
        raise ResolveError("Path walk left the known item tree; metadata may be mid-sync")
    return _Unnamed(cloud_id)


def _drive_id(path: str) -> str | None:
    """The Drive item ID the mount tags a file or folder with, or None.

    Windows: Drive's virtual drive serves it as the alternate data stream
    `user.drive.id` (verified on Drive 135). macOS: the File Provider xattr
    `com.google.drivefs.item-id#S` -- not yet verified on a Mac.
    """
    if sys.platform == "win32":
        try:
            with open(path + ":user.drive.id", encoding="utf-8") as stream:
                return stream.read().strip() or None
        except (OSError, UnicodeDecodeError):
            return None
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["xattr", "-p", "com.google.drivefs.item-id#S", path],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None
    return None


def _child_named_by_id(directory: Path, cloud_id: str) -> str | None:
    """The name of the entry in `directory` that the mount tags with `cloud_id`."""
    try:
        with os.scandir(directory) as entries:
            children = list(entries)
    except OSError:
        return None

    def is_dir(entry: os.DirEntry) -> bool:
        try:
            return entry.is_dir()
        except OSError:
            return False

    # Folders first: every unnamed link above the item is a folder.
    children.sort(key=lambda entry: not is_dir(entry))
    if len(children) <= 32:
        for entry in children:
            if _drive_id(entry.path) == cloud_id:
                return entry.name
        return None

    # Each ID read is a round trip into Drive's virtual drive (~10 ms for a file), so a
    # folder of 1,800 renders took 23 s serially. The reads are independent; overlap them.
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = {pool.submit(_drive_id, entry.path): entry for entry in children}
        for future in as_completed(futures):
            if future.result() == cloud_id:
                for other in futures:
                    other.cancel()
                return futures[future].name
    return None


def _materialize(parts: list, mount: Path) -> PurePath | None:
    """Name every _Unnamed segment by finding its ID on `mount`; None if any is absent."""
    relative = PurePath()
    for part in parts:
        if isinstance(part, _Unnamed):
            name = _child_named_by_id(mount / relative, part.cloud_id)
            if name is None:
                return None
            part = name
        relative = relative / part
    return relative


def _place(
    parts: list, mounts: list[Path], account_mount: Path | None
) -> tuple[PurePath, Path]:
    """Turn walked segments into (relative path, mount)."""
    if all(isinstance(part, str) for part in parts):
        relative = PurePath(*parts)
        return relative, _best_mount(relative, mounts, account_mount)

    # Drive IDs are global, so a match by ID cannot land on the wrong account's mount.
    for mount in ([account_mount] if account_mount is not None else mounts):
        relative = _materialize(parts, mount)
        if relative is not None:
            return relative, mount

    if parts[0] == "Shared drives" and isinstance(parts[1], _Unnamed):
        # The top of the chain was a guess (see _walk_up), and it is no shared drive.
        raise ResolveError(
            "This item has no local location: its top folder is not in your Drive "
            "folder. Items under 'Shared with me' are not there until you add a "
            "shortcut to My Drive."
        )
    sketch = PurePath(*(part if isinstance(part, str) else "?" for part in parts))
    raise ResolveError(
        f"Drive's local metadata has no name for some folders on the way to this item "
        f"({sketch}), and they could not be found on disk by ID either. Drive may still "
        "be syncing, or the item is outside your local Drive."
    )


def resolve(item_id: str) -> Resolved:
    """Turn a Drive item ID into a local path, searching every signed-in account.

    Accounts are searched rather than inferred from the URL's /u/N/ index, because that
    index is per-browser-profile ordering and does not map reliably onto Drive for
    desktop's accounts.
    """
    if not item_id:
        raise ResolveError("No Drive item ID given")

    base = drivefs_dir()
    mounts = mount_points(base)
    problems = []
    shared_drive_problems = []

    for account in account_dirs(base):
        try:
            with closing(_read_only(account / "metadata_sqlite_db")) as db:
                items, by_cloud_id, parents, shared_roots = _tree(db)
                stable_id = by_cloud_id.get(item_id) or _stable_id_for(db, item_id)
                if stable_id is None:
                    continue

                my_root = _my_drive_root(db, by_cloud_id)
                account_mount = _mount_for_account(account.name, mounts, _account_email(db))

                def locate(sid: int) -> tuple[PurePath, Path]:
                    parts = _walk_up(
                        sid, items, parents, my_root, shared_roots,
                        lambda s: _cloud_id_for(db, s),
                    )
                    return _place(parts, mounts, account_mount)

                via_shortcut = False
                try:
                    relative, mount = locate(stable_id)
                except ResolveError:
                    # A shortcut may be unreachable itself while its target is fine.
                    target = _shortcut_target(db, stable_id)
                    if target is None:
                        raise
                    relative, mount = locate(target)
                    stable_id, via_shortcut = target, True

            if not _shared_drive_is_mounted(relative, mounts, account_mount):
                drive_name = relative.parts[1]
                raise SharedDriveUnavailable(
                    f"Shared drive {drive_name!r} is present in cached metadata but "
                    "is not uniquely exposed for this account by Drive for desktop. "
                    "It may be hidden or this account may no longer have access; "
                    "unhide it in Google Drive or reconnect the account in Drive for "
                    "desktop."
                )

            path = mount / relative
            entry = items.get(stable_id)
            return Resolved(
                path=path,
                relative=relative,
                name=entry[1] if entry else relative.name,
                is_folder=entry[2] if entry else path.is_dir(),
                account_id=account.name,
                via_shortcut=via_shortcut,
            )
        except ResolveError as exc:
            destination = (
                shared_drive_problems
                if isinstance(exc, SharedDriveUnavailable)
                else problems
            )
            destination.append(f"{account.name}: {exc}")

    if shared_drive_problems:
        raise ResolveError("; ".join(shared_drive_problems))
    if problems:
        raise ResolveError("; ".join(problems))
    raise ResolveError(
        f"Drive item {item_id} is not in the local metadata for any signed-in account. "
        "It may belong to another account, or Drive may not have synced it yet."
    )
