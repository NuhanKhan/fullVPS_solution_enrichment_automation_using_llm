"""Tests never reach the real database and can never pay.

config.py reads .env, but a variable that is already set wins. So these are set before any test
module imports the code. Tests that need a database use TEST_DATABASE_URL.
"""

import os

os.environ["DATABASE_URL"] = "postgresql://nobody:nothing@127.0.0.1:1/nothing"
os.environ["OPENROUTER_API_KEY"] = "test-openrouter"
os.environ["MISTRAL_API_KEY"] = "test-mistral"
os.environ["SMARTLEAD_API_KEY"] = ""
os.environ["HUBSPOT_SERVICE_KEY"] = ""
# A GPU server sets OCR_BACKEND=local in its .env; the tests must see the default.
os.environ["OCR_BACKEND"] = "mistral"
