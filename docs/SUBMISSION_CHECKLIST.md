# How we covered the model development rubric

We went through the model development guidelines one point at a time and wrote down where each part lives in our repo. To set things up and run them, see the [README](../README.md).

> [!NOTE]
> All paths are from the root of the repo. The data pipeline is its own repo ([finmlops-data-pipeline](https://github.com/aayamrajshakya/finmlops-data-pipeline)), so this whole repo is the model and there's no extra `Model-Development/` folder.

> [!NOTE]
> Our data has no people in it, so there are no demographic groups to slice by. The groups that matter for a news sentiment model are the **companies** (a model that is worse on one stock misleads everyone following it), the **sources and publishers** the news comes from, **headline length**, and **mixed-signal headlines**. Bias detection (2.4, 2.5, 6, 7.3, 8.5, 8.6) slices by those; see [section 6](#6-model-bias-detection-using-slicing-techniques).

All results below come from data snapshot `c04d3a05` (the data pipeline's 4 Dec snapshot, 35,456 rows), with the gold set covering 24 Nov to 4 Dec 2026. The pipeline (`uv run python -m scripts.pipeline --tune`) ran on a free Kaggle notebook with an NVIDIA T4 GPU on 5 Dec 2026.

## 2. Model development and ML code

### 2.1 Loading data from the data pipeline

The data pipeline publishes `news.parquet` with DVC to our Google Cloud Storage bucket. This repo imports it with `dvc import`, so we always train on a specific, versioned snapshot.

| What | Where |
|---|---|
| Which snapshot we use (the data pipeline commit is pinned as `rev_lock`) | [`data/news.parquet.dvc`](../data/news.parquet.dvc) |
| Get it | `uv run dvc pull` (move to the newest snapshot: `uv run dvc update data/news.parquet.dvc`) |
| Load and check it: expected columns and tickers, UTC times, scores between -1 and 1, empty and duplicate rows dropped | `load_news()` in [`scripts/data.py`](../scripts/data.py) |
| Labels from Marketaux's score (±0.15 cut-off), with the score removed so it can't leak into the input | `load_labeled()`, `score_to_label()` |
| Split by date with a 24-hour gap, never train on gold rows, drop training rows that repeat a test headline or URL | `split_by_date()`, `drop_gold()`, `drop_leaks()` |
| What the model reads: `TICKER (Company): headline + summary` | `model_input()` |
| Every MLflow run logs the snapshot it used | `data_info()` (`data_snapshot` param) |

The snapshot has 35,456 rows (one per article per ticker) from 1 Oct to 4 Dec 2026, 94% of them from Finnhub. Finnhub articles come with no sentiment label, and Marketaux's own score agrees with our gold labels only at chance level (Cohen's kappa **0.026**). So every row we train and test on is labeled by **one LLM, Gemini 3.5 Flash, with one written prompt** ([`PROMPT` in `scripts/llm_labels.py`](../scripts/llm_labels.py)):

| Set | Data | Labels | Rows |
|---|---|---|---|
| Training | both sources, 1 Oct to 22 Nov | LLM | 21,942 (76.8% neutral, 11.8% positive, 11.3% negative) |
| Validation (best epoch, Optuna) | the newest 10% of the training period | LLM | 2,439 |
| Gap | the 24 hours before the test window | not used | |
| **Test that decides promotion** | **Gold set: every row from 24 Nov to 4 Dec, both sources** | **LLM** | **5,666** (72.0% neutral, 14.1% positive, 13.9% negative) |
| Secondary test | Marketaux, 24 Nov to 4 Dec (frozen benchmark) | Marketaux score | 463 |

The model reads the ticker because many articles mention more than one company, often with a different sentiment for each. Without the ticker, the model would get the same text with two different answers.

> [!IMPORTANT]
> **All labels come from an LLM, not from people.** Gemini saw only each row's ticker, company name, headline and summary, with no web search, at temperature 0. Training and gold labels come from the same model and prompt, so what the fine-tuned FinBERT learns is to label like Gemini (knowledge distillation), and the gold set measures how well it does that. The 15% of gold rows marked `shared` are for checking Gemini against a person (`label_2`), which we haven't done.

**Why we relabeled.** Our first models (15 Nov) trained on Marketaux's scores and were judged on a gold set labeled by a mix of LLMs. None could beat pretrained FinBERT: they learned Marketaux's labels, which barely match the gold ones. On 4–5 Dec we threw both label sets away and relabeled everything, gold and training, with one model and one prompt (about $45 of Google Cloud class credit through Vertex AI). That is what made fine-tuning work: see [Results](#results).

### 2.2 Training and selecting the best model

| What | Where |
|---|---|
| Base model: [ProsusAI/finbert](https://huggingface.co/ProsusAI/finbert), pinned to one Hugging Face commit so the baseline can't change | `BASE`, `BASE_REVISION` in [`scripts/config.py`](../scripts/config.py) |
| Score pretrained FinBERT and register it as the first champion | `baseline()` in [`scripts/train.py`](../scripts/train.py) |
| Fine-tune with [LoRA](https://huggingface.co/docs/peft) adapters on the attention query and value layers (only those and the classifier head train) | `build_model()`, `fit()` |
| Hyperparameter search | `tune()`, see [section 3](#3-hyperparameter-tuning) |
| Train, validate, compare, promote or roll back, in one command | `run()` in [`scripts/pipeline.py`](../scripts/pipeline.py): `uv run python -m scripts.pipeline [--tune]` |
| Runs on an NVIDIA GPU (bf16/fp16), Apple Silicon GPU or CPU, picked automatically | [`scripts/hardware.py`](../scripts/hardware.py) |

The training loop uses cross-entropy weighted by inverse class frequency (the training labels are 77% neutral), AdamW with weight decay 0.01, a 10% learning-rate warmup then linear decay, and gradient clipping at 1.0. After every epoch it scores the validation set and keeps the weights of the best epoch.

We compare two kinds of model: pretrained FinBERT as it is (the baseline), and FinBERT fine-tuned with LoRA under different settings (the default settings, and the best of the Optuna search). How one of them gets picked is in [section 4](#how-the-final-model-is-chosen).

### 2.3 Model validation

| What | Where |
|---|---|
| Metrics: macro F1 (main), macro precision and recall, accuracy, F1 per label, accuracy per ticker | `metrics()` in [`scripts/evaluate.py`](../scripts/evaluate.py) |
| Hold-out sets: the gold set (decides promotion) and the frozen benchmark, both from 24 Nov to 4 Dec, which training never sees | `load_eval()`, `get()` in [`scripts/benchmark.py`](../scripts/benchmark.py) |
| The benchmark is saved once and never rebuilt, so every model is compared on the same rows | `data/benchmark_20261124_20261205.parquet` |
| Whether a gain is real: a paired bootstrap, 1,000 resamples, 95% interval | `f1_gain()` in [`scripts/evaluate.py`](../scripts/evaluate.py) |
| The validation threshold: macro F1 of at least 0.60 | `MIN_F1` in [`scripts/config.py`](../scripts/config.py), `decide()` in [`scripts/pipeline.py`](../scripts/pipeline.py) |

**Why macro F1.** The dashboard shows net sentiment (% positive − % negative) and the top positive and negative headlines, so the positive and negative calls are what matter. The gold set is 72.0% neutral: a model that always says "neutral" would get 0.720 accuracy while finding nothing. Macro F1 averages the three labels' F1 equally, so missing the rare positive and negative headlines counts as much as missing neutral ones.

### 2.4 and 2.5 Bias detection and the code that checks it

| What | Where |
|---|---|
| Slice the gold set by ticker, source, publisher, headline length and mixed signal, with [Fairlearn](https://fairlearn.org)'s `MetricFrame` (accuracy, macro F1, rows per slice) | `features()`, `analyze()` in [`scripts/slices.py`](../scripts/slices.py) |
| Flag a slice feature when its best and worst slice (20+ rows each) are more than 0.15 accuracy apart | `MIN_SLICE_ROWS`, `MAX_SLICE_GAP` in [`scripts/config.py`](../scripts/config.py) |
| Write a report and a chart per feature, with mitigation suggestions for a flagged one (more labels, re-sampling, re-weighting) | `report()`, `MITIGATION` |
| Run it on every challenger, log it to MLflow, put a warning in the email | `run()` in [`scripts/pipeline.py`](../scripts/pipeline.py) |

Results and what we did about them: [section 6](#6-model-bias-detection-using-slicing-techniques).

### 2.6 Pushing the model to a registry

| What | Where |
|---|---|
| Every trained model is a new version in the MLflow model registry (`finbert-sentiment`), with the pinned `torch` and `transformers` versions | `log_model()` in [`scripts/registry.py`](../scripts/registry.py) |
| The model in use has the `champion` alias | `promote()`, `champion_version()` |
| Copy a version to Google Cloud Storage: `gs://finmlops-models/models/finbert-sentiment/v<N>/` | `push_to_gcs()` |
| Done automatically for a promoted challenger (before the alias moves) and for the first champion | `run()` in [`scripts/pipeline.py`](../scripts/pipeline.py), `baseline()` in [`scripts/train.py`](../scripts/train.py) |
| By hand | `uv run python -m scripts.registry push [VERSION]` |

The current champion, the fine-tuned FinBERT (v2), is in the bucket next to pretrained FinBERT (v1): each a complete MLflow model folder (`MLmodel`, the weights with LoRA merged in, the tokenizer, a model card and the pinned requirements). `registry.json` beside them names the champion, and the live site loads whichever version it names.

![MLflow registered models](assets/mlflow_registry.png)

*The MLflow model registry: `finbert-sentiment` has 2 versions, and the `champion` alias is on version 2 (fine-tuned FinBERT), promoted over pretrained FinBERT (v1).*

![The champion in the model bucket](assets/gcs_model_bucket.png)

*The models in `gs://finmlops-models/models/finbert-sentiment/` on Google Cloud: `v1/` and `v2/` (each with the weights under `model/` and the tokenizer under `components/`), `registry.json` naming the champion, and the scores cache the deploy reuses.*

![The v2 model files in the bucket](assets/gcs_model_v2.png)

*Inside `v2/model/`: the fine-tuned weights with LoRA merged in (`model.safetensors`, 438 MB) and `config.json`.*

> [!NOTE]
> We used a Cloud Storage bucket rather than Artifact Registry because Artifact Registry stores container images and packages, while a model is a folder of files. The bucket is in the same Google Cloud project as our DVC bucket, and only the CI service account and the team can write to it.

## 3. Hyperparameter tuning

[Optuna](https://optuna.org) with its TPE sampler (seed 0), 10 trials, each one a nested MLflow run (`objective()` and `tune()` in [`scripts/train.py`](../scripts/train.py)). A trial is scored by macro F1 on the **validation** set, never on a test set. A trial whose loss becomes NaN is pruned and the search goes on.

| Hyperparameter | Search space | Best (trial 3) |
|---|---|---|
| Learning rate | 1e-5 to 5e-4, log scale | 4.0e-4 |
| LoRA rank `r` | 4, 8, 16 | 4 |
| LoRA alpha | 8, 16, 32 | 8 |
| LoRA dropout | 0.0 to 0.3 | 0.006 |
| Epochs | 2 to 4 | 3 |

Batch size (16), max length (256 tokens), weight decay, warmup and clipping stay fixed. On the T4 each epoch took about 2 minutes (11.4 batches a second), so the whole search took 1 hour 20 minutes.

| Trial | Learning rate | `r` | alpha | Dropout | Epochs | Validation macro F1 |
|---|---|---|---|---|---|---|
| 0 | 8.6e-5 | 4 | 16 | 0.27 | 4 | 0.715 |
| 1 | 4.5e-5 | 4 | 8 | 0.01 | 4 | 0.683 |
| 2 | 2.1e-4 | 8 | 16 | 0.19 | 2 | 0.711 |
| **3** | **4.0e-4** | **4** | **8** | **0.006** | **3** | **0.741** |
| 4 | 1.1e-4 | 8 | 32 | 0.02 | 4 | 0.725 |
| 5 | 1.4e-4 | 16 | 16 | 0.30 | 2 | 0.700 |
| 6 | 2.3e-5 | 8 | 8 | 0.03 | 3 | 0.421 |
| 7 | 1.7e-5 | 16 | 16 | 0.29 | 3 | 0.425 |
| 8 | 4.6e-4 | 8 | 32 | 0.04 | 2 | 0.732 |
| 9 | 5.1e-5 | 8 | 16 | 0.17 | 4 | 0.705 |

The learning rate decides almost everything: the two trials below 3e-5 stayed near 0.42, every trial from 1e-4 up reached 0.70 to 0.74, and LoRA rank and alpha made little difference. > [!NOTE]
> TPE samples its first 10 trials at random before it starts learning from the results, and we ran exactly 10, so in practice this was a **seeded random search**. The same seed proposed the same 10 settings as our 15 Nov search on the old labels; only the scores changed, which makes the two runs a clean comparison of the labels. Running more trials (or fewer random start-up trials) would let TPE actually steer.

Each data snapshot and label cut-off gets its own Optuna study (in `optuna.db`), so trials on old data never mix with new ones. Which hyperparameters mattered most is in [section 5](#5-model-sensitivity-analysis).

![The tune run in MLflow](assets/mlflow_tune.png)

*The `tune` run: the best parameters and their validation macro F1 (0.741), with the 10 trials as child runs (`trial-0` to `trial-9`).*

## 4. Experiment tracking and results

Every run is tracked in MLflow ([`scripts/registry.py`](../scripts/registry.py) `setup()`; open it with `uv run mlflow ui --backend-store-uri sqlite:///mlflow.db`):

| Run | What it logs |
|---|---|
| `baseline` | the model and revision, data snapshot, row counts, hardware; gold and benchmark metrics; how often Marketaux agrees with the gold labels; the registered version |
| `lora` | all hyperparameters, training and validation row counts, label sources, data snapshot, hardware; loss and validation F1 for every epoch; best epoch; validation and benchmark metrics; the registered version |
| `tune` | one nested `trial-N` run per trial, plus the best parameters and best validation F1 |
| `select-vN` | the decision (tag), both models' metrics, the gain and its 95% interval, the charts below |
| `sensitivity-vN` | the SHAP charts, F1 by input field, hyperparameter importance |

![MLflow runs list](assets/mlflow_runs.png)

*All runs of the 5 Dec session (15 with the 10 trials inside `tune`): `baseline`, `tune`, `lora` (best settings), `select-v2` and `sensitivity-v2`. The two model runs link to the versions they registered (v1 and v2).*

![A LoRA run in MLflow](assets/mlflow_lora_run.png)

*The `lora` run with the best Optuna settings: 31 metrics (training loss, validation and benchmark metrics per label and per ticker, the best epoch, 2), the git commit it ran from, and the model version it registered (v2).*

![The LoRA run's parameters](assets/mlflow_lora_params.png)

*Its parameters: the row counts (21,942 training, 2,439 validation), the label source (all LLM), Marketaux's kappa against the gold set (0.026), the data snapshot and test window, and the hardware (Tesla T4, fp16).*

### Results

| Model | Macro F1 (gold, 5,666) | Accuracy (gold) | Macro F1 (benchmark, 463) | Validation macro F1 (2,439) | Decision |
|---|---|---|---|---|---|
| Pretrained FinBERT (v1) | 0.423 | 0.459 | **0.368** | | first champion |
| LoRA, best Optuna settings (v2) | **0.740** | **0.823** | 0.272 | 0.740 | **promoted** |

| On the gold set | F1 negative | F1 neutral | F1 positive | Precision (macro) | Recall (macro) | Mixed-signal accuracy |
|---|---|---|---|---|---|---|
| v1 | 0.410 | 0.535 | 0.324 | 0.438 | 0.532 | 0.487 |
| v2 | **0.687** | **0.900** | **0.632** | **0.709** | **0.789** | **0.557** |

| Accuracy per ticker (gold) | AAPL | MSFT | NVDA | GOOGL | META | AMZN | TSLA |
|---|---|---|---|---|---|---|---|
| v1 | 0.471 | 0.391 | 0.468 | 0.430 | 0.492 | 0.486 | 0.486 |
| v2 | **0.833** | **0.879** | **0.814** | **0.868** | **0.819** | **0.793** | **0.751** |

| Challenger vs champion (gold) | Gain | 95% interval |
|---|---|---|
| v2 vs v1 | **+0.317** | +0.300 to +0.333 |

| Agreement with the gold labels | Rows | Agreement | Cohen's kappa |
|---|---|---|---|
| Marketaux's score (±0.15) | 463 | 28.7% | 0.026 (0.034 at ±0.10, 0.029 at ±0.25) |
| A person (`label_2` on the shared rows) | not done yet | | |

v2 is better than pretrained FinBERT on every metric and every ticker of the gold set, by 0.26 (TSLA) to 0.49 (MSFT) in accuracy. The benchmark goes the other way (0.272 vs 0.368) because its labels are Marketaux's, which agree with the gold labels at chance level: v2 learned the gold labels' idea of sentiment, not Marketaux's. That is why the gold set, not the benchmark, decides promotion. On the 15 Nov data, trained on Marketaux's labels, the same settings scored 0.349 on that gold set and lost to pretrained FinBERT (0.395); the labels, not the model or the settings, were what held it back.

### How the final model is chosen

A challenger replaces the champion only if all three hold (`decide()` in [`scripts/pipeline.py`](../scripts/pipeline.py)):

1. **Validation:** macro F1 of at least 0.60 on the gold set, or the run fails (and CI goes red).
2. **A real gain:** the macro F1 gain stays above zero across the whole 95% interval. With a few hundred rows per slice, a gain of a couple of points can be luck.
3. **No ticker worse off:** not worse than the champion for any ticker (0.02 allowed, since some tickers have few rows).

v2 passed all three (0.740 macro F1; a gain of +0.300 even at the low end of the interval; better on all 7 tickers), so **the final model is the fine-tuned FinBERT (v2)**. It was pushed to the model bucket, `registry.json` was published, and the live site now serves it.

![Champion vs challenger, overall](assets/compare_overall.png)

*Champion v1 vs challenger v2 on the gold set: v2 is higher on every metric.*

![Champion vs challenger, per ticker](assets/compare_per_ticker.png)

*Accuracy per ticker on the gold set: v2 is higher for all 7 tickers.*

| Champion (pretrained FinBERT, v1) | Challenger (v2, best Optuna) |
|---|---|
| ![Champion confusion matrix](assets/confusion_champion.png) | ![Challenger confusion matrix](assets/confusion_challenger.png) |

*Confusion matrices on the gold set (5,666 rows, 4,080 of them neutral). Pretrained FinBERT calls only 1,658 of the neutral headlines neutral and splits the rest between negative (1,158) and positive (1,264). v2 keeps 3,457 of them neutral, and still finds more of the real positive (550 of 798, vs 413) and negative (655 of 788, vs 530) ones.*

The same run also checked v2 for bias across slices of the gold set: see [section 6](#6-model-bias-detection-using-slicing-techniques).

## 5. Model sensitivity analysis

[`scripts/analysis.py`](../scripts/analysis.py) (`uv run python -m scripts.analysis`), run on the champion (v2):

| Analysis | How | Result |
|---|---|---|
| Feature importance (words) | SHAP on 30 gold headlines (`PartitionExplainer`) | charts below |
| Input fields | macro F1 on the headline alone vs headline + summary | 0.691 vs **0.740** |
| Hyperparameters | Optuna's parameter importance (fANOVA) over the 10 trials | learning rate 0.53, dropout 0.44, epochs 0.02, `r` and alpha 0.01 |

| Pushes toward positive | Pushes toward negative |
|---|---|
| ![SHAP, positive](assets/shap_positive.png) | ![SHAP, negative](assets/shap_negative.png) |

*Mean SHAP value per word over 30 gold headlines. Toward positive: "rallies", "bounced", "improve", "competitive"; toward negative: "Cut", "Worried", "tough", "alleged", "trouble", "Sliding". Company names like "Google" and "Tesla" also show up, which with only 30 headlines most likely reflects those few rows rather than a rule the model learned; a larger SHAP sample would tell.*

![Hyperparameter importance](assets/param_importance.png)

*Learning rate and dropout explain almost all of the difference between trials; LoRA rank and alpha barely matter.*

![The sensitivity run in MLflow](assets/mlflow_sensitivity.png)

*The `sensitivity-v2` MLflow run: macro F1 on headline + summary (0.740) vs the headline alone (0.691).*

What we take from it:
- **The summary helps now.** v2 scores 0.740 with headline + summary and 0.691 on the headline alone. Pretrained FinBERT was the other way round on the old data (0.460 headline only vs 0.395), because it was trained on single sentences; fine-tuning on headline + summary taught the model to use the extra context.
- **The learning rate is what to get right.** Trials below 3e-5 barely learned in 2–4 epochs; LoRA rank and alpha hardly matter, so a future search should spend its trials on learning rate and dropout.

## 6. Model bias detection (using slicing techniques)

**6.1 Slicing and 6.2 metrics across slices.** Every challenger is scored on each slice of the gold set ([`scripts/slices.py`](../scripts/slices.py), Fairlearn `MetricFrame`), and the gaps are logged to MLflow (`slice_gap_*` metrics, the report and charts as artifacts of the `select-vN` run). For v2 on the 5,666 gold rows:

| Slice | Best | Worst | Accuracy gap |
|---|---|---|---|
| Ticker | MSFT 0.879 | TSLA 0.750 | 0.13 |
| Source | Marketaux 0.877 | Finnhub 0.818 | 0.06 |
| Publisher | thestockmarketwatch.com 0.976 (83 rows) | Benzinga 0.812 | **0.16, flagged** |
| Length | medium 0.839 | long 0.785 | 0.05 |
| Mixed signal | clear 0.836 | mixed 0.557 (271 rows) | **0.28, flagged** |

![Accuracy by ticker](assets/slices_ticker.png)

*Accuracy per ticker for v2 on the gold set. TSLA trails the others but is above 0.75; v1 was below 0.50 on every ticker.*

| Accuracy by publisher | Accuracy by mixed signal |
|---|---|
| ![Accuracy by publisher](assets/slices_publisher.png) | ![Accuracy by mixed signal](assets/slices_mixed_signal.png) |

*The two flagged features. The publisher gap comes from a small, easy publisher at the top; mixed-signal headlines are the real weak spot.*

What the flags mean:
- **Mixed-signal headlines** ("beats on revenue, but guidance disappoints") are the one real disparity: 0.557 against 0.836. Even so, v2 is better on them than pretrained FinBERT (0.487). They're hard by nature, since the label depends on which half matters more, and the LLM labels on them are the least certain too.
- **Publisher:** the gap is set by thestockmarketwatch.com at the top (83 templated headlines, 0.976). Yahoo, 81% of the rows, sits at 0.816, close to the overall 0.823; the weakest publisher, Benzinga, is at 0.812. No publisher is singled out for bad results.
- **Ticker:** a 0.13 gap, under the 0.15 threshold. Our guess for TSLA: its news often mixes the company with its CEO's other ventures and politics, which makes "good or bad for the stock" harder to read from the text.

**6.3 Bias mitigation.** What is built in, for every model:

| Mitigation | Against | Where |
|---|---|---|
| **Re-weighting:** the loss weighs each label by its inverse frequency | a model that ignores the rare positive and negative headlines (77% of training labels are neutral) | `class_weights()` in [`scripts/train.py`](../scripts/train.py) |
| **A fairness constraint at selection:** a challenger may not be worse than the champion on any ticker (0.02 allowed) | a model that wins on average by getting worse on one company | `is_better()` in [`scripts/evaluate.py`](../scripts/evaluate.py) |
| **The ticker in the input** (`NVDA (NVIDIA): ...`) | one text getting two different labels for two companies, which would pull the model toward whichever ticker is more common | `model_input()` in [`scripts/data.py`](../scripts/data.py) |
| **Labeling every row of both sources** (training and gold) | slices left out of training or testing: before, training had only Marketaux and the gold set was a sample | [`scripts/llm_labels.py`](../scripts/llm_labels.py), [section 2.1](#21-loading-data-from-the-data-pipeline) |

**6.4 Documenting it, and the trade-offs.** For the two flagged features we chose not to apply more mitigation in this round:
- **Mixed signal:** re-weighting or oversampling the 271 mixed headlines would train harder on the labels we trust least (they're the ones where even the LLM has to judge which half wins), and could make the model call clear headlines mixed. The better fix is more and better labels: hand-label mixed headlines and add them to training, which is the first item in [What comes next](#what-comes-next).
- **Publisher:** the gap isn't a weak group but one easy publisher, so there is nothing to correct; we keep it flagged so a real gap would show.

The trade-off we did make is the per-ticker rule: it can keep a challenger with a higher average out if it's worse on one stock. We accept that, since a user following that stock would get worse labels.

## 7. CI/CD pipeline automation

| Rubric point | How | Where |
|---|---|---|
| 7.1 Training on new code | GitHub Actions runs the tests, then the whole pipeline, when started by hand (optionally with `--tune`). Starting it on every push to `main` that changes model code, the data snapshot, the gold set or the dependencies is written in the workflow but commented out: each run costs CI time (training on CPU is slow), so retraining is a person's decision. It pulls the data with DVC using a Google Cloud service account (`GCP_SA_KEY` secret) | [`.github/workflows/train.yml`](../.github/workflows/train.yml) |
| 7.2 Automated validation | the pipeline scores the challenger on the gold set; below 0.60 macro F1 it exits with code 1 and the workflow fails | `decide()`, `main()` in [`scripts/pipeline.py`](../scripts/pipeline.py) |
| 7.3 Automated bias detection | every pipeline run writes the slice report for the challenger, logs the gaps and charts to MLflow, and puts a warning in the email when a slice falls behind; a challenger worse than the champion on any ticker is not promoted | `run()` in [`scripts/pipeline.py`](../scripts/pipeline.py), `is_better()` |
| 7.4 Registry push | a promoted model is copied to `gs://finmlops-models` (`MODEL_BUCKET` repo variable) before it becomes the champion | `run()` in [`scripts/pipeline.py`](../scripts/pipeline.py) |
| 7.5 Notifications | every pipeline result and crash is emailed from the pipeline itself; the workflow also emails when training or the tests fail | `notify()` in [`scripts/pipeline.py`](../scripts/pipeline.py), the email steps in both workflows |
| 7.6 Rollback | if the challenger isn't better, the `champion` alias doesn't move; if the GCS upload fails, the alias doesn't move either | `decide()`, `run()`; `test_a_failed_upload_keeps_the_old_champion` |
| Tests on every push and PR | 100 offline tests | [`.github/workflows/pytest.yml`](../.github/workflows/pytest.yml) |
| Run record | the charts, reports, `mlflow.db` and `mlruns/` are uploaded as a build artifact of every run | `train.yml` |

**First CI run** ([run 43764391235](https://github.com/aayamrajshakya/finmlops-model-dev/actions/runs/43764391235), 15 Nov, on the old Marketaux labels): the tests passed, the data was pulled from the DVC bucket with the service account, and training ran on CPU in 21 minutes. The challenger scored 0.354 against the champion's 0.395 (gain −0.041, 95% interval −0.075 to −0.011), so the run failed validation, the workflow went red, and the failure email went out. That was the expected result while our training labels didn't match the gold labels; the 5 Dec run on the LLM labels was promoted (see [Results](#results)).

![The training job on GitHub Actions](assets/ci_train_run.png)

*The `train` job of that run: the pipeline's decision at the end of the log, exit code 1, then the run record uploaded and the failure email sent.*

> [!NOTE]
> Without a shared MLflow server (`MLFLOW_TRACKING_URI` secret), each CI run starts its own registry, scores pretrained FinBERT as its first champion and keeps the record only as a build artifact. Locally, the record is in `mlflow.db` on each laptop. The bucket is the one place every model that gets used ends up.

## 8. Code implementation

| Rubric point | Where |
|---|---|
| 8.1 Docker | [`Dockerfile`](../Dockerfile): Python 3.12 and the locked packages from `uv.lock`, CPU PyTorch; data, `.env` and the MLflow record are mounted at run time. `docker build -t finmlops-model .` takes about 2 minutes (a 5 GB image). Running `python -m scripts.train baseline` in the container (CPU, 12 minutes) gave the same gold-set scores as on the Mac's GPU (on the 15 Nov data: macro F1 0.395, accuracy 0.433). |
| 8.2 Loading data from the data pipeline | [`scripts/data.py`](../scripts/data.py), [`data/news.parquet.dvc`](../data/news.parquet.dvc) ([2.1](#21-loading-data-from-the-data-pipeline)) |
| 8.3 Training and selecting the best model | [`scripts/train.py`](../scripts/train.py), [`scripts/pipeline.py`](../scripts/pipeline.py) ([2.2](#22-training-and-selecting-the-best-model), [4](#how-the-final-model-is-chosen)) |
| 8.4 Model validation | [`scripts/evaluate.py`](../scripts/evaluate.py), [`scripts/benchmark.py`](../scripts/benchmark.py) ([2.3](#23-model-validation)) |
| 8.5 Bias checking | [`scripts/slices.py`](../scripts/slices.py): the report and one chart per slice feature ([6](#6-model-bias-detection-using-slicing-techniques)) |
| 8.6 Model selection after bias checking | `decide()` in [`scripts/pipeline.py`](../scripts/pipeline.py) with `is_better()` in [`scripts/evaluate.py`](../scripts/evaluate.py): promotion needs the per-ticker check as well as the macro F1 gain ([4](#how-the-final-model-is-chosen)) |
| 8.7 Pushing to a registry | [`scripts/registry.py`](../scripts/registry.py) ([2.6](#26-pushing-the-model-to-a-registry)) |

### Tests

100 tests with pytest, all offline: no model downloads, no API calls, no real emails (a tiny stand-in model, fake MLflow and GCS clients). [`pytest.yml`](../.github/workflows/pytest.yml) runs them on every push and PR to `main`.

| File | Tests | What they check |
|---|---|---|
| [`tests/test_data.py`](../tests/test_data.py) | 18 | loading and checking `news.parquet`, labels from scores, the date split, no gold rows or repeated stories in training, the gold set file, sampling rows to label, the ticker in the input |
| [`tests/test_train.py`](../tests/test_train.py) | 12 | class weights, the training loop learns and keeps the best epoch, NaN loss stops it, diverged Optuna trials are skipped, training on the LLM labels when they exist, the first champion goes to GCS before it's promoted |
| [`tests/test_pipeline.py`](../tests/test_pipeline.py) | 14 | the promotion rule (fail, keep, promote), emails, a failed upload keeps the old champion, a crash emails the traceback, exit code 1 on failed validation |
| [`tests/test_registry.py`](../tests/test_registry.py) | 12 | "no champion" vs a server error, pinned requirements, uploading every file to GCS, the push command, publishing `registry.json`, every version scored on the gold set |
| [`tests/test_llm_labels.py`](../tests/test_llm_labels.py) | 9 | the LLM labeler: only text goes in, no web search, bad answers skipped, resuming, retries |
| [`tests/test_benchmark.py`](../tests/test_benchmark.py) | 7 | freezing the benchmark once, labels follow the cut-off, agreement numbers |
| [`tests/test_evaluate.py`](../tests/test_evaluate.py) | 5 | metrics, the per-ticker rule, our macro F1 matches scikit-learn, the bootstrap interval |
| [`tests/test_hardware.py`](../tests/test_hardware.py) | 4 | device order, forcing a device, mixed precision only on NVIDIA |
| [`tests/test_label_gold.py`](../tests/test_label_gold.py) | 4 | the gold-set labeler never overwrites existing labels |
| [`tests/test_analysis.py`](../tests/test_analysis.py) | 2 | the charts get written |
| [`tests/test_slices.py`](../tests/test_slices.py) | 2 | the slice report |
| [`tests/test_deploy.py`](../tests/test_deploy.py) | 6 | pulling the champion named in `registry.json`, the scores cache, the smoke test |
| [`tests/test_monitor.py`](../tests/test_monitor.py) | 4 | drift (PSI) and decay checks on new news, kept apart from the held-out window |
| [`tests/test_server.py`](../tests/test_server.py) | 1 | scoring the news runs the model only on new articles |

## What comes next

The 15 Nov list is done: the training rows are labeled by the same LLM as the gold set, and fine-tuning now clearly beats pretrained FinBERT. Next:

1. **Check the gold labels against a person.** Everything is LLM-labeled, so 0.740 says how well FinBERT copies Gemini. Hand-label the `shared` gold rows into `label_2` and run `uv run python -m scripts.benchmark` to see how often Gemini agrees with us.
2. **Mixed-signal headlines** (0.557): label more of them, or give them more weight in the loss.
3. **A real Bayesian search:** more than 10 trials, so TPE gets past its random start-up phase, spent on learning rate and dropout.
4. **Retrain on new news** when the monitor reports drift or decay, after moving the test window forward.
