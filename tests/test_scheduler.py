"""The scheduler's update: what it runs, and what it does when dbt fails or hangs."""

import json
import subprocess

from eugene_bus_reliability import scheduler


def make_project(root):
    (root / "models").mkdir()
    (root / "macros").mkdir()
    (root / "tests").mkdir()
    (root / "dbt_project.yml").write_text("name: x\n")
    (root / "models" / "a.sql").write_text("select 1")


def test_code_version_changes_only_with_the_analysis_code(tmp_path, monkeypatch):
    make_project(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    v1 = scheduler.analysis_code_version()
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "run_results.json").write_text("{}")  # build output: not code
    assert scheduler.analysis_code_version() == v1
    (tmp_path / "models" / "a.sql").write_text("select 2")
    assert scheduler.analysis_code_version() != v1


def test_models_built_ok_ignores_failing_tests(tmp_path, monkeypatch):
    make_project(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    assert not scheduler.models_built_ok()  # no results yet
    (tmp_path / "target").mkdir()
    results = tmp_path / "target" / "run_results.json"
    results.write_text(
        json.dumps(
            {
                "results": [
                    {"unique_id": "model.p.a", "status": "success"},
                    {"unique_id": "test.p.t", "status": "fail"},
                ]
            }
        )
    )
    assert scheduler.models_built_ok()
    results.write_text(json.dumps({"results": [{"unique_id": "model.p.a", "status": "error"}]}))
    assert not scheduler.models_built_ok()


def _built(tmp_path):
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "run_results.json").write_text(
        json.dumps({"results": [{"unique_id": "model.p.a", "status": "success"}]})
    )


def test_a_changed_model_never_makes_the_update_recompute_past_days(tmp_path, monkeypatch):
    """Any change under dbt/ used to turn the next build into `--full-refresh` (all history as
    one job). The update is a plain `dbt build` whatever the files say."""
    make_project(tmp_path)
    _built(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    calls = []

    def fake_dbt(args, timeout):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="Done.", stderr="")

    monkeypatch.setattr(scheduler, "_dbt", fake_dbt)
    monkeypatch.setattr(scheduler, "final_before", lambda settings: None)
    assert scheduler.run_dbt_build(None)
    (tmp_path / "models" / "a.sql").write_text("select 2")
    (tmp_path / "dbt_project.yml").write_text("name: y\n")
    assert scheduler.run_dbt_build(None)
    assert calls == [["build"], ["build"]]


def test_an_update_that_hangs_is_recorded_and_the_scheduler_carries_on(tmp_path, monkeypatch):
    make_project(tmp_path)
    _built(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    failures = []

    def hanging_dbt(args, timeout):
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(scheduler, "_dbt", hanging_dbt)
    monkeypatch.setattr(scheduler, "final_before", lambda settings: None)
    monkeypatch.setattr(
        scheduler,
        "record_failure",
        lambda settings, full, version, message: failures.append(message),
    )
    assert (
        scheduler.run_dbt_build(None) is False
    )  # no exception: the loop goes on to the next build
    assert len(failures) == 1 and "cut off" in failures[0]


def test_dbt_connections_ask_postgres_to_cancel_queries_whose_dbt_has_died(tmp_path, monkeypatch):
    make_project(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    monkeypatch.setenv("PGOPTIONS", "-c statement_timeout=0")
    seen = {}

    def fake_run(cmd, env, **kwargs):
        seen["cmd"], seen["env"] = cmd, env
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(scheduler.subprocess, "run", fake_run)
    scheduler._dbt(["build"], timeout=5)
    assert seen["cmd"][:2] == ["dbt", "build"] and "--full-refresh" not in seen["cmd"]
    assert seen["env"]["PGOPTIONS"] == (
        "-c statement_timeout=0 -c client_connection_check_interval=10s"
        " -c max_parallel_workers_per_gather=0"
    )


def test_the_update_tells_dbt_which_days_are_final(tmp_path, monkeypatch):
    make_project(tmp_path)
    _built(tmp_path)
    monkeypatch.setattr(scheduler, "DBT_DIR", tmp_path)
    calls = []

    def fake_dbt(args, timeout):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="Done.", stderr="")

    monkeypatch.setattr(scheduler, "_dbt", fake_dbt)
    monkeypatch.setattr(scheduler, "final_before", lambda settings: "2026-12-18")
    assert scheduler.run_dbt_build(None)
    assert calls == [["build", "--vars", '{"final_before": "2026-12-18"}']]


def test_a_freshness_check_that_hangs_does_not_stop_the_rest_of_the_cycle(monkeypatch, caplog):
    """The check runs after every update, before the report pages and the removal of old
    detail; cut off on a busy database, it used to end the cycle with an exception."""

    def hangs(args, timeout):
        raise subprocess.TimeoutExpired(cmd="dbt", timeout=timeout)

    monkeypatch.setattr(scheduler, "_dbt", hangs)
    with caplog.at_level("ERROR"):
        scheduler.run_source_freshness(settings=None)
    assert "CUT OFF after 5 minutes" in caplog.text
