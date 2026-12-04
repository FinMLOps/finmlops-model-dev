from types import SimpleNamespace

import pandas as pd
import torch

from api import server


def test_score_news_only_runs_the_model_on_new_articles(tmp_path, monkeypatch):
    news = pd.DataFrame({"ticker": ["NVDA", "AMD"], "text": ["old story", "new story"]})
    pd.DataFrame({"ticker": ["NVDA"], "text": ["old story"], "pred": ["negative"], "confidence": [0.9],
                  "version": ["2"]}).to_parquet(tmp_path / "p.parquet")
    seen = []
    def probs(model, tokenizer, texts):
        seen.extend(texts)
        return torch.tensor([[0.8, 0.1, 0.1]] * len(texts))
    model = SimpleNamespace(config=SimpleNamespace(id2label={0: "positive", 1: "neutral", 2: "negative"}))
    monkeypatch.setattr(server, "PRED_PATH", tmp_path / "p.parquet")
    monkeypatch.setattr(server, "champion", lambda: (model, None))
    monkeypatch.setattr(server, "champion_version", lambda: "2")
    monkeypatch.setattr(server, "load_news", lambda: news.copy())
    monkeypatch.setattr(server, "predict_probs", probs)
    server.score_news()
    out = pd.read_parquet(tmp_path / "p.parquet")
    assert len(seen) == 1 and "new story" in seen[0]
    assert out["pred"].tolist() == ["negative", "positive"]
