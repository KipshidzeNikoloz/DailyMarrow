# Legacy upstream 1.x tests

These test modules target DailyMarrow's original single-admin, public-edition
architecture (`/api/settings/login`, setup codes, public `/weather.json`,
`/diversions.json`, legacy `news_server._extract`, etc.) and its old test
harness. DailyMarrow+ replaces that layer with multi-user sessions, scoped
sidecars and the shared `/read` security/extractor modules.

They are kept for reference only and are not discovered by
`python3 -m unittest discover -s tests`. Their coverage is superseded by:

- `tests/test_server.py` — auth, sessions, CSRF, scoped APIs, admin/settings, static/CSP.
- `tests/test_security.py` — SSRF, sanitization, robots, rate limits, path containment.
- `tests/test_extractor.py` — article extraction chain and fallbacks.
- `tests/test_news_fetch.py` / `tests/test_backlog_worker.py` — multi-user editions and queue.
