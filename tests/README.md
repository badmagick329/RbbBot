# Tests

Run the fast unit suite without Postgres:

```powershell
poetry run pytest
```

GitHub Actions (`.github/workflows/ci.yml`) runs `poetry check --lock`, `poetry run black --check .` and this fast suite, with FFmpeg installed, on every push and pull request to `master`. Run `poetry run black .` before pushing. The Postgres suite and the ignored `test_release_workflow.py` run only locally.

Run the full suite against the dedicated local Postgres database:

```powershell
docker compose -f docker-compose-test.yml up -d --wait
poetry run pytest --integration
```

Run only the database integration tests:

```powershell
poetry run pytest --integration -m integration
```

The test database is always `rbb_test` on `127.0.0.1:5433`. It uses its own Docker volume and does not read `.env` or application credentials. Integration tests reset its `public` schema before every test.

`test_command_dispatch.py` runs commands the way Discord would trigger them: the real `RbbBot` with every cog loaded, guilds, members and messages built from gateway payloads, and Discord's REST API replaced by a fake that records each request and can answer with errors such as 403. It covers prefix resolution, aliases, permission checks, the global error handler, slash commands and button presses, so a permission or command-flow change is tested here rather than by hand with several accounts. The harness lives in `test_helpers/discord_harness.py`. The tests need the database: `poetry run pytest --integration tests/test_command_dispatch.py`.

Wins client/cache and hybrid-command/embed regressions run without a database or Discord token: `poetry run pytest tests/test_wins.py tests/test_wins_command.py`. Changes to live slash registration or rendering also need Discord smoke checks. The owner confirmed the original rollout checks passed on 2026-10-18; evidence is recorded in [RBB-19](https://badmagick.youtrack.cloud/issue/RBB-19).

`aerich-test.toml` provides the same isolated configuration for Aerich-related test work. Do not use it to deploy migrations; production continues to use the normal deployment configuration.
