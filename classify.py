#!/usr/bin/env python3
"""
Classify PhilJobs postings with Claude Opus through Claude Code.

Classification runs through the Claude Code CLI (`claude -p`) rather than
the Anthropic API, so it is covered by a Claude subscription (Pro/Max)
instead of per-token API billing:

- In GitHub Actions, authenticate with CLAUDE_CODE_OAUTH_TOKEN (generate it
  once with `claude setup-token`, store it as a repository secret).
- Locally, a normal `claude` login works.

ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / ANTHROPIC_BASE_URL are stripped
from the child process environment on purpose: Claude Code prefers an API
key over a subscription login when both are present, and that would bill
the API. This script can therefore never incur API charges.

Work queue
----------
A job needs classification ("pending") when it has no classification, a
failed one, or one made under an older TAXONOMY_VERSION. Pending jobs are
classified in small batches, newest first; the data file is saved after
every batch, so a run that stops part-way (usage limit, timeout) loses
nothing and the next run picks up where it left off. Nothing is ever
replaced with a placeholder label.

Usage
-----
    python classify.py                 # classify up to --limit pending jobs
    python classify.py --limit 150     # bigger chunk (e.g. the one-time re-run)
    python classify.py --dry-run       # show the queue, call nothing
    python classify.py --show-prompt   # print the system prompt + one batch

Exit codes: 0 ok (including "stopped at usage limit, rest left pending"),
1 too many failures, 2 configuration/authentication problem.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scraper import (  # noqa: E402
    DETAIL_AOS,
    MAIN_AOS_CATEGORIES,
    POSITION_TYPES,
    TAXONOMY_VERSION,
    PhilJobsScraper,
    position_type_from_category,
    reconcile_job_location,
    write_json_atomic,
)

# Pinned model id (not the moving `opus` alias) so a new Opus release can't
# silently change labels mid-series. Changing either value should also bump
# TAXONOMY_VERSION in scraper.py so every job is re-classified consistently.
CLASSIFIER_MODEL = os.environ.get('CLASSIFIER_MODEL', 'claude-opus-5-5')
CLASSIFIER_EFFORT = os.environ.get('CLASSIFIER_EFFORT', 'medium')

BATCH_SIZE = 8              # postings per Claude Code call
DEFAULT_LIMIT = 60          # jobs per run; keeps a weekly run well inside Pro limits
CALL_TIMEOUT_S = 900        # per batch
DESCRIPTION_CHARS = 8000    # cap on description length sent per posting
MAX_FAILURE_RATE = 0.10     # above this share of attempted jobs, exit 1

INSTITUTION_TYPES = ["Research University", "Teaching College", "Other"]

# Every subcategory name is unique across main categories, so the model can
# return a flat list and we map each back to its parent here.
SUBCATEGORY_PARENT = {sub: main for main, subs in DETAIL_AOS.items() for sub in subs}
assert len(SUBCATEGORY_PARENT) == sum(len(v) for v in DETAIL_AOS.values()), \
    "DETAIL_AOS subcategory names must be unique across main categories"

STRIPPED_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL')


def _subcategory_block():
    lines = []
    for main in MAIN_AOS_CATEGORIES:
        subs = DETAIL_AOS.get(main) or []
        if subs:
            lines.append(f"- {main}: " + "; ".join(subs))
    return "\n".join(lines)


SYSTEM_PROMPT = f"""You are an expert in academic philosophy and the philosophy job market. You classify job postings from PhilJobs so that a researcher can track, over many years, which areas of specialization (AOS) departments are hiring in. Read each posting the way a philosopher on the hiring committee would and use your judgment. The guidance below explains what each label means and which distinctions matter; it is not a list of keywords to match.

The label set is fixed: use only the exact names given below, because year-over-year comparisons depend on them.

