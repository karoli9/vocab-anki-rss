#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 karoli9
"""
make_reverse_apkg.py — build the HU→EN reverse deck from vocab.db, fully offline.

For every English word already carded in vocab.db, create ONE reverse card
per Hungarian meaning:

  front: clean Hungarian headword
  back:  English word + IPA + the cached mp3 (hearing the English word is
         the reward for a correct guess)

Front cleanup — a light regex pass over the stored DictZone HTML:
  - <i>(főnév, gyakori)</i> blocks removed        (POS + frequency noise)
  - <small><i>(dictionary.com)</i></small> removed (source attribution)
  - "1. " numbering removed, tags stripped, entities unescaped
  - ALL parentheticals removed: they carry Hungarian context hints
    ("(optikai)") but also English answer leaks ("(lens)")
  - exact duplicates within one word collapsed (case-insensitive)

Words skipped:
  - lemmas on your extra_stopwords list (e.g. "lense")
  - words whose only "meanings" are English dictionary.com fallback
    definitions — no Hungarian at all (e.g. "mirrorless", "digicam")

Dedupe / coexistence with the EN→HU deck:
  - own deck (default "English::Articles (HU→EN)") and own note type
    ("Vocab HU-EN")
  - deterministic note GUIDs ("vocabhu-…" from lemma+meaning), so
    re-importing the .apkg updates instead of duplicating
  - every meaning is its own card, and the same Hungarian meaning under
    a different English word stays separate — nothing is collapsed

No network access: reads vocab.db + out/audio only.

Usage
  python make_reverse_apkg.py                    # -> out/vocab_hu_en.apkg
  python make_reverse_apkg.py --drop-loanwords   # also drop zoom→zoom cards
  python make_reverse_apkg.py --out my.apkg --deck "My::Deck"
"""
from __future__ import annotations

import argparse
import hashlib
import html
import re
import sqlite3
import sys
from pathlib import Path

import yaml

# fixed deck id, distinct from the EN→HU deck (1730485193) in vocab_pipeline
REV_DECK_ID = 1730485194
REV_MODEL_NAME = "Vocab HU-EN"
REV_TAG = "hu-en"

# English-definition fallback marker: words whose meanings_html carries a
# dictionary.com/wiktionary attribution have no Hungarian meaning at all.
EN_FALLBACK = re.compile(r"(?i)dictionary\.com|wiktionary")


