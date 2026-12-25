"""利用者の登録（``/etc/sbx/people.toml``）

DiscordなどのユーザーIDを内部IDに対応付け、内部IDごとに権限を設定する。
このモジュールは読み込みだけを行う。変更するには、Raspberry Piにログインして編集する。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from sbx.pi.state import is_internal_id

Role = Literal["admin", "viewer"]
Service = Literal["discord", "telegram"]
ROLES: Final = frozenset({"admin", "viewer"})
SERVICES: Final[tuple[Service, ...]] = ("discord", "telegram")
_KEYS: Final = frozenset({"id", "role", "discord_id", "telegram_id"})


class PeopleError(ValueError):
    """利用者の登録の形式が正しくない。"""


@dataclass(frozen=True)
class Person:
    #: 内部ID（データベースに記録する）
    id: str
    role: Role
    discord_id: str | None = None
    telegram_id: str | None = None

    def service_id(self, service: Service) -> str | None:
        return self.discord_id if service == "discord" else self.telegram_id


class PeopleTable:
    def __init__(self, people: list[Person]) -> None:
        self._by_id = {p.id: p for p in people}
        self._by_service: dict[tuple[Service, str], Person] = {}
        for person in people:
            for service in SERVICES:
                service_id = person.service_id(service)
                if service_id is not None:
                    self._by_service[(service, service_id)] = person

    def find(self, service: Service, user_id: str) -> Person | None:
        """サービスのユーザーIDから利用者を探す。登録されていなければ ``None`` を返す。"""
        return self._by_service.get((service, str(user_id)))

    def get(self, internal_id: str) -> Person:
        return self._by_id[internal_id]


def _service_id(entry: dict[str, Any], key: str) -> str | None:
    if key not in entry:
        return None
    value = entry[key]
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise PeopleError(f"person.{key} must be an ID written as a string of digits")
    return value


def parse_people(data: dict[str, Any]) -> PeopleTable:
    entries = data.get("person", [])
    if not isinstance(entries, list):
        raise PeopleError("[[person]] must be a list")
    people: list[Person] = []
    seen_ids: set[str] = set()
    seen_service_ids: set[tuple[str, str]] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise PeopleError("each [[person]] must be a table")
        unknown = set(entry) - _KEYS
        if unknown:
            raise PeopleError(f"unknown keys: {', '.join(sorted(unknown))}")
        internal_id = entry.get("id")
        if not is_internal_id(internal_id):
            raise PeopleError("person.id must be an internal id such as 'owner'")
        assert isinstance(internal_id, str)  # noqa: S101
        if internal_id in seen_ids:
            raise PeopleError(f"person.id is repeated: {internal_id}")
        seen_ids.add(internal_id)
        role = entry.get("role")
        if role not in ROLES:
            raise PeopleError("person.role must be admin or viewer")
        person = Person(
            id=internal_id,
            role=role,
            discord_id=_service_id(entry, "discord_id"),
            telegram_id=_service_id(entry, "telegram_id"),
        )
        service_ids = [(s, person.service_id(s)) for s in SERVICES if person.service_id(s)]
        if not service_ids:
            raise PeopleError(f"{internal_id} has no service id")
        for key in service_ids:
            if key in seen_service_ids:
                raise PeopleError(f"{key[0]} id is used by two people")
            seen_service_ids.add(key)  # type: ignore[arg-type]
        people.append(person)
    return PeopleTable(people)


def load_people(path: Path) -> PeopleTable:
    with path.open("rb") as handle:
        return parse_people(tomllib.load(handle))