MAIN AOS CATEGORIES
- Ethics: normative ethics, metaethics, and applied ethics, including the ethics of particular domains (AI and technology, medicine, environment, business, animals, food, future generations).
- Social & Political Philosophy: justice and the state, law, race, gender, disability, feminist and queer theory, PPE, philosophy of education, public philosophy.
- Value Theory / Aesthetics: aesthetics, philosophy of art, music, film and media, literature; value theory and axiology.
- History of Philosophy: historical periods and figures, plus American philosophy, Continental philosophy, and phenomenology.
- Non-Western & Cross-Cultural Philosophy: Asian, African/Africana, Arabic and Islamic, Latin American, Native American and Indigenous, and comparative philosophy.
- Metaphysics & Epistemology: metaphysics, epistemology, mind, language, action, religion.
- Science, Logic, & Mathematics: general philosophy of science and of particular sciences, cognitive science, computing and AI, logic, mathematics, social science, decision theory.
- Open: the research area of the hire is genuinely unrestricted.

SUBCATEGORIES (each belongs to the main category it is listed under)
{_subcategory_block()}

HOW TO DECIDE main_aos
- Ask what research area(s) the department is actually hiring for. Weigh the AOS field, the title, and the description together; ads often state a preference in the prose even when the AOS field says "Open".
- Use more than one main category when the ad genuinely hires across distinct areas (for example "ethics and early modern philosophy" is Ethics and History of Philosophy). Do not add a category for every passing mention.
- An applied field is classified by the kind of philosophy it is, and its subject matter goes in the subcategory. "AI ethics" or "bioethics" is Ethics (with the matching subcategory), not also Science, Logic, & Mathematics. Add the second category only when the ad also wants that area itself, e.g. "philosophy or ethics of AI" wants both philosophy of AI and AI ethics.
- "Open" means no research preference at all, and is never combined with another category. Any stated preference, even a soft one ("open, with preference for X", "X especially welcome"), means use X. Areas that appear only as teaching needs (the AOC field, "ability to teach X", courses to cover) are not research preferences, so an ad with AOS "Open" and AOC "ethics" is still Open.
- A cross-cutting area such as feminist philosophy or philosophy of race goes where its subcategory sits, plus any other area the ad independently wants.
- Some postings are not philosophy jobs at all (e.g. criminal justice, or a staff role). Still return a result: choose the philosophical area(s) the work most draws on, or "Open" if none, and say in the reasoning that it is not a philosophy position. main_aos always has at least one entry.

subcategories: the specific subcategories the ad clearly indicates or strongly implies, using the exact names above. Only include subcategories whose main category you chose. Use an empty list if none fits; general subcategories exist for ads that name only a broad area.

position_type (what kind of job it is for the person hired):
- Tenure-Track: on a path to tenure, or the equivalent permanent-track probationary appointment where tenure is not used, when the ad says so.
- Tenured / Continuing / Permanent: permanent or continuing on appointment, such as tenured associate or full professor, permanent lectureship, continuing teaching-track.
- Postdoc / Fellowship: fixed-term, research-focused posts for people who have (or will soon have) a PhD: postdocs, research fellowships, named fellowships.
- Visiting / Adjunct / Lecturer (Fixed-Term): fixed-term teaching posts: visiting professor, adjunct, instructor, temporary or fixed-term lecturer.
- Grad Fellowship / RA: positions for current or incoming graduate students: PhD studentships, graduate fellowships, research assistantships.
- Other: administrative, staff, or non-academic roles, and anything that fits none of the above.
The "Job Category" line is PhilJobs's own role / contract label, chosen by the advertiser. Treat it as strong evidence. If the posting text clearly contradicts it (for example the category says tenure-track but the ad describes a two-year visiting post), follow the text and say so in the reasoning.

institution_type: "Research University" (PhD-granting or research-intensive), "Teaching College" (liberal arts college, community college, or other teaching-focused institution), or "Other" (research institutes, foundations, companies, government).

state_us: the two-letter code of the US state where the job is located ("DC" for Washington, D.C.), or "INTERNATIONAL" if it is outside the United States. Decide from the institution and location together; for example Washington, DC is "DC", not Washington State, and Georgia the country is "INTERNATIONAL".

reasoning: one or two sentences naming the evidence that decided the labels.

