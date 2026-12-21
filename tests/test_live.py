"""Live checks against this machine's own Drive for desktop metadata.

These are not hermetic: they read the real local Drive database and assert that resolved
paths exist on disk. That is deliberate. The whole tool rests on undocumented Drive
internals, so the test that matters is "does this still produce a real path here", which
is also the fastest way to notice a Drive update changing the schema.

Run: python tests/test_live.py
"""

from __future__ import annotations

import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helper"))

from drive_reveal import ids                                    # noqa: E402
from drive_reveal.cli import main                               # noqa: E402
from drive_reveal.drivefs import (                              # noqa: E402
    ResolveError, _best_mount, _drive_media, _mount_for_account, _read_only,
    _shared_drive_is_mounted, account_dirs, account_email, drivefs_dir, mount_point,
    mount_points, resolve,
)

PASS, FAIL = "  ok  ", " FAIL "
failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    print(f"[{PASS if condition else FAIL}] {label}" + (f"  -- {detail}" if detail else ""))
    if not condition:
        failures.append(label)


# ------------------------------------------------------------------ url parsing (pure)

def test_id_extraction() -> None:
    print("\n== URL / payload parsing ==")
    cases = {
        "https://drive.google.com/drive/folders/1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI":
            "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "https://drive.google.com/drive/u/0/folders/1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI":
            "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "https://drive.google.com/drive/u/2/folders/0APqf2eu_M_LzUk9PVA?resourcekey=0-abc":
            "0APqf2eu_M_LzUk9PVA",
        "https://drive.google.com/file/d/1TKIylHD3-0Dt7gU6szxwSHH4MWzfLq6m/view?usp=sharing":
            "1TKIylHD3-0Dt7gU6szxwSHH4MWzfLq6m",
        "https://docs.google.com/document/d/1KlfSyff-hphr67x1qqPCgqgbiym8SBicarsn6VaZIXQ/edit":
            "1KlfSyff-hphr67x1qqPCgqgbiym8SBicarsn6VaZIXQ",
        "https://docs.google.com/spreadsheets/d/1MSVzjTK5bubSo7_pltKbWausKWoVUYynNdouj4GlIdE/edit#gid=0":
            "1MSVzjTK5bubSo7_pltKbWausKWoVUYynNdouj4GlIdE",
        "https://drive.google.com/open?id=1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI":
            "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI": "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "gdrivereveal://1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI":
            "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "gdrivereveal://reveal?id=1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI":
            "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "gdrivereveal://reveal?url=https%3A%2F%2Fdrive.google.com%2Fdrive%2Fu%2F0%2Ffolders%2F"
        "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI": "1du8fpdeGzr3xLByCtz9UD5BDiudWK5bI",
        "https://drive.google.com/drive/my-drive": ids.MY_DRIVE,
        "https://drive.google.com/drive/u/0/my-drive": ids.MY_DRIVE,
        "https://drive.google.com/drive/u/0/shared-drives": ids.SHARED_DRIVES,
    }
    for payload, expected in cases.items():
        try:
            got = ids.extract(payload)
        except ids.NoIdFound as exc:
            got = f"<error: {exc}>"
        check(f"extract {payload[:64]}", got == expected, f"got {got!r}")

    for bad in ("", "   ", "https://drive.google.com/", "not a url at all"):
        try:
            ids.extract(bad)
            check(f"reject {bad!r}", False, "no exception raised")
        except ids.NoIdFound:
            check(f"reject {bad!r}", True)


# ---------------------------------------------------------------------- live resolving

def test_environment() -> None:
    print("\n== environment discovery ==")
    accounts = account_dirs()
    check("found a signed-in Drive account", bool(accounts), f"{len(accounts)} account(s)")
    mount = mount_point()
    check("mount point is a real Drive mount", mount.is_dir(), str(mount))
    check("mount exposes My Drive or Shared drives",
          any((mount / n).is_dir() for n in ("My Drive", "Shared drives")))
    if sys.platform in ("darwin", "win32"):
        mapped = [_mount_for_account(account.name, mount_points()) for account in accounts]
        check("every account maps to its own mount",
              all(mapped) and len(set(mapped)) == len(accounts),
              ", ".join(f"{account_email(a) or a.name} -> {m}"
                        for a, m in zip(accounts, mapped)))
    if sys.platform == "win32":
        # Drive 135 renamed mounts '<email> - Google Drive'. Missing that made the
        # helper fall back to probing letters Z..D, which put whichever account had the
        # later letter first -- so My Drive links opened the wrong account.
        recorded = _drive_media(drivefs_dir())
        check("Drive's own mount records are read",
              bool(recorded), ", ".join(f"{name} = {path}" for name, path in recorded))
        if recorded:
            check("primary mount is Drive's first recorded mount, not a probed letter",
                  mount == recorded[0][1], f"primary {mount}, first recorded {recorded[0][1]}")


