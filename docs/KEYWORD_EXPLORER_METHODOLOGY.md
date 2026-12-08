# Keyword Explorer — Methodology

**Last updated:** 2026-12-08
**Corpus size at this writing:** 596 jobs
**Vocabulary size eligible for synonym lookup:** 4133 terms
**Synonym groups in current map:** 150

---

## What This Tool Measures

The Keyword Explorer searches the **full text of job descriptions**
posted on PhilJobs.org. It does NOT search:

- AOS (Area of Specialization) labels
- AOC (Area of Competence) labels
- Job titles
- Institution names

This choice is deliberate. Labels reflect institutional and political
choices about how to frame a position; descriptions reflect the actual
work the position is asking for. The two can diverge — for example,
a department may hire someone whose research is on philosophy of race
but avoid labeling the AOS that way for political reasons. By
searching description text only, this tool measures content rather
than framing.

---

## Pipeline Overview

1. **Scrape** PhilJobs.org weekly. Job description text is stored
   per-job in `data/all_jobs.json` under the `description` field.
2. **Strip EEO boilerplate** from descriptions before tokenizing.
3. **Tokenize** descriptions into lowercase word lists.
4. **Filter stopwords** — both generic English stopwords and academic
   job-board boilerplate ("application", "candidates", "faculty",
   etc.).
5. **Identify corpus-frequent terms** (in >80% of descriptions) for
   the bubble-display stopword list. These remain searchable but are
   filtered from the bubble chart to avoid noise.
6. **Generate synonym map** via claude-sonnet-5-5 (see Synonym Expansion).
7. **Embed** the per-job term index, synonym map, and stopword list
   into the dashboard HTML.
8. **Search runs client-side** in the browser: stems the query,
   expands via the synonym map, matches against per-job stem sets.

---

## Key Methodological Choices

### 1. EEO / Equal-Opportunity-Employer Statement Stripping

Almost every academic job description ends with an EEO statement like:

> "The University is an equal opportunity employer and considers
> applicants without regard to race, color, religion, national origin,
> age, sex, gender identity, sexual orientation, veteran status, or
> disability."

Without filtering, these sentences flood the keyword search. Searching
`race` for example would surface 40+ jobs whose only mention of "race"
is in the EEO statement — not actual philosophy-of-race openings.

**Algorithm:** Each sentence is checked against a list of EEO trigger
words: `equal`, `opportunity`, `affirmative`, `regardless`, `protected`,
`veterans`, `disabilities`, `ancestry`, `ethnicity`, `origin`,
`orientation`, `nondiscrimination`, `discrimination`, `harassment`,
`pregnancy`, `citizenship`, `genetic`, `creed`, `nationality`. Any
sentence containing **2 or more** trigger words is stripped before
tokenization.

**Verified impact:** During development, searching `race` dropped from
42 noisy matches (mostly EEO statements) to 9 substantive philosophy-
of-race jobs.

**Known trade-off:** Some legitimate content can be lost. A sentence
like "We welcome applications from diverse candidates including those
from historically excluded groups" might be stripped if it contains
2+ triggers. The trade-off was deemed acceptable because clean signal
on philosophical content matters more than capturing every diversity
statement.

### 2. Stopword Filtering

Three layers of filtering are applied:

1. **Generic English stopwords**: the, and, our, etc.
2. **Academic job-board boilerplate**: application, candidates,
   faculty, university, department, professor, qualification,
   experience, etc. The full list lives in `KEYWORD_STOPWORDS` near
   the top of `scraper.py`.
3. **Corpus-frequency bubble stopwords**: terms appearing in >80% of
   job descriptions get filtered from the bubble chart display (but
   remain searchable). In the current corpus: `philosophy`, `research`.

### 3. Stemming (Recursive)

A rule-based stemmer applies suffix rules repeatedly until the word
stops changing. This lets "feminists" → "feminist" → "femin" all
collapse to a single stem, which keeps morphological variants from
fragmenting bubble groups.

| Suffix | Replacement | Example |
|--------|-------------|---------|
| -ies   | -y          | studies → study |
| -ism   | (drop)      | feminism → femin |
| -ist   | (drop)      | feminist → femin |
| -ing   | (drop)      | teaching → teach |
| -ed    | (drop)      | tested → test |
| -es    | (drop)      | classes → class |
| -s     | (drop)      | ethics → ethic |

Words 3 characters or shorter are not stemmed. The same stemmer runs
in Python (at scrape time, for vocab building) and in JavaScript (at
search time, for query expansion). The Python implementation lives in
`_keyword_stem`; the JS implementation in `kwStem` — they are kept
in lockstep.

