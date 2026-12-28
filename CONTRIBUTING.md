# Development

```bash
pip install -e '.[backtest,test]'
pytest
```

To release, raise the version in `pyproject.toml` and `manifest.json`, then run the Release workflow on `main`. It tests, then publishes a GitHub release with the integration's zip, which the Marketplace installs.

The tests run against a fake Home Assistant WebSocket server (`tests/fake_home_assistant.py`) and temporary SQLite databases with the recorder's tables (`tests/recorder_tables.py`). GitHub Actions runs them on Python 3.14 for every pull request.
