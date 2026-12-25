"""認証情報の読み込みのテスト（sbx.common.credentials）"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from sbx.common import credentials as cr


def directory(tmp_path: Path, **files: bytes) -> dict[str, str]:
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return {"CREDENTIALS_DIRECTORY": str(tmp_path)}


def test_credential_is_read_without_the_last_newline(tmp_path: Path) -> None:
    env = directory(tmp_path, token=b"fake-token\n")
    assert cr.read_credential("token", env) == "fake-token"


def test_missing_directory_or_file_is_an_error_without_the_value(tmp_path: Path) -> None:
    with pytest.raises(cr.CredentialError):
        cr.read_credential("token", {})
    with pytest.raises(cr.CredentialError):
        cr.read_credential("token", directory(tmp_path))


@pytest.mark.parametrize("data", [b"", b"\n", b"fake secret", b"\xff\xfe", b"x" * 5000])
def test_wrong_credentials_are_refused(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(cr.CredentialError) as caught:
        cr.read_credential("token", directory(tmp_path, token=data))
    assert "fake secret" not in str(caught.value)


def test_link_is_not_followed(tmp_path: Path) -> None:
    (tmp_path / "real").write_bytes(b"fake-token")
    os.symlink(tmp_path / "real", tmp_path / "token")
    with pytest.raises(cr.CredentialError):
        cr.read_credential("token", {"CREDENTIALS_DIRECTORY": str(tmp_path)})


@pytest.mark.parametrize("name", ["", "..", "a/b"])
def test_only_plain_names_are_read(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError):
        cr.read_credential(name, directory(tmp_path))
    with pytest.raises(ValueError):
        cr.read_credential_bytes(name, directory(tmp_path))


def test_credential_bytes_keep_spaces_and_newlines(tmp_path: Path) -> None:
    """GoogleのOAuthクライアントは JSON なので、空白や改行を含んだまま読む。"""
    data = b'{"installed": {"client_id": "fake"}}\n'
    assert cr.read_credential_bytes("client", directory(tmp_path, client=data)) == data


@pytest.mark.parametrize("data", [b"", b"x" * 5000])
def test_empty_or_too_long_credential_bytes_are_refused(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(cr.CredentialError):
        cr.read_credential_bytes("client", directory(tmp_path, client=data))


def test_credential_bytes_do_not_follow_links(tmp_path: Path) -> None:
    (tmp_path / "real").write_bytes(b"{}")
    os.symlink(tmp_path / "real", tmp_path / "client")
    with pytest.raises(cr.CredentialError):
        cr.read_credential_bytes("client", {"CREDENTIALS_DIRECTORY": str(tmp_path)})
