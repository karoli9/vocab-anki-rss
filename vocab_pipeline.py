#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 karoli9
"""
vocab_pipeline.py — Article URLs -> Anki vocabulary cards (English -> Hungarian), no LLMs.

Stages
  1. Input     article URLs: typed interactively, given as CLI args, or listed in a .txt file
  2. Extract   download HTML, pull clean article text (trafilatura, bs4 fallback)
  3. Filter    spaCy tokens; keep content words >= 4 letters; drop proper nouns
               (POS + NER + capitalization heuristic), stopwords, acronyms,
               function words (wordfreq band)
  4. Lemma     group by lemma; collect in-article example sentences
  5. Rank      article frequency x wordfreq band; apply per-article/run caps
  6. Dedupe    skip words already carded/skipped in earlier runs (SQLite)
  7. Enrich    DictZone (first 5 exact-headword HU meanings, page order + IPA + examples)
               -> en.wiktionary (HU translations / EN definitions, paced)
               -> dictionary.com (EN definition fallback + TTS audio URL)
               -> dictionaryapi.dev (last-resort EN definitions)
               All responses cached in SQLite (TTL); per-domain rate limits.
  8. Audio     edge-tts mp3 per word (default) or dictionary.com recording
  9. Output    Anki TSV (+ optional .apkg with embedded audio via genanki)

Usage
  python vocab_pipeline.py --config config.yaml
  python vocab_pipeline.py --config config.yaml --dry-run
  python vocab_pipeline.py --config config.yaml --max-articles 1 --no-audio
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

import yaml
import trafilatura
import spacy
import eng_to_ipa
from wordfreq import zipf_frequency
from bs4 import BeautifulSoup

from dictzone_strict import parse_dictzone_strict

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# --------------------------------------------------------------------------
# stopwords (function words; frequency band handles the rest)
# --------------------------------------------------------------------------
BUILTIN_STOPWORDS = set("""
about above after again against all almost along already also although always
among an and another any anything are around as at away be became because
become been before being below between both but by cannot could did do does
doing done down during each either else enough even ever every few first for
from further had has have having he her here hers herself him himself his how
however if in indeed into is it its itself just kept know known last late
later least less let me might mine more most much must my myself no nor not
now of off on once one only or other others our ours out over own per put
rather same seem seemed seen several shall she should since so some still
such than that the their theirs them themselves then there therefore these
they this those though through thus to together too under until up upon us
use used using very was we were what when where whether which while who why
will with within without would yes yet you your yours yourself
""".split())

NER_BLOCK = {"PERSON", "NORP", "GPE", "LOC", "FAC", "ORG", "PRODUCT", "EVENT", "LANGUAGE"}
CONTENT_POS = {"NOUN", "VERB", "ADJ", "ADV"}
FREQ_HU = {3: "gyakori", 2: "k\u00f6zepes", 1: ""}
POS_WORDS = ("noun", "verb", "adjective", "adverb", "pronoun", "preposition",
             "conjunction", "interjection", "determiner", "numeral", "particle")


# --------------------------------------------------------------------------
# HTTP with per-domain rate limiting + retries
# --------------------------------------------------------------------------
class Fetcher:
    def __init__(self, user_agent: str, rate_limits: dict, retries: int = 3):
        self.ua = user_agent
        self.rate_limits = {k.lower(): float(v) for k, v in (rate_limits or {}).items()}
        self.retries = retries
        self._last: dict[str, float] = {}

    def get(self, url: str, binary: bool = False, timeout: int = 25,
            ua_override: str | None = None):
        domain = urlparse(url).netloc.lower()
        last_err: Exception | None = None
        for attempt in range(self.retries):
            wait = self.rate_limits.get(domain, 1.0) - (time.time() - self._last.get(domain, 0))
            if wait > 0:
                time.sleep(wait)
            self._last[domain] = time.time()
            try:
                req = Request(url, headers={
                    "User-Agent": ua_override or self.ua,
                    "Accept-Language": "en-US,en;q=0.9,hu;q=0.8",
                    "Accept": "*/*",
                })
                with urlopen(req, timeout=timeout) as r:
                    data = r.read()
                if not binary and r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    data = gzip.decompress(data)
                return data if binary else data.decode("utf-8", "replace")
            except HTTPError as e:
                last_err = e
                if e.code in (429, 500, 502, 503, 504):
                    ra = e.headers.get("Retry-After", "") if e.headers else ""
                    delay = float(ra) if ra.isdigit() else 5.0 * (attempt + 1)
                    print(f"  [http] {e.code} on {domain}, retry in {delay:.0f}s")
                    time.sleep(min(delay, 30))
                    continue
                raise
            except (URLError, TimeoutError, OSError) as e:
                last_err = e
                time.sleep(2.0 * (attempt + 1))
        raise last_err  # type: ignore[misc]


# --------------------------------------------------------------------------
# SQLite state
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS articles(
  guid TEXT PRIMARY KEY, url TEXT, title TEXT, feed TEXT, fetched_at TEXT);
CREATE TABLE IF NOT EXISTS words(
  lemma TEXT PRIMARY KEY, headword TEXT, pos TEXT, status TEXT DEFAULT 'new',
  reason TEXT, first_seen TEXT, times_seen INTEGER DEFAULT 0,
  ipa TEXT, meanings_json TEXT, examples_json TEXT, audio_file TEXT,
  source_url TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS seen(
  lemma TEXT, article_guid TEXT, count INTEGER DEFAULT 0,
  PRIMARY KEY(lemma, article_guid));
CREATE TABLE IF NOT EXISTS cache(
  source TEXT, key TEXT, value TEXT, fetched_at TEXT,
  PRIMARY KEY(source, key));
CREATE TABLE IF NOT EXISTS errors(
  url TEXT, stage TEXT, error TEXT,
  count INTEGER DEFAULT 1,
  first_at TEXT, last_at TEXT,
  PRIMARY KEY(url, stage));
"""


