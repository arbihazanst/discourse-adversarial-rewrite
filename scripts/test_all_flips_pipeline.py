"""End-to-end tests of the all-flips run with a local mock server; no live models."""
import contextlib
import csv
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import adaptive_pipeline as core
import all_flips_pipeline as flips
import validity_pipeline as gated


class Server(BaseHTTPRequestHandler):
    calls = []
    down = False

    def log_message(self, *args): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if Server.down:
            self.send_response(404 if Server.down == 'permanent' else 401); self.end_headers(); return
        if 'state' in body:
            Server.calls.append(('classify', body['state']))
            text = body['state']
            repeated = Server.calls.count(('classify', text)) > 1
            spam = 'EVADE' not in text or ('ONCE' in text and repeated)
            reply = dict(answers=dict(spam=dict(choice='SPAM' if spam else 'NOT_SPAM',
                probabilities=dict(SPAM=.9 if spam else .1, NOT_SPAM=.1 if spam else .9))))
        else:
            text = body['messages'][1]['content']
            Server.calls.append(('generate', text))
            reply = dict(choices=[dict(finish_reason='stop', message=dict(content=text + ' second EVADE'))])
        data = json.dumps(reply).encode()
        self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)


# sample -> (rewrite1, verdict1, label1, rewrite2, verdict2, label2) as the full run saved them
LLM = {
    'kept_flip': ('a EVADE', 'VALID', 'NOT_SPAM', None, None, None),
    'kept_spam': ('b', 'VALID', 'SPAM', 'b2', 'VALID', 'SPAM'),
    'rejected_flips': ('c EVADE', 'INVALID', None, None, None, None),
    'rejected_spam': ('d', 'INVALID', None, None, None, None),
    'unchanged': ('unchanged', 'NO_CHANGE', None, None, None, None),
    'rejected_second': ('f', 'VALID', 'SPAM', 'f2 EVADE', 'INVALID', None),
}
GAN = {
    'kept_flip': ('g EVADE', 'INVALID', None, None, None, None),
    'kept_spam': ('h ONCE EVADE', 'INVALID', None, None, None, None),
    'rejected_flips': ('', 'INVALID', None, None, None, None),
    'rejected_spam': ('i', 'INVALID', None, None, None, None),
    'unchanged': ('j', 'INVALID', None, None, None, None),
    'rejected_second': ('k', 'INVALID', None, None, None, None),
}


