"""Wiki API client and image downloader."""

import hashlib
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, unquote, urlparse, parse_qs

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
import urllib3
from urllib3.util.retry import Retry

# Certificates are checked. They were not, for environments with self-signed or
# missing CA certs, which also meant nobody on the path between a runner and the
# wiki had to be who they claimed: the bot's password goes over this session, and
# so now does deleting file versions, with every safety decision the trimmer makes
# read back over the same connection. wiki.wirenboard.com presents a valid
# certificate; set WIKI_VERIFY_SSL=0 for a staging wiki that does not.
VERIFY_SSL = os.environ.get("WIKI_VERIFY_SSL", "1") != "0"
if not VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Say who is calling. A shared wiki has to be able to tell this generator apart
# from a scraper when it decides whom to throttle, and whoever reads the access
# log should be able to find the code behind the requests.
USER_AGENT = "wiki-pdf-typst (+https://github.com/wirenboard/wiki-pdf-typst)"

# A full rebuild walks ~100 pages, and every page costs several API calls plus
# one request per image. The wiki started answering 429 to that burst in
# November 2026, which failed about half the pages of every nightly run: the
# generator had no retries, so a throttled request simply lost its page.
# Downloading fewer images at once lowers the peak; backing off on 429 and 503
# turns the rest into a wait instead of a failure. Retry-After is honoured when
# the server sends one, otherwise the delay doubles: 2, 4, 8, 16, 32 seconds.
_MAX_IMAGE_WORKERS = 4
_RETRY = Retry(
    total=5,
    backoff_factor=2,
    status_forcelist=(429, 503),
    # POST included on purpose: login, edit and upload all go by POST, and a
    # throttled one never reached the wiki. An upload that did get through
    # before the 429 is caught by the file-exists-no-change path in wiki_api.
    allowed_methods=frozenset({"GET", "HEAD", "POST"}),
    respect_retry_after_header=True,
    raise_on_status=False,
)


def make_session() -> requests.Session:
    """A requests session that identifies itself and waits out throttling."""
    session = requests.Session()
    session.verify = VERIFY_SSL
    session.headers["User-Agent"] = USER_AGENT
    adapter = HTTPAdapter(max_retries=_RETRY)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


# Module-level calls share one session, so they share its retries and keep the
# connection pool warm instead of opening a socket per image. Anonymous by
# default -- use_session() replaces it with the bot's once something has logged
# in, which matters: the wiki rate-limits anonymous callers and nobody else.
SESSION = make_session()


def use_session(session: requests.Session) -> None:
    """Fetch pages and images through an already authenticated session.

    The wiki throttles anonymous requests only, so every call made here with no
    cookie counts against that limit even when the process is logged in
    elsewhere. Call this after login and the whole generator speaks as the bot.
    """
    global SESSION
    SESSION = session

# Namespaces whose pages are never inlined as article content, by canonical name.
# Which namespaces to skip is a deliberate choice; how they are spelled is not, so the
# spellings are resolved from the wiki — see _skip_prefixes(). Content namespaces such
# as Wbincludes stay inlinable: errata blocks are pulled in that way.
_SKIP_NAMESPACES = ("Special", "Media", "File", "User", "Category", "Template")

# Used only when the wiki cannot be asked for the spellings.
_SKIP_PREFIXES = ("Special:", "Файл:", "File:", "User:", "Участник:",
                  "Category:", "Категория:", "Template:", "Шаблон:")

_NS_PREFIX_CACHE: dict[str, tuple[str, ...]] = {}