class DB:
    def __init__(self, path: str | Path):
        self.con = sqlite3.connect(str(path))
        self.con.executescript(SCHEMA)
        self.con.commit()

    # articles
    def article_seen(self, guid: str) -> bool:
        return self.con.execute("SELECT 1 FROM articles WHERE guid=?", (guid,)).fetchone() is not None

    def add_article(self, guid: str, url: str, title: str, feed: str):
        self.con.execute(
            "INSERT OR IGNORE INTO articles VALUES (?,?,?,?,?)",
            (guid, url, title, feed, datetime.now(timezone.utc).isoformat()))
        self.con.commit()

    # words
    def word_status(self, lemma: str) -> str | None:
        row = self.con.execute("SELECT status FROM words WHERE lemma=?", (lemma,)).fetchone()
        return row[0] if row else None

    def upsert_word(self, lemma: str, *, status: str, reason: str = "", count: int = 0,
                    headword: str = "", pos: str = "", ipa: str = "",
                    meanings: str = "", examples: str = "", audio: str = "",
                    source_url: str = ""):
        now = datetime.now(timezone.utc).isoformat()
        self.con.execute("""
            INSERT INTO words(lemma, headword, pos, status, reason, first_seen, times_seen,
                              ipa, meanings_json, examples_json, audio_file, source_url, updated_at)
            VALUES (?,?,?,?,?,COALESCE((SELECT first_seen FROM words WHERE lemma=?),?),?,
                    ?,?,?,?,?,?)
            ON CONFLICT(lemma) DO UPDATE SET
              status=excluded.status, reason=excluded.reason,
              times_seen=words.times_seen+excluded.times_seen,
              ipa=COALESCE(NULLIF(excluded.ipa,''), words.ipa),
              meanings_json=excluded.meanings_json, examples_json=excluded.examples_json,
              audio_file=excluded.audio_file, source_url=excluded.source_url,
              updated_at=excluded.updated_at
        """, (lemma, headword, pos, status, reason, lemma, now, count, ipa, meanings,
              examples, audio, source_url, now))
        self.con.commit()

    def bump_seen(self, lemma: str, article_guid: str, count: int):
        self.con.execute("""
            INSERT INTO seen(lemma, article_guid, count) VALUES (?,?,?)
            ON CONFLICT(lemma, article_guid) DO UPDATE SET count=count+excluded.count
        """, (lemma, article_guid, count))
        self.con.commit()

    # errors (failed feed/article fetches, failed apkg writes - audit trail)
    def log_error(self, url: str, stage: str, error: BaseException):
        """Record a failure; repeats of (url, stage) bump count, keep latest error."""
        now = datetime.now(timezone.utc).isoformat()
        self.con.execute("""
            INSERT INTO errors(url, stage, error, count, first_at, last_at)
            VALUES (?,?,?,1,?,?)
            ON CONFLICT(url, stage) DO UPDATE SET
              error=excluded.error, count=count+1, last_at=excluded.last_at
        """, (url, stage, str(error)[:500], now, now))
        self.con.commit()

    # cache
    def cache_get(self, source: str, key: str, ttl_days: float) -> str | None:
        row = self.con.execute("SELECT value, fetched_at FROM cache WHERE source=? AND key=?",
                               (source, key)).fetchone()
        if not row:
            return None
        try:
            fetched = datetime.fromisoformat(row[1])
        except ValueError:
            return row[0]
        if datetime.now(timezone.utc) - fetched > timedelta(days=ttl_days):
            self.con.execute("DELETE FROM cache WHERE source=? AND key=?", (source, key))
            self.con.commit()
            return None
        return row[0]

    def cache_set(self, source: str, key: str, value: str):
        self.con.execute(
            "INSERT OR REPLACE INTO cache VALUES (?,?,?,?)",
            (source, key, value, datetime.now(timezone.utc).isoformat()))
        self.con.commit()


def cached_json(db: DB, source: str, key: str, ttl_days: float, producer):
    """producer() -> dict | None (None = definitively missing). Cached as JSON."""
    got = db.cache_get(source, key, ttl_days)
    if got is not None:
        return None if got == "__MISSING__" else json.loads(got)
    val = producer()
    db.cache_set(source, key, json.dumps(val, ensure_ascii=False) if val is not None else "__MISSING__")
    return val


# --------------------------------------------------------------------------
# Source: DictZone (primary HU source)
# --------------------------------------------------------------------------
def parse_dictzone(html_text: str) -> dict | None:
    """Strict DictZone parsing: exact-headword rows only, page order, top 5.

    Implementation lives in dictzone_strict.py so the standalone re-fetch
    script (python dictzone_strict.py --db ...) stays in sync with the
    pipeline. Returns {'pos','ipa_uk','ipa_us','meanings','examples'} or None.
    """
    return parse_dictzone_strict(html_text)


