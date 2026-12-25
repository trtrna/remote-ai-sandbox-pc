"""systemdの ``LoadCredential=`` で渡された認証情報を読み込む。

サービスからは ``$CREDENTIALS_DIRECTORY/<名前>`` として参照できる。
認証情報の内容はログに出力しない。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Final

#: 認証情報の長さの上限（バイト）
MAX_BYTES: Final = 4096


class CredentialError(RuntimeError):
    """認証情報を読み込めない（内容は出力しない）。"""


def read_credential_bytes(name: str, environ: Mapping[str, str] | None = None) -> bytes:
    """``$CREDENTIALS_DIRECTORY/<name>`` をそのまま読み込む（JSONなど）。空の場合はエラーとする。"""
    if "/" in name or name in ("", ".", ".."):
        raise ValueError("credential name must be a plain file name")
    directory = (os.environ if environ is None else environ).get("CREDENTIALS_DIRECTORY")
    if not directory:
        raise CredentialError("CREDENTIALS_DIRECTORY is not set (use LoadCredential=)")
    path = Path(directory) / name
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise CredentialError(f"cannot read credential {name}") from exc
    try:
        data = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_BYTES:
        raise CredentialError(f"credential {name} is too long")
    if not data.strip():
        raise CredentialError(f"credential {name} is empty")
    return data


def read_credential(name: str, environ: Mapping[str, str] | None = None) -> str:
    """``$CREDENTIALS_DIRECTORY/<name>`` を読み込み、末尾の改行を取り除く。空ならエラーとする。"""
    data = read_credential_bytes(name, environ)
    try:
        value = data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise CredentialError(f"credential {name} is not UTF-8") from exc
    if not value or any(ch.isspace() for ch in value):
        raise CredentialError(f"credential {name} is empty or has spaces")
    return value