def clean_meanings(meanings_html: str | None) -> list[str]:
    """Stored DictZone HTML -> list of clean Hungarian headwords/phrases."""
    txt = meanings_html or ""
    txt = re.sub(r"(?i)<i>.*?</i>", "", txt, flags=re.S)         # (főnév, gyakori)
    txt = re.sub(r"(?i)<small>.*?</small>", "", txt, flags=re.S)  # attribution
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html.unescape(txt)
    out: list[str] = []
    seen: set[str] = set()
    for line in txt.split("\n"):
        line = re.sub(r"^\s*\d+[.)]\s*", "", line).strip()   # "1. " numbering
        line = re.sub(r"\([^)]*\)", "", line)                # parentheticals
        line = re.sub(r"[\s\u00a0]+", " ", line).strip(" ,;-–—")
        if not line or line.casefold() in seen:
            continue
        seen.add(line.casefold())
        out.append(line)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Build the HU->EN reverse .apkg from vocab.db (offline).")
    ap.add_argument("--config", default=None,
                    help="config.yaml path (default: next to this script)")
    ap.add_argument("--db", default=None, help="vocab.db path (default: from config)")
    ap.add_argument("--out", default=None, help="output .apkg (default: out/vocab_hu_en.apkg)")
    ap.add_argument("--deck", default=None, help="deck name (default: '<deck> (HU→EN)')")
    ap.add_argument("--tags", default=None, help="tags (default: config tags + hu-en)")
    ap.add_argument("--drop-loanwords", action="store_true",
                    help="also drop cards whose Hungarian front equals the English word")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config) if args.config else \
        Path(__file__).resolve().parent / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    base = cfg_path.parent
    db_path = Path(args.db) if args.db else base / cfg.get("db_path", "vocab.db")
    audio_dir = base / cfg.get("output_dir", "out") / "audio"

    deck_name = args.deck or f"{cfg.get('deck') or 'English::Articles'} (HU→EN)"
    note_tags = (args.tags if args.tags is not None else cfg.get("tags") or "").split()
    if REV_TAG not in note_tags:
        note_tags.append(REV_TAG)
    stopwords = {str(w).lower() for w in (cfg.get("extra_stopwords") or [])}

    con = sqlite3.connect(db_path)
    rows = con.execute(
        "SELECT lemma, ipa, meanings_json, audio_file "
        "FROM words WHERE status='carded' ORDER BY lemma").fetchall()
    con.close()

    cards: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    skipped_stop: list[str] = []
    skipped_en: list[str] = []
    no_hu: list[str] = []
    loan_kept = 0

    for lemma, ipa, mj, af in rows:
        if lemma.lower() in stopwords:
            skipped_stop.append(lemma)
            continue
        if EN_FALLBACK.search(mj or ""):
            skipped_en.append(lemma)
            continue
        meanings = clean_meanings(mj)
        if not meanings:
            no_hu.append(lemma)
            continue
        audio_ok = bool(af) and (audio_dir / af).is_file()
        for m in meanings:
            pair = (lemma, m.casefold())
            if pair in seen_pairs:
                continue
            is_loan = m.casefold() == lemma.casefold()
            if is_loan:
                loan_kept += 1
                if args.drop_loanwords:
                    continue
            seen_pairs.add(pair)
            cards.append({
                "hu": m,
                "en": lemma,
                "ipa": html.escape(html.unescape(ipa or "")),
                "audio": f"[sound:{af}]" if audio_ok else "",
                "audio_file": af if audio_ok else "",
            })

    if not cards:
        print("No cards to build — nothing carded in the database?")
        return 1

    import genanki
    fields = ["Hungarian", "English", "IPA", "Audio"]
    model_id = int(hashlib.md5("|".join(fields).encode()).hexdigest()[:8], 16)
    model = genanki.Model(
        model_id, REV_MODEL_NAME,
        fields=[{"name": n} for n in fields],
        templates=[{
            "name": "Card 1",
            "qfmt": ('<div style="color:#aaa;font-size:70%;letter-spacing:2px;">'
                     'HU &rarr; EN</div>'
                     '<div style="font-size:170%;margin:14px 0;"><b>{{Hungarian}}</b></div>'),
            "afmt": ('{{FrontSide}}<hr id=answer>{{Audio}}'
                     '<div style="margin:10px 0;font-size:150%;"><b>{{English}}</b></div>'
                     '<div style="color:#666;">{{IPA}}</div>'),
        }],
        css=(".card{font-family:'Segoe UI',Arial,sans-serif;font-size:18px;"
             "text-align:center;background-color:#ffffff;}"),
    )
    deck = genanki.Deck(REV_DECK_ID, deck_name)
    for c in cards:
        note = genanki.Note(
            model=model,
            fields=[html.escape(c["hu"]), html.escape(c["en"]), c["ipa"], c["audio"]],
            guid="vocabhu-" + hashlib.md5(
                (c["en"] + "\x1f" + c["hu"]).encode("utf-8")).hexdigest()[:16],
            tags=list(note_tags),
        )
        deck.add_note(note)
    # one embedded copy per unique mp3 (many cards share one word's audio)
    media = list(dict.fromkeys(
        str(audio_dir / c["audio_file"]) for c in cards if c["audio_file"]))

    pkg = genanki.Package(deck)
    pkg.media_files = media
    out_path = Path(args.out) if args.out else \
        base / cfg.get("output_dir", "out") / "vocab_hu_en.apkg"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pkg.write_to_file(str(out_path))

    # ---- summary ----------------------------------------------------------
    n_audio = sum(1 for c in cards if c["audio_file"])
    print("vocab-anki-rss - HU→EN reverse deck (offline)")
    print(f"  carded words in db: {len(rows)}")
    if skipped_stop:
        print(f"  skipped (stopword):     {', '.join(skipped_stop)}")
    if skipped_en:
        print(f"  skipped (EN fallback):  {', '.join(skipped_en)}")
    if no_hu:
        print(f"  skipped (no HU meaning):{', '.join(no_hu)}")
    print(f"  cards built:        {len(cards)} "
          f"(avg {len(cards)/max(1,len(rows)-len(skipped_stop)-len(skipped_en)):.1f}/word)")
    print(f"  loanword cards:     {loan_kept} kept"
          + ("  [kept]" if not args.drop_loanwords else "  [dropped]"))
    print(f"  audio:              {n_audio}/{len(cards)} cards have sound "
          f"({len(media)} unique mp3s embedded)")
    print(f"  deck:               {deck_name}")
    print(f"  note type:          {REV_MODEL_NAME} (model_id {model_id}, "
          f"deck_id {REV_DECK_ID})")
    print(f"  output:             {out_path} "
          f"({out_path.stat().st_size/1e6:.1f} MB)")
    print("\n  sample cards:")
    for c in cards[:8]:
        print(f"    {c['hu']:<28} -> {c['en']}"
              + ("  [sound]" if c["audio_file"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())