Classify each posting independently, and return exactly one result per posting with its job_id copied exactly."""


OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "main_aos": {
                        "type": "array",
                        "items": {"type": "string", "enum": MAIN_AOS_CATEGORIES},
                    },
                    "subcategories": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(SUBCATEGORY_PARENT)},
                    },
                    "position_type": {"type": "string", "enum": POSITION_TYPES},
                    "institution_type": {"type": "string", "enum": INSTITUTION_TYPES},
                    "state_us": {"type": "string"},
                    "reasoning": {"type": "string"},
                },
                "required": ["job_id", "main_aos", "subcategories", "position_type",
                             "institution_type", "state_us", "reasoning"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["results"],
    "additionalProperties": False,
}


class UsageLimitReached(Exception):
    """The subscription's usage limit was hit; stop and leave the rest pending."""


class AuthError(Exception):
    """Claude Code is not logged in / the token is invalid."""


# ── Queue ────────────────────────────────────────────────────────────────

def _job_key(job):
    return str(job.get('id') or job.get('hash'))


def is_pending(job):
    cls = job.get('classification')
    if not cls:
        return True
    if cls.get('reasoning') == 'classification_failed':
        return True
    return cls.get('_taxonomy_version') != TAXONOMY_VERSION


def pending_jobs(jobs):
    """Pending jobs, unclassified/failed first, then stale; newest first within each."""
    def never_classified(job):
        cls = job.get('classification') or {}
        return (not cls) or cls.get('reasoning') == 'classification_failed'
    newest_first = sorted((j for j in jobs if is_pending(j)),
                          key=lambda j: j.get('scraped_date') or '', reverse=True)
    return sorted(newest_first, key=lambda j: 0 if never_classified(j) else 1)  # stable


# ── Prompt ───────────────────────────────────────────────────────────────

def format_posting(job):
    desc = PhilJobsScraper._strip_eeo_boilerplate(job.get('description', '') or '')
    if len(desc) > DESCRIPTION_CHARS:
        desc = desc[:DESCRIPTION_CHARS] + ' […]'
    fields = [
        ('Institution', job.get('institution')),
        ('Title', job.get('title')),
        ('Job Category', job.get('job_category')),
        ('AOS', job.get('aos')),
        ('AOC', job.get('aoc')),
        ('Location', job.get('location')),
        ('Description', desc),
    ]
    body = "\n".join(f"{k}: {v or ''}" for k, v in fields)
    return f'<posting job_id="{_job_key(job)}">\n{body}\n</posting>'


def build_user_prompt(batch):
    return (f"Classify these {len(batch)} PhilJobs postings.\n\n"
            + "\n\n".join(format_posting(j) for j in batch))


# ── Claude Code call ─────────────────────────────────────────────────────

def _child_env():
    env = {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV}
    env.setdefault('DISABLE_AUTOUPDATER', '1')
    return env


def call_claude_code(user_prompt, system_prompt=None, schema=None, model=None, effort=None):
    """Run one `claude -p` call on the Claude subscription and return
    (parsed_structured_output, model_ids). Defaults to the classifier's
    prompt, schema, model and effort; the synonym map and the QC check pass
    their own. Raises AuthError / UsageLimitReached / RuntimeError."""
    if not shutil.which('claude'):
        raise AuthError("Claude Code CLI ('claude') is not installed or not on PATH")
    cmd = [
        'claude', '-p',
        '--model', model or CLASSIFIER_MODEL,
        '--effort', effort or CLASSIFIER_EFFORT,
        '--tools', '',
        '--strict-mcp-config',
        '--disable-slash-commands',
        '--no-session-persistence',
        '--system-prompt', system_prompt or SYSTEM_PROMPT,
        '--output-format', 'json',
        '--json-schema', json.dumps(schema or OUTPUT_SCHEMA),
    ]
    # Run from an empty directory so no project CLAUDE.md or settings leak in.
    with tempfile.TemporaryDirectory() as cwd:
        proc = subprocess.run(cmd, input=user_prompt, capture_output=True, text=True,
                              timeout=CALL_TIMEOUT_S, env=_child_env(), cwd=cwd)

    out = (proc.stdout or '').strip()
    try:
        envelope = json.loads(out) if out else {}
    except json.JSONDecodeError:
        envelope = {}
    message = str(envelope.get('result') or '') + ' ' + (proc.stderr or '')[-2000:]
    lowered = message.lower()

    if envelope.get('is_error') or proc.returncode != 0 or not envelope:
        if any(s in lowered for s in ('authenticate', 'oauth', 'not logged in', 'invalid api key',
                                      '/login', 'unauthorized')):
            raise AuthError(message.strip()[:400])
        if (envelope.get('api_error_status') == 429
                or any(s in lowered for s in ('usage limit', 'hit your limit', 'limit reached',
                                              'rate limit', "you've hit", 'opus limit'))):
            raise UsageLimitReached(message.strip()[:400])
        raise RuntimeError(f"claude exited {proc.returncode}: {message.strip()[:400]}")

    data = envelope.get('structured_output')
    if data is None:
        text = str(envelope.get('result') or '').strip()
        if text.startswith('```'):
            text = text.strip('`').split('\n', 1)[-1]
        data = json.loads(text)
    model_ids = sorted((envelope.get('modelUsage') or {}).keys())
    return data, model_ids


