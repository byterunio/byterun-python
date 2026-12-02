import pytest

from byterun import _credentials as store
from byterun._auth import resolve
from byterun.errors import InvalidConfigError, InvalidCredentialsError, MissingCredentialsError

from conftest import KEY, NEW_KEY
from test_credentials import credential


def test_nothing_anywhere_says_how_to_log_in():
    with pytest.raises(MissingCredentialsError, match="byterun login"):
        resolve()


def test_saved_login_is_the_last_resort():
    store.save(credential())
    got = resolve()
    assert (got.api_key, got.api_url, got.source) == (KEY, "https://api.byterun.io", "file")


def test_environment_beats_the_saved_login(monkeypatch):
    store.save(credential())
    monkeypatch.setenv("BYTERUN_API_KEY", NEW_KEY)
    got = resolve()
    assert (got.api_key, got.source) == (NEW_KEY, "environment")


def test_argument_beats_the_environment(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", NEW_KEY)
    got = resolve(api_key=KEY)
    assert (got.api_key, got.source) == (KEY, "argument")


def test_an_empty_environment_variable_counts_as_unset(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", "  ")
    with pytest.raises(MissingCredentialsError):
        resolve()


def test_an_empty_argument_is_an_error_not_a_fallthrough(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", NEW_KEY)
    with pytest.raises(InvalidCredentialsError):
        resolve(api_key="")


def test_a_value_that_is_not_a_key_is_refused_without_echoing_it(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", "sk-secret-of-another-service")
    with pytest.raises(InvalidCredentialsError) as raised:
        resolve()
    assert "sk-secret" not in str(raised.value)
    assert "BYTERUN_API_KEY" in str(raised.value)


def test_an_env_key_goes_to_the_url_argument_then_env_then_production(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    assert resolve().api_url == "https://api.byterun.io"
    monkeypatch.setenv("BYTERUN_API_URL", "https://api.example.test/")
    assert resolve().api_url == "https://api.example.test"
    assert resolve(api_url="http://localhost:8080").api_url == "http://localhost:8080"


def test_an_insecure_url_is_refused(monkeypatch):
    monkeypatch.setenv("BYTERUN_API_KEY", KEY)
    with pytest.raises(InvalidConfigError):
        resolve(api_url="http://api.example.test")


def test_a_saved_key_is_never_sent_to_another_host(monkeypatch):
    store.save(credential())
    monkeypatch.setenv("BYTERUN_API_URL", "https://api.example.test")
    with pytest.raises(InvalidConfigError, match="saved login is for https://api.byterun.io"):
        resolve()
    assert resolve(api_url="https://api.byterun.io/").source == "file"


def test_repr_does_not_show_the_whole_key():
    assert KEY not in repr(resolve(api_key=KEY))