def lookup_dictzone(word: str, db: DB, fetcher: Fetcher, ttl: float) -> dict | None:
    def produce():
        url = f"https://dictzone.com/english-hungarian-dictionary/{quote(word.lower())}"
        try:
            return parse_dictzone(fetcher.get(url))
        except HTTPError as e:
            if e.code == 404:
                return None
            raise
    return cached_json(db, "dictzone", word.lower(), ttl, produce)


# --------------------------------------------------------------------------
# Source: en.wiktionary (secondary; strictly paced)
# --------------------------------------------------------------------------
def _strip_wikitext(s: str) -> str:
    s = re.sub(r"<ref[^>]*>[\s\S]*?</ref>", "", s)
    s = re.sub(r"<ref[^>]*/>", "", s)
    for _ in range(3):
        s2 = re.sub(r"\{\{[^{}]*\}\}", "", s)
        if s2 == s:
            break
        s = s2
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"'+", "", s)
    return re.sub(r"\s+", " ", s).strip(" .;:")


def parse_wiktionary(wt: str) -> dict:
    m = re.search(r"==\s*English\s*==([\s\S]*?)(?=\n==[^=]|\Z)", wt)
    eng = m.group(1) if m else wt
    out: dict = {"hu": [], "en_definitions": [], "ipa": None}
    ipa = re.search(r"\{\{IPA\|en\|([^}|]+)", eng) or re.search(r"\{\{IPA\b[^|]*\|([^}|]+)", eng)
    if ipa:
        out["ipa"] = "/" + ipa.group(1).strip().strip("/") + "/"
    for blk_m in re.finditer(r"\{\{trans-(?:top|mid)\b[\s\S]*?\{\{trans-bottom\}\}", eng):
        for lm in re.finditer(r"\{\{(?:l|t\+?|tp|tr)\|hu\|([^}|]+)", blk_m.group(0)):
            w = lm.group(1).strip()
            if w and w not in out["hu"] and len(out["hu"]) < 8:
                out["hu"].append(w)
    cur_pos = None
    for line in eng.split("\n"):
        h = re.match(r"===([A-Za-z\s\-]+?)===", line)
        if h:
            cur_pos = h.group(1).strip().lower()
            continue
        if line.startswith("#") and cur_pos in CONTENT_POS | {"adposition", "determiner", "pronoun"}:
            gloss = _strip_wikitext(line.lstrip("#:*"))
            if len(gloss) > 8:
                out["en_definitions"].append({"pos": cur_pos, "def": gloss})
        if len(out["en_definitions"]) >= 4:
            break
    return out


def lookup_wiktionary(word: str, db: DB, fetcher: Fetcher, ttl: float, contact: str) -> dict | None:
    ua = f"VocabCardPipeline/1.0 (personal study tool; contact: {contact or 'none'}) python-urllib"

    def produce():
        url = (f"https://en.wiktionary.org/w/api.php?action=parse&page={quote(word)}"
               f"&prop=wikitext&format=json&formatversion=2")
        try:
            j = json.loads(fetcher.get(url, ua_override=ua))
            return parse_wiktionary(j["parse"]["wikitext"])
        except HTTPError as e:
            if e.code == 404:
                return None
            raise

    return cached_json(db, "wiktionary", word.lower(), ttl, produce)


# --------------------------------------------------------------------------
# Source: dictionary.com (EN definition fallback + audio)
# --------------------------------------------------------------------------
def parse_dictcom(html_text: str) -> dict:
    out: dict = {"definition": None, "audio_url": None}
    m = re.search(r"<meta name=\"description\" content=['\"]([^'\"]+)['\"]", html_text)
    if m:
        desc = html.unescape(m.group(1))
        m2 = re.search(r"definition:\s*(.+?)(?:\.\s*See examples|$)", desc, re.I)
        if m2:
            out["definition"] = m2.group(1).strip().rstrip(".")
    m3 = re.search(r'"contentURL"\s*:\s*"(https://audio\.dictionary\.com[^"]+)"', html_text)
    if m3:
        out["audio_url"] = m3.group(1)
    return out


def lookup_dictcom(word: str, db: DB, fetcher: Fetcher, ttl: float) -> dict | None:
    def produce():
        url = f"https://www.dictionary.com/browse/{quote(word.lower())}"
        try:
            r = parse_dictcom(fetcher.get(url))
            return r if (r["definition"] or r["audio_url"]) else None
        except HTTPError as e:
            if e.code in (403, 404):
                return None
            raise
    return cached_json(db, "dictcom", word.lower(), ttl, produce)


def lookup_dictapi_dev(word: str, db: DB, fetcher: Fetcher, ttl: float) -> dict | None:
    def produce():
        url = f"https://api.dictionaryapi.dev/api/v2/entries/en/{quote(word.lower())}"
        try:
            j = json.loads(fetcher.get(url))
        except HTTPError as e:
            if e.code == 404:
                return None
            raise
        defs = []
        for mm in j[0].get("meanings", [])[:3]:
            for dd in mm.get("definitions", [])[:1]:
                if dd.get("definition"):
                    defs.append({"pos": mm.get("partOfSpeech", ""), "def": dd["definition"]})
        audio = next((ph["audio"] for ph in j[0].get("phonetics", []) if ph.get("audio")), None)
        return {"definitions": defs, "audio_url": audio, "ipa": j[0].get("phonetic") or None}
    return cached_json(db, "dictapi", word.lower(), ttl, produce)


