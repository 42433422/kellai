"""Cloud bootstrap tests: no external accounts or network calls."""

from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from app import cloud_entrypoint


def test_mounted_key_reused_across_restarts(tmp_path):
    secret = tmp_path / "key"
    key = Fernet.generate_key()
    secret.write_bytes(key + b"\n")
    ciphertext = Fernet(key).encrypt(b"original-account")
    for _ in range(2):
        env = {"KELLAI_WORKSPACE_ID": "7"}
        cloud_entrypoint.prepare_environment(env, secret)
        assert Fernet(env["KELLAI_VAULT_KEY"].encode()).decrypt(ciphertext) == b"original-account"
    assert secret.read_bytes() == key + b"\n"


@pytest.mark.parametrize("workspace", ["", "0", "-1", "1.5", "01", "9223372036854775808"])
def test_workspace_must_be_explicit_and_valid(tmp_path, workspace):
    env = {"KELLAI_WORKSPACE_ID": workspace}
    with pytest.raises(RuntimeError, match="workspace ID"):
        cloud_entrypoint.prepare_environment(env, tmp_path / "missing")
    assert "KELLAI_VAULT_KEY" not in env


@pytest.mark.parametrize("value", [None, b"", b"sensitive-invalid-value", b"A" * 257])
def test_invalid_key_fails_without_exposing_contents(tmp_path, value):
    secret = tmp_path / "key"
    if value is not None:
        secret.write_bytes(value)
    env = {"KELLAI_WORKSPACE_ID": "7"}
    with pytest.raises(RuntimeError, match="vault key is missing or invalid") as error:
        cloud_entrypoint.prepare_environment(env, secret)
    assert "sensitive-invalid-value" not in str(error.value)
    assert "KELLAI_VAULT_KEY" not in env


def test_ambiguous_key_source_refused(tmp_path):
    secret = tmp_path / "key"
    secret.write_bytes(Fernet.generate_key())
    env = {"KELLAI_WORKSPACE_ID": "7", "KELLAI_VAULT_KEY": "legacy"}
    with pytest.raises(RuntimeError, match="only the mounted vault key"):
        cloud_entrypoint.prepare_environment(env, secret)
    assert env["KELLAI_VAULT_KEY"] == "legacy"


def test_launch_keeps_loopback_and_disables_proxy_header_trust():
    with patch.object(cloud_entrypoint, "prepare_environment") as prepare, patch("uvicorn.run") as run:
        cloud_entrypoint.main()
    prepare.assert_called_once()
    run.assert_called_once_with("app.main:app", host="127.0.0.1", port=8793, workers=1, proxy_headers=False)
