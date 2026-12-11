#!/usr/bin/env python3
"""Delete the superseded versions of the PDFs this generator uploads.

MediaWiki never discards a file it replaces: every upload appends a version and the
old bytes stay on disk forever. This generator re-uploads a PDF whenever the
rendering of its page changes, so by 2026-12-11 the 498 PDFs on wiki.wirenboard.com
held 1.9 GiB of current versions against 24.3 GiB of superseded ones, growing by
roughly 3 GiB a month. The wiki is running out of space, and 93 per cent of what the
PDFs occupy is history nobody reads.

A few versions are still worth keeping: if a night's rebuild renders a page wrong,
the previous PDF can be restored from the file's own history page. Hence --keep.

Deleting the wrong thing here cannot be undone from this side, so three independent
conditions must all hold before a version is touched:

  * the file's name is one this generator can produce at all -- sanitize_filename()
    in wiki_publish.py always ends it with _manual.pdf;
  * the version was uploaded by the generator's own account, which is the one
    this script logs in as unless --uploader names a different one; and
  * its upload comment is this generator's, matched whole -- marker, revision
    number and repository URL -- not by a substring anyone could type.

Everything else survives, counted against --keep like any other version: the current
version (which has no archive name and so cannot be addressed at all), a version
someone uploaded by hand, a file this generator never touched.

Even then, deleting frees no disk by itself. The version moves into the filearchive
and the bytes sit in the archive directory until a wiki administrator runs
    php maintenance/deleteArchivedFiles.php
Without that second step this script only changes the wiki's bookkeeping.
"""

import argparse
import getpass
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from lib.wiki_api import BOT_UPLOAD_COMMENT_RE, WikiBot

BOT_USER = os.environ.get("WIKI_BOT_USER", "")
BOT_PASS = os.environ.get("WIKI_BOT_PASS", "")

# What sanitize_filename() in wiki_publish.py appends to every page name it uploads.
UPLOAD_NAME_SUFFIX = "_manual.pdf"
# Threads for the read-only version queries. The wiki exempts logged-in callers from
# its rate limit, but a few hundred queries at full tilt is still rude.
_QUERY_WORKERS = 4
MIB = 1 << 20


def uploader_name(login_name: str) -> str:
    """The wiki account a bot password acts as.

    A bot password logs in as "User@BotName" but everything it does is attributed to
    plain "User", which is the name that comes back in a file version's record.
    """
    return login_name.split("@")[0]


def is_bot_version(version: dict, uploader: str) -> bool:
    """True when this version of the file was uploaded by this generator.

    An upload comment is free text that any wiki user with upload rights can write,
    so it is not trusted on its own: the uploading account has to match as well.
    Being wrong in this direction only means a version is kept.
    """
    return (version.get("user") == uploader
            and BOT_UPLOAD_COMMENT_RE.match(version.get("comment") or "") is not None)


def is_generated_name(filename: str) -> bool:
    """True when the name is one this generator could have produced."""
    return filename.endswith(UPLOAD_NAME_SUFFIX)


def plan_for_file(versions: list[dict], keep: int, uploader: str) -> list[dict]:
    """The versions to delete: ours, past the newest `keep`, and addressable.

    Versions arrive newest first. Anything in the kept head is left alone whoever
    uploaded it, so a hand-made version occupies a slot rather than being skipped
    over. Past the head, only this generator's own uploads go, and only those with
    an archive name -- the current version has none, which is what makes it
    impossible to delete by this route.
    """
    return [v for v in versions[keep:]
            if is_bot_version(v, uploader) and v.get("archivename")]