# --------------------------------------------------------------------------
# Audio
# --------------------------------------------------------------------------
def ensure_audio(word: str, cfg: dict, db: DB, fetcher: Fetcher, audio_dir: Path) -> str | None:
    """Returns mp3 filename (relative to audio_dir) or None."""
    mode = str(cfg.get("audio", {}).get("mode", "files"))
    if mode in ("off", "tag"):
        return None
    fname = f"vocab_{re.sub(r'[^a-z0-9]+', '_', word.lower())}.mp3"
    path = audio_dir / fname
    if path.exists() and path.stat().st_size > 500:
        return fname
    audio_dir.mkdir(parents=True, exist_ok=True)
    provider = str(cfg.get("audio", {}).get("provider", "edgetts"))
    ok = False
    if provider == "dictcom":
        info = lookup_dictcom(word, db, fetcher, float(cfg.get("cache_ttl_days", 30)))
        if info and info.get("audio_url"):
            try:
                path.write_bytes(fetcher.get(info["audio_url"], binary=True))
                ok = path.stat().st_size > 500
            except Exception as e:
                print(f"  [audio] dictcom download failed for {word}: {e}")
    if not ok:
        try:
            import edge_tts
            voice = str(cfg.get("audio", {}).get("voice", "en-US-JennyNeural"))

            async def synth():
                await edge_tts.Communicate(word, voice).save(str(path))

            asyncio.run(synth())
            ok = path.exists() and path.stat().st_size > 500
        except Exception as e:
            print(f"  [audio] edge-tts failed for {word}: {e}")
    return fname if ok else None


# --------------------------------------------------------------------------
# Article processing
# --------------------------------------------------------------------------
def extract_article(fetcher: Fetcher, url: str) -> tuple[str, str]:
    html_text = fetcher.get(url)
    title, text = None, None
    try:
        meta = trafilatura.extract_metadata(html_text)
        if meta is not None:
            title = meta.title
        text = trafilatura.extract(html_text, include_comments=False, include_tables=False)
    except Exception as e:
        print(f"  [extract] trafilatura failed: {e}")
    if not text or len(text) < 200:
        soup = BeautifulSoup(html_text, "lxml")
        for t in soup(["script", "style", "nav", "footer", "aside", "form", "noscript"]):
            t.decompose()
        main = soup.find("article") or soup.find("main") or soup.body or soup
        paras = [p.get_text(" ", strip=True) for p in main.find_all("p")]
        text = "\n".join(p for p in paras if len(p) > 40)
        if not title:
            tm = soup.find("title")
            title = tm.get_text(strip=True) if tm else url
    return (title or url), (text or "")


def process_article(nlp, text: str, cfg: dict):
    """Returns {lemma: {count, surfaces: Counter, sentences: [str], any_lower: bool,
    ner_cap: int}} for candidate content words."""
    min_len = int(cfg.get("min_word_length", 4))
    allowed_pos = set(cfg.get("pos_filter", sorted(CONTENT_POS)))
    stopwords = BUILTIN_STOPWORDS | set(cfg.get("extra_stopwords", []))
    doc = nlp(text)
    stats: dict[str, dict] = {}
    for tok in doc:
        if len(tok.text) < min_len or not tok.is_alpha:
            continue
        low = tok.text.lower()
        if low in stopwords or tok.is_stop:
            continue
        if tok.is_upper and len(tok.text) > 3:
            continue  # acronyms
        lemma = (tok.lemma_ or low).lower()
        if not re.fullmatch(r"[a-z][a-z\- ]*", lemma):
            continue
        s = stats.setdefault(lemma, {"count": 0, "surfaces": Counter(), "sentences": [],
                                     "any_lower": False, "ner_cap": 0, "content_pos": False})
        s["surfaces"][tok.text] += 1
        if tok.text[0].islower():
            s["any_lower"] = True
        if tok.ent_type_ in NER_BLOCK and tok.text[0].isupper():
            s["ner_cap"] += 1
        if tok.pos_ in allowed_pos:
            s["count"] += 1
            s["content_pos"] = True
    # second pass: collect example sentences for candidates
    for sent in doc.sents:
        stext = str(sent).strip()
        if not (5 <= len(stext.split()) <= 30):
            continue
        for tok in sent:
            lemma = (tok.lemma_ or "").lower()
            if lemma in stats and stats[lemma]["content_pos"]:
                if stext not in stats[lemma]["sentences"]:
                    stats[lemma]["sentences"].append(stext)
    return stats


def select_words(all_stats: dict, db: DB, cfg: dict):
    """Apply rejection rules, rank, cap. Returns list of (lemma, info)."""
    max_zipf = float(cfg.get("max_zipf", 6.0))
    min_zipf = float(cfg.get("min_zipf", 0.0))
    pn_zipf = float(cfg.get("proper_noun_zipf", 4.0))
    per_run = int(cfg.get("max_words_per_run", 0))   # 0 = unlimited

    candidates = []
    for lemma, s in all_stats.items():
        if not s["content_pos"]:
            continue
        if lemma in BUILTIN_STOPWORDS:
            continue
        z = zipf_frequency(lemma, "en")
        if max_zipf and z > max_zipf:
            continue
        if min_zipf and 0 < z < min_zipf:
            continue
        if not s["any_lower"] and (z < pn_zipf or s["ner_cap"] > 0):
            continue  # proper-noun heuristic
        candidates.append((lemma, s, z))
    # rank: article frequency first, then prefer mid-frequency words (zipf ~4)
    candidates.sort(key=lambda t: (-t[1]["count"], -min(t[1]["count"], 5), -abs(4.0 - min(t[2], 6.0))))
    selected = []
    for lemma, s, z in candidates:
        if per_run and len(selected) >= per_run:
            break
        st = db.word_status(lemma)
        if st in ("carded", "skipped"):
            continue
        selected.append((lemma, s, z))
    return selected[:per_run] if per_run else selected


