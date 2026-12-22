"""User-facing errors are short Arabic sentences, never raw exception text."""
from utils.helpers import REASONS, error_family, log_error, summarize_error

NEON = (
    'connection to server at "ep-noisy-bird-b5mvl7o1-pooler.c-7.us-east-2.aws.neon.tech" '
    "(18.189.49.143), port 5432 failed: ERROR:  Your account or project has exceeded "
    "the quota. Upgrade your plan to increase limits."
)


class OperationalError(Exception):
    pass


def test_database_failure_is_a_sentence():
    out = summarize_error(OperationalError(NEON))
    assert out == REASONS["db"]


def test_no_infrastructure_leaks_into_the_message():
    out = summarize_error(OperationalError(NEON))
    for secret in ("neon.tech", "5432", "quota", "psycopg", "18.189.49.143", "ERROR:"):
        assert secret not in out


def test_unknown_errors_do_not_echo_the_text():
    out = summarize_error(RuntimeError("weird internal thing at /app/store.py line 42"))
    assert "store.py" not in out and out == REASONS["unknown"]


def test_families():
    assert error_family(TimeoutError("timed out")) == "timeout"
    assert error_family(FileNotFoundError("no such file")) == "missing"
    assert error_family(OSError(28, "No space left on device")) == "disk"
    assert error_family(RuntimeError("429 Too Many Requests")) == "rate"


def test_log_error_redacts_credentials():
    class L:
        def __init__(self):
            self.lines = []

        def error(self, *args):
            self.lines.append(args)

    log = L()
    log_error(log, Exception("postgresql://user:secretpw@host:5432/db"), "db")
    joined = " ".join(str(part) for args in log.lines for part in args)
    assert "secretpw" not in joined
