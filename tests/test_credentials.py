import json
import os
import stat
import sys

import pytest

from byterun import _credentials as store
from byterun._config import api_url, credentials_path
from byterun.errors import CredentialStoreError

from conftest import KEY

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes do not apply on Windows")


def credential(**over):
    fields = dict(
        api_key=KEY,
        api_url="https://api.byterun.io",
        key_id="k-1",
        expires_at="2027-02-27T10:00:00Z",
        project_id="p-1",
        project_name="starter",
        organization_id="o-1",
        scopes=["exec", "sql"],
    )
    fields.update(over)
    return store.Credential(**fields)


def test_path_follows_xdg_then_home(monkeypatch, tmp_path):
    assert credentials_path() == tmp_path / "config" / "byterun" / "credentials.json"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert credentials_path() == tmp_path / "home" / ".config" / "byterun" / "credentials.json"


def test_load_missing_is_none():
    assert store.load() is None


@posix_only
def test_save_writes_private_file_in_private_dir_and_round_trips():
    store.save(credential())
    path = credentials_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert json.loads(path.read_text())["version"] == 1
    assert store.load() == credential()


def test_organization_name_round_trips_and_falls_back_to_the_id():
    store.save(credential(organization_name="Acme"))
    assert store.load().organization_label == "Acme"
    store.save(credential())
    assert store.load().organization_label == "o-1"


def test_a_file_written_before_organization_name_existed_still_loads():
    store.save(credential())
    path = credentials_path()
    data = json.loads(path.read_text())
    del data["organization_name"]
    path.write_text(json.dumps(data))
    assert store.load().organization_name == ""


def test_save_replaces_the_old_credential():
    store.save(credential())
    store.save(credential(key_id="k-2"))
    assert store.load().key_id == "k-2"


def test_failed_save_keeps_the_old_file_and_leaves_no_temp(monkeypatch):
    store.save(credential())

    def boom(*_):
        raise OSError("disk full")

    real_replace = os.replace
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(CredentialStoreError) as caught:
        store.save(credential(key_id="k-2"))
    assert caught.value.code == "CREDENTIAL_FILE_ERROR"
    monkeypatch.setattr(os, "replace", real_replace)
    assert store.load().key_id == "k-1"
    assert [p.name for p in credentials_path().parent.iterdir()] == ["credentials.json"]


def test_unwritable_directory_is_a_store_error(tmp_path, monkeypatch):
    blocker = tmp_path / "config"
    blocker.write_text("a file where the directory should be")
    with pytest.raises(CredentialStoreError):
        store.save(credential())


def deny(*args, **kwargs):
    raise PermissionError(13, "Access is denied")


def test_a_file_held_open_elsewhere_says_what_to_do_and_keeps_the_old_one(monkeypatch):
    store.save(credential())
    monkeypatch.setattr(os, "replace", deny)  # Windows: antivirus or a second byterun has the file open
    with pytest.raises(CredentialStoreError, match="close any program that has it open"):
        store.save(credential(key_id="new"))
    assert store.load().key_id == credential().key_id
    assert [p.name for p in credentials_path().parent.iterdir()] == ["credentials.json"]


def test_a_file_that_cannot_be_deleted_says_what_to_do(monkeypatch):
    store.save(credential())
    monkeypatch.setattr(type(credentials_path()), "unlink", deny)
    with pytest.raises(CredentialStoreError, match="read-only"):
        store.delete()


@pytest.mark.parametrize("text", ["not json", "[]", '{"version": 1}', '{"version": 2, "api_key": "x"}'])
def test_corrupt_or_unknown_version_is_refused(text):
    path = credentials_path()
    path.parent.mkdir(parents=True)
    path.write_text(text)
    path.chmod(0o600)
    with pytest.raises(CredentialStoreError):
        store.load()


@posix_only
def test_group_or_world_readable_file_is_refused():
    store.save(credential())
    credentials_path().chmod(0o644)
    with pytest.raises(CredentialStoreError) as caught:
        store.load()
    assert "chmod 600" in str(caught.value)
    assert KEY not in str(caught.value)


def test_delete_is_idempotent():
    store.save(credential())
    assert store.delete() is True
    assert store.delete() is False
    assert store.load() is None


def test_key_prefix_never_exposes_the_secret():
    assert credential().key_prefix == "brk_ABCD1234"


def test_api_url_default_env_and_override(monkeypatch):
    assert api_url() == "https://api.byterun.io"
    monkeypatch.setenv("BYTERUN_API_URL", "https://staging.byterun.io/")
    assert api_url() == "https://staging.byterun.io"
    assert api_url("https://other.example") == "https://other.example"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://localhost:8080", "http://[::1]:8080"])
def test_plain_http_is_allowed_for_loopback(url):
    assert api_url(url) == url


@pytest.mark.parametrize("url", ["http://api.byterun.io", "ftp://x", "api.byterun.io", ""])
def test_other_urls_are_refused(url):
    with pytest.raises(ValueError):
        api_url(url)
