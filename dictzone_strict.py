"""dictzone_strict.py - strict DictZone en->hu parsing + forced refetch.

Drop-in companion for vocab_pipeline.py:
  * parse_dictzone_strict(html)  - same output contract as the old
    parse_dictzone(), but LOCKED to the exact headword rows (no
    "attack assail" / "attack dog" / idiom rows), first 5 in page
    order, no frequency re-sorting.
  * refetch_dictzone.py CLI      - re-pulls every carded word from
    DictZone with aggressive retries (backoff + Retry-After) and
    rewrites cache + words rows. Stdlib only.
"""
import html as _ihtml
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import urllib.parse

POS_WORDS = ["noun", "verb", "adjective", "adverb", "pronoun",
             "preposition", "conjunction", "interjection"]
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
# matches pipeline FREQ_HU: freq 1 -> no label
FREQ_LABEL = {3: "gyakori", 2: "közepes"}


def _strip_tags(s):
    return _ihtml.unescape(re.sub(r"<[^>]+>", " ", s))


def _collapse(s):
    return re.sub(r"\s+", " ", s).strip()


def _headword(en_html):
    t = _collapse(_strip_tags(en_html))
    while True:
        m = re.match(r"^(UK|US)\s+", t)
        if not m:
            break
        t = t[m.end():]
    hw = t.split("[")[0]
    low = hw.lower()
    for w in sorted(POS_WORDS, key=len, reverse=True):
        m = re.search(r"\b" + w + r"\b", low)
        if m:
            hw = hw[:m.start()]
            break
    return _collapse(hw).casefold()


def parse_dictzone_strict(html_text):
    """Returns {'pos','ipa_uk','ipa_us','meanings','examples'} or None.

    meanings: first 5 Hungarian translations OF THE EXACT HEADWORD rows,
    in DictZone page order (its own relevance ranking), deduplicated.
    """
    m = re.search(r'<table[^>]*\bid="r"[^>]*>(.*?)</table>', html_text, re.S)
    if not m:
        return None
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S)
    entries = []  # (headword, en_html, hu_html)
    for tr in rows:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 2:
            continue
        entries.append((_headword(tds[0]), tds[0], tds[1]))
    if not entries:
        return None
    out = {"pos": None, "ipa_uk": None, "ipa_us": None,
           "meanings": [], "examples": []}

    # POS + IPA from the first (exact-word) row
    it = re.search(r"<i>(.*?)</i>", entries[0][1], re.S)
    if it:
        txt = _collapse(_strip_tags(it.group(1)))
        low = txt.lower()
        out["pos"] = next((w for w in sorted(POS_WORDS, key=len, reverse=True)
                           if re.search(r"\b" + w + r"\b", low)), None)
        uk = re.search(r"\[UK:\s*([^\]]+)\]", txt)
        us = re.search(r"\[US:\s*([^\]]+)\]", txt)
        if uk:
            out["ipa_uk"] = uk.group(1).strip()
        if us:
            out["ipa_us"] = us.group(1).strip()

    ref = entries[0][0]
    seen = set()
    for _hw, _en, hu in entries:
        if _hw != ref:
            continue  # skips "attack assail", "attack dog", idioms, inflections
        blocks = re.findall(r"<p[^>]*>(.*?)</p>", hu, re.S) or [hu]
        for blk in blocks:
            links = re.findall(
                r'<a[^>]*href="[^"]*hungarian-english-dictionary[^"]*"[^>]*>(.*?)</a>',
                blk, re.S)
            if not links:
                continue
            word = _collapse(_strip_tags(links[0]))
            if not word or word.casefold() in seen:
                continue
            seen.add(word.casefold())
            freq = 1
            fs = re.search(r'<span[^>]*class="[^"]*freq[^"]*"[^>]*>', blk)
            if fs:
                tag = fs.group(0)
                tm = re.search(r'title="([^"]*)"', tag)
                title = (tm.group(1) if tm else "").lower()
                freq = (3 if "frequent" in title else
                        2 if "medium" in title else
                        (_ihtml.unescape(blk).count("\u25fc") or 1))
            pim = re.search(r"<i>(.*?)</i>", blk, re.S)
            hu_pos = _collapse(_strip_tags(pim.group(1))) if pim else ""
            out["meanings"].append({"word": word, "freq": freq, "pos": hu_pos})
            rest = _collapse(_strip_tags(blk))
            if "=" in rest:
                left, right = rest.split("=", 1)
                left = re.sub(r"\[[^\]]*\]", "", left).strip(" .\u25fc")
                if 4 < len(left) < 140 and 2 < len(right) < 140:
                    out["examples"].append({"en": left, "hu": right})
    out["meanings"] = out["meanings"][:5]
    out["examples"] = out["examples"][:6]
    return out if out["meanings"] else None


