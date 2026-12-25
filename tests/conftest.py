"""Tests must never reach the database named in a developer's .env, which may be the live one."""

import os

# An environment variable wins over .env. test_postgres.py sets its own from TEST_DATABASE_URL.
os.environ["DATABASE_URL"] = ""
os.environ["DATABASE_URL_UNPOOLED"] = ""
