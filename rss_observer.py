#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 karoli9
"""
rss_observer.py — Watch RSS/Atom feeds and card NEW articles automatically.

The RSS sibling of vocab-anki: the same pipeline (vocab_pipeline.py), the same
cards, but instead of pasting article links you hand it a list of feeds and it
watches them around the clock.

How it works
  1. Reads feed URLs from feeds.txt — always looked up in the folder
     containing this script, so nothing needs re-linking when the project
     folder moves (one URL per line, # comments allowed)
  2. Polls every feed (RSS 2.0 / RSS 1.0 / Atom — stdlib parser, no deps)
  3. New items enter a work queue (feed_items table in the same vocab.db):
       - items already seen are never queued twice (GUID dedupe),
       - failed fetches are retried a few times, then given up on,
       - the first poll of a feed keeps only the newest items, the rest of
         the backlog is marked skipped so you are not flooded on day one,
       - an article already processed via another feed / link mode is skipped
  4. Each batch of new articles goes through vocab_pipeline.run_batch() —
     identical filtering, DictZone lookup, examples, audio, TSV/.apkg output
  5. Word-level dedupe (SQLite) means a word that reappears in a later article
     is never carded twice

Usage
  python rss_observer.py --once                 # single poll, then exit
  python rss_observer.py                        # watch forever (Ctrl-C stops)
  python rss_observer.py --interval 30          # watch, poll every 30 minutes
  python rss_observer.py --once --dry-run       # preview, card nothing
  python rss_observer.py --feeds myfeeds.txt    # alternate feed list
  python rss_observer.py --once --max-articles 3 --no-audio

Running unattended: prefer `--once` under cron / Windows Task Scheduler over
the watch loop — a scheduled single poll survives reboots and crashes.
"""
from __future__ import annotations

import argparse
import gzip
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

import yaml

from vocab_pipeline import DB, Fetcher, read_links_file, run_batch

NS_ATOM = "http://www.w3.org/2005/Atom"
NS_RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_RSS10 = "http://purl.org/rss/1.0/"