# ── Validation ───────────────────────────────────────────────────────────

def normalize_result(raw, job, model_ids, effort=None):
    """Turn one model result into a stored classification, or None if unusable."""
    main = []
    for m in raw.get('main_aos') or []:
        if m in MAIN_AOS_CATEGORIES and m not in main:
            main.append(m)
    if len(main) > 1 and 'Open' in main:
        main.remove('Open')
    if not main:
        return None

    detail = {m: [] for m in main if DETAIL_AOS.get(m)}
    for sub in raw.get('subcategories') or []:
        parent = SUBCATEGORY_PARENT.get(sub)
        if parent in detail and sub not in detail[parent]:
            detail[parent].append(sub)

    pt = raw.get('position_type')
    if pt not in POSITION_TYPES:
        return None
    inst = raw.get('institution_type')
    if inst not in INSTITUTION_TYPES:
        inst = 'Other'
    state = (raw.get('state_us') or '').strip().upper()
    if not (len(state) == 2 and state.isalpha()):
        state = 'INTERNATIONAL'

    model = next((m for m in model_ids if 'opus' in m), model_ids[0] if model_ids else CLASSIFIER_MODEL)
    return {
        'main_aos': main,
        'detail_aos': detail,
        'position_type': pt,
        'institution_type': inst,
        'state_us': state,
        'reasoning': (raw.get('reasoning') or '').strip(),
        # PhilJobs's own category mapped deterministically: kept only as a
        # cross-check for QC, it no longer overrides the model's judgment.
        'category_position_type': position_type_from_category(job.get('job_category')),
        '_model': model,
        '_effort': effort or CLASSIFIER_EFFORT,
        '_classifier': 'claude-code',
        '_taxonomy_version': TAXONOMY_VERSION,
        '_classified_at': datetime.now().isoformat(timespec='seconds'),
    }


def apply_classification(job, cls, scraper, history):
    old = job.get('classification')
    if old and old.get('reasoning') != 'classification_failed':
        scraper._archive_classification(history, job.get('id'), old,
                                        old.get('_taxonomy_version') or 'pre-v6')
    job['classification'] = cls
    job['institution_type'] = cls['institution_type']
    reconcile_job_location(job)


def classify_batch(batch, retries=1, effort=None):
    """Classify a batch; returns {job_key: classification}. Raises on limit/auth."""
    last_err = None
    for attempt in range(retries + 1):
        try:
            data, model_ids = call_claude_code(build_user_prompt(batch), effort=effort)
            by_key = {_job_key(j): j for j in batch}
            out = {}
            for raw in (data or {}).get('results') or []:
                key = str(raw.get('job_id', ''))
                if key in by_key and key not in out:
                    cls = normalize_result(raw, by_key[key], model_ids, effort)
                    if cls:
                        out[key] = cls
            return out
        except (UsageLimitReached, AuthError):
            raise
        except Exception as e:  # noqa: BLE001 — retried, then reported
            last_err = e
            print(f"    batch attempt {attempt + 1} failed: {e}")
            time.sleep(5)
    print(f"    giving up on this batch: {last_err}")
    return {}


# ── Public entry points ──────────────────────────────────────────────────