### 4. Synonym Expansion (Claude)

Each Monday, the top 150 most frequent corpus terms are sent to
`claude-sonnet-5-5` (effort low, run through Claude Code) in batches of 25.
The prompt explicitly asks for FIELD-DEFINING terms only — alternative
names the academic discipline uses for the same subfield — and not
broadly related or co-occurring concepts:

> For each keyword below, list 4-10 FIELD-DEFINING synonyms —
> alternative names the academic discipline uses for the same
> subfield, research area, or concept.
>
> INCLUDE: morphological variants (feminism / feminist); alternative
> names for the same subfield (gay / queer / LGBTQ; AI / artificial
> intelligence / machine learning); standard academic terminology
> that NAMES this area.
>
> EXCLUDE: broadly related concepts that aren't field names (e.g.
> 'patriarchy' or 'intersectional' for feminism — these are concepts
> WITHIN feminism, not names FOR it); co-occurring topics (e.g.
> 'ethics' for race — they appear in the same postings but aren't
> synonyms); generic adjectives or institutional jargon.

This selective framing matters because the synonym map is the *only*
source for the bubble chart (see Section 5). Loosely-related terms
would produce noisy bubbles.

The response is parsed, validated (must be valid JSON; non-list values
are dropped), and cached to `data/synonym_map.json` and re-embedded
in the dashboard. If the API call fails or the API key is missing,
the dashboard still works — search falls back to stemming only.

The current synonym map is documented in human-readable form at
[SYNONYMS.md](SYNONYMS.md).

### 5. Bubble Chart Construction (Co-occurrence + Lift)

When a user searches for a term, the bubble chart shows **other
concepts that co-occur with the query in matching job descriptions**,
ranked by how *distinctively* they're associated with that query.
This answers: "given that a posting mentions feminism, what other
philosophy topics tend to show up alongside it?"

1. **Match jobs.** Find every job whose description (after EEO
   stripping and stopword filtering) contains the query, any of its
   stem variants, or any of its synonyms (from Section 4's map).
2. **Tally co-occurring stems.** For each matching job, walk its
   unique stems and increment a counter. The query's own stems and
   the corpus-wide bubble stopwords (terms present in >80% of all
   descriptions, e.g. "philosophy") are excluded so they don't
   crowd out distinctive signals.
3. **Apply a minimum-count floor.** A stem must appear in at least
   `max(2, ceil(5% of matching jobs))` matching descriptions to be
   eligible. This filters single-job coincidences.
4. **Score by lift.** For each eligible stem `t`:

   ```
   lift(t) = P(t | matches query) / P(t | corpus)
          = (count_in_matching / |matching|) / (count_in_corpus / |corpus|)
   ```

   Lift > 1 means the stem appears more often in matching jobs than
   in the corpus generally. Lift around 1 means the stem is just
   evenly distributed (background noise). Lift selects bubbles that
   tell the user something specific about the query, not what's
   merely popular.
5. **Render top 18 by lift.** Bubble *size* is proportional to raw
   count (intuitive: "this many matching jobs mention it") while
   *selection* is driven by lift. Tooltip shows both numbers.
6. **Force-directed layout** via D3 with the query bubble visually
   distinct. Each bubble is clickable; clicking drills into a new
   search for that term.

**Why lift rather than raw count?** Raw count would over-promote
terms that are common everywhere (teaching, research, students)
rather than terms specifically associated with the query. The 80%
bubble-stopword filter handles the most extreme cases, but lift
catches the next tier — terms that aren't quite universal but
aren't distinctively connected to the query either. A previous
iteration of this chart used only synonyms (field-defining
alternatives) and provided no co-occurrence information, which
didn't match the question users actually wanted to answer.

### 6. Trend Chart Construction

Raw count of matching jobs per week. Not normalized to total job
volume — the absolute count reflects market activity in that area.
Shaded background indicates the September-through-January hiring
season.

---

## Known Limitations

- **Static synonyms**: refreshed weekly, not real-time. A search for
  a brand-new term will fall back to stemming only until the next
  scrape.
- **Small corpus in early years**: with N≈200 jobs total, individual
  bubble suggestions can be statistical noise. Signal-to-noise should
  improve as the dataset grows over 3 years.
- **EEO false positives**: occasional substantive sentences may get
  stripped if they happen to contain 2+ EEO trigger words.
- **Description quality varies**: some PhilJobs postings have minimal
  description text. Those jobs simply contribute fewer terms.
- **Stemming is rule-based, not lexical**: words like "race" and
  "racial" do NOT stem to the same form. The synonym map is intended
  to bridge these gaps for important terms.
- **Lift can mislead at small N**: when only a handful of jobs match
  the query, lift scores fluctuate sharply with each new posting.
  Treat suggestions from <10 matching jobs as exploratory, not as
  established field correlations.
- **Stems, not bigrams**: "feminist" and "ethics" are tracked as
  separate stems, not as the compound "feminist ethics". A search
  for either will surface the other as a co-occurring bubble, but
  the chart cannot directly visualize multi-word concepts.

---

## How to Audit a Specific Result

1. **Inspect a specific job description**: open `data/all_jobs.json`,
   find the job by ID, read the `description` field. This is the raw
   text the keyword pipeline operates on.
2. **Inspect the synonym map**: open `data/synonym_map.json` for raw
   JSON, or [SYNONYMS.md](SYNONYMS.md) for a human-readable version.
3. **Verify a search result**: search for any term in the live
   dashboard, then check whether the listed match-count is plausible
   given the corpus size and the topic.
4. **Re-run locally**: clone the repo, log in to Claude Code (`claude`), run
   `python scraper.py`. Everything is reproducible.
5. **Inspect the code**: relevant methods in `scraper.py` are
   `_strip_eeo_boilerplate`, `_extract_description_terms`,
   `build_keyword_index`, `generate_synonym_map`, `_keyword_stem`.

---

## Change Log

- **2026-12-08**: Added semi-annual Opus QC check. Twice a year
  (January 15 and July 15), the more capable `claude-opus-4-5` model
  independently re-classifies the corpus using the same prompt and
  taxonomy as the live Sonnet pipeline. Results are stored in
  `data/qc_opus_<date>.json` (raw) and summarized in
  `docs/QC_REPORT.md` (human-readable). Sonnet remains authoritative;
  Opus output is a parallel audit reference. The dashboard owner
  reviews each QC report manually and decides which (if any)
  corrections to apply. Quantifies agreement rate between Sonnet's
  labels and Opus's labels per field (main_aos, position_type,
  institution_type) and per AOS category, plus a full disagreement
  list for spot-review. Workflow:
  `.github/workflows/semiannual-opus-qc.yml`. Cost scales with corpus;
  downsamples to 200 jobs when corpus exceeds 500 to keep per-run cost
  bounded.