def q(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


def _find_all(el, ns: str, tag: str):
    """Namespaced findall with a plain-tag fallback (for sloppy feeds)."""
    got = el.findall(q(ns, tag))
    return got if got else el.findall(tag)


def _first_text(el, *candidates: str) -> str:
    """First non-empty .text among candidate tag names (CDATA included)."""
    for t in candidates:
        node = el.find(t)
        if node is not None and node.text and node.text.strip():
            return node.text.strip()
    return ""


def _parse_date(s: str):
    """RFC 822 (RSS) or ISO 8601 (Atom); None when missing/unknown.

    Naive datetimes are assumed UTC so queue comparisons never mix offsets.
    """
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def parse_feed(data: bytes) -> list[dict]:
    """Parse RSS 2.0 / RSS 1.0 (RDF) / Atom bytes into [{guid,url,title,date}].

    Standard library only (xml.etree). Entries without a usable http(s) link
    are dropped; GUID falls back to the URL when the feed omits one.
    """
    root = ET.fromstring(data)
    items: list[dict] = []

    def make(guid, url, title, dt):
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return
        guid = " ".join((guid or "").split())[:400] or url
        items.append({
            "guid": guid,
            "url": url,
            "title": " ".join((title or "").split())[:300] or url,
            "date": dt.isoformat() if dt else "",
        })

    root_tag = root.tag.lower()
    if root_tag.endswith("feed"):                        # --- Atom ---
        for e in _find_all(root, NS_ATOM, "entry"):
            title = _first_text(e, q(NS_ATOM, "title"), "title")
            link_href, fallback = "", ""
            for lk in _find_all(e, NS_ATOM, "link"):
                href = (lk.get("href") or "").strip()
                if not href:
                    continue
                rel = (lk.get("rel") or "alternate").lower()
                if rel == "alternate" and not link_href:
                    link_href = href
                elif not fallback:
                    fallback = href
            gid = _first_text(e, q(NS_ATOM, "id"), "id")
            dt = _parse_date(_first_text(e, q(NS_ATOM, "published"),
                                         q(NS_ATOM, "updated"),
                                         "published", "updated"))
            make(gid, link_href or fallback, title, dt)
    elif _find_all(root, NS_RSS10, "item"):              # --- RSS 1.0 / RDF ---
        for e in _find_all(root, NS_RSS10, "item"):
            title = _first_text(e, q(NS_DC, "title"), "title")
            link = e.find(q(NS_RSS10, "link"))
            if link is None:
                link = e.find("link")
            url = (link.text or "").strip() if link is not None else ""
            about = (e.get(q(NS_RDF, "about"), "") or "").strip()
            if not url and about.lower().startswith(("http://", "https://")):
                url = about            # RSS 1.0 items often carry the URI in rdf:about
            gid = (e.get(q(NS_RDF, "about"), "")
                   or _first_text(e, "guid", q(NS_DC, "identifier")))
            dt = _parse_date(_first_text(e, q(NS_DC, "date"), "date", "pubDate"))
            make(gid, url, title, dt)
    else:                                                # --- RSS 2.0 / 0.9x ---
        channel = root.find("channel")
        container = channel if channel is not None else root
        for e in container.findall("item"):
            title = _first_text(e, "title")
            link = _first_text(e, "link")
            gid = _first_text(e, "guid")
            dt = _parse_date(_first_text(e, "pubDate", "pubdate",
                                         q(NS_DC, "date"), "date"))
            make(gid, link, title, dt)
    return items


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_items(
  guid          TEXT PRIMARY KEY,
  url           TEXT,
  feed          TEXT,
  title         TEXT,
  pub_date      TEXT,
  status        TEXT DEFAULT 'new',  -- new|done|skipped_old|skipped_dup
  attempts      INTEGER DEFAULT 0,
  discovered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_feed_items_status ON feed_items(status);
"""


class FeedQueue:
    """Work queue of feed items, stored in the same SQLite DB as the pipeline."""

    def __init__(self, db):
        self.db = db
        db.con.executescript(QUEUE_SCHEMA)
        db.con.commit()

    def add_entries(self, feed_name: str, entries: list[dict],
                    max_age_days: int):
        """Insert newly discovered items. Returns (n_new, first_ever_for_feed)."""
        first = self.db.con.execute(
            "SELECT 1 FROM feed_items WHERE feed=? LIMIT 1", (feed_name,)
        ).fetchone() is None
        cutoff = None
        if max_age_days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
        added = 0
        for it in entries:
            cur = self.db.con.execute(
                "INSERT OR IGNORE INTO feed_items"
                "(guid,url,feed,title,pub_date,discovered_at) VALUES (?,?,?,?,?,?)",
                (it["guid"], it["url"], feed_name, it["title"], it["date"],
                 now_iso()))
            if not cur.rowcount:
                continue
            added += 1
            if cutoff and it["date"]:
                try:
                    if datetime.fromisoformat(it["date"]) < cutoff:
                        self.db.con.execute(
                            "UPDATE feed_items SET status='skipped_old'"
                            " WHERE guid=?", (it["guid"],))
                except (ValueError, TypeError):
                    pass
        self.db.con.commit()
        return added, first

    def mark_backlog_skipped(self, feed_name: str, keep: int):
        """First poll of a feed: keep only the newest `keep` items actionable."""
        self.db.con.execute(
            "UPDATE feed_items SET status='skipped_old'"
            " WHERE feed=? AND status='new' AND rowid NOT IN"
            " (SELECT rowid FROM feed_items WHERE feed=? AND status='new'"
            "  ORDER BY rowid LIMIT ?)",
            (feed_name, feed_name, keep))
        self.db.con.commit()

    def known_urls(self) -> set:
        """URLs already processed or deliberately skipped (never re-queued)."""
        rows = self.db.con.execute("SELECT url FROM articles").fetchall()
        rows += self.db.con.execute(
            "SELECT url FROM feed_items WHERE status!='new'").fetchall()
        return {r[0] for r in rows}

    def pending(self, cap: int, max_attempts: int, known: set) -> list:
        """Up to `cap` actionable items: new, retries left, not seen elsewhere."""
        rows = self.db.con.execute(
            "SELECT guid,url,feed,title FROM feed_items"
            " WHERE status='new' AND attempts<? ORDER BY rowid",
            (max_attempts,)).fetchall()
        out, seen_urls, dupes = [], set(), []
        for guid, url, feed, title in rows:
            if url in known or url in seen_urls:
                dupes.append(guid)
                continue
            seen_urls.add(url)
            out.append((guid, url, feed, title))
            if len(out) >= cap:
                break
        if dupes:
            marks = ",".join("?" * len(dupes))
            self.db.con.execute(
                f"UPDATE feed_items SET status='skipped_dup' WHERE guid IN ({marks})",
                dupes)
            self.db.con.commit()
        return out

    def finish(self, guid: str, ok: bool):
        """ok=True -> done; else count a failed attempt (retried up to the cap)."""
        if ok:
            self.db.con.execute(
                "UPDATE feed_items SET status='done' WHERE guid=?", (guid,))
        else:
            self.db.con.execute(
                "UPDATE feed_items SET attempts=attempts+1 WHERE guid=?", (guid,))
        self.db.con.commit()


def load_nlp(cfg):
    import spacy
    return spacy.load(cfg.get("spacy_model", "en_core_web_sm"))


def poll_once(db, fetcher, queue, feeds, cfg, base, cap, max_attempts,
              limit_words, state, *, dry_run):
    """One polling cycle: fetch all feeds, queue new items, run_batch on them."""
    rss_cfg = cfg.get("rss") or {}
    max_age = int(rss_cfg.get("max_feed_age_days", 0))
    timeout = int(rss_cfg.get("fetch_timeout", 25))

    print(f"\n=== poll {datetime.now():%Y-%m-%d %H:%M:%S} ===")
    parsed: dict[str, list] = {}
    for feed_url in feeds:
        feed_name = urlparse(feed_url).netloc.lower()
        try:
            data = fetcher.get(feed_url, binary=True, timeout=timeout)
            if data[:2] == b"\x1f\x8b":          # gzip despite headers
                data = gzip.decompress(data)
            entries = parse_feed(data)
        except Exception as ex:
            print(f"  ! feed failed: {feed_url} ({ex})")
            db.log_error(feed_url, "feed", ex)
            continue
        parsed[feed_name] = entries
        if dry_run:
            print(f"  - {feed_name}: {len(entries)} item(s) in feed")
            continue
        added, first = queue.add_entries(feed_name, entries, max_age)
        note = "  [first poll: older backlog skipped]" if first else ""
        print(f"  - {feed_name}: {len(entries)} item(s), {added} new{note}")
        if first:
            queue.mark_backlog_skipped(feed_name, cap)

    if dry_run:
        known = queue.known_urls()
        batch, meta, seen_urls = [], {}, set()
        for feed_name, entries in parsed.items():
            for it in entries:
                if it["url"] in known or it["url"] in seen_urls:
                    continue
                seen_urls.add(it["url"])
                batch.append(it["url"])
                meta[it["url"]] = (it["guid"], feed_name)
                if len(batch) >= cap:
                    break
            if len(batch) >= cap:
                break
        print(f"\nDRY RUN - would process {len(batch)} new article(s):")
        for u in batch:
            print(f"  + [{meta[u][1]}] {u[:90]}")
        if batch:
            state["nlp"] = state["nlp"] or load_nlp(cfg)
            run_batch(batch, cfg, base, db, fetcher, state["nlp"],
                      dry_run=True, limit_words=limit_words, article_meta=meta)
        else:
            print("  (nothing new since last poll)")
        return

    batch = queue.pending(cap, max_attempts, queue.known_urls())
    if not batch:
        print("No new articles.")
        return
    print(f"\nNew articles ({len(batch)}):")
    for guid, url, feed, title in batch:
        print(f"  + [{feed}] {title[:70]}")
        print(f"    {url}")
    meta = {url: (guid, feed) for guid, url, feed, _ in batch}
    urls = [url for _, url, _, _ in batch]

    state["nlp"] = state["nlp"] or load_nlp(cfg)
    try:
        run_batch(urls, cfg, base, db, fetcher, state["nlp"],
                  limit_words=limit_words, article_meta=meta)
    except Exception as ex:
        print(f"  ! batch aborted: {ex}")
    for guid, *_ in batch:
        queue.finish(guid, ok=db.article_seen(guid))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="rss_observer.py",
        description="Watch RSS/Atom feeds and turn NEW articles into "
                    "vocab-anki cards (English -> Hungarian, no LLMs).")
    ap.add_argument("--config", default=None,
                    help="config.yaml path (default: next to this script)")
    ap.add_argument("--feeds", default=None,
                    help="alternate feed list file (default: feeds.txt "
                         "next to this script)")
    ap.add_argument("--once", action="store_true",
                    help="poll a single time and exit (good for cron/scheduler)")
    ap.add_argument("--interval", type=int, default=None,
                    help="minutes between polls in watch mode (default: config)")
    ap.add_argument("--max-articles", type=int, default=None,
                    help="override rss.max_articles_per_poll")
    ap.add_argument("--limit-words", type=int, default=None,
                    help="cap total new cards per poll")
    ap.add_argument("--dry-run", action="store_true",
                    help="preview what would be processed; card nothing")
    ap.add_argument("--no-audio", action="store_true",
                    help="skip mp3 generation")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config) if args.config else \
        Path(__file__).resolve().parent / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    base = cfg_path.parent
    if args.no_audio:
        cfg.setdefault("audio", {})["mode"] = "off"
    rss_cfg = cfg.get("rss") or {}

    # feeds.txt always lives next to this script (same folder as
    # vocab_pipeline.py / config.yaml): found automatically, no path to
    # configure or re-link. --feeds is only for occasional overrides.
    feeds_file = (Path(args.feeds) if args.feeds else
                  Path(__file__).resolve().parent / "feeds.txt")
    feeds = read_links_file(feeds_file) if feeds_file.is_file() else []
    if not feeds:
        print(f"No feeds found in {feeds_file}.")
        print("Add feed URLs to that file (one per line, # comments allowed).")
        return 1

    interval = args.interval or int(rss_cfg.get("poll_interval_minutes", 60))
    cap = args.max_articles or int(rss_cfg.get("max_articles_per_poll", 10))
    max_attempts = int(rss_cfg.get("max_retries_per_article", 3))

    print("vocab-anki-rss - RSS feed observer")
    print(f"  feeds:     {len(feeds)} from {feeds_file}")
    print(f"  interval:  {interval} min    per-poll cap: {cap} article(s)")
    print("  mode:      "
          + ("single poll (--once)" if args.once else "watch (Ctrl-C stops)")
          + ("   [DRY RUN]" if args.dry_run else ""))

    db = DB(base / cfg.get("db_path", "vocab.db"))
    fetcher = Fetcher(cfg.get("user_agent", "VocabCardPipeline/1.0"),
                      cfg.get("rate_limits") or {})
    queue = FeedQueue(db)
    state = {"nlp": None}          # spaCy model loads lazily, only once

    try:
        while True:
            poll_once(db, fetcher, queue, feeds, cfg, base, cap, max_attempts,
                      args.limit_words, state, dry_run=args.dry_run)
            if args.once:
                break
            print(f"\nNext poll in {interval} min (Ctrl-C to stop).")
            time.sleep(interval * 60)
    except KeyboardInterrupt:
        print("\nStopped by user.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
