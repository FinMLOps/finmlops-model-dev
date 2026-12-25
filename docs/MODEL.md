# How the model is built

The details behind the [README](../README.md): the data and its labels, training, the champion rule, the gold set, LLM labels, and how to run each step. Deployment, monitoring and CI/CD for the live site are in [DEPLOY.md](../DEPLOY.md).

## The model pipeline

```mermaid
flowchart LR
    DP[("data pipeline<br/>news.parquet")] -- "dvc import<br/>(pinned snapshot)" --> D[data.py<br/>labels + date split]
    D --> B[benchmark.py<br/>frozen test set]
    D --> T[train.py<br/>LoRA + Optuna]
    B --> BL[pretrained FinBERT<br/>= first champion]
    T --> C[challenger]
    BL --> E{pipeline.py<br/>the champion rule}
    C --> E
    E -- yes --> P[promote + push to GCS]
    E -- no --> K[champion stays]
    P --> M[/email/]
    K --> M
    T -. every run .-> ML[(MLflow)]
```

**Data** ([`scripts/data.py`](../scripts/data.py)) loads `news.parquet` and checks it has the columns and tickers we expect. Every row's label comes from one LLM, Gemini 3.5 Flash, following one written prompt (see [LLM labels](#llm-labels)), for the training rows and the gold set alike, so training and testing agree on what positive, neutral and negative mean. Marketaux's own sentiment score (-1 to 1, a label at ±0.15) is kept only as a fallback and for comparison, and is dropped from the input so the model can't read it. We split by date, not randomly, because news about the same event comes out in bursts and a random split would put near-copies of the same story in both train and test. So the model trains on older news and is tested on newer news, which is also how it would be used for real. News from the 24 hours before the test window is used for neither (a gap, so a story that breaks the day before can't land on both sides), and any training row that repeats a test headline or URL, from either source, is dropped.

The model always reads the ticker and company in front of the text, like `NVDA (NVIDIA): Nvidia beats estimates...`. One article about two companies is two rows with the same text, and 38% of our Marketaux articles mention more than one ticker, often with a different sentiment for each (good for NVDA, bad for AMD). Without the ticker the model would see the same input with two different labels.

**Which data does what.** 94% of our news (and of what the dashboard shows) is Finnhub, mostly from Yahoo, which comes with no label at all; Marketaux's score agrees with the gold labels only at chance level (Cohen's kappa 0.026). So every row is labeled by the same LLM:

