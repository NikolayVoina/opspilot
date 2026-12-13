import os

import pytest

os.environ["LANGFUSE_TRACING_ENABLED"] = "false"
os.environ["ATTACK_CLASSIFIER_MODEL"] = ""  # no downloads in quick tests; the eval gate runs it
# Tests of the routes need no key; tests/test_auth.py turns it back on.
os.environ["OPSPILOT_AUTH"] = "off"

from app.settings import get_settings


@pytest.fixture(autouse=True)
def fresh_settings():
    """Settings are read once and kept; a test that changes a variable must be seen."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
