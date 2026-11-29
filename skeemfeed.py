"""Local feed dashboard. Start with python3 skeemfeed.py."""
import argparse
import gzip
import hashlib
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent
INTERVAL = 600
LIMIT = 20
MAX_BYTES = 8 * 1024 * 1024
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
ATOM = "{http://www.w3.org/2005/Atom}"
DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/board.js": ("board.js", "text/javascript"),
}
HN_FEED_HOSTS = {"news.ycombinator.com", "hnrss.org"}
LOBSTERS_FEED_HOSTS = {"lobste.rs", "www.lobste.rs"}


def read_sources(path):
    urls = (line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines())
    return list(dict.fromkeys(url for url in urls if url and not url.startswith("#")))


def is_web_url(url):
    try:
        parts = urlsplit(url)
        return parts.scheme in {"http", "https"} and bool(parts.hostname)
    except ValueError:
        return False


def plain_title(node):
    if node is None:
        return ""
    value = "".join(node.itertext())
    if node.get("type", "").lower() == "html":
        value = re.sub(r"<[^>]+>", "", value)
    return " ".join(unescape(value).split())


def timestamp(value):
    if not value:
        return None
    try:
        try:
            date = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            date = parsedate_to_datetime(value.strip())
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return int(date.timestamp())
    except (ValueError, OverflowError, TypeError, OSError):
        return None


def discussion_links(entry, article_url):
    candidates = [entry.findtext("{*}comments")]
    candidates.extend(link.get("href") for link in entry.findall("{*}link") if link.get("rel") == "replies")
    candidates.extend((entry.findtext("{*}guid"), entry.findtext("{*}id"), article_url))
    for candidate in candidates:
        if candidate and is_web_url(candidate.strip()):
            yield urlsplit(candidate.strip())


def hn_discussion_url(entry, article_url):
    for parts in discussion_links(entry, article_url):
        if parts.hostname == "news.ycombinator.com" and parts.path == "/item":
            story_id = parse_qs(parts.query).get("id", [""])[0]
            if re.fullmatch(r"[1-9][0-9]*", story_id):
                return f"https://news.ycombinator.com/item?id={story_id}"
    return None


def lobsters_discussion_url(entry, article_url):
    for parts in discussion_links(entry, article_url):
        if parts.hostname in LOBSTERS_FEED_HOSTS and re.fullmatch(r"/s/[a-z0-9]+(?:/[^/]+)?/?", parts.path):
            return "https://lobste.rs" + parts.path
    return None


def parse_feed(data, origin):
    root = ET.fromstring(data)
    base = urljoin(origin, root.get(XML_BASE, ""))
    tag = root.tag.rsplit("}", 1)[-1]
    if tag == "feed":
        channel = root
        entries = root.findall("{*}entry")
    elif tag in {"rss", "RDF"}:
        channel = root.find("{*}channel")
        if channel is None:
            raise ValueError("RSS feed has no channel.")
        if tag == "RDF":
            entries = root.findall("{*}item")
        else:
            base = urljoin(base, channel.get(XML_BASE, ""))
            entries = channel.findall("{*}item")
    else:
        raise ValueError("This URL did not return an RSS or Atom feed.")

    feed_host = urlsplit(origin).hostname
    items = []
    seen = set()
    for entry in entries:
        entry_base = urljoin(base, entry.get(XML_BASE, ""))
        link = next((node for node in entry.findall("{*}link")
                     if node.get("rel", "alternate") == "alternate"
                     and (node.get("href") or node.text)), None)
        target = ""
        if link is not None:
            target = (link.get("href") or link.text or "").strip()
            entry_base = urljoin(entry_base, link.get(XML_BASE, ""))
        else:
            guid = entry.find("{*}guid")
            if guid is not None and guid.get("isPermaLink", "true").lower() == "true":
                target = (guid.text or "").strip()
        url = urljoin(entry_base, target) if target else ""
        title = plain_title(entry.find("{*}title"))
        if not title or not is_web_url(url) or url in seen:
            continue
        seen.add(url)
        date = None
        for field in ("{*}pubDate", ATOM + "published", DC_DATE, ATOM + "updated"):
            date = timestamp(entry.findtext(field))
            if date is not None:
                break
        item = {"title": title, "url": url, "published": date}
        if feed_host in HN_FEED_HOSTS:
            item["discussion_url"] = hn_discussion_url(entry, url)
        elif feed_host in LOBSTERS_FEED_HOSTS:
            item["discussion_url"] = lobsters_discussion_url(entry, url)
            item["discussion_site"] = "Lobsters"
        items.append(item)
    return plain_title(channel.find("{*}title")) or urlsplit(origin).hostname, items


