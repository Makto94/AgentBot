"""Il token del bot non deve finire nei log."""

import logging

import requests

import telegram_notifier


def test_network_error_does_not_log_the_token(monkeypatch, caplog):
    def _post(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(telegram_notifier.requests, "post", _post)
    with caplog.at_level(logging.ERROR, logger="BotAlarm"):
        assert telegram_notifier._post("ciao", "finto-1234", "42") is False
    assert "Telegram errore di rete" in caplog.text
    assert "finto-1234" not in caplog.text
