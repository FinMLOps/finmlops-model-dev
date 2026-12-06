from unittest.mock import MagicMock

import pytest

from scripts import pipeline

OLD = {"f1_macro": 0.70, "accuracy_AAPL": 0.80}
SURE_GAIN = (0.05, 0.01, 0.09)  # macro F1 gain and its confidence interval, all above zero
CHANCE_GAIN = (0.05, -0.02, 0.11)  # same gain, but the interval includes zero


@pytest.mark.parametrize("new, gain, status, why", [
    ({"f1_macro": 0.50, "accuracy_AAPL": 0.90}, SURE_GAIN, "failed validation", "below"),
    ({"f1_macro": 0.75, "accuracy_AAPL": 0.90}, CHANCE_GAIN, "kept champion", "chance"),
    ({"f1_macro": 0.75, "accuracy_AAPL": 0.60}, SURE_GAIN, "kept champion", "ticker"),
    ({"f1_macro": 0.75, "accuracy_AAPL": 0.80}, SURE_GAIN, "promoted", "new champion"),
])
def test_decide(new, gain, status, why):
    result, message = pipeline.decide(new, OLD, 2, 1, gain)
    assert result == status and why in message
    assert "interval" in message


def test_notify_skips_without_settings(monkeypatch):
    monkeypatch.delenv("GMAIL_USERNAME", raising=False)
    assert pipeline.notify("subject", "body") is False


def test_notify_sends_and_never_raises(monkeypatch):
    for key, value in [("GMAIL_USERNAME", "a@gmail.com"), ("GMAIL_APP_PASSWORD", "x"), ("ALERT_RECIPIENTS", "b@x.com")]:
        monkeypatch.setenv(key, value)
    smtp = MagicMock()
    monkeypatch.setattr(pipeline.smtplib, "SMTP_SSL", smtp)
    assert pipeline.notify("promoted", "body") is True
    msg = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
    assert msg["Subject"] == "[Market Pulse model] promoted"
    smtp.side_effect = OSError("network down")
    assert pipeline.notify("promoted", "body") is False


@pytest.fixture
def fake_run(monkeypatch, tmp_path):
    """everything heavy in pipeline.run replaced by fakes; returns the promote mock"""
    promote = MagicMock()
    monkeypatch.setattr(pipeline.analysis, "PLOTS_DIR", tmp_path / "plots")
    monkeypatch.setattr(pipeline.slices, "SLICE_DIR", tmp_path / "slices")
    monkeypatch.setattr(pipeline.slices, "report", lambda df, title: ({"ticker": 0.05}, []))
    monkeypatch.setattr(pipeline, "f1_gain", lambda new_df, old_df: SURE_GAIN)
    monkeypatch.setattr(pipeline.registry, "setup", lambda: None)
    monkeypatch.setattr(pipeline.registry, "promote", promote)
    monkeypatch.setattr(pipeline, "train", lambda params: {"version": "2"})
    monkeypatch.setattr(pipeline, "load_eval", lambda: None)
    monkeypatch.setattr(pipeline, "mlflow", MagicMock())
    for name in ["plot_confusion", "plot_compare"]:
        monkeypatch.setattr(pipeline.analysis, name, lambda *a: None)
    return promote


def scores(by_version):
    return lambda version, df: (by_version[version], None)


def test_run_promotes_a_better_challenger(monkeypatch, fake_run):
    monkeypatch.setattr(pipeline.registry, "champion_version", lambda: "1")
    monkeypatch.setattr(pipeline, "evaluate_version", scores({"1": OLD, "2": {"f1_macro": 0.8, "accuracy_AAPL": 0.9}}))
    status, message = pipeline.run()
    assert status == "promoted"
    fake_run.assert_called_once_with("2")
    assert "not pushed" in message


