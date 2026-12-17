#!/usr/bin/env python3
"""Fail when the dashboard template derives an entity id instead of asking.

``dashboard._entity_id`` builds ``sensor.<slugify(dev_id)>_<suffix>`` from the
serial.  That is only correct until Home Assistant renames the entities, which
happens the moment a device is put into an area and the "update entity IDs"
prompt is accepted: every entity of the device gets the area in front of its
object id (``sensor.msa_…_pv_power`` -> ``sensor.ke_ting_msa_…_pv_power``), and
from then on every derived id points at something that no longer exists.  The
symptom is a dashboard whose cards show a dash and whose history charts are
empty while the device keeps publishing.

The fix is that ``build_dashboard_config`` writes ``_real_entity(dev_id, key,
entity_ids)`` - which resolves through the entity registry and only falls back
to the derivation.  This script keeps it that way: a direct ``_entity_id`` call
anywhere except inside ``_real_entity`` itself is an error.

Usage:
    python scripts/check_dashboard_entity_ids.py [path/to/dashboard.py]

Exits 0 when clean, 1 with the offending lines otherwise.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

DEFAULT = Path("custom_components/hoymiles/dashboard.py")
TARGET = "_entity_id"
ALLOWED_CALLER = "_real_entity"


class _Finder(ast.NodeVisitor):
    """Collect every call to ``_entity_id`` and the function holding it."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.offences: list[tuple[int, str]] = []
        self.calls: list[tuple[int, str]] = []

    def _visit_function(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node, node.name)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        name = getattr(func, "id", None) or getattr(func, "attr", None)
        if name == TARGET:
            owner = self.stack[-1] if self.stack else "<module>"
            self.calls.append((node.lineno, owner))
            if owner != ALLOWED_CALLER:
                self.offences.append((node.lineno, owner))
        self.generic_visit(node)


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else DEFAULT
    if not path.is_file():
        print(f"check_dashboard_entity_ids: {path} not found", file=sys.stderr)
        return 2

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    finder = _Finder()
    finder.visit(tree)

    if not finder.calls:
        print(
            f"check_dashboard_entity_ids: no {TARGET} call found in {path} - "
            "the guard is stale, update it together with the module",
            file=sys.stderr,
        )
        return 1

    if finder.offences:
        print(
            f"check_dashboard_entity_ids: {TARGET} must only be called from "
            f"{ALLOWED_CALLER}(); everything else asks the registry:",
            file=sys.stderr,
        )
        for lineno, owner in finder.offences:
            print(f"  {path}:{lineno}: called from {owner}()", file=sys.stderr)
        print(
            "  use _real_entity(dev_id, suffix, entity_ids) instead - a derived "
            "id breaks as soon as the device is assigned to an area",
            file=sys.stderr,
        )
        return 1

    print(f"check_dashboard_entity_ids: {path} ok ({len(finder.calls)} call, all inside {ALLOWED_CALLER})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