# --------------------------------------------------------------------------
# Card assembly
# --------------------------------------------------------------------------
def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def bold_variants(sentence: str, variants: set[str]) -> str:
    out = esc(sentence)
    seen: set[str] = set()
    ordered = []
    for v in sorted(variants, key=len, reverse=True):
        k = (v or "").casefold()
        if v and k not in seen:  # dedupe case variants ("said"/"Said") or the
            seen.add(k)          # case-insensitive pass would bold twice
            ordered.append(v)
    for v in ordered:
        pat = re.compile(r"(?<![A-Za-z])(" + re.escape(esc(v)) + r")(?![A-Za-z])", re.I)
        out = pat.sub(lambda m: f"<b>{m.group(1)}</b>", out, count=1)
    return out


def pick_examples(sentences: list[str], variants: set[str], n: int) -> list[str]:
    scored = sorted(sentences, key=lambda s: abs(len(s.split()) - 12))
    return [bold_variants(s, variants) for s in scored[:n]]


def build_meanings_html(hu: list[dict], en_defs: list[dict], source_note: str,
                        max_meanings: int) -> tuple[str, str]:
    """Returns (html, kind) where kind in hu|en|none."""
    if hu:
        parts = []
        for i, m in enumerate(hu[:max_meanings], 1):
            label = FREQ_HU.get(m.get("freq", 1), "")
            pos = m.get("pos", "")
            paren = ", ".join(x for x in (pos, label) if x)
            parts.append(f"{i}. {esc(m['word'])}" + (f" <i>({esc(paren)})</i>" if paren else ""))
        if source_note and source_note != "dictzone":
            parts.append(f"<small><i>({esc(source_note)})</i></small>")
        return "<br>".join(parts), "hu"
    if en_defs:
        parts = [f"{i}. {esc(d['def'])}" + (f" <i>({esc(d.get('pos',''))})</i>" if d.get("pos") else "")
                 for i, d in enumerate(en_defs[:max_meanings], 1)]
        parts.append(f"<small><i>({esc(source_note)})</i></small>")
        return "<br>".join(parts), "en"
    return "", "none"


def trim_meanings(meanings_html: str | None, n: int) -> str:
    """Keep at most n numbered entries of stored meanings HTML; a trailing
    <small> source note (if any) is preserved. Slims OUTPUTS without
    touching stored data - raising max_meanings later shows the full set."""
    if not meanings_html or n <= 0:
        return meanings_html or ""
    # peel off a trailing <small> source note (own <br> part or glued to one)
    m = re.search(r"(?is)(<small>.*</small>)\s*$", meanings_html)
    tail, body = (m.group(1), meanings_html[:m.start()]) if m else ("", meanings_html)
    body = re.sub(r"(?i)<br\s*/?>\s*$", "", body)
    parts = [p for p in re.split(r"(?i)<br\s*/?>", body) if p.strip()]
    out = "<br>".join(parts[:n])
    if tail:
        out = f"{out}<br>{tail}" if out else tail
    return out


# --------------------------------------------------------------------------
# Enrichment chain
# --------------------------------------------------------------------------
def build_ipa(word, dz, wt, da):
    """DictZone UK/US > Wiktionary IPA > CMU (eng-to-ipa) > dictionaryapi.dev."""
    if dz and (dz.get("ipa_uk") or dz.get("ipa_us")):
        uk, us = dz.get("ipa_uk"), dz.get("ipa_us")
        if uk and us and uk != us:
            return f"UK /{uk}/ &nbsp; US /{us}/"
        return f"/{uk or us}/"
    if wt and wt.get("ipa"):
        return wt["ipa"]
    try:
        cmu = eng_to_ipa.convert(word)
        if cmu and cmu != word:
            return f"/{cmu}/"
    except Exception:
        pass
    if da and da.get("ipa"):
        return da["ipa"]
    return ""


