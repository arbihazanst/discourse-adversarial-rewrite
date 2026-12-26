"""SBERT similarity and Welch t-tests for the historical LLM and GAN attack logs.

Encoder: all-MiniLM-L6-v2 (ONNX export), mean pooling, unit-length vectors, 256-token limit.
See README.md in this folder for setup and for the meaning of the output files.
"""
import argparse
import csv
import io
from pathlib import Path

import numpy as np
import onnxruntime as ort
from scipy import stats
from tokenizers import Tokenizer

HERE = Path(__file__).resolve().parent
HISTORICAL = HERE.parents[1] / 'historical'
MAX_TOKENS = 256
# Paper name -> (LLM log, GAN log)
LOGS = {
    'GPT-5.2': ('raw_six_models/LLM_gpt-5.2-chat.csv', 'GAN_gpt-5.2-chat.csv'),
    'DeepSeek-V3.1': ('raw_six_models/LLM_DeepSeek-V3.1.csv', 'GAN_DeepSeek-V3.1.csv'),
    'Qwen-2.5:32B': ('raw_six_models/LLM_qwen2.5_32b.csv', 'GAN_qwen2.5_32b.csv'),
    'GPT-OSS:20B': ('raw_six_models/LLM_gpt_oss_20B.csv', 'GAN_gpt-oss_latest.csv'),
    'Llama-4-Maverick:17B': ('raw_six_models/LLM_Llama-4-Maverick-17B-128E-I.csv',
                             'GAN_Llama-4-Maverick-17B-128E-I.csv'),
    'DeepSeek-R1:1.5B': ('raw_excluded_archived/LLM_deepseek_r1_1.5b.csv', 'GAN_deepseek_r1_1.5b.csv'),
    'Gemma-3:1B': ('raw_six_models/LLM_gemma3_1b.csv', 'GAN_gemma3_1b.csv'),
    'Qwen-2.5:0.5B': ('raw_excluded_archived/LLM_qwen2.5_0.5b.csv', 'GAN_qwen2.5_0.5b.csv'),
}
SCORE_FIELDS = ['model', 'attack', 'step', 'log_row', 'label', 'sbert', 'original_truncated', 'rewrite_truncated']
SUMMARY_FIELDS = ['model', 'attack', 'step', 'n_not_spam', 'n_spam', 'mean_not_spam', 'sd_not_spam', 'mean_spam',
                  'sd_spam', 'mean_all', 'delta', 'ci95_low', 'ci95_high', 'welch_t', 'welch_df', 'p_value',
                  'p_bonferroni']


def read_log(path):
    text = path.read_bytes().decode('utf-8', 'replace').lstrip('\ufeff')
    header = text.split('\n', 1)[0]
    return list(csv.DictReader(io.StringIO(text), delimiter=max(';|,', key=header.count)))


def label_of(value):
    """Map a logged label to SPAM / NOT_SPAM; anything else (blank, unparsed) is unusable."""
    value = ' '.join(value.upper().replace('_', ' ').split())
    return {'SPAM': 'SPAM', '1': 'SPAM', 'NOT SPAM': 'NOT_SPAM', '0': 'NOT_SPAM'}.get(value)


