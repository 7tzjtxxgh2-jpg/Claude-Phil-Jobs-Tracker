#!/usr/bin/env python3
"""
Opus classification QC: consistency, effort sensitivity, and category overrides.

Runs through Claude Code on the Claude subscription (like classify.py), so it
costs nothing beyond the plan's usage limits.

Opus is now the live classifier, so comparing it against a second model no
longer means much. This check asks three questions instead:

1. Consistency: re-classify a random sample under exactly the live settings
   (same model, effort and prompt). How often does Opus give the same labels
   it gave before? Without temperature=0 this is the honest measure of how
   repeatable the dashboard's labels are.
2. Effort sensitivity: classify the same sample at a higher effort level.
   If the labels barely move, medium effort is enough; categories that shift
   show where more thinking changes the answer.
3. Category overrides: every job where Opus's position type differs from
   PhilJobs's own job category (deterministic mapping), for spot-checking.
   No Claude calls needed for this part.

Nothing here changes live labels. Output:
    data/qc_opus_<date>.json   raw results
    docs/QC_REPORT.md          human-readable report

Usage:
    python opus_qc.py                  # sample of 40, compare effort medium vs high
    python opus_qc.py --sample 20 --high-effort xhigh
"""

import argparse
import random
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import classify  # noqa: E402
from scraper import (  # noqa: E402
    MAIN_AOS_CATEGORIES,
    TAXONOMY_VERSION,
    PhilJobsScraper,
    effective_position_type,
    position_type_from_category,
    write_json_atomic,
)

FIELDS = ('main_aos', 'position_type', 'institution_type', 'state_us')


def _summary(cls):
    if not cls:
        return None
    return {
        'main_aos': sorted(cls.get('main_aos') or []),
        'subcategories': sorted(s for v in (cls.get('detail_aos') or {}).values() for s in v),
        'position_type': cls.get('position_type'),
        'institution_type': cls.get('institution_type'),
        'state_us': cls.get('state_us'),
        'reasoning': cls.get('reasoning', ''),
        'effort': cls.get('_effort'),
        'model': cls.get('_model'),
    }


def classify_sample(jobs, effort, label):
    """Classify `jobs` at `effort`; returns ({job_key: summary}, stopped_reason)."""
    out = {}
    print(f"  {label}: {len(jobs)} jobs at effort {effort}")
    for i in range(0, len(jobs), classify.BATCH_SIZE):
        batch = jobs[i:i + classify.BATCH_SIZE]
        try:
            results = classify.classify_batch(batch, effort=effort)
        except classify.UsageLimitReached as e:
            return out, f'usage limit: {e}'
        for key, cls in results.items():
            out[key] = _summary(cls)
    return out, None


def agreement(reference, other):
    """Agreement of `other` with `reference` per field, over jobs both have."""
    keys = [k for k in reference if reference[k] and other.get(k)]
    n = len(keys)
    field_match = {f: sum(reference[k][f] == other[k][f] for k in keys) for f in FIELDS}
    per_cat_total, per_cat_match = defaultdict(int), defaultdict(int)
    diffs = []
    for k in keys:
        a, b = set(reference[k]['main_aos']), set(other[k]['main_aos'])
        for cat in a | b:
            per_cat_total[cat] += 1
            per_cat_match[cat] += cat in a and cat in b
        changed = [f for f in FIELDS if reference[k][f] != other[k][f]]
        if changed:
            diffs.append((k, changed))
    return {'n': n, 'field_match': field_match, 'per_cat_total': dict(per_cat_total),
            'per_cat_match': dict(per_cat_match), 'diffs': diffs}


def _pct(num, den):
    return f"{num / den * 100:.0f}%" if den else "n/a"


