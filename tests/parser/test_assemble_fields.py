"""共享字段装配内核的行为测试。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from flowing.errors import MissingFieldError, NameMismatchError
from flowing.parser import FieldSpec, assemble_fields
from flowing.parsable import PENDING


@dataclass
class _Target:
    identity: str = "payment"
    source: str = "payment.fya"
    values: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def apply_extra(self, name, value):
        self.extra[name] = value


def _store(target, value, *, name="value"):
    target.values[name] = value


def test_name_match_and_default_identity():
    target = _Target()
    result = assemble_fields({"name": "payment"}, target, specs={"name": FieldSpec()})
    assert result is target
    assert target.values == {}


def test_name_mismatch_uses_target_location():
    with pytest.raises(NameMismatchError) as caught:
        assemble_fields({"name": "other"}, _Target(), specs={"name": FieldSpec()})
    assert caught.value.declared == "other"
    assert caught.value.inferred == "payment"
    assert caught.value.source == "payment.fya"


@pytest.mark.parametrize("value", [None, PENDING])
def test_name_can_treat_empty_declaration_as_missing(value):
    target = _Target()
    assemble_fields({"name": value}, target,
                    specs={"name": FieldSpec(pending_as_missing=True)})


def test_name_pending_can_remain_a_concrete_value():
    with pytest.raises(NameMismatchError):
        assemble_fields({"name": PENDING}, _Target(), specs={"name": FieldSpec()})


@pytest.mark.parametrize("fields", [{}, {"description": None}, {"description": PENDING}])
def test_required_fields(fields):
    with pytest.raises(MissingFieldError) as caught:
        assemble_fields(fields, _Target(), specs={
            "description": FieldSpec(required=True, pending_as_missing=True),
        })
    assert caught.value.field == "description"
    assert caught.value.agent_type == "payment.fya"


def test_pending_defaults_to_a_concrete_value():
    target = _Target()
    assemble_fields({"value": PENDING}, target,
                    specs={"value": FieldSpec(_store)})
    assert target.values["value"] is PENDING


def test_handlers_run_in_spec_order_and_share_target():
    calls = []

    def first(target, value):
        calls.append("first")
        target.values["first"] = value

    def second(target, value):
        calls.append("second")
        target.values["second"] = target.values["first"] + value

    target = _Target()
    assemble_fields({"second": 2, "first": 1}, target, specs={
        "first": FieldSpec(first),
        "second": FieldSpec(second),
    })
    assert calls == ["first", "second"]
    assert target.values == {"first": 1, "second": 3}


def test_marker_field_is_reserved_without_a_handler():
    target = _Target()
    assemble_fields({"command": "echo"}, target,
                    specs={"command": FieldSpec()})
    assert target.values == {} and target.extra == {}


def test_extra_fields_keep_declaration_order():
    target = _Target()
    assemble_fields({"z": 1, "known": 2, "a": 3}, target,
                    specs={"known": FieldSpec()})
    assert list(target.extra.items()) == [("z", 1), ("a", 3)]


def test_handler_exceptions_propagate_unchanged():
    error = RuntimeError("stop")

    def fail(target, value):
        raise error

    with pytest.raises(RuntimeError) as caught:
        assemble_fields({"value": 1}, _Target(), specs={"value": FieldSpec(fail)})
    assert caught.value is error