def test_multiple_mounts() -> None:
    """Several accounts signed in means several mounts, and only one holds a given item.

    The decoy makes path selection deterministic even when this machine's live account
    setup changes. Without _best_mount, an item from another account would be joined
    onto the first account's mount and produce a wrong but plausible path.
    """
    print("\n== choosing among multiple mounts ==")
    import tempfile
    import uuid

    rows = _sample("""
        SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
        WHERE i.trashed = 0 AND i.is_tombstone = 0 AND i.is_folder = 1""", limit=1)
    known = resolve(rows[0][0])
    # The mount that actually holds the sampled item -- not just mount_points()[0].
    # With several signed-in accounts, the "primary" mount and the account an item
    # happens to live in are unrelated, so assuming index 0 holds it is wrong.
    real = _best_mount(known.relative, mount_points())
    decoy = Path(tempfile.mkdtemp(prefix="drive-reveal-decoy-"))
    (decoy / "My Drive").mkdir()
    (decoy / "Shared drives").mkdir()

    check("decoy dir passes the shape test, so this is a real ambiguity",
          all((decoy / n).is_dir() for n in ("My Drive", "Shared drives")))
    check("picks the mount that holds the item, not the first one offered",
          _best_mount(known.relative, [decoy, real]) == real,
          f"chose {_best_mount(known.relative, [decoy, real])}")
    check("keeps the primary mount when the item is downloaded nowhere",
          _best_mount(Path("Shared drives/does-not-exist-anywhere"), [decoy, real]) == decoy)
    check("single mount is returned unchanged",
          _best_mount(known.relative, [real]) == real)

    # The decoy shared drive has to be a name no real mount can also hold. Hardcoding
    # "WORK" made this fail on any machine that actually has a shared drive called
    # WORK: the real mount and the decoy then both hold it, and two matches is exactly
    # the ambiguity _shared_drive_is_mounted is supposed to reject. The bug was in the
    # fixture, not the resolver -- same shape as the mount-picking bug below it.
    decoy_drive = f"drive-reveal-decoy-{uuid.uuid4().hex[:12]}"
    (decoy / "Shared drives" / decoy_drive).mkdir()
    shared_child = Path("Shared drives") / decoy_drive / "not-downloaded-yet.txt"
    check("visible shared-drive root is accepted",
          _shared_drive_is_mounted(shared_child, [real, decoy]))
    check("missing shared-drive root is detected",
          not _shared_drive_is_mounted(
              Path("Shared drives/NOT MOUNTED/file.txt"), [real, decoy]
          ))

    duplicate = Path(tempfile.mkdtemp(prefix="drive-reveal-duplicate-"))
    (duplicate / "Shared drives" / decoy_drive).mkdir(parents=True)
    check("same-named shared drives are treated as ambiguous",
          not _shared_drive_is_mounted(shared_child, [decoy, duplicate]))
    (duplicate / "Shared drives" / decoy_drive).rmdir()
    (duplicate / "Shared drives").rmdir()
    duplicate.rmdir()
    (decoy / "Shared drives" / decoy_drive).rmdir()

    for name in ("My Drive", "Shared drives"):
        (decoy / name).rmdir()
    decoy.rmdir()


def _sample(sql: str, limit: int = 6) -> list[tuple]:
    with closing(_read_only(account_dirs()[0] / "metadata_sqlite_db")) as db:
        return list(db.execute(sql + f" LIMIT {limit}"))