def rank_items(items, old_arrivals, sequence):
    # Assign arrivals oldest-to-newest within one fetch so tied new stories
    # follow the publisher's order. A known story keeps its local ID.
    arrivals = {}
    for item in reversed(items):
        arrival = old_arrivals.get(item["url"])
        if arrival is None:
            sequence += 1
            arrival = sequence
        arrivals[item["url"]] = arrival
        item["arrival"] = arrival
    dated = [row for row in items if row["published"] is not None]
    dated.sort(key=lambda row: (row["published"], row["arrival"]), reverse=True)
    undated = [row for row in items if row["published"] is None]
    return (dated + undated)[:LIMIT], arrivals, sequence


def download(url):
    if not is_web_url(url):
        raise ValueError("Expected an http:// or https:// feed URL.")
    req = Request(url, headers={"User-Agent": "Skeemfeed/1.0 (local RSS reader)",
                                "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, */*"})
    with urlopen(req, timeout=12) as response:
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            with gzip.GzipFile(fileobj=response) as compressed:
                data = compressed.read(MAX_BYTES + 1)
        else:
            data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Feed exceeds the 8 MiB limit.")
        return parse_feed(data, response.geturl())


class FeedStore:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.locks = [threading.Lock() for _ in range(64)]

    def path(self, url):
        return self.directory / (hashlib.sha256(url.encode()).hexdigest() + ".json")

    def read(self, url):
        try:
            record = json.loads(self.path(url).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            record = {"source": url, "title": "", "items": [], "sequence": 0,
                      "checked": 0, "fetched": None, "error": None}
        # Refresh older cache entries once to pick up their discussion links.
        if (record["items"] and not record["error"] and "discussion_url" not in record["items"][0]
                and urlsplit(url).hostname in HN_FEED_HOSTS | LOBSTERS_FEED_HOSTS):
            record["checked"] = 0
        return record

    def refresh(self, url, force=False):
        with self.locks[hash(url) % len(self.locks)]:
            record = self.read(url)
            now = time.time()
            freshness = 2 if force else INTERVAL
            if now - record["checked"] < freshness:
                return record
            try:
                title, items = download(url)
                items, arrivals, sequence = rank_items(items, record.get("arrivals", {}), record["sequence"])
                record.update(title=title, items=items, arrivals=arrivals, sequence=sequence,
                              fetched=int(time.time()), error=None)
            except HTTPError as exc:
                record["error"] = f"Publisher returned HTTP {exc.code}."
            except (URLError, OSError, EOFError, HTTPException):
                record["error"] = "Could not reach the publisher."
            except (ET.ParseError, LookupError):
                record["error"] = "The publisher returned unreadable XML."
            except ValueError as exc:
                record["error"] = str(exc)
            record["checked"] = int(time.time())
            with NamedTemporaryFile("w", encoding="utf-8", dir=self.directory, delete=False) as f:
                json.dump(record, f)
            Path(f.name).replace(self.path(url))
            return record


def make_handler(feeds_file, store):
    def public(record):
        return {key: record[key] for key in ("source", "title", "items", "fetched", "error")}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, content_type="application/json"):
            if content_type == "application/json":
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            request = urlsplit(self.path)
            if request.path in ASSETS:
                filename, mime = ASSETS[request.path]
                return self.reply(200, (ROOT / "static" / filename).read_bytes(), mime)
            if request.path not in ("/api/board", "/api/feed"):
                return self.reply(404, {"error": "Page not found."})
            try:
                sources = read_sources(feeds_file)
            except (OSError, UnicodeError):
                return self.reply(400, {"error": f"Could not read {feeds_file.name}. Check the file and save it as UTF-8."})
            if request.path == "/api/board":
                return self.reply(200, {"file": str(feeds_file), "interval": INTERVAL,
                                        "feeds": [public(store.read(url)) for url in sources]})
            params = parse_qs(request.query)
            url = params.get("url", [""])[0]
            if url not in sources:
                return self.reply(404, {"error": "Feed is no longer in the list."})
            try:
                return self.reply(200, public(store.refresh(url, params.get("refresh") == ["1"])))
            except OSError:
                return self.reply(500, {"error": "Could not write the local feed cache."})

    return Handler


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feeds", type=Path, default=ROOT / "feeds.txt", help="UTF-8 feed list")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".feed-cache")
    args = parser.parse_args()
    store = FeedStore(args.cache_dir)
    handler = make_handler(args.feeds.resolve(), store)
    try:
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
            print(f"Skeemfeed is running at http://127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        sys.exit(f"Could not start Skeemfeed: {exc}")