def fetch_page(base_url: str, page_name: str) -> dict:
    """Fetch parsed HTML, display title, and revision info from MediaWiki API.

    Returns dict with keys: html, title, revid, revtimestamp.
    """
    api_url = f"{base_url}/wiki/api.php"
    params = {
        "action": "parse",
        "page": page_name,
        "prop": "text|displaytitle|revid",
        "format": "json",
        "redirects": 1,
    }
    resp = SESSION.get(api_url, params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    if "error" in data:
        raise RuntimeError(f"MediaWiki API error: {data['error']['info']}")

    html = data["parse"]["text"]["*"]
    title = data["parse"]["displaytitle"]
    title = re.sub(r"<[^>]+>", "", title)
    revid = data["parse"].get("revid", "")

    # Fetch revision timestamp
    revtimestamp = ""
    if revid:
        params2 = {
            "action": "query",
            "revids": revid,
            "prop": "revisions",
            "rvprop": "timestamp",
            "format": "json",
        }
        resp2 = SESSION.get(api_url, params=params2, timeout=15)
        if resp2.ok:
            pages = resp2.json().get("query", {}).get("pages", {})
            for page_data in pages.values():
                revs = page_data.get("revisions", [])
                if revs:
                    revtimestamp = revs[0].get("timestamp", "")

    return {"html": html, "title": title, "revid": revid, "revtimestamp": revtimestamp}


def _skip_prefixes(base_url: str) -> tuple[str, ...]:
    """Every spelling of the _SKIP_NAMESPACES prefixes that this wiki accepts.

    Asked once per run rather than listed by hand: each namespace has a canonical name,
    a localized one and often aliases — Special is also Служебная, File is also Файл and
    Изображение — and a link may use any of them.
    """
    if base_url not in _NS_PREFIX_CACHE:
        try:
            resp = SESSION.get(f"{base_url}/wiki/api.php", params={
                "action": "query", "meta": "siteinfo",
                "siprop": "namespaces|namespacealiases", "format": "json",
            }, timeout=15, verify=VERIFY_SSL)
            resp.raise_for_status()
            data = resp.json()["query"]
            skip_ids = {ns["id"] for ns in data["namespaces"].values()
                        if ns.get("canonical") in _SKIP_NAMESPACES}
            prefixes = {f"{ns[key]}:" for ns in data["namespaces"].values()
                        if ns["id"] in skip_ids
                        for key in ("*", "canonical") if ns.get(key)}
            prefixes |= {f"{alias['*']}:" for alias in data.get("namespacealiases", [])
                         if alias["id"] in skip_ids and alias.get("*")}
        except Exception as e:
            print(f"  Warning: namespace names unavailable ({e}); using fallback",
                  file=sys.stderr, flush=True)
            prefixes = set(_SKIP_PREFIXES)
        _NS_PREFIX_CACHE[base_url] = tuple(prefixes)
    return _NS_PREFIX_CACHE[base_url]


def _href_to_page(href: str, base_url: str) -> str | None:
    """Article title an internal wiki link points at, or None if it is not one.

    Links come in two shapes: /wiki/Page_Name and /wiki/index.php?title=Page_Name&...
    Approved Revs rewrites image links into the second shape, and both percent-encode
    non-ASCII titles. Matching namespace prefixes against the raw href therefore let
    File: and Служебная: links through as articles, and the href was then handed to the
    API as a page title, which it rejected as a bad title.
    """
    if not href.startswith("/wiki/"):
        return None
    parsed = urlparse(href)
    query = parse_qs(parsed.query)
    if "title" in query:
        # Any parameter besides title= addresses a view of the page, not the page:
        # action=edit, oldid=, filetimestamp= and so on.
        if set(query) - {"title"}:
            return None
        title = query["title"][0]
    elif parsed.query:
        return None
    else:
        path = unquote(parsed.path)
        marker = "/wiki/index.php/" if "/wiki/index.php/" in path else "/wiki/"
        title = path.split(marker, 1)[1]
    title = title.strip()
    if not title or any(title.startswith(p) for p in _skip_prefixes(base_url)):
        return None
    return title


def _inline_anchor(page: str) -> str:
    """Label for the section a page was inlined into.

    A hash, not the title: the label has to survive Typst's identifier rules and
    the converter's own sanitisation, and page titles are Cyrillic as often as not.
    """
    return "inlined-" + hashlib.sha1(page.encode("utf-8")).hexdigest()[:8]


def inline_link_sections(html: str, base_url: str) -> str:
    """Replace sections that only contain a link to another wiki page
    with the content of that page."""
    soup = BeautifulSoup(html, "html.parser")
    changed = False
    inlined_pages = set()

    for heading in soup.find_all(["h2", "h3"]):
        # Collect content nodes until next heading of same or higher level
        content_nodes = []
        sib = heading.next_sibling
        while sib:
            if hasattr(sib, "name") and sib.name in ("h2", "h3") and int(sib.name[1]) <= int(heading.name[1]):
                break
            if hasattr(sib, "name") and sib.name:
                content_nodes.append(sib)
            sib = sib.next_sibling

        # Check if section is just a single link to a wiki page
        if not content_nodes:
            continue
        text = " ".join(n.get_text().strip() for n in content_nodes).strip()
        if len(text) > 200:
            continue

        links = []
        for n in content_nodes:
            if hasattr(n, "find_all"):
                for a in n.find_all("a"):
                    page = _href_to_page(a.get("href", "") or "", base_url)
                    if page:
                        links.append(page)

        if len(links) != 1:
            continue
        # This section has exactly one internal wiki link — inline it
        linked_page = links[0]
        print(f"  Inlining: {linked_page}", file=sys.stderr, flush=True)
        try:
            page_data = fetch_page(base_url, linked_page)
            sub_html = page_data["html"]
        except Exception as e:
            print(f"  Warning: failed to fetch {linked_page}: {e}", file=sys.stderr, flush=True)
            continue

        # Parse the sub-page content
        sub_soup = BeautifulSoup(sub_html, "html.parser")
        sub_content = sub_soup.find("div", class_="mw-parser-output")
        if not sub_content:
            continue

        # Remove the original link paragraph(s) and insert sub-page content
        for n in content_nodes:
            n.decompose()

        # Remove back-link paragraphs: short <p> that is almost entirely a link
        # (e.g. "Перейти на страницу устройства")
        for p in list(sub_content.find_all("p")):
            p_links = [a for a in p.find_all("a")
                       if (a.get("href", "") or "").startswith("/wiki/")
                       and "action=" not in (a.get("href", "") or "")]
            if not p_links:
                continue
            text = p.get_text().strip()
            link_text = " ".join(a.get_text().strip() for a in p_links)
            # Only remove if the paragraph is very short and almost entirely a link
            if len(text) < 80 and len(link_text) > len(text) * 0.8:
                p.decompose()

        # Demote headings in sub-content so they nest under the parent heading.
        # E.g. parent is <h2>: sub-content's top-level headings become <h3>.
        sub_headings = sub_content.find_all(["h1", "h2", "h3", "h4", "h5"])
        if sub_headings:
            min_sub_level = min(int(h.name[1]) for h in sub_headings)
            parent_level = int(heading.name[1])
            # Target: top-level sub-headings should be parent_level + 1
            offset = (parent_level + 1) - min_sub_level
            for h_tag in sub_headings:
                level = int(h_tag.name[1])
                new_level = min(max(level + offset, 1), 6)
                h_tag.name = f"h{new_level}"

        # Insert sub-content children after the heading, behind an anchor a link
        # can point at. Only the first time: two markers with one label would make
        # the reference ambiguous and fail the Typst build.
        insert_after = heading
        if linked_page not in inlined_pages:
            marker = soup.new_tag("div", id=_inline_anchor(linked_page))
            insert_after.insert_after(marker)
            insert_after = marker
        for child in list(sub_content.children):
            insert_after.insert_after(child)
            insert_after = child
        inlined_pages.add(linked_page)
        changed = True

    if changed:
        # Rewrite links to inlined pages: their content is now in this document.
        # Matched on the page a link resolves to, not on a substring of the href —
        # "/wiki/WB-MIO" is also a substring of "/wiki/WB-MIO_Revisions", so the old
        # test stripped links to neighbouring pages that were never inlined.
        # Point them at the anchor instead of dropping them: the material is in
        # this document, but it can be tens of pages away, and a reader left with
        # plain text has no way of knowing it is there at all.
        for a in soup.find_all("a"):
            href = a.get("href", "") or ""
            page = _href_to_page(href, base_url)
            if page in inlined_pages:
                a["href"] = "#" + _inline_anchor(page)
        return str(soup)
    return html


def download_images(html: str, base_url: str, output_dir: str) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Download all content images from the HTML.

    Returns a mapping of original src URL -> relative file path for Typst.
    """
    soup = BeautifulSoup(html, "html.parser")
    images_dir = os.path.join(output_dir, "images")
    os.makedirs(images_dir, exist_ok=True)

    # Collect download tasks
    tasks = []
    image_map = {}
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if not src:
            continue
        if any(skip in src for skip in ("/resources/", "/skins/", "Special:")):
            continue
        width = img.get("width")
        if width and str(width).isdigit() and int(width) < 20:
            continue

        full_url = urljoin(base_url, src)
        full_res_url = _get_full_res_url(full_url)
        url_hash = hashlib.md5(full_url.encode()).hexdigest()[:12]
        ext = _get_extension(src)
        local_name = f"{url_hash}{ext}"
        local_path = os.path.join(images_dir, local_name)
        relative_path = os.path.join("images", local_name)
        if os.path.exists(local_path):
            image_map[src] = relative_path
            continue

        tasks.append((src, full_res_url, full_url, local_path, relative_path))

    # Download in parallel
    if tasks:
        with ThreadPoolExecutor(max_workers=_MAX_IMAGE_WORKERS) as pool:
            futures = {
                pool.submit(_download_one, full_res, full, local): (src_key, rel)
                for src_key, full_res, full, local, rel in tasks
            }
            for future in as_completed(futures):
                src_key, rel = futures[future]
                if future.result():
                    image_map[src_key] = rel
                else:
                    print(f"  Warning: failed to download {src_key}", file=sys.stderr, flush=True)

    # Post-process GIF files: extract diverse frames
    gif_frames = {}  # src -> (list of relative frame paths, list of timestamps_ms)
    for src, rel_path in list(image_map.items()):
        if rel_path.lower().endswith(".gif"):
            abs_path = os.path.join(output_dir, rel_path)
            result = _extract_gif_frames(abs_path, images_dir)
            if result:
                paths, timestamps = result
                rel_paths = [os.path.join("images", os.path.basename(f)) for f in paths]
                gif_frames[src] = (rel_paths, timestamps)

    return image_map, gif_frames


def _extract_gif_frames(gif_path: str, output_dir: str, max_frames: int = 8) -> tuple[list[str], list[int]] | None:
    """Extract up to max_frames visually diverse frames from an animated GIF.

    Returns list of saved PNG file paths, or empty list if not animated.
    """
    try:
        from PIL import Image
    except ImportError:
        return None

    try:
        img = Image.open(gif_path)
        n_frames = getattr(img, "n_frames", 1)
        if n_frames <= 1:
            return None

        # Extract all frames as RGBA arrays with cumulative timestamps
        all_frames = []
        cumulative_ms = 0
        for i in range(n_frames):
            img.seek(i)
            duration = img.info.get("duration", 100)  # ms per frame, default 100
            frame = img.convert("RGBA")
            all_frames.append((frame, cumulative_ms))
            cumulative_ms += duration

        cycle_duration = cumulative_ms
        # Only show 2 cycles for short animations (< 4 frames)
        two_cycles = n_frames < 4
        per_cycle = max_frames // 2 if two_cycles else max_frames

        if len(all_frames) <= per_cycle:
            selected_indices = list(range(len(all_frames)))
        else:
            # Select frames with maximum visual diversity using greedy farthest-point
            def frame_diff(a, b):
                arr_a = bytearray(a.tobytes())
                arr_b = bytearray(b.tobytes())
                diff = sum(abs(arr_a[i] - arr_b[i]) for i in range(0, min(len(arr_a), len(arr_b)), 100))
                return diff

            selected_indices = [0]
            remaining = list(range(1, len(all_frames)))

            while len(selected_indices) < per_cycle and remaining:
                best_idx = 0
                best_min_dist = -1
                sel_frames = [all_frames[i][0] for i in selected_indices]
                for j, r_idx in enumerate(remaining):
                    min_dist = min(frame_diff(all_frames[r_idx][0], s) for s in sel_frames)
                    if min_dist > best_min_dist:
                        best_min_dist = min_dist
                        best_idx = j
                selected_indices.append(remaining.pop(best_idx))

            selected_indices.sort()

        # Build 2 cycles: cycle 1 frames + cycle 2 (same frames, offset timestamps)
        base = os.path.splitext(os.path.basename(gif_path))[0]
        paths = []
        timestamps = []

        # Cycle 1
        for i, idx in enumerate(selected_indices):
            frame, ts_ms = all_frames[idx]
            frame_path = os.path.join(output_dir, f"{base}_frame{i}.png")
            frame.convert("RGB").save(frame_path)
            paths.append(frame_path)
            timestamps.append(ts_ms)

        # Cycle 2 for short animations
        if two_cycles:
            for i, idx in enumerate(selected_indices):
                _, ts_ms = all_frames[idx]
                paths.append(paths[i])
                timestamps.append(ts_ms + cycle_duration)

        return paths, timestamps
    except Exception as e:
        print(f"  Warning: GIF frame extraction failed for {gif_path}: {e}", file=sys.stderr, flush=True)
        return None


def _download_one(
    full_res_url: str | None,
    full_url: str,
    local_path: str,
) -> bool:
    """Download a single image. Returns True on success."""
    for url in (full_res_url, full_url):
        if url is None:
            continue
        try:
            resp = SESSION.get(url, timeout=15)
            if resp.status_code == 200 and len(resp.content) > 100:
                with open(local_path, "wb") as f:
                    f.write(resp.content)
                return True
        except requests.RequestException:
            continue
    return False


def _get_full_res_url(thumb_url: str) -> str | None:
    """Convert a thumbnail URL to full-resolution URL."""
    match = re.search(r"(/wiki/images/)thumb/(.+?)/\d+px-[^/]+$", thumb_url)
    if match:
        return thumb_url[: match.start()] + match.group(1) + match.group(2)
    return None


def _get_extension(url: str) -> str:
    """Extract file extension from URL."""
    path = url.split("?")[0]
    basename = path.rsplit("/", 1)[-1]
    if "." in basename:
        ext = "." + basename.rsplit(".", 1)[-1].lower()
        if ext in (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp"):
            return ext
    return ".png"


def extract_page_name(url: str) -> tuple[str, str]:
    """Extract page name and base URL from a wiki URL.

    Handles:
      - https://wiki.wirenboard.com/wiki/PageName
      - https://wiki.wirenboard.com/wiki/index.php/PageName
      - https://wiki.wirenboard.com/wiki/index.php?title=PageName

    Returns (base_url, page_name).
    """
    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"

    qs = parse_qs(parsed.query)
    if "title" in qs:
        return base_url, qs["title"][0]

    path = unquote(parsed.path)
    if "/wiki/index.php/" in path:
        page_name = path.split("/wiki/index.php/", 1)[1]
    elif "/wiki/" in path:
        page_name = path.split("/wiki/", 1)[1]
    else:
        page_name = path.rsplit("/", 1)[-1]

    return base_url, page_name