def main():
    parser = argparse.ArgumentParser(
        description="Delete superseded versions of the PDFs this generator uploads")
    parser.add_argument("--keep", type=int, default=3, metavar="N",
                        help="Versions to keep per file, current one included "
                             "(default: 3)")
    parser.add_argument("--apply", action="store_true",
                        help="Actually delete. Without it nothing is written and the "
                             "run only reports what it would remove")
    parser.add_argument("--files-from", metavar="FILE",
                        help="Trim only the upload names listed in this file, one per "
                             "line, instead of sweeping every PDF on the wiki")
    parser.add_argument("--max-deletions", type=int, metavar="N",
                        help="Stop after N deletions and report the rest as still "
                             "pending. Keeps a run inside a CI job's time budget")
    parser.add_argument("--uploader", metavar="NAME",
                        help="Whose uploads count as the generator's. Defaults to "
                             "the account logged in, which is right while one "
                             "account does both. Name the generator's account to "
                             "clean up after it from another one: deleting takes "
                             "the delete right, not authorship")
    args = parser.parse_args()

    if args.keep < 1:
        sys.exit("--keep must be at least 1: the current version cannot be deleted.")
    if not BOT_USER:
        sys.exit("Error: set WIKI_BOT_USER to a bot password's name, User@BotName")
    password = BOT_PASS
    if not password:
        # Run by hand, the password is typed rather than exported, where it would
        # outlive the command in the shell's history.
        if not sys.stdin.isatty():
            sys.exit("Error: set WIKI_BOT_PASS, or run this where a password can "
                     "be typed in")
        password = getpass.getpass(f"Bot password for {BOT_USER}: ")

    bot = WikiBot()
    print("Logging in...", file=sys.stderr)
    bot.login(BOT_USER, password)
    account = uploader_name(BOT_USER)
    uploader = args.uploader or account
    if uploader != account:
        print(f"Signed in as {account}, trimming what {uploader} uploaded.",
              file=sys.stderr)

    # Checked up front rather than discovered on the first of several thousand POSTs:
    # without the delete right every one of them fails the same way.
    if args.apply and "delete" not in bot.get_user_rights():
        sys.exit(f"Error: {account} has no 'delete' right here, so no version can "
                 f"be removed. A bot password only carries the rights whose grants "
                 f"are ticked for it, so check that first, at Special:BotPasswords "
                 f"on the account the password belongs to.")

    if args.files_from:
        with open(args.files_from) as f:
            names = [line.strip() for line in f if line.strip()]
    else:
        print("Listing PDFs on the wiki...", file=sys.stderr)
        names = [f["name"] for f in bot.list_all_files(".pdf")]
    skipped_names = [n for n in names if not is_generated_name(n)]
    names = [n for n in names if is_generated_name(n)]
    if skipped_names:
        print(f"Skipping {len(skipped_names)} file(s) this generator cannot have "
              f"made.", file=sys.stderr)
    if not names:
        print("No files to inspect.", file=sys.stderr)
        return
    print(f"Reading the history of {len(names)} file(s)...", file=sys.stderr)

    # One unreachable file must not throw away the work done for all the others:
    # over a full sweep that is several minutes of queries.
    histories, unreadable = {}, []
    with ThreadPoolExecutor(max_workers=_QUERY_WORKERS) as pool:
        futures = {pool.submit(bot.get_file_versions, name): name for name in names}
        for future, name in futures.items():
            try:
                histories[name] = future.result()
            except Exception as e:
                unreadable.append(name)
                print(f"  could not read {name}: {str(e).splitlines()[0][:150]}",
                      file=sys.stderr)

    plans = []
    for name, versions in histories.items():
        doomed = plan_for_file(versions, args.keep, uploader)
        if doomed:
            plans.append((name, len(versions), doomed,
                          sum(v["size"] for v in doomed)))
    plans.sort(key=lambda p: p[3], reverse=True)

    if not plans:
        print("Nothing to trim.", file=sys.stderr)
        return

    # The plan is the payload of a run without --apply, so it goes to stdout and can
    # be redirected to a file for review, the way wiki_publish.py --dry-run does.
    for name, held, doomed, freed in plans:
        print(f"  {len(doomed):4d} of {held:4d} versions, {freed / MIB:8.1f} MiB  {name}")
    total_versions = sum(len(p[2]) for p in plans)
    total_bytes = sum(p[3] for p in plans)
    verb = "Deleting" if args.apply else "Would delete"
    print(f"\n{verb} {total_versions} version(s) of {len(plans)} file(s), "
          f"{total_bytes / MIB:.0f} MiB.")

    if not args.apply:
        print("Dry run: nothing was changed. Pass --apply to delete.", file=sys.stderr)
        return

    deleted = failed = 0
    reason = (f"Superseded auto-generated version, keeping the newest {args.keep}. "
              f"https://github.com/wirenboard/wiki-pdf-typst")
    for name, _, doomed, _ in plans:
        if args.max_deletions is not None and deleted + failed >= args.max_deletions:
            break
        done = 0
        for version in doomed:
            if args.max_deletions is not None and deleted + failed >= args.max_deletions:
                break
            try:
                bot.delete_old_file_version(name, version["archivename"], reason)
                deleted += 1
                done += 1
            except Exception as e:
                failed += 1
                print(f"  FAILED {name} {version['timestamp']}: "
                      f"{str(e).splitlines()[0][:150]}", file=sys.stderr)
        print(f"  {name}: {done} of {len(doomed)} removed", file=sys.stderr, flush=True)

    remaining = total_versions - deleted - failed
    print(f"\n=== Trimmed {deleted} version(s), {failed} failed, "
          f"{remaining} left for the next run ===", file=sys.stderr)
    if unreadable:
        print(f"{len(unreadable)} file(s) could not be read and were not trimmed.",
              file=sys.stderr)
    print("The bytes are in the filearchive now, not gone. A wiki administrator has "
          "to run maintenance/deleteArchivedFiles.php to reclaim the disk.",
          file=sys.stderr)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