def test_resolves_real_items() -> None:
    print("\n== resolving real items to real paths ==")

    groups = {
        "My Drive folder": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE i.team_drive_stable_id IS NULL AND i.trashed=0 AND i.is_tombstone=0
              AND i.is_folder=1""",
        "My Drive file": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE i.team_drive_stable_id IS NULL AND i.trashed=0 AND i.is_tombstone=0
              AND i.is_folder=0""",
        "shared drive folder": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE i.team_drive_stable_id IS NOT NULL AND i.trashed=0 AND i.is_tombstone=0
              AND i.is_folder=1""",
        "shared drive file": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE i.team_drive_stable_id IS NOT NULL AND i.trashed=0 AND i.is_tombstone=0
              AND i.is_folder=0""",
        "google-native doc": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE i.mime_type LIKE 'application/vnd.google-apps.%'
              AND i.mime_type != 'application/vnd.google-apps.folder'
              AND i.trashed=0 AND i.is_tombstone=0""",
        "shared drive root": """
            SELECT id FROM items WHERE stable_id = team_drive_stable_id""",
        "shortcut": """
            SELECT i.id FROM shortcut_details s JOIN items i ON i.stable_id = s.shortcut_stable_id
            WHERE i.is_tombstone = 0""",
    }

    for label, sql in groups.items():
        rows = _sample(sql)
        if not rows:
            print(f"[ skip ] {label}: none present in this Drive")
            continue
        ok = missing = 0
        first_problem = ""
        for (cloud_id,) in rows:
            try:
                found = resolve(cloud_id)
            except ResolveError as exc:
                first_problem = first_problem or f"{cloud_id}: {exc}"
                missing += 1
                continue
            if found.path.exists():
                ok += 1
            else:
                missing += 1
                first_problem = first_problem or f"{found.path} does not exist on disk"
        check(f"{label} ({ok}/{len(rows)} exist on disk)", missing == 0, first_problem)


def test_names_missing_from_metadata() -> None:
    """Drive 135 leaves many folders without an `items` row: link and ID, but no name.

    On 2026-12-21 that was 106k of 146k items in one shared drive, and every one of them
    failed with 'Path walk left the known item tree'. The fixed-order samples above
    never hit them, because they take the lowest stable IDs, which still had rows. These
    sample at random from exactly the affected population, in every account.
    """
    print("\n== folder names missing from the metadata ==")
    groups = {
        "item under a folder with no row": """
            SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
            WHERE p.parent_stable_id NOT IN (SELECT stable_id FROM items)
              AND p.parent_stable_id IN (SELECT stable_id FROM stable_ids)
              AND i.trashed = 0 AND i.is_tombstone = 0""",
        "item with no row of its own": """
            SELECT s.cloud_id FROM stable_ids s
            JOIN stable_parents p ON p.item_stable_id = s.stable_id
            WHERE s.stable_id NOT IN (SELECT stable_id FROM items)""",
    }
    for account in account_dirs():
        for label, sql in groups.items():
            with closing(_read_only(account / "metadata_sqlite_db")) as db:
                rows = list(db.execute(sql + " ORDER BY random() LIMIT 6"))
            if not rows:
                print(f"[ skip ] {account.name} {label}: none present")
                continue
            ok = shared_with_me = 0
            problem = ""
            for (cloud_id,) in rows:
                try:
                    found = resolve(cloud_id)
                except ResolveError as exc:
                    # A shared-with-me item has no local location; saying so is right.
                    if "Shared with me" in str(exc):
                        shared_with_me += 1
                    else:
                        problem = problem or f"{cloud_id}: {exc}"
                    continue
                if found.path.exists():
                    ok += 1
                else:
                    problem = problem or f"{found.path} does not exist on disk"
            check(f"{account.name} {label} ({ok} found, {shared_with_me} shared-with-me, "
                  f"of {len(rows)})", not problem, problem[:160])


def test_orphans_fail_cleanly() -> None:
    print("\n== items with no local location ==")
    # NB: no `stable_id != team_drive_stable_id` here. That comparison is NULL, not true,
    # for every My Drive item, so it would silently match nothing. The IS NULL test
    # already excludes shared drive roots.
    rows = _sample("""
        SELECT id, local_title FROM items
        WHERE stable_id NOT IN (SELECT item_stable_id FROM stable_parents)
          AND is_tombstone = 0 AND team_drive_stable_id IS NULL
          AND stable_id > 200""", limit=4)
    if not rows:
        print("[ skip ] no shared-with-me orphans present")
        return
    for cloud_id, title in rows:
        try:
            found = resolve(cloud_id)
            # An orphan that resolves anyway means it really is reachable; only a
            # non-existent path is a bug.
            check(f"orphan {title!r}", found.path.exists(), f"claimed {found.path}")
        except ResolveError as exc:
            readable = "Shared with me" in str(exc) or "no local location" in str(exc)
            check(f"orphan {title!r} explained clearly", readable, str(exc)[:90])


def test_unknown_id() -> None:
    print("\n== unknown id ==")
    try:
        resolve("1ZZZnotarealdriveidZZZ00000000000")
        check("unknown ID rejected", False, "resolved something")
    except ResolveError as exc:
        check("unknown ID rejected", "not in the local metadata" in str(exc), str(exc)[:80])


def test_cli_contract() -> None:
    print("\n== CLI exit codes and output ==")
    rows = _sample("""
        SELECT i.id FROM items i JOIN stable_parents p ON p.item_stable_id = i.stable_id
        WHERE i.trashed=0 AND i.is_tombstone=0 AND i.is_folder=1""", limit=1)
    good = rows[0][0]

    check("--print on a real folder exits 0", main([good, "--print"]) == 0)
    check("--json on a real folder exits 0", main([good, "--json"]) == 0)
    check("unknown id exits 2", main(["1ZZZnotarealdriveidZZZ00000000000", "--print"]) == 2)
    check("unparseable target exits 2", main(["https://drive.google.com/", "--print"]) == 2)
    check("my-drive sentinel exits 0",
          main(["https://drive.google.com/drive/my-drive", "--print"]) == 0)


if __name__ == "__main__":
    test_id_extraction()
    test_environment()
    test_multiple_mounts()
    test_resolves_real_items()
    test_names_missing_from_metadata()
    test_orphans_fail_cleanly()
    test_unknown_id()
    test_cli_contract()

    print()
    if failures:
        print(f"{len(failures)} check(s) failed:")
        for name in failures:
            print(f"  - {name}")
        sys.exit(1)
    print("all checks passed")
