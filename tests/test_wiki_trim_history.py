"""What may and may not be deleted from the wiki's file history.

These two functions are all that stands between a nightly cron job and
action=delete on wiki.wirenboard.com, and a wrong answer here is not a failed run
but somebody else's uploads gone. They are pure functions over the dicts the API
returns, so they are tested directly, without a wiki.
"""

import pytest

from lib.wiki_api import bot_upload_comment
from wiki_trim_history import (is_bot_version, is_generated_name, plan_for_file,
                               uploader_name)

BOT = "EvgenyBoger"


def version(timestamp, comment=None, user=BOT, archived=True, size=1 << 20):
    """One entry as prop=imageinfo returns it."""
    v = {"timestamp": timestamp, "user": user, "size": size,
         "comment": bot_upload_comment(1234) if comment is None else comment}
    if archived:
        v["archivename"] = timestamp.replace("-", "").replace(":", "")[:14] + "!f.pdf"
    return v


def test_uploader_name_strips_the_bot_password_suffix():
    # A bot password logs in as User@BotName but uploads are attributed to User.
    assert uploader_name("EvgenyBoger@PdfUploader") == "EvgenyBoger"
    assert uploader_name("EvgenyBoger") == "EvgenyBoger"


def test_is_bot_version_accepts_exactly_what_the_publisher_writes():
    # The one case that must keep working: the comment wiki_publish.py builds.
    assert is_bot_version(version("2026-12-05", bot_upload_comment(99)), BOT)


@pytest.mark.parametrize("comment", [
    None,                                        # missing key
    "",
    "Auto-generated from revision 7",            # marker alone, no repository
    "Auto-generated from revision. https://github.com/wirenboard/wiki-pdf-typst",
    "see Auto-generated from revision 7. https://github.com/wirenboard/wiki-pdf-typst",
    "Reverted to an earlier version",
])
def test_is_bot_version_rejects_anything_but_the_whole_comment(comment):
    # The comment is free text any wiki user can write, so a substring is not proof.
    v = version("2026-12-05")
    if comment is None:
        del v["comment"]
    else:
        v["comment"] = comment
    assert not is_bot_version(v, BOT)


def test_is_bot_version_rejects_a_comment_revision_deleted_to_none():
    v = version("2026-12-05")
    v["comment"] = None
    assert not is_bot_version(v, BOT)


def test_is_bot_version_rejects_another_uploader():
    # Even with our exact comment: the account is the part nobody else can forge.
    assert not is_bot_version(version("2026-12-05", user="SomeoneElse"), BOT)


@pytest.mark.parametrize("name,ours", [
    ("WB-MAP12E_Multi-channel_Modbus_Power_Meter_manual.pdf", True),
    ("Scan_of_a_datasheet.pdf", False),
    ("WB-MAP12E_manual.pdf.bak", False),
    ("_manual.pdf", True),
])
def test_is_generated_name(name, ours):
    assert is_generated_name(name) is ours


def test_plan_keeps_the_newest_versions_and_deletes_the_rest():
    versions = [version(f"2026-12-0{d}") for d in (5, 4, 3, 2, 1)]
    doomed = plan_for_file(versions, 3, BOT)
    assert [v["timestamp"] for v in doomed] == ["2026-12-02", "2026-12-01"]


def test_plan_with_keep_one_leaves_only_the_current_version():
    versions = [version("2026-12-05", archived=False), version("2026-12-04"),
                version("2026-12-03")]
    doomed = plan_for_file(versions, 1, BOT)
    assert [v["timestamp"] for v in doomed] == ["2026-12-04", "2026-12-03"]


def test_plan_never_returns_the_current_version():
    # It has no archive name, and an empty one tells the wiki to delete the file
    # itself with every version on it.
    versions = [version("2026-12-05", archived=False)]
    assert plan_for_file(versions, 1, BOT) == []
    assert all(v.get("archivename")
               for v in plan_for_file([version("2026-12-05", archived=False),
                                       version("2026-12-04")], 1, BOT))


def test_plan_with_keep_beyond_the_history_deletes_nothing():
    versions = [version("2026-12-05"), version("2026-12-04")]
    assert plan_for_file(versions, 3, BOT) == []
    assert plan_for_file(versions, 99, BOT) == []


def test_a_hand_made_version_in_the_head_takes_a_slot():
    # Kept because it is in the newest three, not because of who uploaded it --
    # so only one of our own versions falls past the head.
    versions = [version("2026-12-05"),
                version("2026-12-04", comment="fixed the table by hand",
                        user="SomeoneElse"),
                version("2026-12-03"),
                version("2026-12-02")]
    doomed = plan_for_file(versions, 3, BOT)
    assert [v["timestamp"] for v in doomed] == ["2026-12-02"]


def test_a_hand_made_version_past_the_head_survives():
    versions = [version("2026-12-05"), version("2026-12-04"), version("2026-12-03"),
                version("2026-12-02", comment="fixed the table by hand",
                        user="SomeoneElse"),
                version("2026-12-01")]
    doomed = plan_for_file(versions, 3, BOT)
    assert [v["timestamp"] for v in doomed] == ["2026-12-01"]


def test_a_file_we_never_uploaded_is_left_alone():
    versions = [version(f"2026-12-0{d}", comment="scanned datasheet",
                        user="SomeoneElse") for d in (5, 4, 3, 2, 1)]
    assert plan_for_file(versions, 3, BOT) == []


def test_one_account_can_clean_up_after_another():
    # --uploader: the deleting account and the uploading account need not be the
    # same. Deleting takes the delete right, not authorship.
    versions = [version(f"2026-12-0{d}", user="EvgenyBoger") for d in (5, 4, 3, 2, 1)]
    assert len(plan_for_file(versions, 3, "EvgenyBoger")) == 2
    # ...and naming the wrong account deletes nothing rather than the wrong thing.
    assert plan_for_file(versions, 3, "DenisNikolaev") == []
