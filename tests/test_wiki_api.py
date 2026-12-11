"""The guard on the one API call in this project that cannot be undone."""

import pytest

from lib.wiki_api import WikiBot, bot_upload_comment, BOT_UPLOAD_COMMENT_RE


@pytest.mark.parametrize("archivename", [
    "", None, "0",
    "WB-MAP12E_manual.pdf",          # a plain file name, no timestamp
    "2026120407233!f.pdf",           # 13 digits, one short
    "!f.pdf",
])
def test_delete_old_file_version_refuses_a_name_that_is_not_an_archived_version(
        archivename):
    # MediaWiki reads a falsy oldimage as "delete the file page and every version
    # on it" and answers like a success, so the refusal happens here, before the
    # request is built. No network: the ValueError comes first.
    bot = WikiBot()
    with pytest.raises(ValueError, match="refusing to delete"):
        bot.delete_old_file_version("WB-MAP12E_manual.pdf", archivename)


def test_the_upload_comment_matches_the_pattern_that_authorises_deleting_it():
    # The producer and the consumer of the comment live in different files; this
    # is what keeps them in step.
    m = BOT_UPLOAD_COMMENT_RE.match(bot_upload_comment(100393))
    assert m and m.group(1) == "100393"
