import json
import os
import subprocess
import sys
from pathlib import Path


def run(*args, cwd, stdin_text=None):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(cwd) / "src")
    return subprocess.run(
        [sys.executable, "-m", "trawl", *args],
        cwd=cwd,
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    target = root / "src" / "trawl"
    target.mkdir(parents=True)
    for item in Path("src/trawl").glob("*.py"):
        (target / item.name).write_text(item.read_text(encoding="utf-8"), encoding="utf-8")
    return root


def test_xargs_runs_the_command_once_per_item(tmp_path):
    root = project(tmp_path)
    items = tmp_path / "items.txt"
    items.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    report = tmp_path / "nested" / "report.json"

    result = run(
        "xargs",
        "--input",
        str(items),
        "--concurrency",
        "2",
        "--report",
        str(report),
        "--json",
        "--",
        sys.executable,
        "-c",
        "import sys; print(sys.argv[1])",
        "{}",
        cwd=root,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["total"] == 3 and payload["ok"]
    assert payload["skipped"] == 0
    assert [outcome["value"]["stdout"].strip() for outcome in payload["outcomes"]] == [
        "alpha",
        "beta",
        "gamma",
    ]


def test_xargs_exits_non_zero_when_an_item_fails(tmp_path):
    root = project(tmp_path)
    items = tmp_path / "items.txt"
    items.write_text("ok\nbad\n", encoding="utf-8")

    result = run(
        "xargs",
        "--input",
        str(items),
        "--json",
        "--",
        sys.executable,
        "-c",
        "import sys; sys.exit(0 if sys.argv[1] == 'ok' else 1)",
        "{}",
        cwd=root,
    )
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["failed"] == 1
    assert payload["outcomes"][1]["error"]["type"] == "CommandFailed"


def test_xargs_reads_stdin_and_substitutes_in_every_argument(tmp_path):
    root = project(tmp_path)
    result = run(
        "xargs",
        "--input",
        "-",
        "--json",
        "--",
        sys.executable,
        "-c",
        "import sys; print(f'{sys.argv[1]}-{sys.argv[2]}', end='')",
        "{}",
        "{}",
        cwd=root,
        stdin_text="a\r\nb\r\n",
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert [outcome["value"]["stdout"] for outcome in payload["outcomes"]] == ["a-a", "b-b"]


def test_events_file_records_every_transition(tmp_path):
    root = project(tmp_path)
    items = tmp_path / "items.txt"
    items.write_text("a\n", encoding="utf-8")
    events = tmp_path / "logs" / "events.jsonl"
    result = run(
        "xargs",
        "--input",
        str(items),
        "--events",
        str(events),
        "--quiet",
        "--",
        sys.executable,
        "-c",
        "pass",
        "{}",
        cwd=root,
    )
    assert result.returncode == 0, result.stderr
    lines = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert [line["event"] for line in lines] == ["start", "finish"]


def test_xargs_retries_non_zero_command_and_records_retry_event(tmp_path):
    root = project(tmp_path)
    marker = tmp_path / "count.txt"
    items = tmp_path / "items.txt"
    items.write_text(f"{marker}\n", encoding="utf-8")
    events = tmp_path / "events.jsonl"
    script = (
        "from pathlib import Path; import sys; "
        "p = Path(sys.argv[1]); "
        "n = int(p.read_text()) if p.exists() else 0; "
        "p.write_text(str(n + 1)); "
        "sys.exit(0 if n >= 1 else 2)"
    )

    result = run(
        "xargs",
        "--input",
        str(items),
        "--retries",
        "2",
        "--events",
        str(events),
        "--json",
        "--",
        sys.executable,
        "-c",
        script,
        "{}",
        cwd=root,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["outcomes"][0]["attempts"] == 2
    lines = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert [line["event"] for line in lines] == ["start", "retry", "start", "finish"]


def test_fan_calls_a_python_function_and_serialises_non_json_values(tmp_path):
    root = project(tmp_path)
    (root / "work.py").write_text(
        "from pathlib import Path\ndef wrap(value):\n    return {'n': value * 2, 'p': Path('x')}\n",
        encoding="utf-8",
    )
    payload = tmp_path / "items.json"
    payload.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    result = run(
        "fan",
        "--function",
        "work.wrap",
        "--input",
        str(payload),
        "--json",
        "--concurrency",
        "2",
        cwd=root,
    )
    assert result.returncode == 0, result.stderr
    outcomes = json.loads(result.stdout)["outcomes"]
    assert [outcome["value"] for outcome in outcomes] == [
        {"n": 2, "p": "x"},
        {"n": 4, "p": "x"},
        {"n": 6, "p": "x"},
    ]


def test_fan_reports_bad_inputs_cleanly(tmp_path):
    root = project(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text('{"not": "a list"}', encoding="utf-8")
    (root / "work.py").write_text("def ident(x):\n    return x\n", encoding="utf-8")

    result = run("fan", "--function", "work.ident", "--input", str(bad), cwd=root)
    assert result.returncode == 2
    assert "must be a list" in result.stderr

    missing = run("fan", "--function", "no_module", "--input", str(bad), cwd=root)
    assert missing.returncode == 2
    assert "module.attribute" in missing.stderr


def test_cli_version_flag(tmp_path):
    root = project(tmp_path)
    result = run("--version", cwd=root)
    assert result.returncode == 0
    assert result.stdout.startswith("trawl ")


def test_fan_reports_search_root_for_unresolved_functions(tmp_path):
    root = project(tmp_path)
    for name in ("missing_trawl_module.work", "json.missing_attribute"):
        result = run("fan", "--function", name, "--input", "-", cwd=root, stdin_text="[]")
        assert result.returncode == 2
        assert name in result.stderr
        assert str(root.resolve()) in result.stderr
        assert "Traceback" not in result.stderr
        assert len(result.stderr.splitlines()) == 1
def test_fail_fast_summary_does_not_count_skips_as_successes(tmp_path):
    result = run(
        "xargs", "--input", "-", "--concurrency", "1", "--fail-fast", "--quiet",
        "--", sys.executable, "-c", "import sys; sys.exit(1)", "{}",
        cwd=project(tmp_path), stdin_text="a\nb\nc\n",
    )
    assert result.returncode == 1
    assert "0/3 ok" in result.stderr
    assert "Skipped:" not in result.stderr
