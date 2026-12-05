import json
from unittest.mock import MagicMock

import pytest
from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import INTERNAL_ERROR, INVALID_PARAMETER_VALUE, RESOURCE_DOES_NOT_EXIST

from scripts import registry


@pytest.mark.parametrize("code", [RESOURCE_DOES_NOT_EXIST, INVALID_PARAMETER_VALUE])
def test_champion_version_is_none_when_there_is_no_champion(monkeypatch, code):
    client = MagicMock()
    client.get_model_version_by_alias.side_effect = MlflowException("not found", code)
    monkeypatch.setattr(registry, "MlflowClient", lambda: client)
    assert registry.champion_version() is None


def test_champion_version_raises_other_errors(monkeypatch):
    """a server problem must not look like "no champion", or the baseline would get promoted again"""
    client = MagicMock()
    client.get_model_version_by_alias.side_effect = MlflowException("server down", INTERNAL_ERROR)
    monkeypatch.setattr(registry, "MlflowClient", lambda: client)
    with pytest.raises(MlflowException, match="server down"):
        registry.champion_version()


def test_setup_treats_an_empty_setting_as_unset(monkeypatch):
    fake = MagicMock()
    fake.get_experiment_by_name.return_value = None
    monkeypatch.setattr(registry, "mlflow", fake)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "")  # what `MLFLOW_TRACKING_URI=` in .env gives
    registry.setup()
    fake.set_tracking_uri.assert_called_once_with(registry.MLFLOW_URI)
    location = fake.create_experiment.call_args.kwargs["artifact_location"]
    assert location.endswith("/mlruns") and location.startswith("file://")


def test_load_without_champion_explains_what_to_do(monkeypatch):
    monkeypatch.setattr(registry, "champion_version", lambda: None)
    with pytest.raises(RuntimeError, match="baseline"):
        registry.load()


def test_requirements_are_pinned_and_minimal():
    reqs = registry.requirements()
    assert [r.split("==")[0] for r in reqs] == ["torch", "transformers"]  # no torchvision, no peft
    assert all("==" in r and "+" not in r for r in reqs)  # exact versions, no +cpu / +cu132 build tag


def test_log_model_passes_the_requirements(monkeypatch):
    log_mock = MagicMock()
    log_mock.return_value.registered_model_version = "1"
    monkeypatch.setattr(registry.mlflow.transformers, "log_model", log_mock)
    assert registry.log_model("fake_model", "fake_tokenizer") == "1"
    assert log_mock.call_args.kwargs["pip_requirements"] == registry.requirements()


def test_push_to_gcs_uploads_every_file(tmp_path, monkeypatch):
    (tmp_path / "sub").mkdir()
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "sub" / "weights.bin").write_text("w")
    monkeypatch.setattr(registry.mlflow.artifacts, "download_artifacts", lambda uri: str(tmp_path))
    bucket = MagicMock()
    monkeypatch.setattr(registry.storage, "Client", lambda: MagicMock(bucket=lambda name: bucket))
    where = registry.push_to_gcs("3", bucket="gs://my-bucket/")
    assert where == "gs://my-bucket/models/finbert-sentiment/v3"
    uploaded = sorted(call.args[0] for call in bucket.blob.call_args_list)
    assert uploaded == ["models/finbert-sentiment/v3/config.json", "models/finbert-sentiment/v3/sub/weights.bin"]
    with pytest.raises(ValueError, match="MODEL_BUCKET"):
        registry.push_to_gcs("3")


def test_cli_pushes_the_champion_by_default(monkeypatch, capsys):
    monkeypatch.setattr(registry, "setup", lambda: None)
    monkeypatch.setattr(registry, "champion_version", lambda: "2")
    pushed = []
    monkeypatch.setattr(registry, "push_to_gcs", lambda v: pushed.append(v) or f"gs://b/models/finbert-sentiment/v{v}")
    registry.main(["push"])
    registry.main(["push", "5"])
    assert pushed == ["2", "5"]
    assert "v2 -> gs://b/models/finbert-sentiment/v2" in capsys.readouterr().out
    for bad in ([], ["pull"], ["push", "x"]):
        with pytest.raises(SystemExit):
            registry.main(bad)


def test_publish_writes_the_champion_and_every_version(monkeypatch):
    blob = MagicMock()
    monkeypatch.setattr(registry, "champion_version", lambda: "2")
    monkeypatch.setattr(registry, "versions", lambda: [{"version": 2, "champion": True}])
    monkeypatch.setattr(registry.storage, "Client", lambda: MagicMock(bucket=lambda name: MagicMock(blob=lambda path: blob)))
    assert registry.publish("gs://b/") == "gs://b/models/finbert-sentiment/registry.json"
    body = json.loads(blob.upload_from_string.call_args.args[0])
    assert body == {"champion": "2", "versions": [{"version": 2, "champion": True}]}


def test_publish_needs_a_champion(monkeypatch):
    monkeypatch.setattr(registry, "champion_version", lambda: None)
    with pytest.raises(RuntimeError, match="no champion"):
        registry.publish("b")


def test_versions_use_the_gold_scores_of_the_selection_run(monkeypatch):
    """a LoRA run's own test_* scores come from another set than the baseline's; the selection run scores both alike"""
    def run(name, metrics):
        return MagicMock(info=MagicMock(run_name=name), data=MagicMock(metrics=metrics))
    select = run("select-v2", {"challenger_f1_macro": 0.74, "champion_f1_macro": 0.42, "f1_gain": 0.32})
    client = MagicMock()
    client.search_model_versions.return_value = [MagicMock(version="1", run_id="a"), MagicMock(version="2", run_id="b"),
                                                 MagicMock(version="3", run_id="c")]
    client.get_run.side_effect = lambda rid: {"a": run("baseline", {"f1_macro": 0.5}), "b": run("lora", {"test_f1_macro": 0.27}),
                                              "c": run("lora", {"test_f1_macro": 0.6})}[rid]
    client.search_runs.side_effect = lambda exp, query, **kw: [select] if query in ("params.challenger = '2'",
                                                                                   "params.champion = '1'") else []
    monkeypatch.setattr(registry, "MlflowClient", lambda: client)
    monkeypatch.setattr(registry, "champion_version", lambda: "2")
    monkeypatch.setattr(registry.mlflow, "get_experiment_by_name", lambda name: MagicMock(experiment_id="0"))
    scores = {r["version"]: r["f1_macro"] for r in registry.versions()}
    assert scores == {3: 0.6, 2: 0.74, 1: 0.42}  # v3 was never compared: its own test score
