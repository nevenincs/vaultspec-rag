"""The monitor's TypeScript result types mirror the service's wire models."""

from __future__ import annotations

import re
import types
from pathlib import Path
from typing import TYPE_CHECKING, Union, get_args, get_origin

import pytest

from ..server._models import DocumentLocatorItem, SearchResultItem

if TYPE_CHECKING:
    from pydantic import BaseModel

pytestmark = pytest.mark.unit

_SEARCH_TS = Path(__file__).resolve().parents[2] / "monitor" / "api" / "search.ts"
_MEMBER = re.compile(r"(\w+)(\??):\s*(.+)", re.DOTALL)


def _typescript_members(name: str) -> dict[str, tuple[bool, bool]]:
    """Return ``{member: (optional, nullable)}`` for one exported interface."""
    source = _SEARCH_TS.read_text(encoding="utf-8")
    block = re.search(rf"export interface {name} \{{\n(.*?)\n\}}", source, re.DOTALL)
    assert block is not None, f"{name} is not declared in {_SEARCH_TS.name}"
    members: dict[str, tuple[bool, bool]] = {}
    for statement in filter(None, map(str.strip, block[1].split(";"))):
        member = _MEMBER.fullmatch(statement)
        assert member is not None, f"unreadable member in {name}: {statement!r}"
        union = [part.strip() for part in member[3].split("|")]
        members[member[1]] = (member[2] == "?", "null" in union)
    return members


def _wire_members(model: type[BaseModel]) -> dict[str, tuple[bool, bool]]:
    """Return the same shape for the fields a model puts on the wire.

    Every serialized field is present in every payload, so none is optional.
    """
    return {
        name: (
            False,
            get_origin(field.annotation) in (Union, types.UnionType)
            and type(None) in get_args(field.annotation),
        )
        for name, field in model.model_fields.items()
        if not field.exclude
    }


@pytest.mark.parametrize("model", [SearchResultItem, DocumentLocatorItem])
def test_monitor_type_lists_the_wire_fields(model: type[BaseModel]) -> None:
    assert _typescript_members(model.__name__) == _wire_members(model)