def fetch_dictzone(word, retries=6, base_sleep=10.0):
    """Forced DictZone fetch: many retries, exponential backoff,
    honours Retry-After. Returns html or raises."""
    url = ("https://dictzone.com/english-hungarian-dictionary/"
           + urllib.parse.quote(word) + "/")
    delay = base_sleep
    last = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                raise  # word genuinely absent - fallback sources allowed
            if e.code in (429, 500, 502, 503) and attempt < retries:
                ra = e.headers.get("Retry-After")
                wait = int(ra) if (ra or "").isdigit() else delay
                time.sleep(wait)
                delay = min(delay * 2, 300)
                continue
            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2, 300)
        except Exception as e:  # timeouts, connection resets
            last = e
            if attempt < retries:
                time.sleep(delay)
                delay = min(delay * 2, 300)
    raise last


def meanings_to_html(meanings):
    """Same format as pipeline build_meanings_html (hu branch), so refetched
    cards look identical to pipeline-generated ones."""
    parts = []
    for i, m in enumerate(meanings, 1):
        label = FREQ_LABEL.get(m.get("freq"), "")
        meta = ", ".join(x for x in (_ihtml.escape(m.get("pos", "")), label) if x)
        parts.append(f'{i}. {_ihtml.escape(m["word"])}'
                     + (f" <i>({meta})</i>" if meta else ""))
    return "<br>".join(parts)


def refetch(db_path, only=None, dry_run=False, pause=3.0):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    q = "SELECT lemma FROM words"
    args = ()
    if only:
        q += " WHERE lemma = ?"
        args = (only,)
    words = [r["lemma"] for r in con.execute(q + " ORDER BY lemma", args)]
    print(f"{len(words)} words to refetch"
          + (" (dry run)" if dry_run else ""))
    ok = skipped = failed = 0
    for n, lemma in enumerate(words, 1):
        try:
            page = fetch_dictzone(lemma)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                skipped += 1
                print(f"  {lemma}: not on DictZone (404) - left as is")
            else:
                failed += 1
                print(f"  {lemma}: FAILED after retries ({e})")
            continue
        except Exception as e:
            failed += 1
            print(f"  {lemma}: FAILED ({e})")
            continue
        parsed = parse_dictzone_strict(page)
        if not parsed:
            skipped += 1
            print(f"  {lemma}: no parseable table - left as is")
            continue
        if dry_run:
            top = ", ".join(m["word"] for m in parsed["meanings"])
            print(f"  {lemma}: {top}")
            ok += 1
        else:
            now = time.strftime("%Y-%m-%dT%H:%M:%S")
            con.execute("INSERT OR REPLACE INTO cache(source,key,value,fetched_at)"
                        " VALUES('dictzone',?,?,?)",
                        (lemma, json.dumps(parsed, ensure_ascii=False), now))
            ipa = parsed.get("ipa_uk") or parsed.get("ipa_us")
            con.execute(
                "UPDATE words SET meanings_json=?, ipa=?,"
                " updated_at=? WHERE lemma=?",
                (meanings_to_html(parsed["meanings"]),
                 f"/{ipa}/" if ipa else None, now, lemma))
            con.commit()
            top = ", ".join(m["word"] for m in parsed["meanings"])
            print(f"  {lemma}: UPDATED -> {top}")
            ok += 1
        time.sleep(pause)
    print(f"done: {ok} ok, {skipped} skipped, {failed} failed")
    con.close()


if __name__ == "__main__":
    import argparse
    import urllib.parse  # noqa: F401  (used by fetch_dictzone)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", required=True, help="path to vocab.db")
    ap.add_argument("--only", help="refetch a single lemma")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pause", type=float, default=3.0,
                    help="seconds between words (default 3)")
    a = ap.parse_args()
    refetch(a.db, only=a.only, dry_run=a.dry_run, pause=a.pause)