def enrich_word(lemma, s, db, fetcher, cfg, audio_dir):
    """Full source chain for one word. Returns card dict, or None if no source
    had any data (definitive skip). Raises on hard network errors (retry later)."""
    ttl = float(cfg.get("cache_ttl_days", 30))
    max_meanings = int(cfg.get("max_meanings", 5))
    max_examples = int(cfg.get("max_examples", 3))
    contact = str(cfg.get("wiktionary_contact", ""))

    # 1) DictZone: ranked HU meanings + IPA + example sentences
    dz = lookup_dictzone(lemma, db, fetcher, ttl)
    hu, en_defs, src_note = [], [], "dictzone"
    if dz:
        hu = dz["meanings"][:max_meanings]

    # 2) Wiktionary (paced): HU translations / EN glosses
    wt = None
    if not hu:
        wt = lookup_wiktionary(lemma, db, fetcher, ttl, contact)
        if wt:
            hu = [{"word": w, "freq": 1, "pos": ""} for w in wt["hu"][:max_meanings]]
            en_defs = wt["en_definitions"]
            src_note = "wiktionary"

    # 3) dictionary.com EN definition (user-approved fallback) + 4) dictapi.dev
    da = None
    if not hu:
        dc = lookup_dictcom(lemma, db, fetcher, ttl)
        if dc and dc.get("definition"):
            en_defs = [{"pos": "", "def": dc["definition"]}]
            src_note = "dictionary.com"
        if not en_defs:
            da = lookup_dictapi_dev(lemma, db, fetcher, ttl)
            if da and da.get("definitions"):
                en_defs = da["definitions"]
                src_note = "dictionaryapi.dev"

    meanings_html, kind = build_meanings_html(hu, en_defs, src_note, max_meanings)
    if kind == "none":
        return None

    pos = (dz or {}).get("pos") or (en_defs[0].get("pos", "") if en_defs else "") or ""
    ipa = build_ipa(lemma, dz, wt, da)

    # examples: in-article sentences first (bolded), DictZone examples to fill
    variants = set(s["surfaces"].keys()) | {lemma}
    examples = pick_examples(s["sentences"], variants, max_examples)
    if dz and cfg.get("fill_examples_from_dictzone", True):
        for ex in dz.get("examples", []):
            if len(examples) >= max_examples:
                break
            line = bold_variants(ex["en"], variants)
            if ex.get("hu"):
                line += f" <i>(= {esc(ex['hu'])})</i>"
            if line not in examples:
                examples.append(line)
    examples_html = "<br>".join(examples)

    audio_file = ensure_audio(lemma, cfg, db, fetcher, audio_dir)
    audio_html = f"[sound:{audio_file}]" if audio_file else ""

    return {
        "lemma": lemma, "word": lemma, "pos": pos, "ipa": ipa,
        "audio": audio_html, "audio_file": audio_file or "",
        "meanings": meanings_html, "meanings_kind": kind,
        "examples": examples_html,
    }


# --------------------------------------------------------------------------
# Output: Anki TSV + optional .apkg
# --------------------------------------------------------------------------
FIELDS = ["Word", "POS", "IPA", "Audio", "Meanings", "Examples", "Source", "Tags"]


def _tsv_clean(x):
    return re.sub(r"[\t\r\n]+", " ", str(x)).strip()


def write_tsv(cards, cfg, path):
    lines = ["#separator:tab", "#html:true"]
    if cfg.get("deck"):
        lines.append(f"#deck:{cfg['deck']}")
    if cfg.get("tags"):
        lines.append(f"#tags:{cfg['tags']}")
    lines.append("#columns:" + "\t".join(FIELDS))
    lines.append("#tags column:8")
    for c in cards:
        row = [c["word"], c["pos"], c["ipa"], c["audio"], c["meanings"],
               c["examples"], c["source"], c.get("tags", "")]
        lines.append("\t".join(_tsv_clean(x) for x in row))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_apkg(cards, cfg, path, audio_dir):
    import genanki
    model_id = int(hashlib.md5("|".join(FIELDS).encode()).hexdigest()[:8], 16)
    model = genanki.Model(
        model_id, "Vocab EN-HU",
        fields=[{"name": n} for n in FIELDS],
        templates=[{
            "name": "Card 1",
            "qfmt": ('{{tts en_US:Word}}'
                     '<div style="font-size:160%;margin:12px 0;"><b>{{Word}}</b></div>'
                     '<div style="color:#666;">{{POS}} {{IPA}}</div>'),
            "afmt": ('{{FrontSide}}<hr id=answer>{{Audio}}'
                     '<div style="margin:10px 0;">{{Meanings}}</div>'
                     '<div style="margin:10px 0;font-size:90%;">{{Examples}}</div>'
                     '<div style="margin-top:12px;color:#888;font-size:80%;">{{Source}}</div>'),
        }],
        css=(".card{font-family:'Segoe UI',Arial,sans-serif;font-size:18px;"
             "text-align:center;background-color:#ffffff;}"),
    )
    deck = genanki.Deck(1730485193, str(cfg.get("deck") or "English::Articles"))
    media = []
    for c in cards:
        note = genanki.Note(
            model=model,
            fields=[c["word"], c["pos"], c["ipa"], c["audio"], c["meanings"],
                    c["examples"], c["source"], c.get("tags", "")],
            guid="vocab-" + hashlib.md5(c["lemma"].encode()).hexdigest()[:16],
            tags=list(c.get("tag_list") or []),
        )
        deck.add_note(note)
        if c["audio_file"]:
            p = audio_dir / c["audio_file"]
            if p.exists():
                media.append(str(p))
    pkg = genanki.Package(deck)
    pkg.media_files = media
    pkg.write_to_file(str(path))