def write_report(path, date_str, meta, live, rerun, high, consist, effort_cmp, overrides, jobs_by_key):
    L = [
        '# Opus Classification QC Report', '',
        f"**Generated:** {date_str}  ",
        f"**Live classifier:** `{meta['model']}`, effort `{meta['effort']}`, taxonomy `{TAXONOMY_VERSION}`  ",
        f"**Sample:** {meta['sample_size']} randomly chosen jobs (seed {meta['seed']})  ",
        f"**Comparison effort:** `{meta['high_effort']}`",
    ]
    if meta.get('stopped'):
        L += ['', f"> ⚠️ Stopped early: {meta['stopped']}. Figures cover only the jobs completed."]
    L += ['', '---', '',
          '## 1. Consistency (same settings, run again)', '',
          'How often a fresh run at the live settings reproduces the stored label.', '',
          '| Field | Same label |', '|---|---|']
    for f in FIELDS:
        L.append(f"| `{f}` | **{_pct(consist['field_match'][f], consist['n'])}** "
                 f"({consist['field_match'][f]}/{consist['n']}) |")
    L += ['', f"## 2. Effort sensitivity (`{meta['effort']}` vs `{meta['high_effort']}`)", '',
          f"How often `{meta['high_effort']}` effort gives the same label as the stored "
          f"`{meta['effort']}` label. If this is about as high as the consistency figures above, "
          "the extra effort isn't changing answers.", '',
          '| Field | Same label |', '|---|---|']
    for f in FIELDS:
        L.append(f"| `{f}` | **{_pct(effort_cmp['field_match'][f], effort_cmp['n'])}** "
                 f"({effort_cmp['field_match'][f]}/{effort_cmp['n']}) |")
    L += ['', '### Per-category agreement (main AOS)', '',
          '| Category | Re-run | Higher effort |', '|---|---|---|']
    for cat in MAIN_AOS_CATEGORIES:
        t1, t2 = consist['per_cat_total'].get(cat, 0), effort_cmp['per_cat_total'].get(cat, 0)
        if t1 or t2:
            m1, m2 = consist['per_cat_match'].get(cat, 0), effort_cmp['per_cat_match'].get(cat, 0)
            L.append(f"| {cat} | {_pct(m1, t1)} ({m1}/{t1}) | {_pct(m2, t2)} ({m2}/{t2}) |")

    changed_keys = sorted({k for k, _ in consist['diffs']} | {k for k, _ in effort_cmp['diffs']})
    L += ['', f'### Jobs whose labels changed ({len(changed_keys)})', '']
    for k in changed_keys[:40]:
        job = jobs_by_key.get(k, {})
        L.append(f"**{(job.get('institution') or '')[:70]}: {(job.get('title') or '')[:70]}** (id {k})")
        for name, res in (('stored', live), ('re-run', rerun), (meta['high_effort'], high)):
            r = res.get(k)
            if r:
                L.append(f"- {name}: {', '.join(r['main_aos'])} · {r['position_type']} · "
                         f"{r['institution_type']} · {r['state_us']}")
        h = high.get(k)
        if h and h.get('reasoning'):
            L.append(f"- {meta['high_effort']} reasoning: {h['reasoning'][:240]}")
        L.append('')

    L += ['---', '', f'## 3. Opus overrode PhilJobs\'s job category ({len(overrides)} jobs)', '',
          "Jobs where the classifier's position type differs from what PhilJobs's own "
          "category maps to. Each is a judgment call worth a glance; the reasoning says why.", '']
    for o in overrides[:60]:
        L.append(f"- **{o['institution'][:60]}: {o['title'][:60]}**: category "
                 f"\"{o['job_category']}\" → maps to {o['category_says']}; Opus: **{o['opus_says']}**. "
                 f"_{o['reasoning'][:200]}_")
    if len(overrides) > 60:
        L.append(f"- …and {len(overrides) - 60} more in the raw JSON.")
    L += ['', '---', '',
          'Raw results: `data/qc_opus_' + date_str + '.json`. Generated by `opus_qc.py`; '
          'live labels are not changed by this check.', '']
    path.parent.mkdir(exist_ok=True)
    path.write_text('\n'.join(L))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--sample', type=int, default=40)
    ap.add_argument('--high-effort', default='high')
    ap.add_argument('--seed', type=int, default=None)
    args = ap.parse_args()

    scraper = PhilJobsScraper()
    data = scraper.load_historical_data()
    jobs = data.get('jobs', [])
    jobs_by_key = {classify._job_key(j): j for j in jobs}
    current = [j for j in jobs
               if (j.get('classification') or {}).get('_taxonomy_version') == TAXONOMY_VERSION]
    if not current:
        print("No jobs classified under the current taxonomy yet; nothing to check.")
        return 0

    seed = args.seed if args.seed is not None else int(datetime.now().strftime('%Y%m%d'))
    sample = random.Random(seed).sample(current, min(args.sample, len(current)))
    live = {classify._job_key(j): _summary(j['classification']) for j in sample}
    print(f"Opus QC on {len(sample)} of {len(current)} current-taxonomy jobs (seed {seed})")

    stopped = None
    try:
        rerun, stopped = classify_sample(sample, classify.CLASSIFIER_EFFORT, 're-run')
        high = {}
        if not stopped:
            high, stopped = classify_sample(sample, args.high_effort, 'higher effort')
    except classify.AuthError as e:
        print(f"ERROR: Claude Code could not authenticate: {e}")
        return 2

    consist = agreement(live, rerun)
    effort_cmp = agreement(live, high)

    overrides = []
    for j in current:
        cls = j['classification']
        cat_pt = position_type_from_category(j.get('job_category'))
        if cat_pt and cat_pt != effective_position_type(j):
            overrides.append({
                'id': classify._job_key(j), 'institution': j.get('institution') or '',
                'title': j.get('title') or '', 'job_category': j.get('job_category') or '',
                'category_says': cat_pt, 'opus_says': cls.get('position_type'),
                'reasoning': cls.get('reasoning') or '',
            })

    date_str = datetime.now().strftime('%Y-%m-%d')
    meta = {'model': classify.CLASSIFIER_MODEL, 'effort': classify.CLASSIFIER_EFFORT,
            'high_effort': args.high_effort, 'sample_size': len(sample), 'seed': seed,
            'taxonomy_version': TAXONOMY_VERSION, 'stopped': stopped}
    write_json_atomic(scraper.data_dir / f'qc_opus_{date_str}.json', {
        'date': date_str, **meta,
        'stored': live, 'rerun': rerun, 'higher_effort': high,
        'consistency': {k: v for k, v in consist.items() if k != 'diffs'},
        'effort_comparison': {k: v for k, v in effort_cmp.items() if k != 'diffs'},
        'category_overrides': overrides,
    })
    write_report(Path('docs/QC_REPORT.md'), date_str, meta, live, rerun, high,
                 consist, effort_cmp, overrides, jobs_by_key)
    print(f"✓ QC written: data/qc_opus_{date_str}.json, docs/QC_REPORT.md "
          f"(consistency main_aos {_pct(consist['field_match']['main_aos'], consist['n'])}, "
          f"{len(overrides)} category overrides)")
    return 0


if __name__ == '__main__':
    sys.exit(main())
