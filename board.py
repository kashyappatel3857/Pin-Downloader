"""Download the pins from a public Pinterest board entered at the terminal."""

import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from requests import RequestException

from downloader import PinterestDownloader
from main import process_single_pin


PINTEREST = "https://www.pinterest.com"
PINTEREST_HOST = re.compile(r"(?:[a-z0-9-]+\.)*pinterest\.(?:com|[a-z]{2}|(?:co|com)\.[a-z]{2})")
BOARD_PATH = re.compile(r"/([a-zA-Z0-9_.-]+)/([^/]+)/?")


def get_board_path(downloader, link):
    """Validate a board link and extract its owner and slug."""
    link = link.strip().strip("\"'")
    if "://" not in link:
        link = "https://" + link
    url = urlsplit(link)
    if url.scheme in ("https", "http") and url.netloc.lower() == "pin.it":
        url = urlsplit(downloader.resolve_url(link))

    match = BOARD_PATH.fullmatch(url.path)
    reserved = {"pin", "search", "ideas", "today", "settings", "login", "_"}
    if (
        url.scheme not in ("https", "http")
        or not PINTEREST_HOST.fullmatch(url.netloc.lower())
        or not match
        or match[1].lower() in reserved
    ):
        raise ValueError("Enter a Pinterest board link, such as https://www.pinterest.com/user/board/.")
    return match[1], unquote(match[2])