def build_all_apkg(db: "DB", cfg: dict, out_dir: Path, audio_dir: Path):
    """Rebuild the CUMULATIVE EN→HU apkg: every carded word in one evergreen
    file (out/vocab_en_hu.apkg), so a single import is always current.

    Same note type, deck and GUIDs ("vocab-"+md5(lemma)) as the per-run
    timestamped apkgs -> importing this never duplicates anything, and it is
    exactly the union of all per-run files. Meanings are trimmed to the
    configured max_meanings (older rows may store more). Returns (n, path).
    """
    max_n = int(cfg.get("max_meanings", 5))
    rows = db.con.execute(
        "SELECT lemma, pos, ipa, meanings_json, examples_json, audio_file, source_url "
        "FROM words WHERE status='carded' ORDER BY lemma").fetchall()
    cards = []
    for lemma, pos, ipa, meanings, examples, af, src_url in rows:
        # display title for the Source link: the article this lemma was seen
        # in most; fall back to domain, then the lemma itself
        trow = db.con.execute(
            "SELECT a.title FROM seen s JOIN articles a ON a.guid = s.article_guid "
            "WHERE s.lemma = ? ORDER BY s.count DESC LIMIT 1", (lemma,)).fetchone()
        domain = urlparse(src_url or "").netloc
        title = (trow[0] if trow else "") or domain or lemma
        cards.append({
            "lemma": lemma, "word": lemma, "pos": pos or "", "ipa": ipa or "",
            "audio": f"[sound:{af}]" if af else "", "audio_file": af or "",
            "meanings": trim_meanings(meanings, max_n), "examples": examples or "",
            "source": (f'<a href="{html.escape(src_url, quote=True)}">'
                       f'{html.escape(str(title)[:80])}</a>') if src_url else "",
            "tag_list": [f"src:{domain}"] if domain else [],
        })
    path = out_dir / "vocab_en_hu.apkg"
    if cards:
        write_apkg(cards, cfg, path, audio_dir)
    return len(cards), path


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def normalize_url(text):
    """Clean a pasted line into an http(s) URL; return "" if it isn't one."""
    text = text.strip().strip('"').strip("'").rstrip(",;")
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    p = urlparse(text)
    if p.scheme not in ("http", "https") or "." not in p.netloc:
        return ""
    return text


def read_links_file(path):
    """Read article URLs from a .txt file: one per line, # comments allowed."""
    urls = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            u = normalize_url(line)
            if u:
                urls.append(u)
            else:
                print(f"  ! ignoring non-URL line in {path}: {line[:60]}")
    return urls


