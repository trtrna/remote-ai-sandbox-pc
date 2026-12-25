"""利用者の権限と確認ボタンの確認（実行前チェックの1と2）

- 登録されていない利用者には応答しない（:class:`Ignore`）
- 権限のない操作は拒否する（:class:`Refuse`）。``viewer`` は状態の確認だけを行える
- Windowsでの起動と電源オフには、確認ボタンが必要（:class:`NeedsConfirm`）
- 確認ボタンは、指示した利用者が期限内に押した場合だけ有効で、1回しか使えない
- 別の利用者が押した場合は無効とするが、指示した利用者は引き続き押すことができる
- 同じ利用者かどうかは、内部IDで判断する

確認待ちの情報はメモリーにだけ保存する。``dispatch`` が再起動したら、もう一度指示する必要がある。
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from sbx.pi.people import PeopleTable, Person, Service

Operation = Literal["status", "task", "start", "cancel", "windows", "shutdown"]


@dataclass(frozen=True)
class Rule:
    roles: frozenset[str]
    confirm: bool


#: 操作ごとに必要な権限と、確認ボタンの有無
OPERATIONS: Final[dict[str, Rule]] = {
    "status": Rule(roles=frozenset({"admin", "viewer"}), confirm=False),
    "task": Rule(roles=frozenset({"admin"}), confirm=False),
    "start": Rule(roles=frozenset({"admin"}), confirm=False),
    "cancel": Rule(roles=frozenset({"admin"}), confirm=False),
    "windows": Rule(roles=frozenset({"admin"}), confirm=True),
    "shutdown": Rule(roles=frozenset({"admin"}), confirm=True),
}


@dataclass(frozen=True)
class Ignore:
    """応答しない（登録されていない利用者）。"""


@dataclass(frozen=True)
class Refuse:
    """登録されているが、この操作の権限がないため拒否する。"""

    person: Person


@dataclass(frozen=True)
class Allow:
    person: Person


@dataclass(frozen=True)
class NeedsConfirm:
    """確認ボタンを表示する。``token`` は、押されたボタンを識別するために使う。"""

    person: Person
    token: str
    expires: datetime


@dataclass(frozen=True)
class Confirmed:
    """指示した利用者が、期限内に確認ボタンを押した。利用者と時刻をデータベースに記録する。"""

    person: Person
    operation: str
    at: datetime


@dataclass(frozen=True)
class Invalid:
    #: ``unknown``（不明または使用済み）、``expired``、``other_person``
    reason: Literal["unknown", "expired", "other_person"]


@dataclass(frozen=True)
class _Pending:
    person_id: str
    operation: str
    expires: datetime


def _new_token() -> str:
    return secrets.token_urlsafe(24)


class Access:
    def __init__(
        self,
        people: PeopleTable,
        *,
        confirm_timeout: timedelta,
        new_token: Callable[[], str] = _new_token,
    ) -> None:
        self.people = people
        self.confirm_timeout = confirm_timeout
        self._new_token = new_token
        self._pending: dict[str, _Pending] = {}

    def authorize(
        self, service: Service, user_id: str, operation: str, *, now: datetime
    ) -> Ignore | Refuse | Allow | NeedsConfirm:
        """利用者の権限を確認する。確認ボタンが必要な操作は :class:`NeedsConfirm` を返す。"""
        rule = OPERATIONS.get(operation)
        if rule is None:
            raise ValueError(f"unknown operation: {operation}")
        self._forget_expired(now)
        person = self.people.find(service, user_id)
        if person is None:
            return Ignore()
        if person.role not in rule.roles:
            return Refuse(person=person)
        if not rule.confirm:
            return Allow(person=person)
        token = self._new_token()
        expires = now + self.confirm_timeout
        self._pending[token] = _Pending(person_id=person.id, operation=operation, expires=expires)
        return NeedsConfirm(person=person, token=token, expires=expires)

    def confirm(
        self, service: Service, user_id: str, token: str, *, now: datetime
    ) -> Ignore | Invalid | Confirmed:
        """押された確認ボタンを確認する。有効であれば :class:`Confirmed` を返す（1回だけ）。"""
        person = self.people.find(service, user_id)
        if person is None:
            return Ignore()
        pending = self._pending.get(token)
        if pending is None:
            return Invalid(reason="unknown")
        if now >= pending.expires:
            del self._pending[token]
            return Invalid(reason="expired")
        if pending.person_id != person.id:
            return Invalid(reason="other_person")
        del self._pending[token]
        return Confirmed(person=person, operation=pending.operation, at=now)

    def _forget_expired(self, now: datetime) -> None:
        """期限切れの確認を削除する（期限切れであることを伝えるため、しばらくは残す）。"""
        stale = now - self.confirm_timeout
        for token in [t for t, p in self._pending.items() if p.expires <= stale]:
            del self._pending[token]