- **2026-12-08**: Switched Claude model from `claude-haiku-4-5-20251001`
  to `claude-sonnet-4-5` across all API calls (classification, state
  resolution, synonym generation). Sonnet is ~3× more expensive per
  token but markedly better on edge-case classification (subtle multi-
  AOS jobs, novel position framings, interdisciplinary postings). Total
  weekly cost remains under $1. Each classification now carries `_model`
  and `_classified_at` metadata fields for per-job audit so we can
  always verify which model produced any given label. TAXONOMY_VERSION
  bumped to `2026-05-16-sonnet`; existing jobs reclassified under
  Sonnet with prior Haiku labels preserved under `classification_v2`.
- **2026-12-08**: Taxonomy revised to add four subcategories from a
  cross-source review against PhilPapers and APA submission tracks:
  Virtue Ethics (under Ethics), Philosophy of Disability and Public
  Philosophy (under Social & Political), and Phenomenology (under
  History of Philosophy). One redundant duplicate removed: "Social
  & Political Philosophy (General)" — the unified "Social and
  Political Philosophy (General / Political Theory)" remains as the
  catchall. All existing jobs were reclassified under the new
  taxonomy; prior classifications preserved on each job under
  `classification_v1`. Taxonomy version bumped to `2026-05-16`.
- **2026-12-08**: Bubble chart rewritten to source from the Claude-
  generated synonym map (field-defining alternatives) rather than from
  corpus co-occurrence. Each bubble is now sized by per-term corpus
  count. The Claude synonym prompt was tightened to ask only for
  field-defining names (gay/queer/LGBTQ) and exclude broadly related
  concepts (patriarchy/intersectional for feminism). Stemmer changed
  from single-pass to recursive so morphological variants collapse
  to a single stem ("feminists" → "feminist" → "femin"). Rationale:
  the prior co-occurrence approach surfaced noise like "three" (from
  "three letters of reference") and "ethics" merely because race-
  related jobs often also discuss ethics. The new approach answers a
  more focused question — "what are the field's alternative names
  for this concept, and how many jobs use each?"
- **2026-12-08**: Initial documented version of the methodology.
