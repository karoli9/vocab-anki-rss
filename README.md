# vocab-anki-rss

**RSS feeds (or pasted article links) → Anki vocabulary cards (English → Hungarian) — no LLMs.**

- Watch RSS/Atom feeds for new articles (or give it links directly — typed in
  one by one, or listed in a `.txt` file),
- it extracts useful English vocabulary,
- looks up Hungarian meanings and pronunciation from real dictionaries,
- writes three example sentences per word,
- generates an audio pronunciation,
- and exports an importable `.apkg` (or TSV).

Words and articles it has already processed are tracked in a local SQLite database, so it only ever adds *new* material.

---

## What each card contains

| Field | Content | Source |
|---|---|---|
| **Word** | the lemma (e.g. *attack* from *attacked*) | spaCy lemmatization |
| **POS** | noun / verb / adjective / adverb … | parsed from DictZone |
| **IPA** | UK + US pronunciation | DictZone, fallback eng-to-ipa (CMU) |
| **Audio** | `[sound:vocab_<word>.mp3]` — real mp3, embedded in the .apkg | edge-tts (Microsoft neural voice) |
| **Meanings** | up to 5 Hungarian translations — the **first 5 exact-headword rows in DictZone page order** (no idiom/phrase contamination), with *gyakori* / *közepes* frequency markers when DictZone labels them | DictZone (strict parser) |
| **Examples** | 3 short sentences with the word **bolded** | pulled from the actual article + dictionary examples |
| **Source** | link to the article the word came from | the URL you provided |
| **Tags** | configurable, default `vocab` | — |