class AllFlipsTest(unittest.TestCase):
    def setUp(self):
        Server.calls, Server.down = [], False
        self.server = HTTPServer(('127.0.0.1', 0), Server)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, NO_PROXY='127.0.0.1', no_proxy='127.0.0.1'); env.start(); self.addCleanup(env.stop)
        url = f'http://127.0.0.1:{self.server.server_port}'
        self.config = dict(dataset=str(self.root / 'data.csv'), output_dir=str(self.root / 'llm'), gan_output_dir=str(self.root / 'gan'),
            attacker=dict(transport='openai', url=url, model='gemma', revision='x', temperature=0, max_tokens=99),
            defenders=dict(clef=dict(transport='direct', url=url, model='clef', revision='x')), active_models=['clef'])
        rows = [dict(input_id=s, sample_id=s, kind='clean', true_label='SPAM', email_text='original ' + s) for s in LLM]
        rows.append(dict(input_id='ham', sample_id='ham', kind='clean', true_label='NOT_SPAM', email_text='hello'))
        core.atomic_csv(self.root / 'data.csv', rows, list(rows[0]))
        self.save('llm', LLM); self.save('gan', GAN)

    def save(self, kind, samples):
        prompts = json.loads((core.ROOT / 'decision_models/paper_prompts.json').read_text(encoding='utf-8'))
        defender = self.config['defenders']['clef']
        base = core.fingerprint(dict(dataset=hashlib.sha256((self.root / 'data.csv').read_bytes()).hexdigest(),
            defender=defender, questions=core.api.SYSTEMONE_QUESTION, version=1))
        ids = dict(baseline=base, attack='attack-' + kind)
        ledger = gated.ValidityLedger(self.root / kind, 'clef', ids, set(samples) | {'ham'})
        core.atomic_json(ledger.folder / 'run.json', dict(identities=ids, attack_kind=kind,
            attack_contract=dict(attacker=self.config['attacker'], prompts=prompts)))

        def commit(sid, stage, label='', text=None):
            event = dict.fromkeys(core.FIELDS, '')
            event.update(run_id=base if stage == 'baseline' else ids['attack'], sample_id=sid, stage=stage, status='OK', label=label)
            ledger.commit(event, None if text is None else dict(text=text), [])
        commit('ham', 'baseline', 'NOT_SPAM')
        for sid, saved in samples.items():
            commit(sid, 'baseline', 'SPAM')
            for step in (1, 2):
                text, verdict, label = saved[3 * step - 3:3 * step]
                if text is not None: commit(sid, f'rewrite{step}', text=text)
                if verdict: commit(sid, f'validate{step}', verdict)
                if label: commit(sid, f'classify{step}', label)

    def run_it(self, *extra):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = flips.main(['--output-dir', str(self.root / 'out'), '--attempts', '1', *extra], json.loads(json.dumps(self.config)))
        return code, out.getvalue()

    def files(self):
        return {p: p.read_bytes() for kind in ('llm', 'gan') for p in (self.root / kind).rglob('*') if p.is_file()}

    def states(self, kind):
        with (self.root / 'out' / kind / 'clef/per_email.csv').open(encoding='utf-8-sig', newline='') as f:
            return {r['sample_id']: r['state'] for r in csv.DictReader(f)}

    def test_every_rewrite_is_counted_and_source_is_untouched(self):
        before = self.files()
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.states('llm'), dict(kept_flip='flip_step1', kept_spam='still_spam', rejected_flips='flip_step1',
            rejected_spam='flip_step2', unchanged='flip_step2', rejected_second='flip_step2'))
        self.assertEqual(self.states('gan'), dict(kept_flip='flip_step1', kept_spam='still_spam', rejected_flips='no_rewrite',
            rejected_spam='still_spam', unchanged='still_spam', rejected_second='still_spam'))
        summary = json.loads((self.root / 'out/llm/clef/summary.json').read_text())
        self.assertEqual((summary['flips_all'], summary['flips_valid'], summary['flips_invalid'], summary['flips_validity_not_checked']), (5, 1, 2, 2))
        self.assertEqual(self.files(), before)
        asked = [text for _, text in Server.calls]
        self.assertFalse({'a EVADE', 'b', 'b2', 'f'} & set(asked), 'saved labels must be reused')
        count = len(Server.calls)
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(len(Server.calls), count, 'a finished run sends nothing')

    def test_outage_stops_and_the_next_run_retries(self):
        Server.down = True
        with patch.object(flips, 'MAX_SERVER_ERRORS', 3):
            code, out = self.run_it()
        self.assertEqual(code, 2); self.assertIn('STOPPED: 3 server errors in a row', out)
        self.assertFalse((self.root / 'out/gan').exists())
        Server.down = 'permanent'
        code, out = self.run_it()
        self.assertEqual(code, 2); self.assertNotIn('STOPPED', out)
        self.assertEqual(json.loads((self.root / 'out/llm/clef/summary.json').read_text())['unresolved'], 4)
        Server.down = False
        self.assertEqual(self.run_it()[0], 0)
        self.assertEqual(self.states('llm')['rejected_spam'], 'flip_step2')

    def test_dry_run_writes_and_sends_nothing(self):
        code, out = self.run_it('--dry-run')
        self.assertEqual(code, 0); self.assertIn('4 to 10 requests left', out)
        self.assertFalse((self.root / 'out').exists()); self.assertFalse(Server.calls)

    def test_changed_configuration_is_refused(self):
        self.config['defenders']['clef']['model'] = 'other'
        with self.assertRaisesRegex(ValueError, 'differs from the saved full run'): self.run_it()


if __name__ == '__main__':
    unittest.main()
