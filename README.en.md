# BriefMe · 今日简讯

*[中文](README.md)*

BriefMe pulls the **last 48 hours** of news from twenty-odd Chinese and
international outlets, has an AI sort it into categories and write short briefs,
and generates a web page you can open offline. One command a day, five minutes
to read. A button in the top-right switches the whole site between 中文 and English.

```
Home                 Chinese and overseas media Top 5 (one slot per event, not per article)
 ├─ Chinese media    four-column grid of 16 categories, filter by outlet on the left
 │   ├─ World Politics   AI event brief + every report in that category
 │   └─ By source    every report in the window grouped by outlet, no AI needed
 ├─ Overseas media   original headline stays; the translation goes underneath
 ├─ Explore         archive, updates, comparisons, research radar, saved items and usage
 └─ Journals        19 journals across 8 disciplines + five AI picks each for SCI/SSCI
                    (a separate track — it does not touch the news pipeline)
```

> The interface is fully bilingual out of the box. Translating the
> **AI-generated** text as well is opt-in — see [Language switching](#language-switching).

---

## Quick start

```bash
git clone <your repo URL>
cd briefme
pip install -r requirements.txt

cp .env.example .env      # Windows: copy .env.example .env
# For the lightweight workflow, set GEMINI_API_KEY for a Free Tier project.

python run.py --lite
```

The generated page opens automatically when the run finishes. To read it again
later, double-click `view.bat` — no need to re-run anything.

---

## Daily reading

| Command | What it does |
|---|---|
| `python run.py --preview` or `preview.bat` | Render the last saved edition under `preview/` using a disposable copy of the database. No API requests. |
| `lite.bat` | Windows launcher for Gemini only, at most four attempts including retries. Refresh the sources, both Top 5 lists and journal picks. Skip bulk translation, classification and category briefs. |
| `python run.py --lite` | Same Gemini-only policy and default cap. New unclassified stories are in the source and Explore views. |
| `python run.py --lite --compare --max-requests 5` | At most five attempts in total, including at most one Gemini request to select paired quotations from titles and short excerpts for up to three events. Only exact matches are cached. Local comparisons work without a model. |
| `python run.py --max-requests 20` | Example cap for a full run. The two event lists take priority when a request budget is configured. Zero disables all model calls. |
| `python run.py --no-ai --research` | Fetch sources and optional research metadata with no AI. |
| `python run.py --render-only` | Redraw the primary output at the current time without fetching. Older material remains in Explore. |
| `python run.py --serve` | Serve the existing site at 127.0.0.1:8791 for consistent cross-page storage. Stop with Ctrl+C. |
| `python run.py --mobile` or `python run.py --pdf` | Export the existing homepage as a single portable HTML file or PDF. Automatic PDF export requires the development dependencies and a browser. |
| `./tools/schedule.ps1` | Preview a Windows schedule. Add `-Install -At 08:00 -MaxRequests 4` to register a daily lightweight update while logged in. Manage it in Windows Task Scheduler. |

Use `--no-open` for unattended runs. Unknown options and incompatible combinations fail before network operations.

### Translation retries and results

- On HTTP 503, model calls retry after 5, 15 and 30 seconds. After four consecutive 503s from the same provider and model, its next call waits until 60 seconds have elapsed since the last failure. Retries and recovery calls count toward the request limits. Question answering and quotation selection retain their one-request limit.
- News titles, paper titles and each `--en` translation task get one recovery pass after their first round. This pass regroups temporary failures, unparseable replies and missing items. It skips saved translations, refusals and items rejected by quality checks. Reaching the request cap stops recovery and preserves completed work.
- The final summary counts each attempted item once. The success rate is the share of attempted items saved after recovery. Remaining work includes failures and unattempted items, including papers beyond the 300-per-run limit. The next full run picks up pending items still inside the time window.

### Reading and searching

Explore includes date and keyword search, new arrivals since the last Updates visit, a research radar, local question matching, saved items, and usage. Compare & track uses up to six retained editions per media group with related headlines within seven days on either side. Similar titles can be wrong, so original citations stay separate. The local archive can have gaps.

The optional `--research` flag sends search terms from `config/research.yaml` to arXiv and DBLP for a bounded sample of preprints and ICRA, IROS, CVPR and NeurIPS entries. These records appear in Explore and terminal search. DBLP entries with just a year are sorted by first discovery. Successful lookups have a 24-hour cooldown.

The web app uses local search only. Run `python -m newsagg.ask "Which papers discuss visual place recognition?"` for a terminal search. Adding `--ai` explicitly sends the question and up to eight matching titles, snippets, dates and source names to Gemini for one attempt. The CLI falls back to the local results if validation fails.

Reading state and preferences stay in browser storage. Use the JSON export and merge buttons to move them between browsers. Local files may have separate storage per page. The Listen button requires local voices. Both `output/` and `preview/` include a monthly index of historical material, operational status and usage. Use the mobile export to transfer only the front page.

## How it works

The news pipeline has five stages, each writing its output to a local SQLite
database so any stage can be re-run on its own. (Journals are a parallel track
that takes no part in these stages — see the Journals section.)

| Stage | What it does | Notes |
|---|---|---|
| **1. Fetch** | RSS / Google News / per-site parsing for a few outlets | Takes **headline, short excerpt, link** only — never the full article; also filters out non-article pages (see below) |
| **2. Translate** | English headline → Chinese | The original headline is never modified; the translation is stored in a separate column |
| **3. Classify** | 1–2 categories per article | Headline first; only reads the excerpt when the headline is not enough |
| **4. Aggregate** | Picks the Top 5 **events** per region | Local clustering and time balancing select up to 90 headlines. Independent sources adjust the final order once |
| **5. Summarise + render** | One brief per category, then static HTML | Plain static pages, no server required |

Some deliberate trade-offs:

- **Rolling 48-hour window.** The homepage and automatic news pipeline use the last 48 hours, measured by the outlet's **publication**
  time, not when the article was fetched. 48 rather than 24 so the site reads the
  same across time zones — check it before bed and after waking and you still
  won't miss what was published while you slept. Change `WINDOW_HOURS` in
  `newsagg/models.py` to adjust; Google News sources expand into several
  `when:Nd` queries to match the window automatically (see below).
- **Timestamps stored in UTC**, converted to your local time in the browser.
- **Briefs are computed up front**, not on click, so navigation is instant and
  the AI cost stays predictable.
- **Static output.** `output/` is just HTML — open it in a browser, copy it to a
  USB stick, and keep the archive private.
- **Non-article pages are dropped before they reach the database.** Google News
  also picks up stock quote pages (`SPYA.N - | Stock Price…`), show and podcast
  pages (`CNN Newsroom`) and topic tags (`Virginia - AP News`) and presents them
  as articles — around 12% of what gets fetched, in practice. They carry no
  content but would still be classified and summarised, so they are discarded at
  fetch time. The rules live in `JUNK_TITLE_PATTERNS` in `newsagg/fetch.py`, they
  deliberately err on the side of letting junk through rather than dropping real
  news, and **every dropped item is logged** so you can audit for false positives
  (see below).

---

## Configuring an AI provider

With a Gemini key configured, the default policy is exclusive to Gemini. Other providers are also supported.

**Reachable from mainland China:** DeepSeek, Zhipu GLM, Qwen, MiniMax
**Elsewhere:** ChatGPT, Gemini, Grok, Claude, Groq

To allow multi-provider fallback, explicitly set `BRIEFME_GEMINI_ONLY=0` and an order such as `AI_PROVIDERS=deepseek,qwen`. Other providers may charge for usage.

To add another provider, add one entry to `PROVIDERS` in `newsagg/ai.py`. As long
as it exposes an OpenAI-compatible endpoint, the URL, environment variable name
and model name are all it needs:

```python
"your-provider": Provider(
    name="your-provider",
    base_url="https://api.example.com/v1",
    api_key_env="YOUR_API_KEY",
    models={"default": "model-name"},
),
```

> Model names change over time. If you get a "model not found" error, check the
> provider's docs for the current name and edit that line.

### Protect the free allowance

BriefMe defaults to `gemini-3.5-flash-lite` for Gemini. Confirm the project tier and active limits in [AI Studio](https://aistudio.google.com/rate-limit). The program cannot tell whether billing is enabled. Set `BRIEFME_GEMINI_ONLY=1` to block all other providers even if the Gemini key is missing. Without a Gemini key, auto mode still supports existing deployments using other providers.

Optional `BRIEFME_GEMINI_RPD` and `BRIEFME_GEMINI_RPM` settings limit local attempts including retries. Leave unset for no local limit or set to zero to pause. Gemini quotas are shared across the Google project. Requests from other machines and apps are invisible locally. Explicit daily quota errors pause the model until midnight Pacific time, including after a restart.

`python -m newsagg.ai --quota` reads local counters without a test request. Use `--smoke-test` only for an actual test request. Explore shows seven days of reported usage and time taken. Optionally set `BRIEFME_GEMINI_USD_PER_MILLION` to two comma-separated input and output rates, such as `0,0` for a verified free project. This estimate does not access the bill.

Use `BRIEFME_GEMINI_MODEL` and `BRIEFME_GEMINI_EVENTS_MODEL` for optional model overrides. The OpenAI provider defaults to `gpt-6-luna`. Supported backends use JSON Schema with fallback to plain JSON. Category briefs use up to 40 candidates and can show per-line citations for new editions. Local checks flag some scale and causality errors. Check original reporting for important claims.

## Run modes

```bash
python run.py             # full run (calls the AI)
python run.py --cn-only   # mainland Chinese sources only
python run.py --all       # skip the connectivity probe, fetch everything
python run.py --no-ai     # fetch and render only, no AI calls
python run.py --manual    # spend no API credit — hand the AI work to a coding assistant
python run.py --en        # also generate the English version of the AI content
```

### Where the articles go when there is no AI

Categories come from the AI (or from `--manual`), so articles fetched under
`--no-ai` have no category and cannot appear on any category page. Each region
therefore has a permanent **by-source page** (`src-china.html` / `src-world.html`)
listing every report in the window grouped by outlet. It does not read the
category table, so **every article in the window is on it**, with or without AI.

Two entry points: a "Browse by source →" link under the filter sidebar on each
region page, and — only when articles really are missing because they are
unclassified — a note above the category grid stating how many and linking there.
A full `python run.py` makes that note disappear.

> This section exists because of a real bug. The original logic only fell back to
> an outlet listing when *nothing* in a region was classified — but classifications
> persist in the database, so after the first AI run the fallback never fired again.
> In the resulting mixed state, unclassified articles were invisible everywhere on
> the site: 1028 of them (38% of the window) were fetched but unreachable. A
> regression test now pins this: every article in the window must be findable in
> some page under `output/`.

### Auditing what got filtered out

Fetching discards non-article pages (stock quotes, show pages, topic tags). The
risk with rules like these is dropping real news, so **every dropped item is
logged together with the rule that caught it**:

```bash
python -m newsagg.fetch --dropped
```

Output is grouped by rule, with **the least-used rules first** — a rule that
caught forty stock quote pages is almost certainly fine, while one that fired
only once or twice is where a false positive would hide. Each entry shows the
outlet, the full headline and the original link, so you can open it and check.

To save it as a file (on Windows, don't use `>` — the console writes Chinese in
cp936 and mangles it):

```bash
python -m newsagg.fetch --dropped --out data/dropped-review.txt
```

If you find real news being dropped, edit the offending entry in
`JUNK_TITLE_PATTERNS` in `newsagg/fetch.py`; the next fetch will let it through.
The log lives in the `dropped_titles` table, deduplicated by URL — a page that
reappears every day occupies one row with a running count.

The reverse also matters: **after you add a rule, pages already in the database
stay there** and keep showing up on the pages. This re-checks the whole database
against the current rules (preview only by default):

```bash
python -m newsagg.fetch --purge-junk        # review the list first
python -m newsagg.fetch --purge-junk --yes  # delete once you're satisfied
```

Anything removed is logged to `dropped_titles` too, so `--dropped` can still show it.

### Journals

The fourth nav item: 19 journals grouped into 8 disciplines, plus five AI-selected
papers each for SCI and SSCI.

**Data comes from the public [Crossref](https://www.crossref.org/) API** — publishers
deposit their own metadata there, so one interface covers every journal, free and
without a key. That means no per-publisher scraping and no robots.txt to negotiate.
Records missing an abstract are topped up from [OpenAlex](https://openalex.org/).

| | Value | Why |
|---|---|---|
| Display window | 90 days | Quarterlies need it: *Demography* publishes 28 papers per 90 days, *Academy of Management Perspectives* 10. A 24-hour window would be empty most days |
| Picks drawn from | 30 days | Over 90 days the list would barely change for months |
| Fetch frequency | once per 24h | Papers do not update hourly |
| Title translation | 300 per run | Shares the daily quota with the news, so it is throttled by default. To clear the whole backlog at once: `python -m newsagg.paperai --translate-all` |
| Cap per journal | **none** | Everything in the window is kept, via Crossref cursor paging. Discipline pages group by journal and can be filtered by journal, so a prolific journal cannot bury a small one. Each journal still shows its **actual** coverage range, because output density varies by two orders of magnitude |
| Retention | 365 days | ~9,000 rows a year — nothing for SQLite |

**This is a separate track from the news.** Papers live in their own `papers` table
rather than in `articles`, because the translate / classify / Top-5 / summary steps
all query without a region filter — anything landing in `articles` gets swept into
the whole AI pipeline, burning tokens and polluting the news categories. A separate
table is structural isolation: the existing code cannot reach it.

**On the "cited" figure: that is the OpenAlex 2-year mean citedness, not the Clarivate
Journal Impact Factor.** The JIF is proprietary; this project cannot obtain it and
should not substitute another metric while implying otherwise.

**On how far to trust the five picks.** This step is a *selection* task: the model may
only choose from the supplied candidates and write one sentence that stays inside the
title and abstract. Every returned DOI must match a candidate, or the whole batch is
discarded and the previous picks kept. The page shows the current rate of missing abstracts and marks title-only selections. Journal metrics and
DOI links are emitted directly by the program, never by the model, so every entry can
be opened and checked.

To add a journal, edit `config/journals.yaml` with its ISSN, discipline and
`sci: true/false`. Note that a journal's print and electronic ISSNs are separate
records in Crossref, and picking the wrong one can return data that stopped years ago
(*World Politics* requires the electronic ISSN).

### Language switching

The button in the top-right switches the whole site; your choice is remembered.
There are two layers to it:

| | Needs `--en`? | What it covers |
|---|---|---|
| **Interface text** | No | Navigation, buttons, category names, outlet names, relative timestamps — all bilingual, built in |
| **AI-generated text** | Yes | English headlines for Chinese articles, category briefs, Top 5 events |

Without `--en`, switching to English still gives you an English interface; the
AI-written parts fall back to Chinese. Nothing goes blank and nothing errors.

`--en` works by **translating the Chinese output that was already generated**,
rather than running the whole AI pipeline a second time in English. That keeps
both languages describing the same events in the same order — otherwise the two
Top 5 lists would disagree and the toggle would be confusing — and it costs far
less. The trade-off is roughly 40% more AI calls per run, which is why it is off
by default.

> **The original headline is never replaced.** English reports always show the
> English headline as the main title, Chinese reports always show the Chinese one.
> Translations only ever appear as a subtitle, and which one appears depends on
> the interface language.

### Using `--manual` mode

For when you have no API credit but do have an AI coding assistant.
**Two steps:**

**Step 1 — you run:**

```bash
python run.py --manual
```

Fetching happens as usual, but instead of calling an AI it writes the pending
work into `manual/*.md` — one file each for translation, classification, Top 5
and briefs, each stating its task and output format. Add `--en` here too if you
want the English version; the assistant will be asked for both languages in the
same pass.

**Step 2 — you tell your assistant:**

> Handle the tasks in manual/

It reads those markdown files, writes the results to `manual/results.json`, and
**runs the load command itself**. Refresh the page when it's done.

---

<details>
<summary>If the assistant wrote results.json but didn't load it (manual fallback)</summary>

Run this yourself:

```bash
python -m newsagg.manual load manual/results.json && python -m newsagg.render
```

It does two things: reads the results from `results.json` into the database
(`load`), then regenerates the pages (`render`). Normally the assistant does
this for you and you never need to remember it.

</details>

---

## Notes for users in mainland China

**It works without a proxy — you just won't see the international outlets.**

At startup the program probes whether overseas sites are reachable, over the
same network path used for fetching:

- **Reachable** → all 23 sources are fetched normally
- **Not reachable** → it says so, skips the 17 overseas sources, and fetches the
  6 mainland outlets (Xinhua, CCTV News, Caixin, Yicai, Cankao Xiaoxi,
  Southern Weekly). The pages are generated as usual.

The point is to avoid having every overseas source time out one by one and drag
a single run out for minutes.

**The probe uses exactly the same network path as the fetching** (httpx with
`trust_env`), so proxy environment variables, a Windows system proxy (what
Clash / v2rayN normally set) and TUN/global mode are all detected correctly.
Users with a working connection are not blocked.

If it does get it wrong anyway — a very slow proxy, or routing rules that send
the probe domains direct — use `--all` to skip the probe and fetch everything:

```bash
python run.py --all
```

Conversely, if you know you have no access and want to skip the few seconds the
probe takes, use `--cn-only`.

The same applies to AI providers: DeepSeek, GLM, Qwen and MiniMax are directly
reachable from the mainland, so using one of those needs no proxy at all.

---

## Adding a news source

Edit `config/sources.yaml`:

```yaml
  - id: example                 # unique id
    name: 示例日报               # name shown in the Chinese interface
    name_en: Example Daily      # name shown in the English interface (falls back to name)
    region: china               # china or world
    lang: zh                    # zh or en
    method: rss                 # rss / gnews / scrape
    feeds:
      - https://example.com/rss.xml
```

- `rss` — use this whenever a feed exists
- `gnews` — for a broken or missing feed, fall back to a Google News `site:` query
- `scrape` — when neither works, write a parser for it in `newsagg/scrapers.py`

Then just run `python run.py`. No other code needs to change.

> **Leave `when:1d` as-is in gnews queries — the program expands it.**
> Google News returns at most ~100 results per query. With a 48-hour window the
> obvious move is `when:2d`, but measured, that *reduces* recent coverage: Xinhua
> returns 100 items under `when:1d`, all within 24h; under `when:2d` it is still
> capped at 100 but spread over two days, leaving only 50 within 24h. So each
> query is expanded into `when:1d`, `when:2d`, … and merged by URL: `1d`
> guarantees density near the present, larger `when` values fill in the tail.
> Measured for Xinhua: 155 unique items, 105 of them within 24h — better than
> either query alone. Changing `WINDOW_HOURS` adjusts this automatically.

---

## Project layout

```
config/sources.yaml     the source list (add sources here)
config/journals.yaml    the journal list (add journals here)
newsagg/
  fetch.py              fetching + the overseas connectivity probe
  scrapers.py           per-site parsing (respects robots.txt)
  classify.py           categories    translate.py  foreign -> Chinese headlines
  events.py             Top 5 events  summarize.py  category briefs
  english.py            --en mode: translates the Chinese output into English
  render.py             static site   ai.py         AI provider registry
  manual.py             export/load for --manual mode
  journals.py           journal fetching (Crossref)  paperai.py  paper titles + picks
templates/              page templates + CSS + front-end scripts (i18n.js runs the toggle)
run.py                  entry point   view.bat      opens the generated page
```

> **A note on the source comments.** The comments and docstrings throughout
> `newsagg/` are written in Chinese, as are the prompts sent to the AI — the
> prompts are functional, and rewriting them would change what language the model
> replies in. The code itself, along with all identifiers, is standard Python,
> and this file documents the behaviour of every module.

A fresh clone has empty `data/`, `output/`, `manual/` and `logos/` directories —
those are local artifacts and appear after the first run.

---

## Repeat runs, abstract enrichment and filters

- **Reuse news Top5:** when a region's candidate content, Chinese translations, prompt and ranking rules are unchanged, reuse its intact, unexpired batch with the original generation time and English text. New, corrected or expired candidates and prompt-version changes trigger generation. Failures retain the previous result and retry next run. Legacy batches without a fingerprint generate once after upgrading. Explicit manual imports replace results and invalidate automatic reuse.
- **Share abstract lookups:** among papers fetched in this run, rotate through journals with missing abstracts from the last 30 days, newest first within each journal. Unused shares go to the remaining journals. The limit remains 260 papers per run, with existing per-request retries; duplicate DOIs do not consume extra slots, and saved abstracts are reused.
- **Show filtered counts and empty results:** source-group counts and page totals follow the trivia filter. An empty-result message also appears when sources remain selected but every item is filtered out. Journal filters affect discipline browsing and detail lists; SCI/SSCI picks remain complete, as stated on the journal page.

---

## Source status and offline verification

After a run, open **Source status** in the navigation. Each outlet and journal shows success, empty, partial, failed or skipped status, the last complete success, fetched/new counts and the reading-window count at that attempt. Expand the last five attempts to inspect errors. The `fetch_runs` table retains the full history; later successes do not erase failures. History begins with the first run after this update. Existing journal success timestamps are retained, but past errors cannot be reconstructed. Journal status covers the primary Crossref fetch; OpenAlex enrichment keeps its existing logs.

Development checks require Node.js and the extra dependencies below. Windows uses installed Microsoft Edge; other systems need Playwright Chromium:

```sh
python -m pip install -r requirements-dev.txt
# Non-Windows only:
python -m playwright install chromium

python tools/verify.py
python tools/verify_snapshot.py --browser
python tools/check_coverage.py
```

- `verify.py` runs fixed Python regressions, browser fault fixtures and the real source-filter script: dates, late classification, incomplete AI replies, manual batches, rollover and fetch recovery.
- `verify_snapshot.py --browser` migrates a temporary copy of the real database, renders the entire site and checks browser reachability, visibility and filters. It verifies the original database and output files remain unchanged. Nonempty news and paper samples are required.
- `check_coverage.py` reads existing output and the database at the homepage's generation window. Only visible links reachable from the homepage count. Orphan pages, URL comments and hidden elements cannot pass. It exercises each source, none/all and trivia filters. If data changed after generation, render again before checking. Exit codes: 0 passed, 1 problems found, 2 incomplete. Empty sample types are explicitly unverified; an entirely empty sample never passes.

Checks use temporary files and isolated headless browser processes, without reading `.env`, calling live news/AI services or changing your browser preferences. They check local pages, not whether external articles are reachable online. Playwright is a development dependency and is not needed for normal `run.py` use.

---

## Permissions and privacy

**No administrator rights are required.** A normal `python run.py` is enough and
will not trigger a UAC prompt.

| | |
|---|---|
| **Reads** | Your system proxy settings (read-only, current user); the API key you put in `.env` |
| **Writes** | Local data, output, manual tasks, previews and temporary test files |
| **Network** | News feeds, metadata sources and selected AI providers |

**Why it reads the system proxy:** to decide whether outgoing requests should go
through a proxy. That step is done by the `httpx` / `urllib` standard library, not
by any call in this project's code; `pip`, `requests` and most other tools take the
same path. On Windows it reads the current user's `Internet Settings` — the same
proxy box you see in Internet Options — and the standard library implementation
only queries it, never writes to it.

AI features send selected titles, excerpts, prompts and internal IDs to the configured provider. Development checks use temporary files and headless browsers. Scheduled tasks require explicit installation.

**About antivirus software:** a `.py` script run from source is not usually
flagged. If you package it into an `.exe` yourself with something like
PyInstaller, you may hit the false positives those packers are known for — that
comes from the packaging, not from this project's code.

The Python implementation is in `newsagg/` and browser logic in `templates/`.

---

## Content and copyright

- Only **headlines, excerpts of at most 300 characters, and links** are fetched
  and displayed. Full article text is never fetched or stored.
- Every item names its source outlet and links back to the original.
- Sites with a custom parser have their `robots.txt` checked first; disallowed
  paths are not fetched.
- The public repository does not include your local archive.
- Outlet logos are third-party trademarks and are not distributed with the
  repository. When an image is missing the page falls back to a text badge.
  To add your own, put the files in `logos/` — see the README in that directory.

This project is intended for personal reading. If you deploy it publicly or use
it commercially, check the terms of the outlets involved yourself — their rules
on republication and aggregation are not the same.

The code is MIT licensed; see [LICENSE](LICENSE).