def classify_one(job):
    """Classify a single job dict (used by tests). Returns a classification or None."""
    return classify_batch([job]).get(_job_key(job))


def run(historical_data=None, limit=DEFAULT_LIMIT, dry_run=False, scraper=None):
    """Classify up to `limit` pending jobs. Returns a status dict (also saved to
    data/classification_status.json)."""
    scraper = scraper or PhilJobsScraper()
    if historical_data is None:
        historical_data = scraper.load_historical_data()
    jobs = historical_data.get('jobs', [])
    queue = pending_jobs(jobs)
    todo = queue[:limit] if limit else queue

    print(f"Classifier: {CLASSIFIER_MODEL} (effort {CLASSIFIER_EFFORT}) via Claude Code; "
          f"taxonomy {TAXONOMY_VERSION}")
    print(f"  {len(queue)} pending; classifying {len(todo)} this run in batches of {BATCH_SIZE}")
    if any(os.environ.get(k) for k in STRIPPED_ENV):
        print("  Note: Anthropic API variables found in the environment and ignored "
              "(classification uses the Claude subscription only).")

    status = {
        'last_run': datetime.now().isoformat(timespec='seconds'),
        'model': CLASSIFIER_MODEL,
        'effort': CLASSIFIER_EFFORT,
        'taxonomy_version': TAXONOMY_VERSION,
        'attempted': 0,
        'classified': 0,
        'failed': 0,
        'stopped': None,
    }
    if dry_run or not todo:
        status['pending_remaining'] = len(queue)
        if not dry_run:
            write_json_atomic(scraper.data_dir / 'classification_status.json', status)
        return status

    history = scraper._load_classification_history()
    for i in range(0, len(todo), BATCH_SIZE):
        batch = todo[i:i + BATCH_SIZE]
        print(f"  batch {i // BATCH_SIZE + 1}: {len(batch)} jobs")
        try:
            results = classify_batch(batch)
        except UsageLimitReached as e:
            status['stopped'] = f'usage limit: {e}'
            print(f"  Stopping: subscription usage limit reached. Remaining jobs stay pending. ({e})")
            break
        status['attempted'] += len(batch)
        for job in batch:
            cls = results.get(_job_key(job))
            if cls:
                apply_classification(job, cls, scraper, history)
                status['classified'] += 1
            else:
                status['failed'] += 1
                print(f"    no valid result for job {_job_key(job)} "
                      f"({(job.get('institution') or '?')[:40]}) — left pending")
        scraper._save_all_jobs(historical_data)
        scraper._save_classification_history(history)

    status['pending_remaining'] = len(pending_jobs(jobs))
    write_json_atomic(scraper.data_dir / 'classification_status.json', status)
    print(f"✓ Classified {status['classified']}, failed {status['failed']}, "
          f"{status['pending_remaining']} still pending")
    return status


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--limit', type=int, default=DEFAULT_LIMIT,
                    help=f'max jobs to classify this run (0 = all; default {DEFAULT_LIMIT})')
    ap.add_argument('--dry-run', action='store_true', help='show the queue, call nothing')
    ap.add_argument('--show-prompt', action='store_true',
                    help='print the system prompt and the first pending batch, then exit')
    args = ap.parse_args()

    if args.show_prompt:
        data = PhilJobsScraper().load_historical_data()
        print(SYSTEM_PROMPT, "\n\n" + "=" * 70 + "\n")
        print(build_user_prompt(pending_jobs(data['jobs'])[:BATCH_SIZE]))
        return 0

    try:
        status = run(limit=args.limit, dry_run=args.dry_run)
    except AuthError as e:
        print(f"ERROR: Claude Code could not authenticate: {e}\n"
              "  In CI: set the CLAUDE_CODE_OAUTH_TOKEN secret (from `claude setup-token`).\n"
              "  Locally: run `claude` and log in with your Claude account.")
        return 2
    attempted = status['attempted']
    if attempted and status['failed'] / attempted > MAX_FAILURE_RATE:
        print(f"ERROR: {status['failed']}/{attempted} jobs failed to classify "
              f"(threshold {MAX_FAILURE_RATE:.0%}).")
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
