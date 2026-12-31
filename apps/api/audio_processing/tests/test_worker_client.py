"""Run the worker's own tests (apps/worker) in CI, which only tests this app."""

import unittest
from pathlib import Path

WORKER = Path(__file__).resolve().parents[3] / "worker"


def load_tests(loader, tests, pattern):
    # The API's Docker image has no apps/worker; a repo checkout does.
    if not WORKER.is_dir():
        return tests
    suite = unittest.TestSuite()
    suite.addTests(
        unittest.TestLoader().discover(
            str(WORKER / "tests"), top_level_dir=str(WORKER / "tests")
        )
    )
    return suite