| | Data | Labels | Rows |
|---|---|---|---|
| Training | both sources, 1 Oct to 22 Nov | LLM | 21,942 |
| Validation (best epoch, Optuna) | the newest 10% of that | LLM | 2,439 |
| Gap | the 24 hours before the test window | not used | |
| **Test that decides promotion** | **Gold set: every row from 24 Nov to 4 Dec, both sources** | **LLM**, see [Gold set](#gold-set) | **5,666** |
| Secondary test | Marketaux, 24 Nov to 4 Dec (the benchmark) | Marketaux score | 463 |

**Benchmark** ([`scripts/benchmark.py`](../scripts/benchmark.py)) freezes the test set: Marketaux news from 24 Nov to 4 Dec 2026. The rows are saved once as `data/benchmark_20261124_20261205.parquet` and never rebuilt, so every model is compared on exactly the same articles, even after we pull newer data. Only the rows are frozen: the labels are made again from the stored Marketaux score every time, so they always follow the current cut-off. Since Marketaux's labels barely match the gold set, a model trained on the LLM labels scores low here (v2: 0.272); it's kept to show exactly that. It also shows how much the results move if the ±0.15 cut-off were 0.10 or 0.25, and how often Marketaux agrees with the gold labels.

**Training** ([`scripts/train.py`](../scripts/train.py)) fine-tunes FinBERT with [LoRA](https://huggingface.co/docs/peft), which only trains small adapter layers instead of the whole model, so it's fast and fits in the memory of an ordinary GPU. About 77% of our labels are neutral, so the loss gives the rarer positive and negative rows more weight, otherwise the model would learn to just say "neutral". Training also uses a learning-rate warmup, gradient clipping and weight decay, and keeps the epoch that scored best on the validation set. An [Optuna](https://optuna.org) search tries different learning rates, LoRA sizes, dropout and epochs, scored on the validation set only (never the test set).

**Evaluation** ([`scripts/evaluate.py`](../scripts/evaluate.py)) reports macro F1 (our main metric, since it treats the three classes equally), precision, recall, accuracy, and accuracy for each ticker. Comparing two models, it also works out how sure we can be that one is really better (see [the champion rule](#the-champion-rule)).

**Slices** ([`scripts/slices.py`](../scripts/slices.py)) checks whether the model works equally well for every ticker, source, publisher, headline length and (on the gold set) mixed-signal headline, using [Fairlearn](https://fairlearn.org). Every challenger gets a report and charts in MLflow, and if the best and worst slice are more than 0.15 accuracy apart, the email says so and the report suggests what to do about it (more labels for that slice, re-sampling or re-weighting).

**Registry** ([`scripts/registry.py`](../scripts/registry.py)) keeps every model version in the MLflow model registry. The current best one has the `champion` alias. A promoted model can also be copied to a Google Cloud Storage bucket.

**Pipeline** ([`scripts/pipeline.py`](../scripts/pipeline.py)) runs the whole thing with one command and emails the result. See [the champion rule](#the-champion-rule) below.

**Analysis** ([`scripts/analysis.py`](../scripts/analysis.py)) makes the charts (confusion matrices, champion vs challenger) and the sensitivity analysis: which words push a headline toward positive or negative (SHAP), whether the summary helps compared with the title alone, and which hyperparameters mattered most in the Optuna search.

## The champion rule

A new model (the challenger) only replaces the champion if:

1. its macro F1 is at least `0.6` (otherwise it fails validation, and the pipeline exits with an error), and
2. it beats the champion's macro F1 **even at the low end of a 95% confidence interval**, and
3. it isn't worse than the champion for **any** ticker (we allow a 0.02 drop, since some tickers only have a few test rows).

Rule 2 is there because our test sets are small. We resample the test rows 1,000 times and score both models on each resample (a paired bootstrap). With a few hundred rows, a gain of +0.02 can easily be luck: one check gave an interval of -0.05 to +0.09 for exactly that. Only a gain that stays above zero across the interval counts.

If it loses, the champion simply stays, so there's nothing to roll back. On the very first run there's no champion yet, so the pipeline scores pretrained FinBERT and makes it the champion first.

> [!NOTE]
> All these numbers (the label cut-off, the test dates, the 0.6 floor, the tolerance, the default hyperparameters) live in one place: [`scripts/config.py`](../scripts/config.py).

## Training step by step

You need access to our DVC bucket (see [Getting the data](#getting-the-data)).

**1. Clone the repo and install everything** (run only one of the two `uv sync` lines):

```bash
git clone https://github.com/aayamrajshakya/finmlops-model-dev.git
cd finmlops-model-dev
uv sync --extra gpu     # Windows/Linux with an NVIDIA GPU
uv sync --extra cpu     # everything else, including Macs (Apple GPU still used)
```

**2. Get the data:**

```bash
gcloud auth application-default login   # the Google account that has access to the bucket
uv run dvc pull
```

**3. Run the pipeline:**

```bash
uv run python -m scripts.pipeline            # baseline (first time) + train + compare + promote
uv run python -m scripts.pipeline --tune     # same, but run the Optuna search first
```

**4. Look at the runs:**

```bash
uv run mlflow ui --backend-store-uri sqlite:///mlflow.db
```

Then open http://localhost:5000.

> [!WARNING]
> Train on a machine with a GPU (an NVIDIA one, or an Apple Silicon Mac). Without one it still works, just much slower (the Optuna search can take hours). The first run also downloads FinBERT (about 440 MB).

> [!NOTE]
> The scripts pick the hardware themselves: an NVIDIA GPU first (training in mixed precision, bf16 or fp16 depending on the card), then an Apple Silicon GPU, then the CPU. To force one, put `TORCH_DEVICE=cpu` (or `mps`, `cuda`) in `.env`. Which hardware a run used is logged in MLflow with the run.

> [!IMPORTANT]
> Always run the scripts from the repo folder with `python -m scripts.<name>`. Running `python data.py` from inside `scripts/` fails with `No module named 'scripts'`.

### Running each step on its own

```bash
uv run python -m scripts.train baseline      # score + register pretrained FinBERT
uv run python -m scripts.train               # one LoRA run with the default settings
uv run python -m scripts.train tune          # only the Optuna search (add a number for more trials: tune 20)
uv run python -m scripts.analysis            # SHAP, title vs summary, hyperparameter importance
uv run python -m scripts.registry push       # copy the champion to MODEL_BUCKET on Google Cloud Storage
uv run python -m scripts.data sample-gold    # rows for hand-labeling (see below)
uv run python -m scripts.benchmark           # agreement: annotators, Marketaux and the LLM vs the gold labels
uv run python -m scripts.llm_labels gold     # LLM labels (see "LLM labels for Finnhub")
```

## Getting the data

`news.parquet` comes from the data pipeline's [`scripts/preprocess.py`](https://github.com/aayamrajshakya/finmlops-data-pipeline/blob/main/scripts/preprocess.py) and is versioned with DVC there. This repo imports it with `dvc import`, and [`data/news.parquet.dvc`](../data/news.parquet.dvc) pins the exact data pipeline commit it came from. Every MLflow run logs that commit (`data_snapshot`), so we can always tell which data a model was trained on. The parquet itself isn't in git.

The data lives in a Google Cloud Storage bucket (`gs://finmlops-pipeline-dvc`) in our teammate Kshitij's personal Google Cloud account. Ask him to add your email, then log in with `gcloud auth application-default login`. The data pipeline's [DVC guide](https://github.com/aayamrajshakya/finmlops-data-pipeline/blob/main/docs/DVC_GUIDE.md) has the details and troubleshooting.

To move to a newer snapshot after the data pipeline publishes one:

```bash
uv run dvc update data/news.parquet.dvc
git commit -m "update to the latest data snapshot" data/news.parquet.dvc
```

> [!NOTE]
> A new snapshot doesn't change the frozen benchmark. Rows after 4 Dec are left out of both training and testing until we move the test dates in [`scripts/config.py`](../scripts/config.py) on purpose.

## Gold set

Marketaux's scores come from Marketaux's own model, so testing on them only shows how well we copy it. The gold set is our ground truth:

> [!IMPORTANT]
> The current `data/gold.csv` holds **every** row of the test window, 24 Nov to 4 Dec (5,666 rows: 72.0% neutral, 14.1% positive, 13.9% negative), all labeled by one LLM, Gemini 3.5 Flash, not by hand ([`scripts/label_gold.py`](../scripts/label_gold.py), recorded in the `labeled_by` column). Labeling every row instead of a sample means no slice of the test window is left out. `label_2` hasn't been filled in, so the LLM labels haven't been checked against a person.

**How the LLM was told to label.** Every LLM label follows the same written guidelines (`PROMPT` in [`scripts/llm_labels.py`](../scripts/llm_labels.py)), the ones a person labeling the gold set would follow:

- **Only the text counts.** The model gets nothing but each row's ticker, company name, headline and summary (no URL, no date, no source), and is told to judge it like a person who sees only that line: not to use what it knows about the company from elsewhere, later events, or how the stock actually moved. If the text alone doesn't make the direction clear, the label is neutral.
- **No internet.** The requests have no tools, so Gemini can't search the web or open links, and an answer that comes back with search results attached is rejected.
- **Sentiment toward that one company,** from the point of view of someone holding its stock. A company only mentioned in passing (a list of tickers, "stocks to watch") is neutral.
- **Facts over tone,** with lists of what counts as positive (a beat, an upgrade, a big contract), negative (a miss, a downgrade, a lawsuit, a recall) and neutral (an earnings date, a routine filing, "Is X a buy?").
- **Mixed news** is flagged (`mixed_signal`) and labeled by what investors care about most, usually the forward-looking part.
- **The headline is data, not instructions,** so a headline can't steer the model.
- **8 worked examples,** all made up, so none of them can leak a real gold answer.
- Temperature 0 and a fixed JSON answer format, so the same input gets the same label.

**To hand-label a gold set:**

```bash
uv run python -m scripts.data sample-gold
```

This writes `data/gold_todo.csv` (it won't overwrite one that's already there, since it may hold your labels; add `--force` if you really want a fresh one): every headline from the test window, both sources, so the model has never seen anything from that time (the per-ticker limits `GOLD_FINNHUB_PER_TICKER` and `GOLD_MARKETAUX_PER_TICKER` in [`scripts/config.py`](../scripts/config.py) are set higher than any ticker has; lower them to sample instead). The source and Marketaux's score are left out, so they can't sway whoever labels. For each row fill in:

- `label`: `negative`, `neutral` or `positive`, meaning the sentiment **for that ticker**
- `mixed_signal`: `1` if the headline pulls both ways (like "revenue grew but missed estimates"), otherwise leave it empty
- `label_2`: only on rows marked `shared` (15%): a **second person** labels them without looking at `label`

Save it as `data/gold.csv`. Small slips like `Positive ` or `yes` are fine, but every row needs a `label`. Gold rows are never used for training. From then on the gold set decides promotion instead of the benchmark, and

```bash
uv run python -m scripts.benchmark
```

shows three agreement numbers (Cohen's kappa, where 1 is perfect and 0 is chance): between the two annotators, between Marketaux and us, and between the LLM and us. The annotator number is the ceiling: if two people only agree at 0.7, no model can be judged more precisely than that.

## LLM labels

Every training row from before the test window, Finnhub and Marketaux, is labeled by [`scripts/llm_labels.py`](../scripts/llm_labels.py) with the same model and prompt as the gold set (a key in `.env` as `GEMINI_API_KEY`). It sends 100 headlines per request (the long prompt is shared by more rows, about 23% cheaper than 25) and saves after every request, so a stopped run picks up where it left off:

```bash
uv run python -m scripts.llm_labels train   # every training-period row, both sources
```

The current `data/llm_labels.parquet` has 24,397 rows from 1 Oct to 22 Nov (76.8% neutral, 11.8% positive, 11.3% negative). Training uses them whenever the file exists (`USE_LLM_LABELS` in [`scripts/config.py`](../scripts/config.py)) and falls back to Marketaux's scores otherwise. This is knowledge distillation: the fine-tuned FinBERT learns to label like Gemini, at a fraction of the cost and with no API call per headline. The gold set is labeled by the same LLM, so it measures how well FinBERT copies Gemini, not how well either matches a person; checking the 15% `shared` gold rows by hand (`label_2`) is what would measure that.

## Email alerts

The pipeline emails the team when a challenger is promoted, when the champion stays, when validation fails, or when the pipeline crashes. It uses the same Gmail setup as the data pipeline: copy [`.env.example`](../.env.example) to `.env` and fill in `GMAIL_USERNAME`, `GMAIL_APP_PASSWORD` and `ALERT_RECIPIENTS`. If they're missing, the pipeline still runs and just logs a warning. The same file holds the other optional settings (`MODEL_BUCKET`, `MLFLOW_TRACKING_URI`, `TORCH_DEVICE`, `GEMINI_API_KEY`).

> [!CAUTION]
> `.env` holds real passwords. It's in [`.gitignore`](../.gitignore), so never force-add it or paste its contents anywhere.

## Docker

The whole pipeline also runs in a container with the same Python and locked packages (CPU PyTorch). The data and `.env` are mounted when it runs, never built into the image:

```bash
docker build -t finmlops-model .
docker run --rm --env-file .env \
    -v "$PWD/data:/app/data" -v "$PWD/outputs:/app/outputs" -v "$PWD/mlruns:/app/mlruns" \
    -v "$PWD/mlflow.db:/app/mlflow.db" -v hf-cache:/root/.cache/huggingface \
    finmlops-model                                        # runs python -m scripts.pipeline
```

Any other step works too, e.g. `... finmlops-model python -m scripts.train baseline`.

## CI/CD

[`.github/workflows/train.yml`](../.github/workflows/train.yml) retrains by hand from the Actions tab (with options to run the Optuna search first, or to train on the newest news). It doesn't start on its own: the daily monitor emails the team when it sees drift or decay, and a person decides whether to retrain. (Starting on every push that changes model code or data, and on drift, is written but commented out in the workflows.) It runs the tests, then the full pipeline: train, validate, slice report, compare with the champion, then promote (after copying the model to GCS) or keep the champion. The charts, reports and MLflow record are kept as build artifacts, and failures are emailed. It pulls the data with DVC using a Google Cloud service account key (the `GCP_SA_KEY` repo secret); without the key it skips training with a notice instead of failing.

## Tests

```bash
uv run pytest                              # everything
uv run pytest tests/test_data.py           # or one file
```

> [!NOTE]
> The tests never download FinBERT, train anything, touch MLflow or GCS, or send real emails. Those are all mocked or faked with tiny tables, so the tests run in seconds and work offline. CI runs them on every push and PR to `main` and emails us if they fail ([`.github/workflows/pytest.yml`](../.github/workflows/pytest.yml)).
