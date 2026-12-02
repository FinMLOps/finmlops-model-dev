from unittest.mock import MagicMock

import pandas as pd
# import torch  # prediction drift tests, below

from scripts import monitor


def test_psi_is_zero_for_the_same_mix_and_large_for_a_shift():
    mix = pd.Series(["AAPL"] * 50 + ["NVDA"] * 50)
    assert monitor.psi(mix, mix) == 0
    assert monitor.psi(mix, pd.Series(["NVDA"] * 95 + ["AAPL"] * 5)) > monitor.DRIFT_PSI


def test_decide_flags_drift_and_decay_only_past_their_thresholds():
    assert monitor.decide({"ticker": 0.05}, {"f1_macro": 0.70}, {"f1_macro": 0.65}) == []
    reasons = monitor.decide({"ticker": 0.5}, {"f1_macro": 0.70}, {"f1_macro": 0.50})
    assert len(reasons) == 2 and "ticker" in reasons[0] and "macro F1" in reasons[1]
    assert monitor.decide({}, None, {"f1_macro": 0.1}) == []  # no held-out score to compare with


def test_windows_never_mix_the_held_out_window_with_new_news(make_news):
    df = make_news([{"published": "2026-10-01"}, {"published": "2026-11-08"}, {"published": "2026-11-14"}])
    train, held_out, new = monitor.windows(df)
    assert [len(train), len(held_out), len(new)] == [1, 1, 1]
    assert new["published"].iloc[0].day == 14


def test_held_out_score_is_computed_once_per_champion(make_news, monkeypatch):
    blob = MagicMock()
    monkeypatch.setattr(monitor, "cache_blob", lambda name: blob)
    monkeypatch.setattr(monitor, "scores", lambda df, model, tokenizer: {"f1_macro": 0.7})
    blob.exists.return_value = False
    assert monitor.held_out_scores(make_news([{}]), None, None, "1") == {"f1_macro": 0.7}
    blob.upload_from_string.assert_called_once()
    blob.exists.return_value = True
    blob.download_as_text.return_value = '{"f1_macro": 0.6}'
    assert monitor.held_out_scores(make_news([{}]), None, None, "1") == {"f1_macro": 0.6}



# Prediction drift: not enabled (see the note above predictions() in scripts/monitor.py); these tests pass
# once it is.
# def test_predictions_give_the_label_mix_and_mean_confidence(make_news, monkeypatch):
#     model = MagicMock()
#     model.config.id2label = {0: "positive", 1: "neutral", 2: "negative"}
#     probs = torch.tensor([[0.9, 0.05, 0.05], [0.1, 0.7, 0.2], [0.2, 0.6, 0.2], [0.1, 0.2, 0.7]])
#     monkeypatch.setattr(monitor, "predict_probs", lambda model, tokenizer, texts: probs)
#     out = monitor.predictions(make_news([{}] * 4), model, None)
#     assert out["labels"] == {"neutral": 0.5, "positive": 0.25, "negative": 0.25}
#     assert out["confidence"] == 0.725
#
#
# def test_decide_flags_a_shifted_label_mix_and_a_confidence_drop():
#     ref = {"labels": {"positive": 0.3, "neutral": 0.5, "negative": 0.2}, "confidence": 0.80}
#     calm = {"labels": {"positive": 0.32, "neutral": 0.48, "negative": 0.2}, "confidence": 0.78}
#     shifted = {"labels": {"negative": 0.9, "neutral": 0.1}, "confidence": 0.60}
#     assert monitor.decide({}, None, None, monitor.prediction_drift(ref, calm)) == []
#     reasons = monitor.decide({}, None, None, monitor.prediction_drift(ref, shifted))
#     assert len(reasons) == 2 and "label mix" in reasons[0] and "confidence" in reasons[1]
