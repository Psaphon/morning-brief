"""Shared test setup."""

import os

# Fixture articles are a few words long. Set at import so module-scoped fixtures see it too;
# teaser-gate tests set MIN_BODY_WORDS themselves.
os.environ.setdefault("MIN_BODY_WORDS", "1")
