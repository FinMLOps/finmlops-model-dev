<p align="center">
  <img src="docs/assets/logo.png" alt="Market Pulse bull and bear logo" width="140">
</p>

<h1 align="center">Market Pulse: News Sentiment for the Magnificent 7</h1>

<p align="center">
  <a href="https://finmlops-web-466435757584.us-east1.run.app"><img src="https://img.shields.io/website?url=https%3A%2F%2Ffinmlops-web-466435757584.us-east1.run.app&label=live%20site&up_message=online&down_message=offline&logo=googlecloud&logoColor=white" alt="live site"></a>
  <a href="https://github.com/aayamrajshakya/finmlops-model-dev/actions/workflows/pytest.yml"><img src="https://github.com/aayamrajshakya/finmlops-model-dev/actions/workflows/pytest.yml/badge.svg?branch=main" alt="pytest"></a>
  <a href="https://huggingface.co/ProsusAI/finbert"><img src="https://img.shields.io/badge/FinBERT-%F0%9F%A4%97%20Hugging%20Face-FFD21E" alt="FinBERT on Hugging Face"></a>
  <a href="https://cloud.google.com/run"><img src="https://img.shields.io/badge/deployed%20on-Cloud%20Run-4285F4?logo=googlecloud&logoColor=white" alt="Cloud Run"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="MIT license"></a>
</p>

