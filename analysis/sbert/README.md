# SBERT similarity of the historical attacks

Semantic similarity between each original spam email and its rewrite, for the LLM and GAN attack logs in `historical/`. These are the SBERT values reported in the paper.

The encoder behind the earlier versions of the paper was not recorded: the papers do not name it, and the original scoring code is not in this repository. All SBERT values were therefore recomputed with `all-MiniLM-L6-v2`, which is also the default of `scripts/evaluate_paper.py`. They differ from the values in the earlier papers.

## Files

- `sbert_similarity.py` computes both CSV files from the logs.
- `sbert_per_email.csv` has one row per rewrite. `log_row` is the data row in the source log, counted from 1 without the header. `label` is the classifier's answer for the rewrite, so `NOT_SPAM` is a successful attack. The `*_truncated` columns mark texts longer than 256 tokens, which are scored on their beginning only.
- `sbert_summary.csv` has the group means, standard deviations and, for the LLM attack, the two-sided Welch t-tests. `delta` is the mean of successful minus failed rewrites. `p_bonferroni` corrects for the 16 LLM tests. The GAN groups are not tested, because several hold only a few rewrites.

The raw GAN log of Gemma-3:27B is not in this repository, so that model has no scores here.

## Run

```bash
python -m pip install -r analysis/sbert/requirements.txt
curl -L -o ../minilm.tar.gz https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz
echo "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3  ../minilm.tar.gz" | sha256sum -c
mkdir -p ../minilm && tar -xzf ../minilm.tar.gz -C ../minilm
python analysis/sbert/sbert_similarity.py --model-dir ../minilm/onnx
```

This is Chroma's ONNX export of the public model. The run takes a few minutes on a CPU and sends no email text anywhere.
