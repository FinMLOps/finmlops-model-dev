"""Monitoring the deployed champion: has it decayed, or has the news drifted from what it was trained on?

uv run python -m scripts.deploy pull    # the deployed champion, from the model registry in GCS, into bundle/
uv run python -m scripts.monitor        # writes outputs/monitor.json; emails when retraining is recommended

Decay: the champion's macro F1 on the newest Marketaux headlines (they come with a sentiment score, so they can be
labeled like the training data) against its macro F1 on the held-out benchmark window's Marketaux headlines. Same
labels, both unseen in training, so a gap means the model got worse on new news, not that the yardstick changed.
Drift: population stability index (PSI) between the training news and the newest news, for the ticker mix, the
source mix and headline length.
Prediction drift (designed and tested, but not enabled; see the note above predictions()): the champion's own
outputs on the newest news against the held-out window, the mix of labels it gives (PSI) and its mean confidence.
"""

import hashlib
import json
import logging
import os

import numpy as np
import pandas as pd

from scripts import registry
from scripts.config import (DECAY_DROP, DRIFT_PSI, EMBARGO, MIN_MONITOR_ROWS, MONITOR_DAYS, OUT_DIR, TEST_END,
                            TEST_START, setup_logging)  # prediction drift adds CONFIDENCE_DROP
from scripts.data import load_news, model_input, score_to_label
from scripts.deploy import BUNDLE, cache_blob, scoring_code
from scripts.evaluate import metrics, predict  # prediction drift adds predict_probs
from scripts.pipeline import notify

log = logging.getLogger(__name__)

LENGTH_BINS = [0, 8, 12, 16, 24, 1000]  # headline length in words


def psi(ref, cur, eps=1e-4):
    """population stability index between two samples of a categorical feature; 0 means the same mix"""
    return mix_psi(ref.value_counts(normalize=True), cur.value_counts(normalize=True), eps)


def mix_psi(a, b, eps=1e-4):
    """PSI between two mixes given as {category: share}"""
    a, b = pd.Series(a, dtype=float), pd.Series(b, dtype=float)
    keys = a.index.union(b.index)
    a = a.reindex(keys, fill_value=0).clip(lower=eps)
    b = b.reindex(keys, fill_value=0).clip(lower=eps)
    return float(((b - a) * np.log(b / a)).sum())


def features(df):
    words = df["title"].fillna("").str.split().str.len()
    return {"ticker": df["ticker"], "source": df["source"],
            "title_words": pd.cut(words, LENGTH_BINS, right=False).astype(str)}


def drift(ref, cur):
    a, b = features(ref), features(cur)
    return {k: round(psi(a[k], b[k]), 4) for k in a}


def windows(news):
    """train: what the model learned from; held_out: the benchmark window, never trained on; new: the newest news
    after it, at most MONITOR_DAYS of it"""
    published = news["published"]
    train = news[published < TEST_START - EMBARGO]
    held_out = news[(published >= TEST_START) & (published < TEST_END)]
    new = news[(published >= TEST_END) & (published > published.max() - pd.Timedelta(days=MONITOR_DAYS))]
    return train, held_out, new


def scores(df, model, tokenizer):
    """the model's scores on df's Marketaux rows, labeled from their sentiment score; None if there are too few"""
    rows = df[(df["source"] == "marketaux") & df["sentiment_score"].notna()]
    if len(rows) < MIN_MONITOR_ROWS:
        return None
    rows = rows.assign(label=rows["sentiment_score"].map(score_to_label))
    m = metrics(rows.assign(pred=predict(model, tokenizer, model_input(rows))))
    return {"rows": len(rows), "f1_macro": round(m["f1_macro"], 4), "accuracy": round(m["accuracy"], 4)}


def cached(name, held_out, version, compute):
    """compute() on the held-out window, cached in MODEL_BUCKET: it changes only with the champion, those rows or the
    scoring code, so the daily run doesn't score the same headlines again"""
    rows = pd.util.hash_pandas_object(held_out[["id", "source", "ticker", "text", "sentiment_score"]], index=False)
    blob = cache_blob(f"{name}-v{version}-{hashlib.md5(rows.values.tobytes()).hexdigest()[:8]}-{scoring_code()}.json")
    if blob.exists():
        return json.loads(blob.download_as_text())
    result = compute()
    try:
        blob.upload_from_string(json.dumps(result), content_type="application/json")
    except Exception as exc:
        log.warning("couldn't cache %s (%s); the next run computes it again", name, exc)
    return result


def held_out_scores(held_out, model, tokenizer, version):
    return cached("held_out", held_out, version, lambda: scores(held_out, model, tokenizer))