def get_resource(session, resource, options):
    response = session.get(
        f"{PINTEREST}/resource/{resource}Resource/get/",
        params={"source_url": "", "data": json.dumps({"options": options})},
        headers={
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
            "X-APP-VERSION": "a89153f",
            "X-Pinterest-AppState": "active",
            "X-Pinterest-PWS-Handler": "www/[username].js",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": None,
        },
        timeout=20,
    )
    if response.status_code in (401, 403, 404):
        raise ValueError(
            f"Pinterest returned HTTP {response.status_code}. Check that the link opens a public board."
        )
    response.raise_for_status()
    try:
        payload = response.json()
        result = payload["resource_response"]["data"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Pinterest did not return {resource} data. Check that the board is public.") from exc
    if payload["resource_response"].get("error") or result is None:
        raise ValueError(f"Pinterest did not return {resource} data. Check that the board is public.")
    return result, payload.get("resource", {})


def iter_resource_items(session, resource, options):
    """Follow the web feed's bookmarks until Pinterest marks the last page."""
    options = dict(options)
    seen_bookmarks = set()
    while True:
        items, metadata = get_resource(session, resource, options)
        if isinstance(items, dict):
            items = items.get("results")
        if not isinstance(items, list):
            raise ValueError(f"Pinterest returned an unexpected {resource} response.")
        yield from items

        bookmarks = metadata.get("options", {}).get("bookmarks")
        if not bookmarks or bookmarks[0] == "-end-" or bookmarks[0].startswith("Y2JOb25lO"):
            return
        cursor = tuple(bookmarks)
        if cursor in seen_bookmarks:
            raise ValueError(f"Pinterest repeated a {resource} page before reaching the end.")
        seen_bookmarks.add(cursor)
        options["bookmarks"] = bookmarks


def iter_board_pins(session, board):
    board_id = board["id"]
    feed_options = {
        "board_id": board_id,
        "field_set_key": "react_grid_pin",
        "prepend": False,
        "bookmarks": None,
    }
    yield from iter_resource_items(session, "BoardFeed", feed_options)

    if board.get("section_count", 0):
        for section in iter_resource_items(session, "BoardSections", {"board_id": board_id}):
            yield from iter_resource_items(
                session, "BoardSectionPins", {"section_id": section["id"]}
            )


def media_urls(sources, extensions):
    candidates = [
        item for item in sources.values()
        if item and item.get("url") and Path(urlsplit(item["url"]).path).suffix.lower() in extensions
    ]
    candidates.sort(key=lambda item: item.get("width") or 0, reverse=True)
    return [item["url"] for item in candidates]


def image_urls(images):
    original = images.get("orig") or images.get("originals") or {}
    urls = media_urls(images, {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"})
    if original.get("url"):
        urls.insert(0, original["url"])
    return urls


def iter_pin_parts(pin):
    """Read the media URLs for individual story and carousel items."""
    story = pin.get("story_pin_data") or {}
    carousel = pin.get("carousel_data") or {}
    for page in story.get("pages") or []:
        for block in page.get("blocks") or []:
            video = block.get("video") or {}
            image = block.get("image") or {}
            urls = media_urls(video.get("video_list") or {}, {".mp4"}) or image_urls(image.get("images") or {})
            if urls:
                yield urls
    for slot in carousel.get("carousel_slots") or []:
        urls = image_urls(slot.get("images") or {})
        if urls:
            yield urls


def download_board_pin(downloader, pin_id, pin):
    # Public feeds can return opaque IDs that the single-pin HTML parser cannot resolve.
    parts = {}
    for urls in iter_pin_parts(pin):
        parts.setdefault(urls[0], urls)
    if not parts:
        video = pin.get("videos") or {}
        urls = media_urls(video.get("video_list") or {}, {".mp4"}) or image_urls(pin.get("images") or {})
        if urls:
            parts[urls[0]] = urls
    if not parts and pin_id.isdecimal():
        yield from process_single_pin(downloader, f"{PINTEREST}/pin/{pin_id}/")
        return
    if not parts:
        yield {"status": "Failed", "message": "Pinterest did not expose downloadable media for this pin."}
        return

    title = downloader.sanitize_filename(pin.get("title") or pin.get("grid_title") or "", max_length=50)
    for index, urls in enumerate(parts.values(), 1):
        stem = f"{pin_id}_{index}_{title}" if len(parts) > 1 else f"{pin_id}_{title}"
        message = ""
        for url in dict.fromkeys(urls):
            suffix = Path(urlsplit(url).path).suffix.lower()
            filepath = Path(downloader.output_dir) / f"{stem}{suffix}"
            success, message = downloader.download_media({"download_url": url, "filepath": str(filepath)})
            if success:
                status = "Skipped (Exists)" if message.startswith("Already downloaded:") else "Success"
                yield {"status": status, "message": message}
                break
        else:
            yield {"status": "Failed", "message": message}


def main():
    link = input("Paste a public Pinterest board link: ")
    downloader = PinterestDownloader()
    with downloader.session as session:
        owner, slug = get_board_path(downloader, link)
        print("Finding pins on the board...", flush=True)
        board, _ = get_resource(
            session, "Board", {"username": owner, "slug": slug, "field_set_key": "detailed"}
        )
        if not isinstance(board, dict) or not board.get("id"):
            raise ValueError("Pinterest could not find a public board at that link.")

        pins = {}
        for pin in iter_board_pins(session, board):
            if pin.get("type", "pin") != "pin":
                continue
            pin_id = str(pin.get("id") or "")
            if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", pin_id):
                pins.setdefault(pin_id, pin)
        reported_count = board.get("pin_count")
        if isinstance(reported_count, int) and len(pins) < reported_count:
            print(f"Pinterest reports {reported_count} pins and exposed {len(pins)} in the public feed.")
        if not pins:
            print("No pins found on this board.")
            return 0

        print(f"Found {len(pins)} pins. Downloading to {downloader.output_dir}/")
        counts = Counter()
        for index, (pin_id, pin) in enumerate(pins.items(), 1):
            print(f"[{index}/{len(pins)}] Pin {pin_id}", flush=True)
            for item in download_board_pin(downloader, pin_id, pin):
                counts[item["status"]] += 1
                print(f"  {item['status']} - {item['message']}")

        print(
            f"Downloaded {counts['Success']} files, skipped {counts['Skipped (Exists)']}, "
            f"failed {counts['Failed']}."
        )
        return int(counts["Failed"] > 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RequestException, ValueError, OSError) as exc:
        print(f"Board download failed: {exc}", file=sys.stderr)
        sys.exit(1)
    except (EOFError, KeyboardInterrupt):
        print("\nBoard download cancelled.")
        sys.exit(130)
