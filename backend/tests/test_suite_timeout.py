"""A hung test fails the backend lane instead of stalling it."""

import subprocess
import sys
from pathlib import Path

BACKEND_INI = Path(__file__).resolve().parents[1] / "pyproject.toml"


# Validates: SEL-692
def test_the_suite_sets_a_per_test_timeout_that_ends_the_run(pytestconfig):
    assert float(pytestconfig.getini("faulthandler_timeout")) > 0
    assert pytestconfig.getini("faulthandler_exit_on_timeout") is True


# Validates: SEL-692
def test_a_hung_test_ends_the_run_red_with_every_thread_dumped(tmp_path):
    (tmp_path / "test_hang.py").write_text(
        "import threading\n"
        "def test_hang():\n"
        "    threading.Event().wait()\n"
    )
    # The suite's own ini (exit on timeout), with the limit shortened.
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(BACKEND_INI), "--rootdir", str(tmp_path),
         "-p", "no:randomly", "-p", "no:cacheprovider", "-o", "faulthandler_timeout=1",
         str(tmp_path / "test_hang.py")],
        capture_output=True, text=True, timeout=60,
    )
    assert run.returncode != 0
    assert "Timeout (0:00:01)!" in run.stderr
    assert "test_hang" in run.stderr