def test_run_keeps_champion_and_bootstraps_baseline(monkeypatch, fake_run):
    versions = iter([None, "1"])  # no champion until the baseline is registered
    monkeypatch.setattr(pipeline.registry, "champion_version", lambda: next(versions))
    baseline = MagicMock()
    monkeypatch.setattr(pipeline, "baseline", baseline)
    monkeypatch.setattr(pipeline, "evaluate_version", scores({"1": OLD, "2": {"f1_macro": 0.65, "accuracy_AAPL": 0.9}}))
    status, _ = pipeline.run()
    assert status == "kept champion"
    baseline.assert_called_once()
    fake_run.assert_not_called()


def test_a_failed_upload_keeps_the_old_champion(monkeypatch, fake_run):
    monkeypatch.setenv("MODEL_BUCKET", "my-bucket")
    monkeypatch.setattr(pipeline.registry, "champion_version", lambda: "1")
    monkeypatch.setattr(pipeline, "evaluate_version", scores({"1": OLD, "2": {"f1_macro": 0.8, "accuracy_AAPL": 0.9}}))
    monkeypatch.setattr(pipeline.registry, "push_to_gcs", MagicMock(side_effect=OSError("bucket unreachable")))
    with pytest.raises(OSError):
        pipeline.run()
    fake_run.assert_not_called()  # the alias never moved


def test_a_promotion_publishes_the_registry_for_the_deployment(monkeypatch, fake_run):
    monkeypatch.setenv("MODEL_BUCKET", "my-bucket")
    monkeypatch.setattr(pipeline.registry, "champion_version", lambda: "1")
    monkeypatch.setattr(pipeline, "evaluate_version", scores({"1": OLD, "2": {"f1_macro": 0.8, "accuracy_AAPL": 0.9}}))
    monkeypatch.setattr(pipeline.registry, "push_to_gcs", lambda version: "gs://my-bucket/v2")
    publish = MagicMock(return_value="gs://my-bucket/registry.json")
    monkeypatch.setattr(pipeline.registry, "publish", publish)
    status, message = pipeline.run()
    assert status == "promoted" and "registry published" in message
    fake_run.assert_called_once_with("2")
    publish.assert_called_once()


def test_main_tells_the_workflow_the_status(monkeypatch, tmp_path):
    out = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(pipeline, "run", lambda do_tune=False: ("promoted", "v2 is the new champion"))
    monkeypatch.setattr(pipeline, "notify", lambda *a: True)
    monkeypatch.setattr(pipeline.sys, "argv", ["pipeline"])
    pipeline.main()
    assert out.read_text() == "status=promoted\n"


def test_main_emails_the_traceback_when_it_crashes(monkeypatch):
    sent = MagicMock()
    monkeypatch.setattr(pipeline, "notify", sent)
    monkeypatch.setattr(pipeline, "run", MagicMock(side_effect=ValueError("bad data")))
    monkeypatch.setattr(pipeline.sys, "argv", ["pipeline"])
    with pytest.raises(ValueError):
        pipeline.main()
    subject, body = sent.call_args.args
    assert subject == "pipeline crashed" and "Traceback" in body and "bad data" in body


def test_main_exits_with_1_when_validation_fails(monkeypatch):
    monkeypatch.setattr(pipeline, "notify", MagicMock())
    monkeypatch.setattr(pipeline, "run", lambda do_tune: ("failed validation", "macro F1 below 0.6"))
    monkeypatch.setattr(pipeline.sys, "argv", ["pipeline"])
    with pytest.raises(SystemExit) as exit_info:
        pipeline.main()
    assert exit_info.value.code == 1


def test_run_warns_when_a_slice_falls_behind(monkeypatch, fake_run):
    monkeypatch.setattr(pipeline.registry, "champion_version", lambda: "1")
    monkeypatch.setattr(pipeline, "evaluate_version", scores({"1": OLD, "2": {"f1_macro": 0.8, "accuracy_AAPL": 0.9}}))
    monkeypatch.setattr(pipeline.slices, "report", lambda df, title: ({"publisher": 0.3}, ["publisher"]))
    status, message = pipeline.run()
    assert status == "promoted"  # a warning, not a block
    assert "warning" in message and "publisher" in message
