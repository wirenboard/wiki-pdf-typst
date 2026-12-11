"""MediaWiki API client for bot operations (login, upload, page queries)."""

import re
from lib.fetcher import make_session

DEFAULT_API_URL = "https://wiki.wirenboard.com/wiki/api.php"

# How the wiki reports that an upload matched the stored version exactly. This is an
# error, not a warning: LocalFile::upload() fails the operation outright once the
# hashes match, so ignorewarnings never comes into it and there is no second form to
# read. The upload warning for an unchanged file is a different thing entirely, keyed
# "nochange", and is unreachable here because ignorewarnings is always set.
NO_CHANGE_CODE = "fileexists-no-change"

# The upload comment is a contract between three places: wiki_publish.py writes it,
# get_file_state() reads the source revision back out of it, and wiki_trim_history.py
# treats it as proof that a stored version is ours and may be deleted. Reword it in
# one of those places alone and the trimmer silently decides nothing on the wiki
# belongs to this generator -- a cleanup that cleans nothing and still reports
# success. So the text lives here once and the three of them build it from this.
BOT_UPLOAD_MARKER = "Auto-generated from revision"
BOT_REPO_URL = "https://github.com/wirenboard/wiki-pdf-typst"
# Deliberately stricter than the marker alone: a free-text upload summary is
# something any wiki user can write, and this one decides what may be deleted.
BOT_UPLOAD_COMMENT_RE = re.compile(
    rf"^{re.escape(BOT_UPLOAD_MARKER)} (\d+)\. {re.escape(BOT_REPO_URL)}$")
# MediaWiki stores a superseded version under <14-digit timestamp>!<name>.
ARCHIVE_NAME_RE = re.compile(r"^\d{14}!.+")


def bot_upload_comment(revid: str | int) -> str:
    """The comment this generator puts on every file it uploads."""
    return f"{BOT_UPLOAD_MARKER} {revid}. {BOT_REPO_URL}"


def upload_is_no_change(result: dict) -> bool:
    """True when the wiki kept the stored file because the upload matched it byte for byte."""
    return result.get("error", {}).get("code") == NO_CHANGE_CODE