The card front also speaks the word via Anki's native `{{tts en_US:…}}` (see
[Anki setup](#4-import-into-anki)).

## How it works

```
Article URLs (typed in, CLI args, or a .txt file) ──▶ fetch article pages
         ──▶ extract clean article text (trafilatura, bs4 fallback)
         ──▶ tokenize (spaCy) ──▶ keep content words ≥ 4 letters
         ──▶ drop proper nouns (POS + NER + capitalization heuristic)
         ──▶ drop stopwords / function words (wordfreq band)
         ──▶ group by lemma ──▶ rank by article frequency × word frequency
         ──▶ skip words already in vocab.db
         ──▶ enrich: DictZone STRICT (first 5 exact-headword HU meanings,
                     page order + IPA + examples)
                     → Wiktionary (HU translations / EN definitions)
                     → dictionary.com (EN definition fallback)
                     → dictionaryapi.dev (last resort)
         ──▶ audio: edge-tts mp3 per word
         ──▶ export: Anki TSV + .apkg with embedded audio
```

All dictionary responses are cached in SQLite (default TTL 30 days) with per-domain rate
limits, so repeat runs are fast and polite to the sources.

## Requirements

- **Python 3.10+** (developed and tested on 3.15)
- **Anki 2.1.55+** desktop (for native TTS and .apkg import; older versions import the TSV fine)
- Internet access (article pages + dictionaries + TTS)
- Optional: a Microsoft account is **not** needed — edge-tts uses the public endpoint

## 1. Installation

```bash
# Clone the repository
git clone https://github.com/karoli9/vocab-anki-rss.git
cd vocab-anki-rss

# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate          # Linux / macOS
.venv\Scripts\activate            # Windows (PowerShell / CMD)

# Install dependencies
python -m pip install --upgrade pip
pip install -r requirements.txt

# Download the spaCy English model (lemmatization + proper-noun detection)
python -m spacy download en_core_web_sm
```

> **Tip:** the spaCy model must match your spaCy major/minor version — the command above
> always installs the right one. If `spacy.load("en_core_web_sm")` fails later, re-run it.

## 2. Configure

Edit `config.yaml`. The important knobs:

| Key | Default | Meaning |
|---|---|---|
| `min_word_length` | `4` | minimum letters per word |
| `pos_filter` | `[NOUN, VERB, ADJ, ADV]` | part-of-speech tags to keep |
| `max_zipf` | `6.0` | words above this frequency are treated as function words and dropped (lower ⇒ fewer easy words like *say*, *free*, *city*) |
| `min_zipf` | `0.0` | `0` = off; raise to ~`2.0` to skip very rare words |
| `proper_noun_zipf` | `4.0` | words above this frequency are kept even if always capitalized |
| `extra_stopwords` | `[]` | your own word blacklist, e.g. `[said, says]` |
| `max_words_per_run` | `0` | per-run card cap; `0` = unlimited |
| `max_meanings` / `max_examples` | `3` / `3` | top HU meanings / example sentences per card; outputs trim older stored 5-meaning rows |
| `fill_examples_from_dictzone` | `true` | also fill example sentences from DictZone's own examples |
| `audio.mode` | `files` | `files` = mp3 + `[sound:]` tag, `off` = silent cards |
| `audio.provider` | `edgetts` | `edgetts` (neural voice) or `dictcom` (dictionary.com recording) |
| `audio.voice` | `en-US-JennyNeural` | any Azure neural voice, e.g. `en-GB-SoniaNeural` |
| `deck` / `tags` | `English::Articles` / `vocab` | Anki deck + tag |
| `make_apkg` | `true` | also build a ready-to-import `.apkg` |
| `reverse_apkg` | `true` | rebuild the HU→EN reverse deck after card-producing runs |
| `all_apkg` | `true` | rebuild the cumulative `vocab_en_hu.apkg` (every carded word) |
| `cache_ttl_days` | `30` | cached dictionary responses older than this are refetched |
| `wiktionary_contact` | `""` | **put your email here** — Wikimedia asks for it in the User-Agent |
| `rate_limits` | see file | minimum seconds between requests per domain |

## 3. Run it

Just run it — it asks which articles to process:

```text
Link or .txt file: https://www.petapixel.com/some-article
Link or .txt file: my-reading-list.txt    <- a .txt with one URL per line (# comments OK)
Link or .txt file:                        <- empty line = done
```

You can also skip the prompts and pass everything on the command line:

```bash
# URLs and/or .txt files as arguments
python vocab_pipeline.py https://www.petapixel.com/some-article my-reading-list.txt

# Or a single list file
python vocab_pipeline.py --input my-reading-list.txt

# Preview only — shows candidate words, writes nothing
python vocab_pipeline.py --input my-reading-list.txt --dry-run

# Useful flags
python vocab_pipeline.py --input my-reading-list.txt --max-articles 5   # only the first 5 links
python vocab_pipeline.py --input my-reading-list.txt --limit-words 10   # cap total new cards
python vocab_pipeline.py --input my-reading-list.txt --no-audio         # skip mp3 generation
python vocab_pipeline.py --config other.yaml                            # alternate config
```

Every run ends with fresh `out/*.tsv` + `out/*.apkg` files. Words that were already carded
in earlier runs are skipped automatically (SQLite), so re-submitting an article you've
processed before is safe — you only get *new* words from it. Every run that produces cards
also rebuilds two evergreen files: `out/vocab_en_hu.apkg` — the cumulative EN→HU deck with
*every* carded word (§5) — and `out/vocab_hu_en.apkg`, the HU→EN reverse deck (§5), so
nothing ever falls out of sync (`all_apkg` / `reverse_apkg` in `config.yaml` toggle them).

Output lands in `out/`:

- `anki_import_<timestamp>.tsv` — Anki TSV with `#separator:tab`, `#html:true`, deck & tag directives
- `vocab_<timestamp>.apkg` — deck + note type + embedded mp3s (easiest import)
- `audio/vocab_<word>.mp3` — the pronunciation files
- `vocab_en_hu.apkg` — cumulative EN→HU deck (every carded word), rebuilt automatically
- `vocab_hu_en.apkg` — HU→EN reverse deck, rebuilt automatically after card-producing runs

## 4. RSS feed mode

`rss_observer.py` watches RSS/Atom feeds and turns **new** articles into cards —
the same pipeline, same dedupe, no links to collect by hand.

```bash
python rss_observer.py --once            # poll each feed once, then exit
python rss_observer.py                   # watch mode: poll every N minutes (config)
python rss_observer.py --once --dry-run  # preview what's new; card nothing
```

- **Feeds** live in `feeds.txt` in the same folder as the scripts — found
  automatically, no path to configure (one URL per line, `#` comments
  allowed); RSS 2.0, RSS 1.0/RDF and Atom are all supported.
- **New items only.** Every feed item is queued in the `feed_items` table of
  `vocab.db` by its feed GUID; articles already processed (or deliberately
  skipped) never come back, even when they show up in another feed.
- **First poll of a feed** keeps only the newest `max_articles_per_poll` items
  and marks the rest of the backlog `skipped_old` — so a fresh setup doesn't
  drown you in hundreds of old articles.
- **Failures retry** up to `max_retries_per_article` times, then stay parked in
  the queue instead of blocking the feed.
- Everything else — word filtering, DictZone lookups, audio, `.apkg` export,
  dedupe against your link-mode history — is identical to `vocab_pipeline.py`.

Tune it in `config.yaml` under `rss:` (poll interval, per-poll cap, feed-age
limit, retries). To run it unattended on Windows, use Task Scheduler with
`python rss_observer.py --once` on a schedule.

## 5. Import into Anki

### Easiest: the .apkg

**File → Import…** → select `out/vocab_<timestamp>.apkg`. It creates the deck
`English::Articles` and the note type `Vocab EN-HU` (8 fields + styled template).
The mp3s are embedded, so they sync to AnkiWeb / AnkiMobile / AnkiDroid automatically.
Re-importing the same file is safe — notes are GUID-keyed by lemma, so duplicates are
merged, not added.

### Alternative: the TSV

1. Copy `out/audio/*.mp3` into your collection's media folder:
   - Windows: `C:\Users\<you>\AppData\Roaming\Anki2\<profile>\collection.media\`
   - macOS: `~/Library/Application Support/Anki2/<profile>/collection.media/`
   - Linux: `~/.local/share/Anki2/<profile>/collection.media/`
2. Import `out/anki_import_<timestamp>.tsv` (File → Import). The header directives
   (`#separator:tab`, `#html:true`, `#deck`, `#tags`) are picked up automatically.
3. Map the 8 columns to the note type `Vocab EN-HU` — fields in order:
   `Word, POS, IPA, Audio, Meanings, Examples, Source, Tags`.

### Native TTS

The card front contains `{{tts en_US:Word}}`, which speaks the word with your OS voice
(Anki 2.1.55+ desktop). If TTS isn't available it simply renders nothing — the embedded
mp3 in the Audio column is the reliable fallback on every platform.

### The cumulative deck: `out/vocab_en_hu.apkg`

Rebuilt automatically after every run that produces cards (toggle: `all_apkg`). Contains
**every** carded word in one file — same note type, deck and GUIDs as the per-run `.apkg`s,
so importing it is idempotent and it supersedes the timestamped files: import this one and
you are always current.

### The reverse deck: `out/vocab_hu_en.apkg`

Built automatically at the end of every run that produces cards (or by hand with
`python make_reverse_apkg.py`). Importing it creates the separate deck
`English::Articles (HU→EN)` and note type `Vocab HU-EN` — one card per Hungarian
meaning (up to `max_meanings` per word): front is the cleaned Hungarian headword, back is the English word + IPA +
the same mp3. No example sentences. Re-importing is safe: notes are GUID-keyed per
(word, meaning), and the same Hungarian meaning under different English words stays
separate.

## Data sources

The enrichment chain, in order of preference:

1. **[DictZone](https://dictzone.com/english-hungarian-dictionary/)** — primary. Parsed by the
   **strict parser** (`dictzone_strict.py`): only rows whose headword is the exact lemma are
   accepted (no *"attack assail"* / *"attack dog"* idiom rows), and the **first 5 in page
   order** are kept — no re-sorting. Also provides UK/US IPA and example sentences with HU
   translation. Frequency markers (*gyakori*, *közepes*) appear when DictZone labels them.
2. **[Wiktionary](https://en.wiktionary.org/)** — Hungarian translation sections / English definitions (paced at 3 s per request).
3. **[dictionary.com](https://www.dictionary.com/)** — English-definition fallback + real human pronunciation recordings (`provider: dictcom`).
4. **[dictionaryapi.dev](https://dictionaryapi.dev/)** — last-resort definitions.

If a word has no reliable Hungarian entry, the card falls back to an **English definition**
(clearly marked) rather than a machine translation.

> Why not Glosbe / SZTAKI / DeepL / Google Translate? They were all tested: Glosbe, SZTAKI,
> Tatoeba and DeepL block automated access (403 / bot checks), and Google Translate is the
> least accurate of the lot anyway — deliberately last resort. The sources above were
> verified working and are scraped politely (custom UA, rate limits, 30-day cache).

## Fixing stale or wrong translations

Cards built with an older version of the pipeline may carry truncated or idiom-merged
meanings (e.g. *attack* showing "attack assail"). The standalone refetch tool re-pulls
**every carded word** from DictZone with the strict parser and rewrites the cache + the
word's meanings and IPA, in exactly the same format the pipeline produces:

```bash
python dictzone_strict.py --db vocab.db                 # refetch all carded words
python dictzone_strict.py --db vocab.db --dry-run       # preview only, writes nothing
python dictzone_strict.py --db vocab.db --only attack   # single word
python dictzone_strict.py --db vocab.db --pause 5       # slower (default 3 s between words)
```

It retries aggressively with exponential backoff (honouring `Retry-After`) when DictZone
rate-limits, and uses stdlib only — no extra dependencies. After refetching, re-import the
TSV/apkg or simply run the pipeline again to regenerate the deck.

## How deduplication works

`vocab.db` (SQLite, created automatically, git-ignored) has five tables:

- **articles** — URLs of the articles you submitted (so you can see what's been used)
- **words** — lemma → status (`carded` / `skipped`), plus its cached meanings/IPA ⇒ each word is carded once
- **seen** — auxiliary dedupe cache
- **cache** — dictionary responses with timestamps (TTL from config) ⇒ no hammering
- **feed_items** — (RSS mode) the observer's work queue: every feed item with
  its status (`new` / `done` / `skipped_old` / `skipped_dup`) and retry count

Delete `vocab.db` to start over from scratch (or individual rows to re-learn a word).

## Project structure

```
vocab-anki-rss/
├── vocab_pipeline.py    # the whole pipeline (single file)
├── rss_observer.py      # RSS/Atom feed watcher → same pipeline
├── feeds.txt            # the feeds to watch (edit me)
├── dictzone_strict.py   # strict DictZone parser + standalone refetch tool
├── make_reverse_apkg.py # HU→EN reverse deck builder (auto-chained after runs)
├── config.yaml          # filters, audio, output, rate limits, rss settings
├── requirements.txt
├── README.md
├── LICENSE
├── vocab.db             # generated: dedupe + dictionary cache (git-ignored)
└── out/                 # generated: TSV, apkg, audio/  (git-ignored)
```

## Troubleshooting

| Problem | Fix |
|---|---|
| `ModuleNotFoundError: en_core_web_sm` | `python -m spacy download en_core_web_sm` |
| HTTP 429 from DictZone | built-in retry handles it; if frequent, raise `dictzone.com` in `rate_limits` |
| Meanings look like merged idioms (*"attack assail"*) | stale cache from before the strict parser — run `python dictzone_strict.py --db vocab.db` |
| edge-tts fails (firewall/proxy) | switch `audio.provider: dictcom` or `audio.mode: off` |
| Wiktionary returns 403 | set `wiktionary_contact: you@example.com` in config |
| Cards show English definitions | expected fallback when no HU entry exists (see above) |
| `[sound:]` tag silent in Anki | mp3 not in `collection.media` — use the .apkg instead, or copy the files |
| Too many easy words (*good*, *thing*…) | lower `max_zipf` (e.g. 5.5) or add them to `extra_stopwords` |

## License

GPL-3.0-only — see [LICENSE](LICENSE).

You are free to use, study, modify, and share this tool, but any modified
version you distribute must carry the same GPL-3.0 license (copyleft).