# Prediction drift: designed and tested, but not enabled this time.
#
# How we would also catch drift in the model's own outputs: compare the champion's label mix (PSI, same 0.2 rule as
# data drift) and its mean confidence on the newest news with the held-out window. Unlike the decay check, it needs no
# labels, so it covers every source, not just Marketaux, and it often moves first: a model that suddenly calls far
# more headlines negative, or grows unsure, is a warning before accuracy can be measured.
# We left it off because of the added complexity: it scores the newest week a second time (every row, not only the
# labeled ones), adds a threshold to tune (CONFIDENCE_DROP), and adds a third way to start a retrain.
#
# To enable it: uncomment this block, CONFIDENCE_DROP in scripts/config.py, the imports above (CONFIDENCE_DROP,
# predict_probs), the preds checks in decide(), the two lines in run(), and the tests at the end of
# tests/test_monitor.py.
#
# def predictions(df, model, tokenizer):
#     """the champion's label mix and mean confidence on df"""
#     probs = predict_probs(model, tokenizer, model_input(df))
#     labels = pd.Series([model.config.id2label[i].lower() for i in probs.argmax(dim=-1).tolist()])
#     return {"rows": len(df), "labels": {k: round(v, 4) for k, v in labels.value_counts(normalize=True).items()},
#             "confidence": round(float(probs.max(dim=-1).values.mean()), 4)}
#
#
# def prediction_drift(held_out, new):
#     return {"held_out": held_out, "new": new, "label_psi": round(mix_psi(held_out["labels"], new["labels"]), 4)}
#
#
# def held_out_predictions(held_out, model, tokenizer, version):
#     return cached("held_out_predictions", held_out, version, lambda: predictions(held_out, model, tokenizer))


def decide(drifts, held_out, new):  # prediction drift: decide(drifts, held_out, new, preds=None)
    """the reasons to retrain (empty: all good)"""
    reasons = [f"{k} drifted (PSI {v:.2f} > {DRIFT_PSI})" for k, v in drifts.items() if v > DRIFT_PSI]
    if held_out and new and new["f1_macro"] < held_out["f1_macro"] - DECAY_DROP:
        reasons.append(f"macro F1 on new news fell to {new['f1_macro']:.3f}, "
                       f"from {held_out['f1_macro']:.3f} on the held-out window (allowed drop {DECAY_DROP})")
    # prediction drift (not enabled; see the note above predictions()):
    # if preds and preds["label_psi"] > DRIFT_PSI:
    #     reasons.append(f"the predicted label mix shifted (PSI {preds['label_psi']:.2f} > {DRIFT_PSI}): "
    #                    f"{preds['held_out']['labels']} -> {preds['new']['labels']}")
    # if preds and preds["new"]["confidence"] < preds["held_out"]["confidence"] - CONFIDENCE_DROP:
    #     reasons.append(f"mean confidence on new news fell to {preds['new']['confidence']:.3f}, from "
    #                    f"{preds['held_out']['confidence']:.3f} on the held-out window (allowed drop {CONFIDENCE_DROP})")
    return reasons


def run():
    version = json.loads((BUNDLE / "registry.json").read_text())["champion"]
    news = load_news()
    train, held_out, new = windows(news)
    report = {"champion": version, "news_as_of": news["published"].max().isoformat(), "new_rows": len(new),
              "drift_psi": None, "held_out": None, "new": None, "retrain": False, "reasons": []}
    if len(new) < MIN_MONITOR_ROWS:
        report["reasons"] = [f"only {len(new)} new rows after the benchmark window; nothing to judge yet"]
        return report
    model, tokenizer = registry.load_dir(BUNDLE / "model")
    report["drift_psi"] = drift(train, new)
    report["held_out"] = held_out_scores(held_out, model, tokenizer, version)
    report["new"] = scores(new, model, tokenizer)
    # prediction drift (not enabled; see the note above predictions()):
    # report["prediction_drift"] = prediction_drift(held_out_predictions(held_out, model, tokenizer, version),
    #                                               predictions(new, model, tokenizer))
    reasons = decide(report["drift_psi"], report["held_out"], report["new"])  # + report["prediction_drift"]
    report.update(retrain=bool(reasons), reasons=reasons)
    return report


def main():
    setup_logging()
    report = run()
    OUT_DIR.mkdir(exist_ok=True)
    (OUT_DIR / "monitor.json").write_text(json.dumps(report, indent=1))
    # one structured line, so the result is searchable in Cloud Logging / the Actions log
    print(json.dumps({"severity": "WARNING" if report["retrain"] else "INFO", "message": "model monitor", **report}))
    if os.getenv("GITHUB_OUTPUT"):  # shown on the monitor run's page (starting a retrain from it is switched off)
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"retrain={str(report['retrain']).lower()}\n")
    if report["retrain"]:
        notify("retraining recommended", "\n".join(report["reasons"]) + "\n\n" + json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