class Encoder:
    def __init__(self, folder):
        self.tokenizer = Tokenizer.from_file(str(folder / 'tokenizer.json'))
        self.tokenizer.no_padding()
        self.session = ort.InferenceSession(str(folder / 'model.onnx'))
        self.cache = {}

    def add(self, texts):
        todo = [t for t in dict.fromkeys(texts) if t not in self.cache]
        self.tokenizer.no_truncation()
        too_long = [len(e.ids) > MAX_TOKENS for e in self.tokenizer.encode_batch(todo)]
        self.tokenizer.enable_truncation(MAX_TOKENS)
        encoded = self.tokenizer.encode_batch(todo)
        order = sorted(range(len(todo)), key=lambda i: len(encoded[i].ids))
        for start in range(0, len(order), 32):
            batch = order[start:start + 32]
            ids = np.zeros((len(batch), max(len(encoded[i].ids) for i in batch)), np.int64)
            mask = np.zeros_like(ids)
            for row, i in enumerate(batch):
                ids[row, :len(encoded[i].ids)] = encoded[i].ids
                mask[row, :len(encoded[i].ids)] = 1
            hidden = self.session.run(None, {'input_ids': ids, 'attention_mask': mask,
                                             'token_type_ids': np.zeros_like(ids)})[0]
            pooled = (hidden * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
            pooled /= np.linalg.norm(pooled, axis=1, keepdims=True)
            for row, i in enumerate(batch):
                self.cache[todo[i]] = (pooled[row], too_long[i])

    def score(self, model, attack, step, items):
        self.add([t for item in items for t in item[1:3]])
        for log_row, original, rewrite, label in items:
            (a, cut_a), (b, cut_b) = self.cache[original], self.cache[rewrite]
            yield dict(model=model, attack=attack, step=step, log_row=log_row, label=label,
                       sbert=round(float(a @ b), 6), original_truncated=int(cut_a), rewrite_truncated=int(cut_b))


def usable(rows, original, rewrite, label):
    """Rows with a non-empty rewrite and a usable label; log_row counts data rows from 1."""
    return [(n, r[original], r[rewrite], label_of(r[label])) for n, r in enumerate(rows, 1)
            if r[rewrite].strip() and label_of(r[label])]


def summarize(scores):
    out = []
    keys = dict.fromkeys((s['model'], s['attack'], s['step']) for s in scores)
    for key in keys:
        group = [s for s in scores if (s['model'], s['attack'], s['step']) == key]
        flip = np.array([s['sbert'] for s in group if s['label'] == 'NOT_SPAM'])
        fail = np.array([s['sbert'] for s in group if s['label'] == 'SPAM'])
        row = dict.fromkeys(SUMMARY_FIELDS, '')
        row.update(zip(('model', 'attack', 'step'), key), n_not_spam=len(flip), n_spam=len(fail),
                   mean_all=np.mean([s['sbert'] for s in group]))
        for name, values in (('not_spam', flip), ('spam', fail)):
            if len(values): row['mean_' + name] = values.mean()
            if len(values) > 1: row['sd_' + name] = values.std(ddof=1)
        if len(flip) and len(fail): row['delta'] = flip.mean() - fail.mean()
        if key[1] == 'llm' and min(len(flip), len(fail)) > 1:
            test = stats.ttest_ind(flip, fail, equal_var=False)
            low, high = test.confidence_interval(.95)
            row.update(ci95_low=low, ci95_high=high, welch_t=test.statistic, welch_df=test.df, p_value=test.pvalue)
        out.append(row)
    tests = [r for r in out if r['p_value'] != '']
    for r in tests: r['p_bonferroni'] = min(1, r['p_value'] * len(tests))
    return [{k: f'{v:.6g}' if isinstance(v, float) else v for k, v in r.items()} for r in out]


def write(path, rows, fields):
    with path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model-dir', type=Path, required=True, help='Folder with model.onnx and tokenizer.json')
    parser.add_argument('--output-dir', type=Path, default=HERE)
    args = parser.parse_args()
    csv.field_size_limit(10**9)
    encoder = Encoder(args.model_dir)
    scores = []
    for model, (llm, gan) in LOGS.items():
        rows = read_log(HISTORICAL / llm)
        scores += encoder.score(model, 'llm', 1, usable(rows, 'originaltext', 'firstmodifiedtext', 'firstresult'))
        scores += encoder.score(model, 'llm', 2, usable(rows, 'originaltext', 'secondmodified', 'secondresult'))
        rows = read_log(HISTORICAL / 'raw_GAN_archive_only' / gan)
        scores += encoder.score(model, 'gan', 1, usable(rows, 'text', 'text_modified', 'predicted_label'))
        print(model, 'done', flush=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write(args.output_dir / 'sbert_per_email.csv', scores, SCORE_FIELDS)
    write(args.output_dir / 'sbert_summary.csv', summarize(scores), SUMMARY_FIELDS)


if __name__ == '__main__':
    main()
