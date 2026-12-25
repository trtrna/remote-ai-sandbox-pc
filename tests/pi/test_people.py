"""利用者の登録と権限のテスト（sbx.pi.people、sbx.pi.access）"""

from __future__ import annotations

import copy
import tomllib
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from sbx.pi import access as ac
from sbx.pi import people as pp

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
EXAMPLE = Path(__file__).resolve().parents[2] / "config" / "people.example.toml"
OWNER_DISCORD = "111111111111111111"
VIEWER_DISCORD = "333333333333333333"
STRANGER = "999999999999999999"
TIMEOUT = timedelta(minutes=2)


def table_data() -> dict[str, Any]:
    return {
        "person": [
            {"id": "owner", "role": "admin", "discord_id": OWNER_DISCORD},
            {"id": "family", "role": "viewer", "discord_id": VIEWER_DISCORD},
        ]
    }


PEOPLE = pp.parse_people(table_data())


def access() -> ac.Access:
    tokens = count(1)
    return ac.Access(PEOPLE, confirm_timeout=TIMEOUT, new_token=lambda: f"token-{next(tokens)}")


# --- 許可する人の表 ------------------------------------------------------------------


def test_example_table_has_the_owner_as_admin() -> None:
    raw = EXAMPLE.read_text(encoding="utf-8").replace(
        "<利用者のDiscordのユーザーID>", OWNER_DISCORD
    )
    people = pp.parse_people(tomllib.loads(raw))
    owner = people.find("discord", OWNER_DISCORD)
    assert owner == pp.Person(id="owner", role="admin", discord_id=OWNER_DISCORD)


def test_placeholder_in_the_table_is_refused() -> None:
    with pytest.raises(pp.PeopleError):
        pp.parse_people(tomllib.loads(EXAMPLE.read_text(encoding="utf-8")))


def test_service_ids_are_turned_into_internal_ids() -> None:
    person = PEOPLE.find("discord", VIEWER_DISCORD)
    assert person is not None and person.id == "family" and person.role == "viewer"


def test_unknown_id_is_not_found() -> None:
    assert PEOPLE.find("discord", STRANGER) is None
    assert PEOPLE.find("telegram", OWNER_DISCORD) is None


def test_telegram_id_can_be_added_later() -> None:
    data = table_data()
    data["person"][0]["telegram_id"] = "123456789"
    people = pp.parse_people(data)
    assert people.find("telegram", "123456789") == people.find("discord", OWNER_DISCORD)


def test_table_file_is_read(tmp_path: Path) -> None:
    path = tmp_path / "people.toml"
    path.write_text(
        f'[[person]]\nid = "owner"\nrole = "admin"\ndiscord_id = "{OWNER_DISCORD}"\n',
        encoding="utf-8",
    )
    assert pp.load_people(path).find("discord", OWNER_DISCORD) is not None


@pytest.mark.parametrize(
    ("index", "key", "value"),
    [
        (0, "id", "Owner"),  # 内部IDの形でない
        (0, "id", "family"),  # 内部IDが重なる
        (0, "role", "root"),
        (0, "discord_id", 111111111111111111),  # 文字列で書く
        (0, "discord_id", "12x"),
        (1, "discord_id", OWNER_DISCORD),  # DiscordのIDが重なる
        (0, "unknown_key", "x"),
    ],
)
def test_wrong_tables_are_refused(index: int, key: str, value: object) -> None:
    data = copy.deepcopy(table_data())
    data["person"][index][key] = value
    with pytest.raises(pp.PeopleError):
        pp.parse_people(data)


def test_person_without_any_service_id_is_refused() -> None:
    with pytest.raises(pp.PeopleError):
        pp.parse_people({"person": [{"id": "owner", "role": "admin"}]})


# --- 利用者の権限 ---


@pytest.mark.parametrize("operation", ac.OPERATIONS)
def test_unknown_id_gets_no_reply_for_any_operation(operation: str) -> None:
    assert access().authorize("discord", STRANGER, operation, now=NOW) == ac.Ignore()


@pytest.mark.parametrize("operation", ["status", "task", "start", "cancel"])
def test_admin_can_do_operations_without_confirmation(operation: str) -> None:
    decision = access().authorize("discord", OWNER_DISCORD, operation, now=NOW)
    assert decision == ac.Allow(person=PEOPLE.get("owner"))