class WikiBot:
    """Authenticated MediaWiki bot session."""

    def __init__(self, api_url: str = DEFAULT_API_URL):
        self.api_url = api_url
        self.session = make_session()
        self._csrf_token: str | None = None

    def login(self, username: str, password: str):
        """Two-step MediaWiki bot login."""
        # Step 1: get login token
        resp = self.session.get(self.api_url, params={
            "action": "query", "meta": "tokens",
            "type": "login", "format": "json",
        }, timeout=15)
        resp.raise_for_status()
        token = resp.json()["query"]["tokens"]["logintoken"]

        # Step 2: login with token
        resp = self.session.post(self.api_url, data={
            "action": "login", "lgname": username, "lgpassword": password,
            "lgtoken": token, "format": "json",
        }, timeout=15)
        resp.raise_for_status()
        result = resp.json()["login"]["result"]
        if result != "Success":
            raise RuntimeError(f"Login failed: {result}")
        self._csrf_token = None  # tokens are per-session; this is a new one

    def get_csrf_token(self, refresh: bool = False) -> str:
        """A CSRF token for write operations, fetched once and kept.

        The token is constant for the login session. Asking for a fresh one before
        every write doubled the request count of the history trim, which deletes
        versions one at a time and can have thousands to get through, against a wiki
        that has already throttled this bot for asking too often.
        """
        if self._csrf_token is None or refresh:
            resp = self.session.get(self.api_url, params={
                "action": "query", "meta": "tokens",
                "type": "csrf", "format": "json",
            }, timeout=15)
            resp.raise_for_status()
            self._csrf_token = resp.json()["query"]["tokens"]["csrftoken"]
        return self._csrf_token

    def get_content_language(self) -> str:
        """The wiki's own content language code, e.g. "ru"."""
        resp = self.session.get(self.api_url, params={
            "action": "query", "meta": "siteinfo",
            "siprop": "general", "format": "json",
        }, timeout=15)
        resp.raise_for_status()
        return resp.json()["query"]["general"]["lang"]

    def get_pages_with_template(self, template_title: str,
                                namespace: int = 0) -> list[str]:
        """Query all pages in a namespace transcluding a given template."""
        pages = []
        params = {
            "action": "query", "list": "embeddedin",
            "eititle": template_title, "eilimit": "500",
            "einamespace": str(namespace),
            "format": "json",
        }
        while True:
            resp = self.session.get(self.api_url, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for page in data["query"]["embeddedin"]:
                pages.append(page["title"])
            if "continue" in data:
                params["eicontinue"] = data["continue"]["eicontinue"]
            else:
                break
        return pages

    def upload_file(self, filename: str, file_path: str, comment: str = "") -> dict:
        """Upload a file to the wiki.

        An upload identical to the stored version is refused with
        fileexists-no-change. The wiki already holds what we wanted it to hold, so
        that comes back as a result to inspect, not as a raised failure.
        """
        token = self.get_csrf_token()
        with open(file_path, "rb") as f:
            resp = self.session.post(self.api_url, data={
                "action": "upload", "filename": filename,
                "comment": comment or "Auto-generated PDF manual",
                "ignorewarnings": "1", "format": "json",
                "token": token,
            }, files={"file": (filename, f)}, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data and not upload_is_no_change(data):
            raise RuntimeError(f"Upload failed: {data['error']['info']}")
        return data

    def get_all_pages(self, namespace: int = 0) -> list[str]:
        """Get all pages in a namespace."""
        pages = []
        params = {
            "action": "query", "list": "allpages",
            "apnamespace": str(namespace), "aplimit": "500",
            "format": "json",
        }
        while True:
            resp = self.session.get(self.api_url, params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for page in data["query"]["allpages"]:
                pages.append(page["title"])
            if "continue" in data:
                params["apcontinue"] = data["continue"]["apcontinue"]
            else:
                break
        return pages

    def page_has_text(self, page_title: str, search_text: str) -> bool:
        """Check if a page's raw wikitext contains a string."""
        resp = self.session.get(self.api_url, params={
            "action": "query", "titles": page_title,
            "prop": "revisions", "rvprop": "content",
            "rvslots": "main", "format": "json",
        }, timeout=30)
        resp.raise_for_status()
        pages = resp.json()["query"]["pages"]
        page = next(iter(pages.values()))
        if "revisions" not in page:
            return False
        content = page["revisions"][0]["slots"]["main"]["*"]
        return search_text in content

    def get_page_revisions(self, titles: list[str]) -> dict[str, str | None]:
        """Batch-fetch current revision IDs for multiple pages."""
        results = {t: None for t in titles}
        for i in range(0, len(titles), 50):
            batch = titles[i:i+50]
            resp = self.session.get(self.api_url, params={
                "action": "query", "titles": "|".join(batch),
                "prop": "revisions", "rvprop": "ids",
                "format": "json",
            }, timeout=30)
            resp.raise_for_status()
            for page in resp.json()["query"]["pages"].values():
                title = page.get("title", "")
                if "revisions" in page:
                    results[title] = str(page["revisions"][0]["revid"])
        return results

    def _imageinfo(self, filenames: list[str], iiprop: str):
        """Yield (requested filename, imageinfo of current version) for files that exist."""
        # Build a lookup: normalized name -> original filename
        norm_lookup = {f.replace("_", " "): f for f in filenames}
        titles = [f"File:{f}" for f in filenames]
        for i in range(0, len(titles), 50):
            batch = titles[i:i+50]
            resp = self.session.get(self.api_url, params={
                "action": "query", "titles": "|".join(batch),
                "prop": "imageinfo", "iiprop": iiprop,
                "format": "json",
            }, timeout=30)
            resp.raise_for_status()
            for page in resp.json()["query"]["pages"].values():
                title = page.get("title", "")
                # Strip namespace prefix (File: / Файл:) and match back
                fname = title.split(":", 1)[-1] if ":" in title else title
                original = norm_lookup.get(fname) or norm_lookup.get(fname.replace(" ", "_"))
                if original and "imageinfo" in page:
                    yield original, page["imageinfo"][0]

    def get_file_state(self, filenames: list[str]) -> dict[str, dict[str, str | None]]:
        """Batch-fetch what is stored for each file: source revision id and SHA-1.

        The revision id is read back from the upload comment, the SHA-1 comes as hex,
        directly comparable with hashlib. Both live in the same imageinfo record, so
        they are asked for together rather than in two passes over the same titles.
        """
        results = {f: {"revid": None, "sha1": None} for f in filenames}
        for name, info in self._imageinfo(filenames, "comment|sha1"):
            m = re.search(rf"{re.escape(BOT_UPLOAD_MARKER)} (\d+)", info.get("comment", ""))
            results[name] = {"revid": m.group(1) if m else None, "sha1": info.get("sha1")}
        return results

    def get_user_rights(self) -> set[str]:
        """The rights the logged-in account actually holds on this wiki."""
        resp = self.session.get(self.api_url, params={
            "action": "query", "meta": "userinfo",
            "uiprop": "rights", "format": "json",
        }, timeout=15)
        resp.raise_for_status()
        return set(resp.json()["query"]["userinfo"].get("rights", []))

    def list_all_files(self, extension: str | None = None) -> list[dict]:
        """The name of every file on the wiki, in the API's own order, by name.

        With `extension`, only the files whose name ends with it. Nothing but the
        name is asked for: the only caller wants a list of titles to look up, and
        this walks the entire wiki, not just the matching files.
        """
        files = []
        params = {
            "action": "query", "list": "allimages", "ailimit": "500",
            "format": "json",
        }
        while True:
            resp = self.session.get(self.api_url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            files.extend(data["query"]["allimages"])
            if "continue" not in data:
                break
            params["aicontinue"] = data["continue"]["aicontinue"]
        if extension:
            files = [f for f in files if f["name"].lower().endswith(extension.lower())]
        return files

    def get_file_versions(self, filename: str) -> list[dict]:
        """Every stored version of one file, newest first.

        The current version is the only one without an archivename; the others carry
        the name their bytes live under in the archive, which is what action=delete
        needs to single one of them out. iilimit caps at 500 even for a bot, and a
        runaway upload loop can leave more than that, so the continuation is followed.
        """
        versions = []
        params = {
            "action": "query", "titles": f"File:{filename}",
            "prop": "imageinfo", "iilimit": "max", "format": "json",
            # user and comment together say whether a version is this generator's
            # and may be deleted; archivename is how one is named to the wiki.
            "iiprop": "timestamp|user|size|comment|archivename",
        }
        seen = set()
        while True:
            resp = self.session.get(self.api_url, params=params, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            page = next(iter(data["query"]["pages"].values()))
            for version in page.get("imageinfo", []):
                # The continuation is by timestamp, not by an opaque cursor, and
                # the boundary version comes back a second time.
                key = version.get("archivename") or version["timestamp"]
                if key not in seen:
                    seen.add(key)
                    versions.append(version)
            if "continue" not in data:
                break
            # Whatever the module names its continuation parameter -- iistart here,
            # not the iicontinue the other list modules use.
            params.update(data["continue"])
        return sorted(versions, key=lambda v: v["timestamp"], reverse=True)

    def delete_old_file_version(self, filename: str, archivename: str,
                                reason: str = "") -> dict:
        """Delete one superseded version of a file, leaving the file itself in place.

        This is the oldimage form of action=delete: the page and its current version
        are untouched. The bytes are not freed by this call -- the version moves to
        the filearchive, where it stays until a wiki administrator runs
        deleteArchivedFiles.php. Without that second step nothing is reclaimed.
        """
        # MediaWiki's action=delete tests oldimage for truthiness, and an empty one
        # does not fail: it falls through to deleting the file page with every
        # version on it, current included, and answers exactly like a success. The
        # only caller cannot produce one, but this is a library method pointed at a
        # production wiki, so it refuses rather than trusts.
        if not archivename or not ARCHIVE_NAME_RE.match(archivename):
            raise ValueError(
                f"refusing to delete a version of File:{filename}: "
                f"{archivename!r} is not an archived version's name, and the wiki "
                f"would read that as 'delete the whole file'")
        for attempt in (1, 2):
            resp = self.session.post(self.api_url, data={
                "action": "delete", "title": f"File:{filename}",
                "oldimage": archivename, "format": "json",
                "reason": reason or "Superseded auto-generated version",
                "token": self.get_csrf_token(refresh=attempt == 2),
            }, timeout=60)
            resp.raise_for_status()
            data = resp.json()
            if data.get("error", {}).get("code") == "badtoken" and attempt == 1:
                continue  # the kept token went stale; fetch a new one and retry once
            if "error" in data:
                raise RuntimeError(
                    f"Delete failed: {data['error'].get('info', data['error'])}")
            return data

    def edit_page(self, title: str, text: str, summary: str = "",
                  createonly: bool = False) -> dict:
        """Create or edit a wiki page; createonly fails if it already exists."""
        token = self.get_csrf_token()
        params = {
            "action": "edit", "title": title,
            "text": text, "summary": summary or "Auto-created",
            "format": "json", "token": token,
        }
        if createonly:
            params["createonly"] = "1"
        resp = self.session.post(self.api_url, data=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"Edit failed: {data['error']['info']}")
        return data