Market Pulse reads the financial news about the Magnificent 7 (AAPL, MSFT, NVDA, GOOGL, META, AMZN, TSLA), labels every headline positive, neutral or negative with [FinBERT](https://huggingface.co/ProsusAI/finbert), and shows the result next to each stock's price. Built by team FinMLOps. This repo is the model stage: training, the model registry, the website and its deployment. The news comes from our [data pipeline](https://github.com/aayamrajshakya/finmlops-data-pipeline).

![The landing page: Market Pulse turns the financial news into one clear signal per stock](docs/assets/site_home.png)

> [!NOTE]
> The first visit after a quiet spell takes 20-30 s while the model loads.

| Analyzer | One article, explained |
|---|---|
| ![The analyzer labeling "Tesla recalls 200,000 vehicles over steering defect" as negative, with the words that pushed it](docs/assets/site_analyzer.png) | ![An article's detail drawer: the label, the confidence and each word's influence](docs/assets/site_article.png) |
| Paste a headline: the label, the confidence, and which words pushed it there | Open any article to see why the model labeled it that way |

| News | Dashboard |
|---|---|
| ![The news feed: every headline with its label and the model's confidence](docs/assets/site_news.png) | ![The dashboard: NVIDIA's daily net sentiment next to its closing price, with the watchlist of all seven stocks](docs/assets/site_dashboard.png) |
| Every headline, labeled, newest first | Each stock's daily net sentiment next to its price |

## What it does

- **Labels the news.** Every article is labeled by the current best model (the "champion"), and the site turns the labels into a daily net sentiment per stock: % positive minus % negative.
- **Only better models ship.** A new model replaces the champion only if it passes validation and beats it with statistical confidence, without getting worse on any ticker. Every run is tracked in MLflow.
- **Runs in the cloud.** The website and the model's API run on Google Cloud Run, deployed with one script or from GitHub Actions.
- **Watches itself.** Every day it picks up the newest news snapshot, checks for data drift and model decay, and emails the team when retraining is recommended.

## How it works

```mermaid
flowchart LR
    DP[("data pipeline<br/>news snapshots")] -- DVC --> TR["train + validate<br/>FinBERT with LoRA"]
    TR --> RULE{"better than<br/>the champion?"}
    RULE -- yes --> REG[("model registry<br/>Cloud Storage")]
    RULE -- no --> KEEP[champion stays]
    REG --> DEP["deploy<br/>score the news, build images"]
    DP -- daily refresh --> DEP
    DEP --> RUN["Cloud Run<br/>website + API"]
    RUN --> MON["daily monitor<br/>drift + decay"]
    MON -. emails the team .-> TR
```

> [!NOTE]
> Training is started by hand: the monitor recommends a retrain, and a person decides.

How the model is built (the data, labels, training and the champion rule) is in [docs/MODEL.md](docs/MODEL.md); how the site is deployed and monitored is in [DEPLOY.md](DEPLOY.md).

## Quick start

> [!IMPORTANT]
> This project uses [`uv`](https://docs.astral.sh/uv/), not `pip`. [Install uv](https://docs.astral.sh/uv/getting-started/installation/) first.

**Run the site locally.** The labeled news is in the repo, so there's nothing to download:

```bash
git clone https://github.com/aayamrajshakya/finmlops-model-dev.git && cd finmlops-model-dev
uv sync --extra cpu
uv run python -m api.server              # terminal 1: the API on http://localhost:8000
cd web && npm install && npm run dev     # terminal 2: the site on http://localhost:3000
```

**Train a model.** This needs access to the data bucket ([Getting the data](docs/MODEL.md#getting-the-data)):

```bash
gcloud auth application-default login
uv run dvc pull
uv run python -m scripts.pipeline        # train, validate, compare, then promote or keep the champion
uv run mlflow ui --backend-store-uri sqlite:///mlflow.db    # the runs, on http://localhost:5000
```

> [!TIP]
> Training is much faster on a GPU. To run one step at a time, see [Training step by step](docs/MODEL.md#training-step-by-step).

**Deploy** to Google Cloud Run: `GCP_PROJECT=<project> MODEL_BUCKET=<bucket> deploy/deploy.sh` ([DEPLOY.md](DEPLOY.md)).

> [!WARNING]
> Deploying to `finmlops-f26` replaces the live site and uses the project's cloud credits. To try it out, deploy to your own project.

**Test:** `uv run pytest`. The tests are offline and run in seconds.

## Project structure

```text
finmlops-model-dev/
├── scripts/            # the model: data, training, evaluation, registry, pipeline, monitoring, deploy helpers
├── api/                # the API (FastAPI) that runs the model and serves the site's data
├── web/                # the website (Next.js)
├── deploy/             # setup.sh (once per project), deploy.sh, bundle.sh
├── data/               # the news snapshot pointer (DVC), the frozen benchmark, the gold set
├── outputs/            # every article labeled by the champion, and daily prices (the site's data)
├── tests/              # offline tests
├── docs/               # MODEL.md, SUBMISSION_CHECKLIST.md, screenshots
├── .github/workflows/  # pytest, train (by hand), deploy, monitor (daily), refresh-news (daily)
├── Dockerfile          # the training pipeline in a container
├── Dockerfile.api      # the API image for Cloud Run
└── DEPLOY.md           # deployment, CI/CD and monitoring
```

## Docs

| Doc | What's in it |
|---|---|
| [docs/MODEL.md](docs/MODEL.md) | how the model is built: data and labels, training, the champion rule, the gold set, LLM labels, email alerts, Docker, CI, tests |
| [DEPLOY.md](DEPLOY.md) | deploying to Cloud Run, CI/CD, logs, monitoring and retraining |
| [api/UI_SETUP.md](api/UI_SETUP.md) | running the API and the site locally, in detail |
| [web/README.md](web/README.md) | the website's pages and code |
| [docs/SUBMISSION_CHECKLIST.md](docs/SUBMISSION_CHECKLIST.md) | results, screenshots and how each rubric point is covered |

## Team

| Name | GitHub | Email (edu) |
|---|---|---|
| Nina Gharachorloo | [@ninaghar](https://github.com/ninaghar) | [gharachorloo.ni](mailto:gharachorloo.ni@northeastern.edu) |
| Aayam Raj Shakya | [@aayamrajshakya](https://github.com/aayamrajshakya) | [shakya.aa](mailto:shakya.aa@northeastern.edu) |
| Geethanjali Ravichandra | [@alpha2505](https://github.com/Alpha2505) | [ravichandra.g](mailto:ravichandra.g@northeastern.edu) |
| Kshitij Maurya | [@kmaurya9](https://github.com/kmaurya9) | [maurya.k](mailto:maurya.k@northeastern.edu) |
| Keshav Girish Adkar | [@keshav8087](https://github.com/KESHAV8087) | [adkar.k](mailto:adkar.k@northeastern.edu) |

## License

[MIT](LICENSE)
