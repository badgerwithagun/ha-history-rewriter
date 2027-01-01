# Development

```bash
pip install -e '.[backtest,test]'
pytest
```

To release, publish a GitHub release from `main` with a new tag, such as `v0.2.0`. The Release workflow takes the version from the tag, tests, and attaches the integration's zip, which the Marketplace installs. Until the zip is attached, the Marketplace can't install that release. Only the zip holds the version: `pyproject.toml` and `manifest.json` stay at `0.0.0`.

The package in `src/ha_history_rewriter` holds what the command line and the integration share: replaying, planning, backing up, logging, and the rules for changing the recorder's states and 5-minute statistics. Each front end has its own writer (see `writer.py`):

- The command line's `spook_writer.py` writes through Spook, the WebSocket API and its own SQLite connection (`recorder_database.py`). Whatever those need, such as waiting for a queued clear, belongs there.
- The integration's `session_writer.py`, in `custom_components/history_rewriter`, writes through the recorder's own session, in one transaction.

`replay_process.py` and `plan_json.py` are the integration's, but stay in the package: the replay process imports them without Home Assistant running.

The tests run against a fake Home Assistant WebSocket server (`tests/fake_home_assistant.py`) and temporary SQLite databases with the recorder's tables (`tests/recorder_tables.py`). GitHub Actions runs them on Python 3.14 for every pull request.

`tests/test_page.py` also opens the sidebar page (`page.js`, which has no build step) in the Chrome installed on your machine. To use another Chromium, put its path in the `CHROMIUM` environment variable. The page is built from Home Assistant's own elements, which can change in any release, so run these tests when you update the pinned `homeassistant` and `home-assistant-frontend`.

`tests/test_integration*.py` run a real Home Assistant with its own recorder. The integration writes to the recorder's tables directly, so it refuses a database schema version that isn't in `TESTED_SCHEMA_VERSIONS` in `custom_components/history_rewriter/recorder_runs.py`. When a Home Assistant release raises the version, update the pinned `homeassistant`, run those tests, then add the version.

`tests/test_external_database.py` takes SQLite for an external database, unless `RECORDER_DB_URL` gives a real one. GitHub Actions also runs it on PostgreSQL and MariaDB. The database must be empty at the start:

```bash
RECORDER_DB_URL=postgresql+psycopg2://user:password@127.0.0.1/empty_database pytest tests/test_external_database.py
```

Dependabot opens a pull request each week for a new `homeassistant` release, and one for GitHub's actions. It leaves out the packages that Home Assistant itself pins, such as `home-assistant-frontend`. If one of those has changed, the pull request fails until you update its pin too: a test compares them with Home Assistant's own. Dependabot offers only releases that run on the Python in `.python-version`, so raise that when Home Assistant needs a newer one.

Every Monday and Thursday, GitHub Actions also runs all the tests on the newest Home Assistant, betas included, to find what the next release breaks. To run it on a branch, start the "Test on Home Assistant's beta" workflow by hand. It isn't needed to merge a pull request.

## Help wanted: full support for external databases

On MariaDB, MySQL and PostgreSQL, only hourly statistics are changed (see [External databases](README.md#external-databases)). Recorded states and 5-minute statistics need someone who runs the recorder on one of these, to build it and to try it on their own system. The integration is the easier half:

- **Where the limit is:** `SessionWriter` in `session_writer.py` sets `tables` to `None` unless the recorder is on SQLite. Everything that leaves recent history alone checks for that. `SessionTables`, which changes the rows, already goes through SQLAlchemy and the recorder's own session.
- **Where a run to now ends:** `runs.py` checks `uses_external_database`, and `run_folder.py` and `remap.py` check `tables`. All three stop such a run at the last whole hour.
- **Backups made on SQLite:** the IDs in them belong to other rows after a move to another database. Their states and 5-minute statistics must stay out of it, as now.
- **Command line:** `recorder_database.py` opens the SQLite file itself, so it needs a version that connects to a database server.
- **Tests:** `tests/test_external_database.py` checks today's limit, so its expectations change. `tests/test_integration_writes.py` covers states and 5-minute statistics, but reads SQLite directly.

When it works, remove the warning in `recorder_runs.py` and its text in `translations/en.json`, and update the README.
