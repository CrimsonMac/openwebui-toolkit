"""Tests for the helper scripts bundled with skills. Run: python tests/test_skill_scripts.py"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"


def call(script, *args, cwd=None, stdin=None):
    runner = ["bash"] if script.endswith(".sh") else [sys.executable, "-B"]
    return subprocess.run(
        [*runner, str(SKILLS / script), *map(str, args)], cwd=cwd, input=stdin, capture_output=True, text=True, timeout=60
    )


def test_csv_numbers():
    sys.path.insert(0, str(SKILLS / "csv-data-profiling" / "scripts"))
    from profile_csv import to_number

    cases = {
        "1,234": 1234, "12,000": 12000, "1,234.56": 1234.56, "1.234,56": 1234.56, "1,234,567": 1234567,
        "12,50": 12.5, "0,125": 0.125, "-3,5": -3.5, "1.5": 1.5, "abc": None,
    }
    for text, want in cases.items():
        assert to_number(text) == want, (text, to_number(text))


def test_log_summary_finds_real_errors():
    log = "\n".join([
        "0 errors found", "kernel: Out of memory: Killed process 12", "connect: Connection refused",
        "java.lang.NullPointerException: x", "ValueError: bad", "Segmentation fault", "done in 12ms", "done in 13ms",
    ])
    out = call("log-triage/scripts/log_summary.py", "-", "--level", "all", stdin=log).stdout
    assert "errors 5," in out and "first error is at line 2" in out, out
    assert "lines 7–8" in out, out  # the same line with another duration is one pattern


def test_json_diff_sees_empty_values():
    with tempfile.TemporaryDirectory() as d:
        a, b = Path(d, "a.json"), Path(d, "b.json")
        a.write_text(json.dumps({"a": []}))
        b.write_text(json.dumps({"a": {}}))
        assert "a" in call("json-wrangling/scripts/json_tool.py", "paths", a).stdout
        assert "0 difference" not in call("json-wrangling/scripts/json_tool.py", "diff", a, b).stdout


def test_py_check_follows_parent_folders():
    with tempfile.TemporaryDirectory() as d:
        Path(d, "src").mkdir()
        Path(d, "work").mkdir()
        Path(d, "src", "m.py").write_text("x = 1\n")
        r = call("python-quality/scripts/py_check.py", "../src", cwd=Path(d, "work"))
        assert "in 1 file(s)" in r.stdout and r.returncode == 0, r.stdout
        assert call("python-quality/scripts/py_check.py", "missing.py", cwd=d).returncode == 1


def test_bash_template_exit_codes():
    script = "shell-scripting/scripts/bash_template.sh"
    assert call(script, "-h").returncode == 0
    assert call(script).returncode == 2


def test_git_overview_survives_many_files():
    with tempfile.TemporaryDirectory() as d:
        subprocess.run(["git", "init", "-q", d], check=True)
        for i in range(6000):
            Path(d, f"file-{i}").touch()
        r = call("git-rescue/scripts/git_overview.sh", d)
        assert r.returncode == 0 and "reflog" in r.stdout, (r.returncode, r.stdout[-300:])


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {e}")
    sys.exit(1 if failed else 0)