def test_viewer_can_only_see_the_status() -> None:
    gate = access()
    viewer = PEOPLE.get("family")
    assert gate.authorize("discord", VIEWER_DISCORD, "status", now=NOW) == ac.Allow(person=viewer)
    for operation in ("task", "start", "cancel", "windows", "shutdown"):
        decision = gate.authorize("discord", VIEWER_DISCORD, operation, now=NOW)
        assert decision == ac.Refuse(person=viewer), operation


def test_unknown_operation_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        access().authorize("discord", OWNER_DISCORD, "reboot", now=NOW)


# --- 確認ボタン ---


@pytest.mark.parametrize("operation", ["windows", "shutdown"])
def test_windows_and_shutdown_need_a_confirmation(operation: str) -> None:
    decision = access().authorize("discord", OWNER_DISCORD, operation, now=NOW)
    assert decision == ac.NeedsConfirm(
        person=PEOPLE.get("owner"), token="token-1", expires=NOW + TIMEOUT
    )


def test_same_person_within_two_minutes_is_confirmed() -> None:
    gate = access()
    gate.authorize("discord", OWNER_DISCORD, "windows", now=NOW)
    pressed = NOW + TIMEOUT - timedelta(seconds=1)
    assert gate.confirm("discord", OWNER_DISCORD, "token-1", now=pressed) == ac.Confirmed(
        person=PEOPLE.get("owner"), operation="windows", at=pressed
    )


def test_confirmation_after_two_minutes_is_invalid() -> None:
    gate = access()
    gate.authorize("discord", OWNER_DISCORD, "shutdown", now=NOW)
    assert gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW + TIMEOUT) == ac.Invalid(
        reason="expired"
    )
    # 期限が過ぎた確認は消え、もう一度押しても通らない
    assert gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW) == ac.Invalid(
        reason="unknown"
    )


def test_press_by_another_person_is_invalid_but_the_owner_can_still_confirm() -> None:
    gate = access()
    gate.authorize("discord", OWNER_DISCORD, "shutdown", now=NOW)
    assert gate.confirm("discord", VIEWER_DISCORD, "token-1", now=NOW) == ac.Invalid(
        reason="other_person"
    )
    confirmed = gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW)
    assert isinstance(confirmed, ac.Confirmed)


def test_press_by_an_unknown_id_gets_no_reply() -> None:
    gate = access()
    gate.authorize("discord", OWNER_DISCORD, "shutdown", now=NOW)
    assert gate.confirm("discord", STRANGER, "token-1", now=NOW) == ac.Ignore()
    assert isinstance(gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW), ac.Confirmed)


def test_confirmation_is_used_only_once() -> None:
    gate = access()
    gate.authorize("discord", OWNER_DISCORD, "windows", now=NOW)
    assert isinstance(gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW), ac.Confirmed)
    assert gate.confirm("discord", OWNER_DISCORD, "token-1", now=NOW) == ac.Invalid(
        reason="unknown"
    )


def test_unknown_token_is_invalid() -> None:
    assert access().confirm("discord", OWNER_DISCORD, "token-42", now=NOW) == ac.Invalid(
        reason="unknown"
    )


def test_same_person_on_another_service_counts_as_the_same_person() -> None:
    """「同じ人」は内部IDで比べる（Telegram を足したときも同じ人として扱う）。"""
    data = table_data()
    data["person"][0]["telegram_id"] = "123456789"
    gate = ac.Access(pp.parse_people(data), confirm_timeout=TIMEOUT, new_token=lambda: "t")
    gate.authorize("discord", OWNER_DISCORD, "windows", now=NOW)
    assert isinstance(gate.confirm("telegram", "123456789", "t", now=NOW), ac.Confirmed)


def test_default_tokens_are_random_and_long() -> None:
    gate = ac.Access(PEOPLE, confirm_timeout=TIMEOUT)
    first = gate.authorize("discord", OWNER_DISCORD, "windows", now=NOW)
    second = gate.authorize("discord", OWNER_DISCORD, "windows", now=NOW)
    assert isinstance(first, ac.NeedsConfirm) and isinstance(second, ac.NeedsConfirm)
    assert first.token != second.token and len(first.token) >= 20