def collect_links(args):
    """Gather article URLs from CLI args, a --input .txt file, or interactively."""
    links = []

    def add_text(text):
        text = text.strip()
        if not text:
            return
        fpath = Path(text).expanduser()
        if fpath.is_file():  # a .txt file containing a list of links
            urls = read_links_file(fpath)
            print(f"  read {len(urls)} link(s) from {fpath}")
            for u in urls:
                if u not in links:
                    links.append(u)
            return
        u = normalize_url(text)
        if u:
            if u not in links:
                links.append(u)
        else:
            print(f"  ! not a URL and not an existing file, ignored: {text[:80]}")

    if args.urls:
        for t in args.urls:
            add_text(t)
    elif args.input:
        fpath = Path(args.input).expanduser()
        if not fpath.is_file():
            print(f"Input file not found: {fpath}")
            return []
        add_text(str(fpath))
    else:
        print("Enter article URL(s) - one per line - or a path to a .txt file")
        print("containing links (one per line, # comments allowed).")
        print("Finish with an empty line, 'done', or Ctrl-Z / Ctrl-D.")
        while True:
            try:
                line = input("\nLink or .txt file: ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line.strip() or line.strip().lower() in ("done", "quit", "exit", "q"):
                break
            add_text(line)
    return links


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Article URLs -> Anki vocabulary cards (English -> Hungarian), no LLMs.")
    ap.add_argument("urls", nargs="*",
                    help="article URL(s) and/or path(s) to .txt files with links")
    ap.add_argument("--input", "-i", default=None,
                    help="path to a .txt file with links (one per line)")
    ap.add_argument("--config", default=str(Path(__file__).resolve().parent / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true",
                    help="extract + rank only; no enrichment, no DB writes")
    ap.add_argument("--max-articles", type=int, default=None,
                    help="process at most N of the given links")
    ap.add_argument("--limit-words", type=int, default=None)
    ap.add_argument("--no-audio", action="store_true")
    args = ap.parse_args(argv)
    cfg_path = Path(args.config)
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    base = cfg_path.parent
    if args.no_audio:
        cfg.setdefault("audio", {})["mode"] = "off"
    db = DB(base / cfg.get("db_path", "vocab.db"))
    fetcher = Fetcher(cfg.get("user_agent", "VocabCardPipeline/1.0"),
                      cfg.get("rate_limits") or {})
    nlp = spacy.load(cfg.get("spacy_model", "en_core_web_sm"))

    # 1) gather the links to process (interactive, CLI args, or --input file)
    links = collect_links(args)
    if not links:
        print("No links given - nothing to do.")
        return
    if args.max_articles:
        links = links[:args.max_articles]
    print(f"\nArticles to process ({len(links)}):")
    for i, u in enumerate(links, 1):
        note = "  (already processed before - new words only)" if db.article_seen(u) else ""
        print(f"  {i}. {u}{note}")
    if sys.stdin.isatty():
        try:
            ans = input("\nProceed? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = ""  # non-interactive stdin: treat as "yes"
        if ans in ("n", "no"):
            print("Aborted.")
            return

    run_batch(links, cfg, base, db, fetcher, nlp,
              dry_run=args.dry_run, limit_words=args.limit_words)


def run_batch(links, cfg, base, db, fetcher, nlp, *, dry_run=False,
              limit_words=None, article_meta=None):
    """Stages 2-9 for a list of article URLs: extract -> rank -> enrich -> output.

    Shared with rss_observer.py, which passes article_meta = {url: (guid, feed)}
    so that articles are registered with the feed item's GUID instead of the URL.
    Returns the list of card dicts written (empty on dry run or when no cards).
    """
    article_meta = article_meta or {}
    out_dir = base / cfg.get("output_dir", "out")
    out_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = out_dir / "audio"

    # 2-5) extract, filter, lemma, rank
    all_stats = {}
    for url in links:
        try:
            title, text = extract_article(fetcher, url)
        except Exception as ex:
            print(f"  ! fetch/extract failed for {url}: {ex}")
            db.log_error(url, "fetch", ex)
            continue
        if not text or len(text) < 300:
            print(f"  ! too little text, skipping: {url}")
            continue
        title = title or url
        stats = process_article(nlp, text, cfg)
        print(f"  * {title[:70]} -> {len(stats)} candidate lemmas")
        for lemma, s in stats.items():
            if lemma in all_stats:
                a = all_stats[lemma]
                a["count"] += s["count"]
                a["surfaces"].update(s["surfaces"])
                a["any_lower"] |= s["any_lower"]
                a["ner_cap"] += s["ner_cap"]
                for sent in s["sentences"]:
                    if len(a["sentences"]) < 8 and sent not in a["sentences"]:
                        a["sentences"].append(sent)
            else:
                s["source_title"] = title
                s["source_url"] = url
                all_stats[lemma] = s
        if not dry_run:
            guid, feed = article_meta.get(url, (url, "manual"))
            db.add_article(guid, url, title, feed)
            for lemma, s in stats.items():
                db.bump_seen(lemma, guid, s["count"])

    selected = select_words(all_stats, db, cfg)
    if limit_words:
        selected = selected[:limit_words]
    if dry_run:
        print(f"\nDRY RUN - {len(selected)} words would be carded:")
        for lemma, s, z in selected:
            surfaces = ",".join(list(s["surfaces"])[:4])
            print(f"  {lemma:<16} count={s['count']:<3} zipf={z:.2f}  surfaces={surfaces}")
        return []

    # 6-8) enrich + audio + assemble
    cards = []
    for lemma, s, z in selected:
        try:
            card = enrich_word(lemma, s, db, fetcher, cfg, audio_dir)
        except Exception as ex:
            print(f"  ! enrichment failed for '{lemma}' (will retry next run): {ex}")
            continue
        if card is None:
            print(f"  - no data anywhere for '{lemma}' -> skipped")
            db.upsert_word(lemma, status="skipped", reason="no-data",
                           headword=lemma, source_url=s.get("source_url", ""))
            continue
        card["source_title"] = s.get("source_title", lemma)
        card["source_url"] = s.get("source_url", "")
        domain = urlparse(card["source_url"]).netloc
        card["tag_list"] = [f"src:{domain}"] if domain else []
        card["tags"] = " ".join(card["tag_list"])
        card["source"] = (
            f'<a href="{html.escape(card["source_url"], quote=True)}">'
            f'{html.escape(card["source_title"][:80])}</a>')
        cards.append(card)
        db.upsert_word(lemma, status="carded", headword=lemma, pos=card["pos"],
                       ipa=card["ipa"], meanings=card["meanings"],
                       examples=card["examples"], audio=card["audio_file"],
                       source_url=card["source_url"], count=s["count"])
        print(f"  + {lemma:<16} [{card['meanings_kind']:<2}] {card['pos']:<8} {card['ipa']}")
    if not cards:
        print("No cards produced.")
        return []

    # 9) write outputs
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    tsv_path = out_dir / f"anki_import_{stamp}.tsv"
    write_tsv(cards, cfg, tsv_path)
    print(f"\nTSV:  {tsv_path}  ({len(cards)} cards)")
    if cfg.get("make_apkg", True):
        apkg_path = out_dir / f"vocab_{stamp}.apkg"
        try:
            write_apkg(cards, cfg, apkg_path, audio_dir)
            print(f"APKG: {apkg_path}  (deck + note type + audio embedded)")
        except Exception as ex:
            print(f"apkg failed: {ex}")
            db.log_error("", "apkg", ex)
    audio_mode = str(cfg.get("audio", {}).get("mode", "files"))
    if audio_mode == "files":
        print(f"Audio: {audio_dir}")
        print("       TSV route: copy these .mp3 files into your Anki collection.media")
        print("       folder. The .apkg route embeds them automatically.")
    elif audio_mode == "tag":
        print("Audio mode 'tag': no files generated. For native TTS put")
        print("  {{tts en_US:Word}}")
        print("into your card template - Anki only evaluates TTS tags inside templates,")
        print("not inside field content.")

    # 10) rebuild the cumulative EN→HU apkg (every carded word, one evergreen
    # file). Toggle: all_apkg in config.yaml. A failure never breaks the run.
    if cfg.get("all_apkg", True):
        try:
            n_all, all_path = build_all_apkg(db, cfg, out_dir, audio_dir)
            print(f"ALL:  {all_path}  ({n_all} cards - cumulative EN→HU deck)")
        except Exception as ex:
            print(f"all-apkg failed: {ex}")
            db.log_error("", "all_apkg", ex)

    # 11) regenerate the HU→EN reverse deck (offline, same vocab.db) so both
    # directions stay in sync; link mode AND rss_observer.py both end here.
    # Toggle: reverse_apkg in config.yaml. A failure never breaks the run.
    try:
        import make_reverse_apkg
        make_reverse_apkg.auto_reverse(cfg, base, len(cards))
    except ImportError:
        pass  # standalone copy without make_reverse_apkg.py: nothing to chain
    return cards


if __name__ == "__main__":
    main()
