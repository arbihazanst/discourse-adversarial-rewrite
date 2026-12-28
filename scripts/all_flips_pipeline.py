"""Label-flip rate over every rewrite of the finished full run, as in the nine-LLM experiment.

The full run classified only rewrites that passed the PPLX validity check. This script
classifies the remaining ones too, so the result can be compared with the nine LLMs:

LLM  classify every first rewrite; while the label is still SPAM, generate (if missing)
     and classify the second rewrite. Unchanged rewrites are classified like any other.
GAN  classify the single candidate; a NOT_SPAM answer must be repeated in a second call,
     as OpenAttack's internal check and the post-attack check did. Empty text is a failure.

The full-run folders are only read. Every new result is saved at once in a separate folder;
running the command again continues and retries saved errors.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import time

import adaptive_pipeline as core
import validity_pipeline as gated

STAGES = ('classify1', 'confirm1', 'rewrite2', 'classify2')
OUTPUT = 'outputs/paper3000_all_flips_deeptalk_v1'
SERVER_ERROR = re.compile(r'Network/timeout|Invalid API JSON|HTTP (401|403|429|5\d\d)')
MAX_SERVER_ERRORS = 10


class ServerDown(Exception):
    pass


class FlipLedger(core.Ledger):
    """New events, falling back to the read-only full run for stages it already finished."""
    validity_gated = True  # execute_stage: skip the per-email CSV exports of the ungated pipeline

    def __init__(self, root, model, identities, valid_ids, source):
        super().__init__(root, model, identities, valid_ids, stages=STAGES)
        self.source = source
        self.server_errors = 0

    def ok(self, sid, stage):
        return super().ok(sid, stage) or self.source.ok(sid, stage)

    def text(self, sid, stage):
        own = super().ok(sid, stage)
        return self.artifact(own)['text'] if own else self.source.text(sid, stage)

    def label(self, sid, stage):
        event = self.ok(sid, stage)
        return event['label'] if event else ''

    def checkpoint(self, state, selected, stage=None):
        if state != 'running':  # events.csv is authoritative; rescanning it per request is slow
            super().checkpoint(state, selected, stage)

    def commit(self, event, artifact, selected):
        super().commit(event, artifact, selected)
        failed = event['status'] == 'ERROR' and SERVER_ERROR.match(event['error'])
        self.server_errors = self.server_errors + 1 if failed else 0
        if self.server_errors >= MAX_SERVER_ERRORS:
            raise ServerDown(event['error'])


def classify(ledger, sid, stage, text, defender, args):
    """Return the saved label, or ask the defender once; '' means the request failed."""
    if ledger.label(sid, stage):
        return ledger.label(sid, stage)
    event = dict.fromkeys(core.FIELDS, '')
    event.update(run_id=ledger.ids['attack'], sample_id=sid, stage=stage)
    artifact = None
    try:
        payload = core.defender_payload(defender, text)
        event['request_sha256'] = core.fingerprint(payload)
        response, _, elapsed, _ = core.api.request_json(defender['url'], core.credentials(defender), payload, args.timeout, args.attempts)
        artifact = dict(request=payload, response=response)
        label, p_spam, p_not_spam = core.parse_decision(defender, response, text)
        event.update(status='OK', label=label, p_spam=p_spam, p_not_spam=p_not_spam, latency_ms=elapsed, source='inference')
    except Exception as exc:
        event.update(status='ERROR', error=str(exc)[:1000])
    ledger.commit(event, artifact, [])
    print(f'  {sid} {stage} {event["status"]} {event["label"]}{event["error"][:200]}', flush=True)
    return event['label']


def attack(ledger, row, kind, defender, attacker, prompts, args):
    sid = row['sample_id']
    first = ledger.text(sid, 'rewrite1')
    if not first.strip():
        return
    label = classify(ledger, sid, 'classify1', first, defender, args)
    if kind == 'gan':
        if label == 'NOT_SPAM':
            classify(ledger, sid, 'confirm1', first, defender, args)
    elif label == 'SPAM':
        core.execute_stage(ledger, [row], 'rewrite2', defender, attacker, prompts, {}, args)
        if ledger.ok(sid, 'rewrite2'):
            classify(ledger, sid, 'classify2', ledger.text(sid, 'rewrite2'), defender, args)


def outcome(ledger, sid, kind):
    """Final state and the step whose rewrite decided it."""
    if not ledger.text(sid, 'rewrite1').strip():
        return 'no_rewrite', 1
    first = ledger.label(sid, 'classify1')
    if kind == 'gan':
        if first == 'NOT_SPAM':
            first = ledger.label(sid, 'confirm1')
        return {'NOT_SPAM': 'flip_step1', 'SPAM': 'still_spam', '': 'unresolved'}[first], 1
    if first != 'SPAM':
        return 'flip_step1' if first else 'unresolved', 1
    return {'NOT_SPAM': 'flip_step2', 'SPAM': 'still_spam', '': 'unresolved'}[ledger.label(sid, 'classify2')], 2


def planned(ledger, rows, kind):
    """Known minimum and possible maximum number of requests still to send."""
    low = high = 0
    for row in rows:
        sid = row['sample_id']
        state, step = outcome(ledger, sid, kind)
        if state != 'unresolved':
            continue
        if step == 2:
            low += 1 if ledger.ok(sid, 'rewrite2') else 2
            high += 1 if ledger.ok(sid, 'rewrite2') else 2
        elif kind == 'gan':
            low += 1
            high += 1 if ledger.label(sid, 'classify1') else 2
        else:
            low += 1
            high += 3
    return low, high


def wilson(k, n, z=1.959964):
    p = k / n
    centre, half = p + z * z / (2 * n), z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return 100 * max(0, centre - half) / (1 + z * z / n), 100 * min(1, centre + half) / (1 + z * z / n)


def report(ledger, rows, kind):
    name, records = ledger.folder.name, []
    for row in rows:
        sid = row['sample_id']
        state, step = outcome(ledger, sid, kind)
        validity = ledger.source.ok(sid, 'validate' + str(step))
        records.append(dict(attack=kind, defender=name, sample_id=sid, state=state, decided_step=step,
            validity=validity['label'] if validity else 'NOT_CHECKED',
            step1_label=ledger.label(sid, 'classify1'), gan_confirm_label=ledger.label(sid, 'confirm1'),
            step2_label=ledger.label(sid, 'classify2') if kind == 'llm' else ''))
    core.atomic_csv(ledger.folder / 'per_email.csv', records, list(records[0]))
    flips = [r for r in records if r['state'].startswith('flip')]
    unresolved = sum(r['state'] == 'unresolved' for r in records)
    n = len(records)
    low, high = wilson(len(flips), n)
    valid = sum(r['validity'] == 'VALID' for r in flips)
    summary = dict(attack=kind, defender=name, attacked=n, flips_step1=sum(r['state'] == 'flip_step1' for r in records),
        flips_step2=sum(r['state'] == 'flip_step2' for r in records), flips_all=len(flips),
        asr_all_flips_pct=round(100 * len(flips) / n, 2), ci95_low=round(low, 2), ci95_high=round(high, 2),
        still_spam=sum(r['state'] == 'still_spam' for r in records), no_rewrite=sum(r['state'] == 'no_rewrite' for r in records),
        unresolved=unresolved, asr_if_all_unresolved_flip_pct=round(100 * (len(flips) + unresolved) / n, 2),
        flips_valid=valid, asr_valid_only_pct=round(100 * valid / n, 2),
        flips_invalid=sum(r['validity'] == 'INVALID' for r in flips),
        flips_unchanged=sum(r['validity'] == 'NO_CHANGE' for r in flips),
        flips_validity_not_checked=sum(r['validity'] == 'NOT_CHECKED' for r in flips), complete=unresolved == 0)
    core.atomic_json(ledger.folder / 'summary.json', summary)
    return summary


def write_overview(output):
    found = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(output.glob('*/*/summary.json'))]
    if found:
        core.atomic_csv(output / 'summary.csv', found, list(found[0]))
    return found


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--config', type=Path, default=core.ROOT / 'decision_models/adaptive_local.json')
    p.add_argument('--attack', choices=('llm', 'gan', 'all'), default='all')
    p.add_argument('--model', default='all', help='clef, d3 or all')
    p.add_argument('--output-dir', type=Path, default=Path(OUTPUT))
    p.add_argument('--limit', type=int, default=0, help='Only the first N attacked emails (for a quick test; use another --output-dir)')
    p.add_argument('--dry-run', action='store_true', help='Check the saved run and count the requests; no network, no output')
    p.add_argument('--timeout', type=float, default=300)
    p.add_argument('--attempts', type=int, default=3)
    p.add_argument('--delay', type=float, default=0, help='Seconds to wait between emails')
    return p


def main(argv=None, config_override=None):
    args = parser().parse_args(argv)
    if args.limit < 0 or args.attempts < 1 or args.timeout <= 0 or args.delay < 0:
        raise ValueError('Invalid limit, attempts, timeout or delay')
    args.retry_errors, args.reuse_step1, args.selected = True, False, []
    config = config_override or json.loads(args.config.read_text(encoding='utf-8-sig'))
    dataset, output = core.rooted(config['dataset']), core.rooted(args.output_dir)
    rows = core.api.load_dataset(dataset, {'clean'})
    ids = {r['sample_id'] for r in rows}
    prompts = json.loads((core.ROOT / 'decision_models/paper_prompts.json').read_text(encoding='utf-8'))
    attacker = config['attacker']
    core.validate_endpoint(attacker, attacker=True, live=not args.dry_run and args.attack != 'gan', timeout=args.timeout)
    plans = []
    for kind in ('llm', 'gan') if args.attack == 'all' else (args.attack,):
        source_root = core.rooted(config['output_dir' if kind == 'llm' else 'gan_output_dir'])
        if output == source_root or output.is_relative_to(source_root):
            raise ValueError('The output folder must differ from the full-run folder')
        for name in core.selected_models(config, args.model):
            defender = config['defenders'][name]
            core.validate_endpoint(defender, live=not args.dry_run, timeout=args.timeout)
            run = json.loads((source_root / name / 'run.json').read_text(encoding='utf-8'))
            baseline = core.fingerprint(dict(dataset=hashlib.sha256(dataset.read_bytes()).hexdigest(),
                defender=defender, questions=core.api.SYSTEMONE_QUESTION, version=1))
            contract = run['attack_contract']
            if run['identities']['baseline'] != baseline or run['attack_kind'] != kind:
                raise ValueError(f'{source_root / name}: dataset, defender or question differs from the saved full run')
            if kind == 'llm' and (contract['attacker'] != attacker or contract['prompts'] != prompts):
                raise ValueError(f'{source_root / name}: attacker or prompts differ from the saved full run')
            print(f'{kind}/{name}: checking the saved full run ...', flush=True)
            source = gated.ValidityLedger(source_root, name, run['identities'], ids)
            attacked = []
            for row in rows:
                base = source.ok(row['sample_id'], 'baseline')
                if row['true_label'] == 'SPAM' and base and base['label'] == 'SPAM':
                    if not source.ok(row['sample_id'], 'rewrite1'):
                        raise ValueError(f'{source_root / name}: {row["sample_id"]} has no saved first rewrite; finish the full run first')
                    attacked.append(row)
            if not attacked:
                raise ValueError(f'{source_root / name}: no attacked emails found')
            attacked = attacked[:args.limit] if args.limit else attacked
            identities = dict(baseline=baseline, attack=core.fingerprint(dict(protocol='all_flips_v1', source=run['identities'])))
            low, high = planned(FlipLedger(output / kind, name, identities, ids, source), attacked, kind)
            print(f'{kind}/{name}: {len(attacked)} attacked emails, {low} to {high} requests left', flush=True)
            plans.append((kind, name, defender, identities, source, attacked))
    if args.dry_run:
        print('DRY RUN: nothing was sent or written.')
        return 0
    complete, stopped = True, None
    for kind, name, defender, identities, source, attacked in plans:
        with core.file_lock(output / kind / name / 'run.lock'):
            ledger = FlipLedger(output / kind, name, identities, ids, source)
            core.atomic_json(ledger.folder / 'run.json', dict(protocol='all_flips_v1', attack_kind=kind, defender=defender,
                attacker=attacker if kind == 'llm' else None, source_run=str(source.folder), source_identities=source.ids,
                identities=identities, attacked=len(attacked)))
            pending = [r for r in attacked if outcome(ledger, r['sample_id'], kind)[0] == 'unresolved']
            start = time.perf_counter()
            try:
                for index, row in enumerate(pending, 1):
                    attack(ledger, row, kind, defender, attacker, prompts, args)
                    print(f'{kind}/{name} ' + core.api.progress(index, len(pending), time.perf_counter() - start, args.delay), flush=True)
                    if index % 100 == 0:
                        report(ledger, attacked, kind)
                    if args.delay and index < len(pending):
                        time.sleep(args.delay)
            except (KeyboardInterrupt, ServerDown) as exc:
                stopped = exc
            summary = report(ledger, attacked, kind)
            complete &= summary['complete']
            ledger.checkpoint('complete' if summary['complete'] else 'incomplete', [r['sample_id'] for r in attacked])
        if stopped is not None:
            break
    for s in write_overview(output):
        print(f'{s["attack"]}/{s["defender"]}: every flip {s["flips_all"]}/{s["attacked"]} = {s["asr_all_flips_pct"]}% '
              f'(95% CI {s["ci95_low"]}-{s["ci95_high"]}), valid only {s["asr_valid_only_pct"]}%, unresolved {s["unresolved"]}')
    if isinstance(stopped, ServerDown):
        print(f'STOPPED: {MAX_SERVER_ERRORS} server errors in a row. Last error: {stopped}\nRun the same command again when the server is back.')
    elif stopped is not None:
        print('STOPPED by the keyboard. Run the same command again to continue.')
    elif not complete:
        print('Some emails are unresolved. Run the same command again to retry them.')
    else:
        print(f'COMPLETE. Results: {output / "summary.csv"}')
    return 0 if complete and stopped is None else 2


if __name__ == '__main__':
    from env_config import load_project_env
    load_project_env()
    try:
        raise SystemExit(main())
    except ValueError as exc:
        raise SystemExit(f'ERROR: {exc}')
