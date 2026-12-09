"""Story threads: persistent multi-day stories with a background and a daily update.

* ``store``  — the ``stories`` / ``story_items`` tables and the lifecycle.
* ``match``  — keyword shortlist plus a local-model confirm; new-story creation.
* ``writer`` — one capped Claude call per story with items today.
"""
