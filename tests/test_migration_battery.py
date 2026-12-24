"""M3.6a1 obligation battery — one test per contract obligation.

DIFF-BLIND. Written from `.agent/decisions/m3u6a1-contract.md` and this
worktree's own pre-implementation baseline. The migrated `tests/` and
`examples/` trees, `m3u6a1-surgery.py`, `git show main:` and `git diff main`
are all out of bounds.

Each test asserts the PROPERTY its obligation states, derived from the shipped
tree by AST or by running the named gate. It never pins a helper name, a
variable name, an occurrence count or an assertion spelling that the contract
does not itself state: those are the migration author's choice, and a pin on
one of them goes red against correct code.

Graded by `.agent/decisions/m3u6a1-battery-validate.py`.
"""

from __future__ import annotations

import ast
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import defaultdict
from collections.abc import Iterator
from typing import Any
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
BASELINE = "6fb4d92"
OPENING_CENSUS = "4db71a9"  # p57: the ruled census before the landing pruned its MIGRATE rows
M3U6A1_TIP = "dc4ab5e"  # M3.6a1's DONE commit — the closed endpoint every D16 claim reads against
SURGERY = pathlib.Path(".agent") / "decisions" / "m3u6a1-surgery.py"
LIFECYCLE = frozenset({"handle", "request_status"})
# Purged and restored around the worktree swap below. `cement_runtime` alone is not enough: the
# example package modules bind its classes at THEIR import time, and `test_hospital_ocr_example.py`
# imports all three at module scope, so in a full run they survive into this class holding the
# PRIMARY tree's classes. The worktree's `run_demo` then reuses them, D19's demo builds a candidate
# whose class is not the one the worktree's `System.propose` accepts, and `propose` swallows the
# mismatch as `candidate source failed` — green when this module runs alone, red in composition.
SWAPPED_ROOTS = ("cement_runtime", "pipeline", "plan_adapter", "run_demo")
# D30's allowlist. Only an obligation whose SUBJECT is the live range belongs here; every
# other frame reads the closed transition and cannot name `ROOT`.
WORKING_TREE_READERS = frozenset({"test_d28_gate_1_stays_green_at_every_commit_never_only_at_the_last"})
# D30's second allowlist. `__file__` is the handle `ROOT` is built from, so a frame can reach the
# tree through it while naming `ROOT` nowhere — a `ROOT` census alone forbids a spelling, not a
# capability. Only a frame whose subject IS this module's own text belongs here.
SELF_READERS = frozenset(
    {
        "test_d28_gate_1_stays_green_at_every_commit_never_only_at_the_last",
        "test_d30_every_obligation_reads_the_closed_transition",
    }
)


def _environment(root: pathlib.Path) -> dict[str, str]:
    environment = os.environ.copy()
    prefixes = [str(root), str(root / "src")]
    if environment.get("PYTHONPATH"):
        prefixes.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(prefixes)
    return environment


def _run(
    command: list[str],
    *,
    cwd: pathlib.Path,
    root: pathlib.Path,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=_environment(root),
        timeout=timeout,
        check=False,
    )


def _result(result: subprocess.CompletedProcess[str]) -> str:
    return (
        f"command={result.args!r} rc={result.returncode}\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def _required_match(pattern: str, text: str) -> re.Match[str]:
    match = re.search(pattern, text)
    if match is None:
        raise AssertionError(f"pattern did not match: {pattern!r}")
    return match


def _source(root: pathlib.Path, path: str) -> str:
    return (root / path).read_text(encoding="utf-8")


def _tree(root: pathlib.Path, path: str) -> ast.Module:
    return ast.parse(_source(root, path), filename=path)


def _baseline_source(root: pathlib.Path, path: str) -> str:
    result = _run(
        ["git", "show", f"{BASELINE}:{path}"],
        cwd=root,
        root=root,
    )
    if result.returncode != 0:
        raise AssertionError(_result(result))
    return result.stdout


def _baseline_tree(root: pathlib.Path, path: str) -> ast.Module:
    return ast.parse(_baseline_source(root, path), filename=f"{BASELINE}:{path}")


def _top_definitions(tree: ast.Module) -> Iterator[ast.FunctionDef]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            yield node
        elif isinstance(node, ast.ClassDef):
            yield from (
                member for member in node.body if isinstance(member, ast.FunctionDef)
            )


def _top_definition(root: pathlib.Path, path: str, name: str) -> ast.FunctionDef:
    matches = [node for node in _top_definitions(_tree(root, path)) if node.name == name]
    if len(matches) != 1:
        raise AssertionError(f"{path}::{name}: expected one top definition, got {len(matches)}")
    return matches[0]


def _class_method(root: pathlib.Path, path: str, name: str) -> ast.FunctionDef:
    tree = _tree(root, path)
    matches = [
        member
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        for member in node.body
        if isinstance(member, ast.FunctionDef) and member.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"{path}::{name}: expected one class method, got {len(matches)}")
    return matches[0]


def _module_function(root: pathlib.Path, path: str, name: str) -> ast.FunctionDef:
    matches = [
        node
        for node in _tree(root, path).body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"{path}::{name}: expected one module function, got {len(matches)}")
    return matches[0]


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        item
        for item in ast.walk(node)
        if isinstance(item, ast.Call)
        and (
            isinstance(item.func, ast.Attribute)
            and item.func.attr == name
            or isinstance(item.func, ast.Name)
            and item.func.id == name
        )
    ]


def _attribute_calls(node: ast.AST, names: set[str] | frozenset[str]) -> list[ast.Call]:
    return [
        item
        for item in ast.walk(node)
        if isinstance(item, ast.Call)
        and isinstance(item.func, ast.Attribute)
        and item.func.attr in names
    ]


def _lifecycle_count(node: ast.AST) -> int:
    return len(_attribute_calls(node, LIFECYCLE))


def _consumer_map(root: pathlib.Path) -> dict[str, int]:
    consumers: dict[str, int] = {}
    paths = sorted((root / "tests").rglob("*.py")) + sorted(
        (root / "examples").rglob("*.py")
    )
    for file_path in paths:
        relative = file_path.relative_to(root).as_posix()
        for definition in _top_definitions(_tree(root, relative)):
            count = _lifecycle_count(definition)
            if count:
                consumers[f"{relative}::{definition.name}"] = count
    return consumers


def _census(root: pathlib.Path) -> dict[str, Any]:
    return json.loads(
        (root / ".agent" / "decisions" / "m3u6a1-census.json").read_text(
            encoding="utf-8"
        )
    )


def _fallback(root: pathlib.Path) -> dict[str, Any]:
    return json.loads(
        (root / ".agent" / "decisions" / "m3u6a1-fallback.json").read_text(
            encoding="utf-8"
        )
    )


def _owner_at(tree: ast.Module, line: int) -> ast.FunctionDef:
    matches = [
        node
        for node in _top_definitions(tree)
        if node.lineno <= line <= (node.end_lineno or node.lineno)
    ]
    if len(matches) != 1:
        raise AssertionError(f"line {line}: expected one owning definition, got {len(matches)}")
    return matches[0]


def _shape_owners(root: pathlib.Path, shape: str) -> list[tuple[str, str]]:
    owners: list[tuple[str, str]] = []
    sites = _fallback(root)["sites"]
    if not isinstance(sites, dict):
        raise TypeError("fallback sites must be an object")
    trees: dict[str, ast.Module] = {}
    for key, row in sites.items():
        if not isinstance(row, dict) or row.get("shape") != shape:
            continue
        path, raw_line = key.rsplit(":", 1)
        tree = trees.setdefault(path, _baseline_tree(root, path))
        owners.append((path, _owner_at(tree, int(raw_line)).name))
    return owners


def _test_id(root: pathlib.Path, path: str, name: str) -> str:
    tree = _tree(root, path)
    module = path.removesuffix(".py").replace("/", ".")
    matches: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            matches.append(f"{module}.{name}")
        elif isinstance(node, ast.ClassDef) and any(
            isinstance(member, ast.FunctionDef) and member.name == name
            for member in node.body
        ):
            matches.append(f"{module}.{node.name}.{name}")
    if len(matches) != 1:
        raise AssertionError(f"{path}::{name}: expected one test id, got {matches}")
    return matches[0]


def _p06_handle_spans(root: pathlib.Path) -> tuple[str, str, str]:
    """P06's three span conventions for `System.handle`, recomputed from history.

    M3.6a2 L26 retires the freeze: the method is deleted, so the pin moves onto the git
    object it always described. All three figures are derived from `3b7769b` on every run,
    because a transcribed number satisfies a text-presence assertion while disagreeing with
    history, and the only executable recomputers were the frames being retired.
    """
    result = _run(
        ["git", "show", "3b7769b:src/cement_runtime/system.py"],
        cwd=root,
        root=root,
    )
    if result.returncode != 0:
        raise AssertionError(_result(result))
    source = result.stdout
    system_node = next(
        item
        for item in ast.parse(source).body
        if isinstance(item, ast.ClassDef) and item.name == "System"
    )
    node = next(
        item
        for item in system_node.body
        if isinstance(item, ast.FunctionDef) and item.name == "handle"
    )
    kept = "".join(source.splitlines(keepends=True)[node.lineno - 1 : node.end_lineno])
    return kept.rstrip("\r\n"), kept, ast.get_source_segment(source, node) or ""


def _run_test_methods(
    root: pathlib.Path,
    specifications: list[tuple[str, str]],
) -> subprocess.CompletedProcess[str]:
    ids = [_test_id(root, path, name) for path, name in specifications]
    return _run(
        [sys.executable, "-m", "unittest", *ids],
        cwd=root,
        root=root,
        timeout=600,
    )


def _string_constants(node: ast.AST) -> list[str]:
    return [
        item.value
        for item in ast.walk(node)
        if isinstance(item, ast.Constant) and isinstance(item.value, str)
    ]


def _parameters(node: ast.FunctionDef) -> list[str]:
    return [
        argument.arg
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        )
    ]


def _confirm_call_owners(tree: ast.AST) -> set[str]:
    owners = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if _attribute_calls(node, {"confirm"}):
            owners.add(node.name)
    return owners


def _unused_parameters(node: ast.FunctionDef) -> set[str]:
    loaded = {
        item.id
        for statement in node.body
        for item in ast.walk(statement)
        if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)
    }
    # `self`/`cls` are bound by the method protocol, never migration residue: removing
    # one rewrites the call convention of every caller. D14's domain is the parameters
    # the migration itself could drop.
    return set(_parameters(node)) - loaded - {"self", "cls"}


def _attribute_path(node: ast.AST) -> tuple[str, tuple[str, ...]] | None:
    attributes: list[str] = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return node.id, tuple(reversed(attributes))


def _relation_claims(node: ast.AST, expected: bool = True) -> list[tuple[ast.AST, bool]]:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _relation_claims(node.operand, not expected)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And) and expected:
        return [claim for value in node.values for claim in _relation_claims(value, True)]
    if isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators) == 1:
        left, right = node.left, node.comparators[0]
        operator = node.ops[0]
        equal = isinstance(operator, (ast.Eq, ast.Is))
        unequal = isinstance(operator, (ast.NotEq, ast.IsNot))
        for candidate, constant in ((left, right), (right, left)):
            if (
                isinstance(constant, ast.Constant)
                and isinstance(constant.value, bool)
                and (equal or unequal)
            ):
                value = constant.value if equal else not constant.value
                return _relation_claims(candidate, value if expected else not value)
        if (
            isinstance(left, (ast.Tuple, ast.List))
            and isinstance(right, (ast.Tuple, ast.List))
            and len(left.elts) == len(right.elts)
            and equal
            and expected
        ):
            return [
                claim
                for left_item, right_item in zip(left.elts, right.elts, strict=True)
                for claim in _relation_claims(
                    ast.Compare(left=left_item, ops=[ast.Eq()], comparators=[right_item]),
                    True,
                )
            ]
    return [(node, expected)]


def _boolean_claims(node: ast.FunctionDef) -> list[tuple[int, str, tuple[str, ...], bool]]:
    claims: list[tuple[int, str, tuple[str, ...], bool]] = []
    for item in ast.walk(node):
        relations: list[tuple[ast.AST, bool]] = []
        if isinstance(item, ast.Assert):
            relations = _relation_claims(item.test)
        elif (
            isinstance(item, ast.Call)
            and isinstance(item.func, ast.Attribute)
            and item.func.attr
            in {"assertTrue", "assertFalse", "assertEqual", "assertIs", "assertNotEqual", "assertIsNot"}
        ):
            if item.func.attr == "assertTrue" and item.args:
                relations = _relation_claims(item.args[0], True)
            elif item.func.attr == "assertFalse" and item.args:
                relations = _relation_claims(item.args[0], False)
            elif len(item.args) >= 2:
                operator: ast.cmpop
                if item.func.attr in {"assertEqual", "assertIs"}:
                    operator = ast.Eq()
                else:
                    operator = ast.NotEq()
                relations = _relation_claims(
                    ast.Compare(left=item.args[0], ops=[operator], comparators=[item.args[1]])
                )
        for expression, value in relations:
            path = _attribute_path(expression)
            if path is not None:
                claims.append((getattr(item, "lineno", 0), path[0], path[1], value))
    return claims


def _resolve_bindings(node: ast.FunctionDef) -> list[tuple[int, str]]:
    bindings: list[tuple[int, str]] = []
    for item in ast.walk(node):
        target: ast.expr | None = None
        value: ast.expr | None = None
        if isinstance(item, ast.Assign) and len(item.targets) == 1:
            target, value = item.targets[0], item.value
        elif isinstance(item, ast.AnnAssign):
            target, value = item.target, item.value
        if not isinstance(target, ast.Name) or value is None:
            continue
        resolve_calls = _attribute_calls(value, {"resolve"})
        if len(resolve_calls) == 1:
            bindings.append((resolve_calls[0].lineno, target.id))
    return bindings


def _assert_calls_fit(
    case: unittest.TestCase,
    node: ast.FunctionDef,
    calls: list[ast.Call],
    *,
    bound: bool,
) -> None:
    positional = [*node.args.posonlyargs, *node.args.args]
    allowed = len(positional) - int(bound)
    names = set(_parameters(node))
    for call in calls:
        if not any(isinstance(argument, ast.Starred) for argument in call.args):
            case.assertLessEqual(len(call.args), allowed, ast.unparse(call))
        for keyword in call.keywords:
            if keyword.arg is not None:
                case.assertIn(keyword.arg, names, ast.unparse(call))


@contextlib.contextmanager
def _detached_worktree(
    root: pathlib.Path,
    revision: str,
) -> Iterator[pathlib.Path]:
    with _run_scoped_directory(root) as directory:
        path = pathlib.Path(directory) / "tree"
        added = _run(
            ["git", "worktree", "add", "--detach", str(path), revision],
            cwd=root,
            root=root,
        )
        if added.returncode != 0:
            raise AssertionError(_result(added))
        try:
            yield path
        finally:
            removed = _run(
                ["git", "worktree", "remove", "--force", str(path)],
                cwd=root,
                root=root,
            )
            pruned = _run(
                ["git", "worktree", "prune"],
                cwd=root,
                root=root,
            )
            if removed.returncode != 0:
                raise AssertionError(_result(removed))
            if pruned.returncode != 0:
                raise AssertionError(_result(pruned))


def _copy_surgery(source_root: pathlib.Path, target_root: pathlib.Path) -> pathlib.Path:
    target = target_root / SURGERY
    shutil.copy2(source_root / SURGERY, target)
    return target


def _run_demo(root: pathlib.Path, *flags: str) -> subprocess.CompletedProcess[str]:
    return _run(
        [sys.executable, *flags, "run_demo.py"],
        cwd=root / "examples" / "hospital_ocr",
        root=root,
    )


@contextlib.contextmanager
def _demo_module(root: pathlib.Path) -> Iterator[Any]:
    example = root / "examples" / "hospital_ocr"
    module_name = "_m3u6a1_run_demo"
    spec = importlib.util.spec_from_file_location(module_name, example / "run_demo.py")
    if spec is None or spec.loader is None:
        raise AssertionError("cannot load hospital OCR demo")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(example))
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(module_name, None)
        sys.path.remove(str(example))


def _text_blocks(text: str) -> list[str]:
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in text.splitlines():
        if current is None:
            if line == "```text":
                current = []
        elif line == "```":
            blocks.append(current)
            current = None
        else:
            current.append(line)
    if current is not None:
        raise AssertionError("unterminated text fence")
    return ["".join(f"{line}\n" for line in block) for block in blocks]


class MigrationBatteryTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._closed_transition = _detached_worktree(ROOT, M3U6A1_TIP)
        cls.root = cls._closed_transition.__enter__()
        try:
            cls._saved_path = sys.path.copy()
            cls._saved_runtime_modules = {
                name: module
                for name, module in sys.modules.items()
                if name.partition(".")[0] in SWAPPED_ROOTS
            }
            for name in cls._saved_runtime_modules:
                del sys.modules[name]
            sys.path[:0] = [str(cls.root), str(cls.root / "src")]
            importlib.invalidate_caches()
        except BaseException:
            cls._closed_transition.__exit__(*sys.exc_info())
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            for name in list(sys.modules):
                if name.partition(".")[0] in SWAPPED_ROOTS:
                    del sys.modules[name]
            sys.modules.update(cls._saved_runtime_modules)
            sys.path[:] = cls._saved_path
            importlib.invalidate_caches()
        finally:
            try:
                cls._closed_transition.__exit__(None, None, None)
            finally:
                super().tearDownClass()

    def test_d01_m3u6a1_census_py_reports_surviving_migrate_0_with_unruled(self) -> None:
        """D01 — `m3u6a1-census.py` reports `SURVIVING-MIGRATE: 0`, with `UNRULED`, `STALE`,
        `MEASURE-DRIFT`, `UNGROUNDED-OVERRIDE` and `BAD-VERDICT` all 0.

        CORRECTED-BY C02, C11
        """
        result = _run(
            [
                sys.executable,
                str(self.root / ".agent" / "decisions" / "m3u6a1-census.py"),
            ],
            cwd=self.root,
            root=self.root,
        )
        self.assertEqual(result.returncode, 0, _result(result))
        for label in (
            "UNRULED",
            "STALE",
            "MEASURE-DRIFT",
            "UNGROUNDED-OVERRIDE",
            "BAD-VERDICT",
            "SURVIVING-MIGRATE",
        ):
            self.assertRegex(result.stdout, rf"(?m)^{re.escape(label)}: 0$")
        self.assertIn("RESULT: PASS", result.stdout)

        corrected = [
            (
                "tests/test_system.py",
                "test_proposal_paths_translate_malformed_persisted_json",
            ),
            (
                "tests/test_system.py",
                "test_orphaned_binding_fails_closed_and_stays_distinct_from_an_absent_proposal",
            ),
            (
                "tests/test_system.py",
                "test_review_rejects_cross_table_state_corruption",
            ),
            (
                "tests/test_system.py",
                "test_function_report_pending_request_join_is_like_and_case_exact",
            ),
        ]
        corrected_result = _run_test_methods(self.root, corrected)
        self.assertEqual(corrected_result.returncode, 0, _result(corrected_result))

    def test_d02_m3u6a1_rule_census_py_check_reports_in_sync(self) -> None:
        """D02 — `m3u6a1-rule-census.py --check` reports `IN-SYNC`.
        """
        result = _run(
            [
                sys.executable,
                str(self.root / ".agent" / "decisions" / "m3u6a1-rule-census.py"),
                "--check",
            ],
            cwd=self.root,
            root=self.root,
        )
        self.assertEqual(result.returncode, 0, _result(result))
        self.assertEqual(result.stdout.strip(), "IN-SYNC")

    def test_d03_no_definition_ruled_retain_is_edited_to_remove_its(self) -> None:
        """D03 — No definition ruled RETAIN is edited to remove its lifecycle call. The census
        cannot see the difference between a migrated site and a deleted one, so the RETAIN
        set is pinned by name and by call count.

        CORRECTED-BY C03
        """
        retained = [
            row
            for row in _census(self.root)["definitions"]
            if row["verdict"] == "RETAIN"
        ]
        self.assertEqual(len(retained), 23)
        specifications: list[tuple[str, str]] = []
        for row in retained:
            path, name = row["site"].split("::", 1)
            definition = _top_definition(self.root, path, name)
            self.assertEqual(
                _lifecycle_count(definition),
                row["sites"],
                f"{row['site']} lost or gained a retained lifecycle call",
            )
            specifications.append((path, name))
        specifications.append(
            (
                "tests/test_system.py",
                "test_unknown_resolved_source_kind_fails_closed_at_storage",
            )
        )
        result = _run_test_methods(
            self.root,
            list(dict.fromkeys(specifications)),
        )
        self.assertEqual(result.returncode, 0, _result(result))

    def test_d04_system_handle_and_system_request_status_still_ship(self) -> None:
        """D04 — `System.handle` and `System.request_status` still ship, unchanged, and are
        still reachable. The unit deletes no production surface.

        CORRECTED-BY C15
        """
        unchanged = _run(
            ["git", "diff", "--exit-code", BASELINE, "--", "src"],
            cwd=self.root,
            root=self.root,
        )
        self.assertEqual(unchanged.returncode, 0, _result(unchanged))

        from cement_runtime import System

        for name in ("handle", "request_status"):
            with self.subTest(name=name):
                method = getattr(System, name, None)
                self.assertIsNotNone(method)
                self.assertTrue(callable(method))

    def test_d05_the_surviving_lifecycle_consumers_after_this_unit_are(self) -> None:
        """D05 — The surviving lifecycle consumers after this unit are exactly: the 23 RETAIN
        definitions, the two ACTOR tests among them, and the library itself.

        CORRECTED-BY C11, C17
        """
        retained = {
            row["site"]: row["sites"]
            for row in _census(self.root)["definitions"]
            if row["verdict"] == "RETAIN"
        }
        self.assertEqual(len(retained), 23)
        self.assertEqual(sum(retained.values()), 45)
        self.assertEqual(_consumer_map(self.root), retained)
        # C17: the seed totals 44 and the whole increment is this one definition,
        # 6 sites -> 7, because `self.confirm("old-confirmed")` was inlined into the
        # direct `handle` call it always was. Binding 45 to its cause is what makes
        # the denominator auditable; the aggregate alone survives an opposite swap.
        self.assertEqual(
            retained[
                "tests/test_system.py::"
                "test_operation_revision_invalidates_every_old_request_path"
            ],
            7,
        )

        system_tree = _tree(self.root, "src/cement_runtime/system.py")
        methods = {
            node.name
            for node in _top_definitions(system_tree)
            if node.name in LIFECYCLE
        }
        self.assertEqual(methods, LIFECYCLE)

    def test_d06_each_of_the_four_miss_guarded_sites_carries_a_resolve_call(self) -> None:
        """D06 — Each of the four MISS-GUARDED sites carries a `resolve` call asserting
        `verification.passed` true and `match.matched` false, positioned BEFORE its
        `propose` call in the same test body.
        """
        owners = _shape_owners(self.root, "MISS-GUARDED")
        self.assertEqual(len(owners), 4)
        for path, name in owners:
            with self.subTest(site=f"{path}::{name}"):
                definition = _top_definition(self.root, path, name)
                proposes = sorted(
                    _attribute_calls(definition, {"propose"}), key=lambda call: call.lineno
                )
                claims = _boolean_claims(definition)
                preserved = False
                for resolve_line, binding in _resolve_bindings(definition):
                    later = [call.lineno for call in proposes if call.lineno > resolve_line]
                    if not later:
                        continue
                    propose_line = min(later)
                    local = {
                        (attributes, value)
                        for line, root, attributes, value in claims
                        if resolve_line < line < propose_line and root == binding
                    }
                    preserved |= (
                        (("verification", "passed"), True) in local
                        and (("match", "matched"), False) in local
                    )
                self.assertTrue(
                    preserved,
                    f"{path}::{name} lacks the verified-miss claims before propose",
                )

    def test_d07_each_of_the_four_miss_guarded_sites_retains_a_propose_call(self) -> None:
        """D07 — Each of the four MISS-GUARDED sites retains a `propose` call, so P1's row-
        state equivalence holds site by site.

        CORRECTED-BY C16
        """
        owners = _shape_owners(self.root, "MISS-GUARDED")
        self.assertEqual(len(owners), 4)
        for path, name in owners:
            with self.subTest(site=f"{path}::{name}"):
                definition = _top_definition(self.root, path, name)
                resolves = _attribute_calls(definition, {"resolve"})
                proposes = _attribute_calls(definition, {"propose"})
                self.assertTrue(
                    any(propose.lineno > resolve.lineno for resolve in resolves for propose in proposes),
                    f"{path}::{name} dropped the row-creating propose call",
                )

    def test_d08_no_factory_site_gains_a_resolve_call_a_verified_miss(self) -> None:
        """D08 — No FACTORY site gains a `resolve` call. A verified-miss assertion at a site
        with no once-promoted artifact asserts nothing and would misrepresent the shape
        table.
        """
        shapes: dict[tuple[str, str], list[str]] = defaultdict(list)
        sites = _fallback(self.root)["sites"]
        self.assertIsInstance(sites, dict)
        baseline_trees: dict[str, ast.Module] = {}
        for key, row in sites.items():
            path, raw_line = key.rsplit(":", 1)
            tree = baseline_trees.setdefault(path, _baseline_tree(self.root, path))
            owner = _owner_at(tree, int(raw_line)).name
            shapes[(path, owner)].append(row["shape"])

        factory_owners = {
            owner_shapes: values
            for owner_shapes, values in shapes.items()
            if "FACTORY" in values
        }
        self.assertTrue(factory_owners)
        for (path, name), values in factory_owners.items():
            with self.subTest(site=f"{path}::{name}"):
                baseline = _owner_at(
                    baseline_trees[path],
                    next(
                        int(key.rsplit(":", 1)[1])
                        for key, row in sites.items()
                        if key.startswith(f"{path}:")
                        and _owner_at(
                            baseline_trees[path], int(key.rsplit(":", 1)[1])
                        ).name
                        == name
                    ),
                )
                current = _top_definition(self.root, path, name)
                expected = len(_attribute_calls(baseline, {"resolve"})) + values.count(
                    "MISS-GUARDED"
                )
                self.assertEqual(
                    len(_attribute_calls(current, {"resolve"})),
                    expected,
                    f"{path}::{name} added resolve outside a MISS-GUARDED site",
                )

    def test_d09_m3u6a1_fallback_py_reruns_from_committed_state_and_reports(self) -> None:
        """D09 — `m3u6a1-fallback.py` reruns from committed state and reports `RESULT: PASS`,
        with its positive control at 0 failed and 0 unreadable over EVERY returning call,
        attributed to its site. After migration its target population shrinks; the grader's
        `UNOBSERVED-MIGRATE` control stays 0.

        CORRECTED-BY C18
        """
        result = _run(
            [
                sys.executable,
                str(self.root / ".agent" / "decisions" / "m3u6a1-fallback.py"),
            ],
            cwd=self.root,
            root=self.root,
            timeout=600,
        )
        self.assertEqual(result.returncode, 0, _result(result))
        self.assertIn("RESULT: PASS", result.stdout)
        control = _required_match(
            r"(?m)^CONTROL-DIGESTS: (\d+) checked, (\d+) failed, (\d+) unreadable, "
            r"(\d+) sites raise on every call and carry no request id$",
            result.stdout,
        )
        checked, failed, unreadable, _raising = map(int, control.groups())
        self.assertGreater(checked, 0)
        self.assertEqual((failed, unreadable), (0, 0))
        # The control's coverage is the half C18 repaired: a global count that
        # names no site cannot reject a site-selective corruption.
        self.assertNotIn("CONTROL-UNATTRIBUTED", result.stdout)
        self.assertNotIn("CONTROL-SITE-FAILED", result.stdout)
        # C01 declares two of the nine former HIT rows not hits. Pinning the split
        # is what stops the gate certifying a taxonomy the contract calls false.
        hit = _required_match(r"(?m)^HIT: (\d+)$", result.stdout)
        ambiguous = _required_match(r"(?m)^AMBIGUOUS: (\d+)$", result.stdout)
        self.assertEqual((int(hit.group(1)), int(ambiguous.group(1))), (7, 2))
        targets = _required_match(r"(?m)^TARGETS: (\d+)$", result.stdout)
        retained_sites = sum(
            row["sites"]
            for row in _census(self.root)["definitions"]
            if row["verdict"] == "RETAIN"
        )
        self.assertEqual(int(targets.group(1)), retained_sites)
        self.assertNotIn("UNOBSERVED-MIGRATE:", result.stdout)

    def test_d10_tests_test_system_py_confirm_loses_its_request_id(self) -> None:
        """D10 — `tests/test_system.py::confirm` loses its `request_id` positional parameter.
        Every one of its 41 call sites drops the corresponding argument.

        CORRECTED-BY C12
        """
        path = "tests/test_system.py"
        helper = _class_method(self.root, path, "confirm")
        self.assertNotIn("request_id", _parameters(helper))
        baseline_calls = _attribute_calls(_baseline_tree(self.root, path), {"confirm"})
        current_calls = _attribute_calls(_tree(self.root, path), {"confirm"})
        self.assertEqual(len(baseline_calls), 41)
        # C03's third repair re-bases `test_operation_revision_invalidates_every_old_
        # request_path` onto a direct `handle` + `review` plant, so exactly one RETAIN
        # consumer leaves the population. Pin WHICH site left, not just the arithmetic.
        self.assertEqual(len(current_calls), 40)
        self.assertEqual(
            _confirm_call_owners(_baseline_tree(self.root, path))
            - _confirm_call_owners(_tree(self.root, path)),
            {"test_operation_revision_invalidates_every_old_request_path"},
        )
        _assert_calls_fit(self, helper, current_calls, bound=True)

    def test_d11_tests_test_system_py_confirm_scope_loses_its_request_id(self) -> None:
        """D11 — `tests/test_system.py::_confirm_scope` loses its `request_id` positional
        parameter. Every one of its 65 call sites drops the corresponding argument.
        """
        path = "tests/test_system.py"
        helper = _class_method(self.root, path, "_confirm_scope")
        self.assertNotIn("request_id", _parameters(helper))
        baseline_calls = _attribute_calls(
            _baseline_tree(self.root, path), {"_confirm_scope"}
        )
        current_calls = _attribute_calls(_tree(self.root, path), {"_confirm_scope"})
        self.assertEqual(len(baseline_calls), 65)
        self.assertEqual(len(current_calls), len(baseline_calls))
        _assert_calls_fit(self, helper, current_calls, bound=True)

    def test_d12_tests_test_system_py_promote_scope_loses_its_prefix(self) -> None:
        """D12 — `tests/test_system.py::_promote_scope` loses its `prefix` positional
        parameter, because `prefix` exists only to build the two request identifiers
        `_confirm_scope` no longer takes. RULED REMOVE, not keep: a parameter that every
        caller supplies and no callee reads is exactly the residue a migration unit must not
        leave behind, and the surgery script rewrites its 14 call sites at the same cost as
        leaving them. The removal is observable — a retained `prefix` fails D14's dead-
        parameter check.
        """
        path = "tests/test_system.py"
        helper = _class_method(self.root, path, "_promote_scope")
        self.assertNotIn("prefix", _parameters(helper))
        baseline_calls = _attribute_calls(
            _baseline_tree(self.root, path), {"_promote_scope"}
        )
        current_calls = _attribute_calls(_tree(self.root, path), {"_promote_scope"})
        self.assertEqual(len(baseline_calls), 14)
        self.assertEqual(len(current_calls), len(baseline_calls))
        _assert_calls_fit(self, helper, current_calls, bound=True)

    def test_d13_tests_test_resolve_battery_py_confirm_tests_test_proposal(self) -> None:
        """D13 — `tests/test_resolve_battery.py::_confirm`,
        `tests/test_proposal_binding_battery.py::_promoted_conflict_fixture` and
        `tests/test_hospital_ocr_example.py::_promoted_example_ledger` migrate onto
        `propose`; any parameter that becomes unread is removed with its arguments.

        CORRECTED-BY C13, C14
        """
        helpers = [
            ("tests/test_resolve_battery.py", "_confirm", True, 1),
            (
                "tests/test_proposal_binding_battery.py",
                "_promoted_conflict_fixture",
                True,
                6,
            ),
            (
                "tests/test_hospital_ocr_example.py",
                "_promoted_example_ledger",
                False,
                3,
            ),
        ]
        for path, name, bound, expected_calls in helpers:
            with self.subTest(helper=f"{path}::{name}"):
                helper = (
                    _class_method(self.root, path, name)
                    if bound
                    else _module_function(self.root, path, name)
                )
                self.assertEqual(len(_attribute_calls(helper, {"handle"})), 0)
                self.assertGreaterEqual(len(_attribute_calls(helper, {"propose"})), 1)
                self.assertEqual(_unused_parameters(helper), set())
                baseline_calls = _calls(_baseline_tree(self.root, path), name)
                current_calls = _calls(_tree(self.root, path), name)
                self.assertEqual(len(baseline_calls), expected_calls)
                self.assertEqual(len(current_calls), len(baseline_calls))
                _assert_calls_fit(self, helper, current_calls, bound=bound)

    def test_d14_no_migrated_helper_retains_a_parameter_that_no_statement(self) -> None:
        """D14 — No migrated helper retains a parameter that no statement in its body reads.
        Checked over the shipped source by AST, not by grep.

        CORRECTED-BY C13
        """
        helpers = [
            ("tests/test_system.py", _class_method(self.root, "tests/test_system.py", "confirm")),
            (
                "tests/test_system.py",
                _class_method(self.root, "tests/test_system.py", "_confirm_scope"),
            ),
            (
                "tests/test_system.py",
                _class_method(self.root, "tests/test_system.py", "_promote_scope"),
            ),
            (
                "tests/test_resolve_battery.py",
                _class_method(self.root, "tests/test_resolve_battery.py", "_confirm"),
            ),
            (
                "tests/test_proposal_binding_battery.py",
                _class_method(
                    self.root,
                    "tests/test_proposal_binding_battery.py",
                    "_promoted_conflict_fixture",
                ),
            ),
            (
                "tests/test_hospital_ocr_example.py",
                _module_function(
                    self.root,
                    "tests/test_hospital_ocr_example.py",
                    "_promoted_example_ledger",
                ),
            ),
        ]
        outer = _top_definition(
            self.root,
            "tests/test_system.py",
            "test_function_report_reaches_every_compiler_block_reason_through_public_apis",
        )
        nested = [
            node
            for node in ast.walk(outer)
            if isinstance(node, ast.FunctionDef) and node.name == "confirm"
        ]
        self.assertEqual(len(nested), 1)
        helpers.append(("tests/test_system.py", nested[0]))

        for path, helper in helpers:
            with self.subTest(helper=f"{path}:{helper.name}:{helper.lineno}"):
                self.assertEqual(_unused_parameters(helper), set())
                baseline_matches = [
                    node
                    for node in ast.walk(_baseline_tree(self.root, path))
                    if isinstance(node, ast.FunctionDef)
                    and node.name == helper.name
                    and _lifecycle_count(node)
                ]
                if baseline_matches:
                    self.assertEqual(len(_attribute_calls(helper, {"handle"})), 0)
                    self.assertGreaterEqual(
                        len(_attribute_calls(helper, {"propose"})), 1
                    )

    def test_d14a_tests_test_system_py_holds_two_definitions_named_confirm(self) -> None:
        """D14a — `tests/test_system.py` holds TWO definitions named `confirm`: the method at
        `:226`, called as `self.confirm(...)` 41 times, and a nested function at `:14452`
        shadowing it inside
        `test_function_report_reaches_every_compiler_block_reason_through_public_apis`,
        which takes `system` as its first parameter and is called bare. The two carry
        different signatures and different lifecycle sites (`:235` and `:14461`), so each is
        migrated under its own anchor. A bare `confirm(` anchor spans both and is forbidden.

        CORRECTED-BY C06, C12
        """
        path = "tests/test_system.py"
        tree = _tree(self.root, path)
        definitions = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "confirm"
        ]
        self.assertEqual(len(definitions), 2)
        method = _class_method(self.root, path, "confirm")
        outer = _top_definition(
            self.root,
            path,
            "test_function_report_reaches_every_compiler_block_reason_through_public_apis",
        )
        nested = [
            node
            for node in ast.walk(outer)
            if isinstance(node, ast.FunctionDef) and node.name == "confirm"
        ]
        self.assertEqual(len(nested), 1)
        nested_function = nested[0]
        self.assertEqual(_parameters(method)[0], "self")
        self.assertEqual(_parameters(nested_function)[0], "system")
        self.assertNotEqual(_parameters(method), _parameters(nested_function))
        for definition in (method, nested_function):
            self.assertEqual(len(_attribute_calls(definition, {"handle"})), 0)
            self.assertGreaterEqual(len(_attribute_calls(definition, {"propose"})), 1)
        self.assertEqual(len(_attribute_calls(tree, {"confirm"})), 40)
        bare_calls = [
            call
            for call in _calls(outer, "confirm")
            if isinstance(call.func, ast.Name)
        ]
        self.assertTrue(bare_calls)

    def test_d15_the_migration_lands_through_one_idempotent_script_m3u6a1(self) -> None:
        """D15 — The migration lands through ONE idempotent script, `m3u6a1-surgery.py`, which
        asserts the expected occurrence count of every anchor before applying it and prints
        `no-op` on a second run against a repaired tree. A repeated fragment aborts loudly
        rather than mutating the wrong span.

        CORRECTED-BY C02, C05

        p59: ONE source answers both halves — the script committed at `M3U6A1_TIP`
        (`self.root` is the class's detached worktree at that tip, and `_copy_surgery` copies
        from it). Seed = a throwaway commit on that tip whose script prints `applied:` where it
        owes `no-op`, with `M3U6A1_TIP` pointed at it: the first half goes red.
        """
        self.assertTrue((self.root / SURGERY).is_file())
        with _detached_worktree(self.root, M3U6A1_TIP) as repaired:
            result = _run(
                [sys.executable, str(repaired / SURGERY)],
                cwd=repaired,
                root=repaired,
            )
            self.assertEqual(result.returncode, 0, _result(result))
            self.assertIn("no-op", result.stdout + result.stderr)
            dirty = _run(
                ["git", "status", "--short", "--", "tests", "examples"],
                cwd=repaired,
                root=repaired,
            )
            self.assertEqual(dirty.returncode, 0, _result(dirty))
            self.assertEqual(dirty.stdout, "")

        with _detached_worktree(self.root, BASELINE) as repeated:
            script = _copy_surgery(self.root, repeated)
            demo = repeated / "examples" / "hospital_ocr" / "run_demo.py"
            text = demo.read_text(encoding="utf-8")
            tree = ast.parse(text)
            main = next(
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "main"
            )
            fragment = ast.get_source_segment(text, main)
            self.assertIsNotNone(fragment)
            demo.write_text(f"{text}\n\n{fragment}\n", encoding="utf-8")
            before = demo.read_bytes()
            result = _run([sys.executable, str(script)], cwd=repeated, root=repeated)
            self.assertNotEqual(result.returncode, 0, _result(result))
            self.assertEqual(demo.read_bytes(), before)

    def test_d16_the_script_is_replayable_from_a_clean_base_applying_it_to(self) -> None:
        """D16 — The script is replayable from a clean base: applying it to a detached worktree
        at this unit's opening commit reproduces the shipped tree, with every divergence
        recorded as a named exception in section 10.

        CORRECTED-BY C05

        Re-scoped by M3.6a2 L30 to the CLOSED range `6fb4d92..dc4ab5e`, M3.6a1's own baseline and
        tip. Read against `HEAD` it asserted that M3.6a1's surgery script reproduces every later
        unit's `tests/` and `examples/` edits too, which no script pinned to an earlier baseline can
        do: the first file M3.6a2 added entered `expected` and the clause inverted. Same family as
        D15b and D22b, which M3.6a1 re-scoped for the same reason, and as D15a, which it missed.
        """
        self.assertTrue((self.root / SURGERY).is_file())
        expected_result = _run(
            [
                "git",
                "diff",
                "--name-only",
                f"{BASELINE}..{M3U6A1_TIP}",
                "--",
                "tests",
                "examples",
            ],
            cwd=self.root,
            root=self.root,
        )
        self.assertEqual(expected_result.returncode, 0, _result(expected_result))
        expected = {
            path
            for path in expected_result.stdout.splitlines()
            if path != "tests/test_migration_battery.py"
        }
        self.assertTrue(expected)

        with _detached_worktree(self.root, BASELINE) as replay:
            script = _copy_surgery(self.root, replay)
            result = _run([sys.executable, str(script)], cwd=replay, root=replay)
            self.assertEqual(result.returncode, 0, _result(result))
            changed_result = _run(
                ["git", "diff", "--name-only", BASELINE, "--", "tests", "examples"],
                cwd=replay,
                root=replay,
            )
            self.assertEqual(changed_result.returncode, 0, _result(changed_result))
            changed = set(changed_result.stdout.splitlines())
            self.assertEqual(changed, expected)
            for path in sorted(expected):
                with self.subTest(path=path):
                    # Against the TIP's blob, not the working tree: a later unit editing one of
                    # these files must not redden a claim about what M3.6a1's script produced.
                    shipped = _run(
                        ["git", "show", f"{M3U6A1_TIP}:{path}"],
                        cwd=self.root,
                        root=self.root,
                    )
                    self.assertEqual(shipped.returncode, 0, _result(shipped))
                    self.assertEqual(
                        (replay / path).read_text(encoding="utf-8"), shipped.stdout
                    )

    def test_d17_multi_line_anchors_wherever_a_fragment_repeats_a_count_1(self) -> None:
        """D17 — Multi-line anchors wherever a fragment repeats. A `count == 1` assertion is
        what converts the occurrence-index trap into a loud failure.

        CORRECTED-BY C06
        """
        self.assertTrue((self.root / SURGERY).is_file())
        with _detached_worktree(self.root, BASELINE) as shifted:
            script = _copy_surgery(self.root, shifted)
            system_tests = shifted / "tests" / "test_system.py"
            system_tests.write_text(
                "\n" * 37 + system_tests.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            first = _run([sys.executable, str(script)], cwd=shifted, root=shifted)
            self.assertEqual(first.returncode, 0, _result(first))
            second = _run([sys.executable, str(script)], cwd=shifted, root=shifted)
            self.assertEqual(second.returncode, 0, _result(second))
            self.assertIn("no-op", second.stdout + second.stderr)

            # p57: the closed census keeps the 23 RETAIN rows alone, so it lists no site to
            # check. The work list is the ruled OPENING census instead (`4db71a9`, the last
            # revision before the landing pruned its MIGRATE rows), read from git.
            opening = _run(
                ["git", "show", f"{OPENING_CENSUS}:.agent/decisions/m3u6a1-census.json"],
                cwd=self.root,
                root=self.root,
            )
            self.assertEqual(opening.returncode, 0, _result(opening))
            migrated = [
                row
                for row in json.loads(opening.stdout)["definitions"]
                if row["verdict"] in {"MIGRATE", "MIGRATE-RESOLVE"}
            ]
            self.assertEqual(len(migrated), 26)
            for row in migrated:
                path, name = row["site"].split("::", 1)
                definition = _top_definition(shifted, path, name)
                self.assertEqual(
                    _lifecycle_count(definition),
                    0,
                    f"line-shifted replay missed {row['site']}",
                )
            self.assertNotIn(
                "request_id",
                _parameters(_class_method(shifted, "tests/test_system.py", "confirm")),
            )
            self.assertNotIn(
                "request_id",
                _parameters(
                    _class_method(shifted, "tests/test_system.py", "_confirm_scope")
                ),
            )
            self.assertNotIn(
                "prefix",
                _parameters(
                    _class_method(shifted, "tests/test_system.py", "_promote_scope")
                ),
            )

    def test_d18_examples_hospital_ocr_run_demo_py_s_seven_system_handle(self) -> None:
        """D18 — `examples/hospital_ocr/run_demo.py`'s seven `system.handle` sites migrate:
        five onto `propose`, and the two `Resolved(source="artifact")` sites onto `resolve`.

        CORRECTED-BY C07
        """
        main = _module_function(
            self.root, "examples/hospital_ocr/run_demo.py", "main"
        )
        counts = {
            name: len(_attribute_calls(main, {name}))
            for name in ("handle", "propose", "resolve")
        }
        self.assertEqual(counts, {"handle": 0, "propose": 5, "resolve": 2})

    def test_d19_the_walkthrough_promotes_its_function_set_immediately(self) -> None:
        """D19 — The walkthrough promotes its function set immediately after each artifact
        promotion, so Acts 2 and 3 answer through `resolve`. P2 measures that `resolve`
        fails `persisted-function-receipt` at the un-checkpointed Act-2 state and matches
        once the set is promoted, so the checkpoint MOVES rather than the assertion
        weakening.

        CORRECTED-BY C09
        """
        with _demo_module(self.root) as demo:
            events: list[tuple[str, int | bool]] = []
            verifications: list[object] = []
            real_checkpoint = demo.checkpoint_function
            real_resolve = demo.System.resolve
            real_verify = demo.System.verify_function

            def recording_checkpoint(system):
                document = real_checkpoint(system)
                events.append(("checkpoint", len(document.input_hashes)))
                return document

            def recording_resolve(system, *args, **kwargs):
                resolution = real_resolve(system, *args, **kwargs)
                events.append(
                    (
                        "resolve",
                        resolution.match is not None and resolution.match.matched,
                    )
                )
                return resolution

            def recording_verify(system, *args, **kwargs):
                verification = real_verify(system, *args, **kwargs)
                verifications.append(verification)
                return verification

            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(
                demo, "checkpoint_function", recording_checkpoint
            ), mock.patch.object(
                demo.System, "resolve", recording_resolve
            ), mock.patch.object(
                demo.System, "verify_function", recording_verify
            ):
                demo.main()

        self.assertEqual(
            events,
            [
                ("checkpoint", 1),
                ("resolve", True),
                ("checkpoint", 2),
                ("resolve", True),
            ],
        )
        self.assertEqual(len(verifications), 4)

    def test_d20_act_5_keeps_export_and_identity_and_loses_its_becomes_one(self) -> None:
        """D20 — Act 5 keeps export and identity and loses its "becomes one exportable
        function" framing, because the set is now promoted earlier. The demo teaches M3's
        post-trim lifecycle: propose, review, compile, verify, promote artifact, promote
        set, resolve.
        """
        path = "examples/hospital_ocr/run_demo.py"
        main = _module_function(self.root, path, "main")
        lifecycle = sorted(
            [
                (call.lineno, call.func.attr)
                for call in ast.walk(main)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr
                in {"propose", "review", "compile", "verify", "promote", "resolve"}
            ]
            + [
                (call.lineno, "checkpoint_function")
                for call in _calls(main, "checkpoint_function")
            ]
        )
        cursor = -1
        for name in (
            "propose",
            "review",
            "compile",
            "verify",
            "promote",
            "checkpoint_function",
            "resolve",
        ):
            candidates = [
                line for line, candidate in lifecycle if line > cursor and candidate == name
            ]
            self.assertTrue(candidates, f"demo omits lifecycle step {name!r}")
            cursor = min(candidates)

        result = _run_demo(self.root)
        self.assertEqual(result.returncode, 0, _result(result))
        # p58: the framing is the baseline's own act-5 heading, derived from its blob — a
        # retyped literal ("becomes", where the blob says "become") matched nothing either side.
        baseline = _run(
            ["git", "show", f"{BASELINE}:{path}"], cwd=self.root, root=self.root
        )
        self.assertEqual(baseline.returncode, 0, _result(baseline))
        headings = re.findall(r"=== Act 5: ([^=]+?) ===", baseline.stdout)
        self.assertEqual(len(headings), 1)
        self.assertIn("exportable function", headings[0])
        self.assertNotIn(headings[0], result.stdout)
        act_five = result.stdout.split("=== Act 5:", 1)[1].split(
            "=== Audit event trace ===", 1
        )[0]
        self.assertRegex(act_five, r"(?i)function hash")
        self.assertIn("Exported bundle:", act_five)

    def test_d21_the_demo_still_refuses_to_run_under_o_oo_and_its_assert(self) -> None:
        """D21 — The demo still refuses to run under `-O`/`-OO`, and its `assert` verdict count
        is re-derived rather than carried; the count moves with the act structure.
        """
        path = "examples/hospital_ocr/run_demo.py"
        # The refusal claim is MODULE-wide - every verdict in the demo is an `assert`,
        # and `-O` strips them wherever they sit. Counting inside `main` alone reads 33
        # against the module's 35 and cannot match the shipped pin.
        current_count = sum(
            isinstance(node, ast.Assert)
            for node in ast.walk(_tree(self.root, path))
        )
        baseline_count = sum(
            isinstance(node, ast.Assert)
            for node in ast.walk(_baseline_tree(self.root, path))
        )
        self.assertNotEqual(current_count, baseline_count)

        test_path = "tests/test_hospital_ocr_example.py"
        test_source = _source(self.root, test_path)
        refusal_test = _top_definition(
            self.root,
            test_path,
            "test_demo_refuses_to_run_where_python_removes_its_assertions",
        )
        refusal_segment = ast.get_source_segment(test_source, refusal_test)
        if refusal_segment is None:
            self.fail("cannot recover the optimization-refusal test source")
        self.assertRegex(refusal_segment, rf"\b{current_count}\b")

        for flag in ("-O", "-OO"):
            with self.subTest(flag=flag):
                result = _run_demo(self.root, flag)
                self.assertNotEqual(result.returncode, 0, _result(result))
                self.assertNotIn("All checks passed.", result.stdout)

    def test_d22_the_example_readme_s_text_transcript_block_is_regenerated(self) -> None:
        """D22 — The example README's `text` transcript block is regenerated from the demo's
        own output. Both dynamic-value masks and their occurrence counts move with the act
        structure, and
        `DemoTranscriptTests.test_demo_output_matches_the_pinned_readme_transcript` keeps
        asserting exactly one match per mask.

        CORRECTED-BY C05, C15
        """
        result = _run_demo(self.root)
        self.assertEqual(result.returncode, 0, _result(result))
        artifact_mask = re.compile(r"art_[0-9a-f]{32}")
        function_mask = re.compile(r"[0-9a-f]{64}")
        self.assertEqual(len(artifact_mask.findall(result.stdout)), 1)
        self.assertEqual(len(function_mask.findall(result.stdout)), 1)
        masked = artifact_mask.sub(
            "art_<hex>", function_mask.sub("<function-hash>", result.stdout)
        )
        blocks = _text_blocks(
            (self.root / "examples" / "hospital_ocr" / "README.md").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(len(blocks), 1)
        self.assertEqual(masked, blocks[0])

        frame = _run_test_methods(
            self.root,
            [
                (
                    "tests/test_hospital_ocr_example.py",
                    "test_demo_output_matches_the_pinned_readme_transcript",
                )
            ]
        )
        self.assertEqual(frame.returncode, 0, _result(frame))

    def test_d23_examples_hospital_ocr_readme_md_208_and_216_name_the(self) -> None:
        """D23 — `examples/hospital_ocr/README.md:208` and `:216` name the vanishing
        `request.resolved_by_artifact` event inside the pinned transcript. Both are
        rewritten by regeneration, never by hand. No shipped prose names an event kind the
        migrated demo no longer emits.

        CORRECTED-BY C07
        """
        paths = [
            self.root / "README.md",
            *sorted((self.root / "docs").glob("*.md")),
        ]
        paths.extend(sorted((self.root / "examples").glob("*/README.md")))
        offenders = {
            path.relative_to(self.root).as_posix(): [
                line_number
                for line_number, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), start=1
                )
                if "request.resolved_by_artifact" in line
            ]
            for path in paths
        }
        offenders = {path: lines for path, lines in offenders.items() if lines}
        self.assertEqual(offenders, {})

    def test_d24_tests_test_proposal_binding_battery_py_test_b30_and_the(self) -> None:
        """D24 — `tests/test_proposal_binding_battery.py::test_b30_...` and the `test_d03_...`
        payload pin stay RETAIN and stay green. They pin the `{"request_id": ...}` payload
        that P1 measures as the migration's sole attributable row difference, so retiring
        either would silently delete the record of that difference.

        CORRECTED-BY C15
        """
        targets = [
            (
                "tests/test_proposal_binding_battery.py",
                "test_b30_the_six_owned_event_payloads_are_2",
            ),
            (
                "tests/test_submission_battery.py",
                "test_d03_the_event_is_proposal_created_with",
            ),
        ]
        rows = {row["site"]: row for row in _census(self.root)["definitions"]}
        for path, name in targets:
            site = f"{path}::{name}"
            with self.subTest(site=site):
                self.assertEqual(rows[site]["verdict"], "RETAIN")
                self.assertEqual(
                    _lifecycle_count(_top_definition(self.root, path, name)),
                    rows[site]["sites"],
                )
        result = _run_test_methods(self.root, targets)
        self.assertEqual(result.returncode, 0, _result(result))

    def test_d25_m3_3_s_p06_byte_span_freeze_on_system_handle_stays_green(self) -> None:
        """D25 — M3.3's P06 byte-span freeze on `System.handle` stays green. The unit edits no
        production source, so the span must not move; the three slicing conventions (12,866
        B `1182130a2b3a`, 12,867 B `cd60036faf5c`, 12,862 B `c27e71b0b4c7`) are recorded
        here so a lens on the wrong row is checkable.

        CORRECTED-BY C10, C15

        RETIRED by M3.6a2 L26: the method is deleted, so the freeze moves onto `3b7769b`.
        The row LABELS travel with the figures, which is the subproperty this frame owns —
        a lens reading the wrong convention names its row rather than silently disagreeing.
        The peer-frame replay left with the retirement: `_test_id` reads the live tree, which
        L26 forbids in this closure, and L26 already runs all four frames itself.
        """
        stripped, kept, segment = _p06_handle_spans(self.root)
        measured = {
            "lineno..end_lineno, trailing newlines stripped": (
                len(stripped.encode()),
                hashlib.sha256(stripped.encode()).hexdigest()[:12],
            ),
            "lineno..end_lineno, newlines kept": (
                len(kept.encode()),
                hashlib.sha256(kept.encode()).hexdigest()[:12],
            ),
            "ast.get_source_segment": (
                len(segment.encode()),
                hashlib.sha256(segment.encode()).hexdigest()[:12],
            ),
        }
        self.assertEqual(
            measured,
            {
                "lineno..end_lineno, trailing newlines stripped": (
                    12_866,
                    "1182130a2b3a",
                ),
                "lineno..end_lineno, newlines kept": (12_867, "cd60036faf5c"),
                "ast.get_source_segment": (12_862, "c27e71b0b4c7"),
            },
        )
        self.assertEqual(len(set(measured.values())), 3)

    def test_d26_m3_5b_s_d01_pin_at_tests_test_cli_removal_battery_py_617(self) -> None:
        """D26 — M3.5b's D01 pin at `tests/test_cli_removal_battery.py:617`, asserting
        `System.handle` and `System.request_status` still ship as library methods, stays
        green.

        CORRECTED-BY C15
        """
        from cement_runtime import System

        self.assertTrue(callable(getattr(System, "handle", None)))
        self.assertTrue(callable(getattr(System, "request_status", None)))
        result = _run_test_methods(
            self.root,
            [
                (
                    "tests/test_cli_removal_battery.py",
                    "test_d01_m3_5b_ships_system_handle_and_system_request_status_as",
                )
            ]
        )
        self.assertEqual(result.returncode, 0, _result(result))

    def test_d27_m3_5b_s_d15a_six_module_byte_identity_freeze_stays_green(self) -> None:
        """D27 — M3.5b's D15a six-module byte-identity freeze stays green.

        CORRECTED-BY C15
        """
        result = _run_test_methods(
            self.root,
            [
                (
                    "tests/test_cli_removal_battery.py",
                    "test_d15a_the_six_runtime_modules_stay_byte_identical_to_their_3",
                )
            ]
        )
        self.assertEqual(result.returncode, 0, _result(result))

    def test_d28_gate_1_stays_green_at_every_commit_never_only_at_the_last(self) -> None:
        """D28 — Gate 1 stays green at every commit, never only at the last one. A migration
        that lands red and is repaired later forfeits the axis's own guarantee.

        This battery is the instrument, not part of what it measures: every checkout drops
        `tests/test_migration_battery.py` before the inner run. Keeping it turns D28 into its
        own subject — each battery-bearing revision re-enters this method, and the nesting
        alone exhausts the timeout.

        The range opens at `D28_START` (owner-ruled, p123): replays run on the full leg's
        Python, the latest line, and a revision whose own suite pins an older interpreter's
        behavior cannot pass there.
        """
        revision_result = _run(
            [
                "git",
                "rev-list",
                "--reverse",
                f"{D28_START}^..HEAD",
                "--",
                ".agent/decisions/m3u6a1-surgery.py",
                "tests",
                "examples",
                ":(exclude)tests/test_migration_battery.py",
            ],
            cwd=ROOT,
            root=ROOT,
        )
        self.assertEqual(revision_result.returncode, 0, _result(revision_result))
        revisions = revision_result.stdout.splitlines()
        self.assertTrue(revisions, "no migration commit exists after the opening commit")
        # Dropping this module hides it from the four frames in
        # `tests/test_lifecycle_removal_battery.py` that read it, which then error on a file the
        # replay itself removed. The inner run announces itself so those frames narrow to what
        # the checkout holds; `_environment` copies `os.environ`, so this reaches every one.
        os.environ["CEMENT_D28_INNER_REPLAY"] = "1"
        # p78: a revision whose content already replayed GREEN under this interpreter + lock is
        # served from that verdict; red is never recorded, so a red revision replays every run.
        replayed = 0
        try:
            for revision in revisions:
                with self.subTest(revision=revision):
                    key = _d28_content_key(ROOT, revision)
                    verdict = _d28_verdict(ROOT, key)
                    if verdict is not None:
                        self.assertGreaterEqual(verdict[0], 949)
                        continue
                    replayed += 1
                    with _detached_worktree(ROOT, revision) as tree:
                        (tree / "tests" / pathlib.Path(__file__).name).unlink(missing_ok=True)
                        result = _run(
                            [sys.executable, *D28_INNER],
                            cwd=tree,
                            root=tree,
                            timeout=D28_REPLAY_LIMIT,
                        )
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, _result(result))
                    ran = int(_required_match(r"(?m)^Ran (\d+) tests? in ", output).group(1))
                    self.assertGreaterEqual(ran, 949)
                    _d28_record(ROOT, key, ran=ran, summary=output.rstrip().splitlines()[-1])
        finally:
            os.environ.pop("CEMENT_D28_INNER_REPLAY", None)
            print(
                f"\nD28: {len(revisions)} revisions, {replayed} replayed, "
                f"{len(revisions) - replayed} from green verdicts",
                file=sys.stderr,
            )

    def test_d29_m3u6a1_premise_py_grades_its_two_premises_rather_than(self) -> None:
        """D29 — `m3u6a1-premise.py` grades its two premises rather than printing them: it
        names the findings it expects, reports `RESULT: PASS`, and exits nonzero on any
        divergence.

        CORRECTED-BY C19, C21
        """
        probe = self.root / ".agent" / "decisions" / "m3u6a1-premise.py"
        result = _run(
            [sys.executable, str(probe)],
            cwd=self.root,
            root=self.root,
            timeout=600,
        )
        self.assertEqual(result.returncode, 0, _result(result))
        self.assertIn("RESULT: PASS", result.stdout)
        self.assertIn(
            "FINDING P1 propose-matches-handle-after-identity-projection-except: "
            "['events.rows:row1.payload_json']",
            result.stdout,
        )
        self.assertIn("FINDING P2 resolve-matches-after-function-set-promotion: True", result.stdout)

        # The obligation is that the probe CAN fail. A copy with one expectation
        # perturbed must report FAIL and exit nonzero, or rc 0 carries no
        # information and recording it as a gate asserts a check that never ran.
        source = probe.read_text(encoding="utf-8")
        original = "EXPECTED_P2 = (True, False, True)"
        self.assertIn(original, source)
        with tempfile.TemporaryDirectory(prefix="cement-m3u6a1-d29-") as directory:
            mutant = pathlib.Path(directory) / "premise_mutant.py"
            mutant.write_text(
                source.replace(original, "EXPECTED_P2 = (True, True, True)"),
                encoding="utf-8",
            )
            mutated = _run(
                [sys.executable, str(mutant)],
                cwd=self.root,
                root=self.root,
                timeout=600,
            )
        self.assertEqual(mutated.returncode, 1, _result(mutated))
        self.assertIn("RESULT: FAIL", mutated.stdout)
        self.assertIn("P2-DRIFT", mutated.stdout)

    def test_d30_every_obligation_reads_the_closed_transition(self) -> None:
        """D30 — Every obligation here reads the CLOSED transition `6fb4d92` -> `dc4ab5e`, and
        only D28 reads the working tree.

        This battery grades what M3.6a1 DID. That question is settled and permanently
        answerable from two git objects, so an obligation aimed at the working tree asserts a
        claim with an expiry: it holds until some later unit legitimately edits the tree, then
        reddens correct code. Measured, not argued — all 29 non-D28 frames pass at `dc4ab5e`
        and 13 of them fail at M3.6a2's HEAD, and one (D15) was already failing on `main`
        because the ITERATE-phase `mercy-general` -> `example-hospital` rename moved an anchor
        the surgery script replays.

        D28 is the exception by subject: `gate 1 stays green at EVERY commit` is a standing
        property of the whole range and is meaningless read against a frozen endpoint.

        The frame census is total ONLY while no helper and no module constant carries the
        working tree implicitly, so that half is asserted first: a `root=ROOT` default or a
        `ROOT`-derived constant lets a frame reach the tree without naming it, and the census
        then reports exactly like a converted battery.

        `ROOT` alone is NOT the whole predicate, because a token census forbids a SPELLING
        rather than a capability. This module reaches the tree through exactly three handles
        and each is pinned below: `ROOT`; `__file__`, which is what `ROOT` is built from and
        which a frame can navigate without ever naming `ROOT`; and an inherited working
        directory, closed structurally because `subprocess.run` has ONE call site, inside
        `_run`, whose `cwd` and `root` carry no defaults. `SELF_READERS` holds the frames that
        may touch `__file__` — D28 takes this module's NAME to drop it from each replayed
        worktree, and D30 reads its own source because a census of the frames that will
        actually run cannot come from a frozen copy. Both allowlists are checked in REVERSE, so
        a converted frame cannot be parked on either.

        Seeds that red this: pass `ROOT` in any frame off `WORKING_TREE_READERS`; give any
        helper a `ROOT` default; name `__file__` in any frame off `SELF_READERS`; add a second
        `subprocess.run` call site; give `_run` a `cwd` or `root` default; put a name on either
        allowlist that this module does not define.
        """
        source = pathlib.Path(__file__).read_text(encoding="utf-8")
        module = ast.parse(source)

        def names(node: ast.AST, symbol: str) -> bool:
            return any(
                isinstance(item, ast.Name) and item.id == symbol for item in ast.walk(node)
            )

        # Handles 1 and 2, module level: no helper and no constant may carry a tree handle, or a
        # frame reaches the tree without naming anything the frame census can see. `ROOT` itself
        # is the one permitted derivation, and it is what makes `__file__` a handle at all.
        for symbol in ("ROOT", "__file__"):
            with self.subTest(handle=symbol):
                implicit = sorted(
                    node.name
                    for node in module.body
                    if isinstance(node, ast.FunctionDef) and names(node, symbol)
                )
                self.assertEqual(implicit, [])
                derived = sorted(
                    target.id
                    for node in module.body
                    if isinstance(node, ast.Assign)
                    for target in node.targets
                    if isinstance(target, ast.Name)
                    and target.id != "ROOT"
                    and names(node.value, symbol)
                )
                self.assertEqual(derived, [])
        body = next(
            node
            for node in module.body
            if isinstance(node, ast.ClassDef) and node.name == "MigrationBatteryTests"
        ).body
        frames = [
            node
            for node in body
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        ]
        # Anti-collapse floor: a census over an empty frame list reports exactly like a
        # census over a converted one.
        self.assertGreaterEqual(len(frames), 30)
        by_name = {node.name: node for node in frames}
        # Handles 1 and 2, frame level. Each handle carries its own allowlist and each allowlist
        # is checked in REVERSE: every name on it must exist AND must really use that handle, so
        # a converted frame cannot be parked there.
        for symbol, allowed in (("ROOT", WORKING_TREE_READERS), ("__file__", SELF_READERS)):
            with self.subTest(handle=symbol):
                self.assertEqual(
                    sorted(
                        node.name
                        for node in frames
                        if node.name not in allowed and names(node, symbol)
                    ),
                    [],
                )
                for name in sorted(allowed):
                    with self.subTest(allowed=name):
                        self.assertIn(name, by_name)
                        self.assertTrue(
                            names(by_name[name], symbol),
                            f"{name} no longer reads {symbol}; drop it from the allowlist",
                        )
        # Handle 3, an inherited working directory. Closed structurally rather than by census:
        # `subprocess.run` has ONE call site, it sits inside `_run`, and `_run` gives `cwd` and
        # `root` no defaults, so no frame can spawn a process rooted at the runner's own cwd.
        run_sites = [
            node
            for node in ast.walk(module)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ]
        self.assertEqual(len(run_sites), 1)
        runner = next(
            node
            for node in module.body
            if isinstance(node, ast.FunctionDef) and node.name == "_run"
        )
        self.assertLess(runner.lineno, run_sites[0].lineno)
        self.assertGreaterEqual(runner.end_lineno or 0, run_sites[0].lineno)
        defaults = dict(
            zip(
                (argument.arg for argument in runner.args.kwonlyargs),
                runner.args.kw_defaults,
            )
        )
        for required in ("cwd", "root"):
            with self.subTest(parameter=required):
                self.assertIn(required, defaults)
                self.assertIsNone(defaults[required])


# D28's first revision (p123, owner-ruled): `99f260a` gave the CLI its own invalid-choice
# wording, and every earlier revision pins argparse's, to which 3.15 appends `maybe you meant`
# (V18 + D14 at `e7137f3` on 3.15.1: `FAILED (failures=2)`). The 77 revisions before it hold
# green verdicts on the 3.13 full leg (run 39962224658: all 81 range revisions green).
D28_START = "99f260a"
D28_VERDICT_FORMAT = "cement-d28-verdict-v1"
# Bounds a hung replay, never a slow host: the newest suite took 713 s at a 1-minute load of 16-20
# on 8 CPUs, against 172 s on a quiet CI runner (p154).
D28_REPLAY_LIMIT = 1800
# The inner run, verbatim: it is part of what a verdict proved, so it is part of the key.
D28_INNER = ("-m", "unittest", "discover", "-s", "tests", "-t", ".")


def _d28_store(root: pathlib.Path) -> pathlib.Path:
    """Verdicts live in the common git dir: shared by every worktree, tracked by none."""

    common = _run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root, root=root
    )
    if common.returncode != 0:
        raise AssertionError(_result(common))
    return pathlib.Path(common.stdout.strip()) / "cement-d28-verdicts"


def _d28_content_key(root: pathlib.Path, revision: str) -> dict[str, str]:
    import sqlite3

    tree = _run(["git", "rev-parse", f"{revision}^{{tree}}"], cwd=root, root=root)
    if tree.returncode != 0:
        raise AssertionError(_result(tree))
    return {
        "tree": tree.stdout.strip(),
        "inner": " ".join(D28_INNER),
        "python": sys.version,
        "implementation": sys.implementation.name,
        "platform": sys.platform,
        "sqlite": sqlite3.sqlite_version,
        "lock": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
    }


def _d28_verdict_path(root: pathlib.Path, key: dict[str, str]) -> pathlib.Path:
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode("utf-8")).hexdigest()
    return _d28_store(root) / f"{digest}.json"


def _d28_verdict(root: pathlib.Path, key: dict[str, str]) -> tuple[int, str] | None:
    """The `(ran, summary)` of a green replay under exactly this key; anything else replays."""

    try:
        record = json.loads(_d28_verdict_path(root, key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(record, dict)
        or record.get("format") != D28_VERDICT_FORMAT
        or record.get("key") != key
        or type(record.get("ran")) is not int
        or type(record.get("summary")) is not str
    ):
        return None
    return record["ran"], record["summary"]


def _d28_record(root: pathlib.Path, key: dict[str, str], *, ran: int, summary: str) -> None:
    """Record one GREEN replay; D28 calls this only after both of its replay assertions."""

    path = _d28_verdict_path(root, key)
    path.parent.mkdir(exist_ok=True)
    text = json.dumps(
        {"format": D28_VERDICT_FORMAT, "key": key, "ran": ran, "summary": summary},
        sort_keys=True,
    )
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    os.replace(temporary, path)


class D28VerdictCacheTests(unittest.TestCase):
    """p78: D28 serves a revision from a GREEN verdict keyed on its content, else replays it.

    A committed tree never changes, so a replay already proven green under the same interpreter
    and lock proves nothing new. Red is never recorded, so a red revision replays on every run.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="cement-d28-cache-")
        self.addCleanup(directory.cleanup)
        self.repo = pathlib.Path(directory.name) / "repo"
        self.repo.mkdir()
        for command in (
            ["git", "init", "-q"],
            ["git", "config", "user.email", "d28@example.invalid"],
            ["git", "config", "user.name", "d28"],
        ):
            self.assertEqual(_run(command, cwd=self.repo, root=self.repo).returncode, 0)
        (self.repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        self.first = self._commit("a.txt", "one\n")
        self.second = self._commit("a.txt", "two\n")

    def _commit(self, name: str, text: str) -> str:
        (self.repo / name).write_text(text, encoding="utf-8")
        for command in (["git", "add", "-A"], ["git", "commit", "-q", "-m", name]):
            self.assertEqual(_run(command, cwd=self.repo, root=self.repo).returncode, 0)
        head = _run(["git", "rev-parse", "HEAD"], cwd=self.repo, root=self.repo)
        return head.stdout.strip()

    def test_the_key_tracks_tree_interpreter_sqlite_and_lock(self) -> None:
        key = _d28_content_key(self.repo, self.first)
        self.assertEqual(key, _d28_content_key(self.repo, self.first))
        self.assertNotEqual(key, _d28_content_key(self.repo, self.second))
        tree = _run(
            ["git", "rev-parse", f"{self.first}^{{tree}}"], cwd=self.repo, root=self.repo
        )
        self.assertEqual(key["tree"], tree.stdout.strip())
        with mock.patch.object(sys, "version", sys.version + " (other build)"):
            self.assertNotEqual(key, _d28_content_key(self.repo, self.first))
        with mock.patch("sqlite3.sqlite_version", "0.0.0"):
            self.assertNotEqual(key, _d28_content_key(self.repo, self.first))
        (self.repo / "uv.lock").write_text("version = 2\n", encoding="utf-8")
        self.assertNotEqual(key, _d28_content_key(self.repo, self.first))

    def test_a_green_record_round_trips_and_nothing_else_is_served(self) -> None:
        key = _d28_content_key(self.repo, self.first)
        self.assertIsNone(_d28_verdict(self.repo, key))
        _d28_record(self.repo, key, ran=1000, summary="OK (skipped=1)")
        self.assertEqual(_d28_verdict(self.repo, key), (1000, "OK (skipped=1)"))
        other = _d28_content_key(self.repo, self.second)
        self.assertIsNone(_d28_verdict(self.repo, other))
        store = _d28_store(self.repo)
        self.assertEqual(sorted(path.suffix for path in store.iterdir()), [".json"])

    def test_a_damaged_or_foreign_record_replays_instead_of_passing(self) -> None:
        key = _d28_content_key(self.repo, self.first)
        _d28_record(self.repo, key, ran=1000, summary="OK")
        (path,) = _d28_store(self.repo).iterdir()
        damaged = {
            "corrupt": "{",
            "format": json.dumps({**json.loads(path.read_text()), "format": "other"}),
            "key": json.dumps({**json.loads(path.read_text()), "key": {**key, "tree": "0" * 40}}),
            "ran": json.dumps({**json.loads(path.read_text()), "ran": "1000"}),
        }
        original = path.read_text(encoding="utf-8")
        for name, text in damaged.items():
            with self.subTest(damage=name):
                path.write_text(text, encoding="utf-8")
                self.assertIsNone(_d28_verdict(self.repo, key))
        path.write_text(original, encoding="utf-8")
        self.assertEqual(_d28_verdict(self.repo, key), (1000, "OK"))

    def test_the_store_sits_in_the_common_git_dir_outside_every_tree(self) -> None:
        store = _d28_store(self.repo)
        common = _run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=self.repo,
            root=self.repo,
        )
        self.assertEqual(store.parent, pathlib.Path(common.stdout.strip()))
        status = _run(["git", "status", "--porcelain"], cwd=self.repo, root=self.repo)
        self.assertEqual(status.stdout, "")

    def test_d28_records_only_after_both_of_its_assertions(self) -> None:
        import inspect
        import textwrap

        source = textwrap.dedent(inspect.getsource(MigrationBatteryTests))
        frame = next(
            node
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.FunctionDef)
            and node.name == "test_d28_gate_1_stays_green_at_every_commit_never_only_at_the_last"
        )
        lines = {
            name: [call.lineno for call in _calls(frame, name)]
            for name in ("_d28_record", "_d28_verdict", "_detached_worktree")
        }
        asserts = sorted(
            call.lineno
            for call in ast.walk(frame)
            if isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr in {"assertEqual", "assertGreaterEqual"}
        )
        self.assertEqual(len(lines["_d28_record"]), 1)
        self.assertEqual(len(lines["_d28_verdict"]), 1)
        self.assertEqual(len(lines["_detached_worktree"]), 1)
        replay_asserts = [line for line in asserts if line > lines["_detached_worktree"][0]]
        self.assertGreaterEqual(len(replay_asserts), 2)
        self.assertGreater(lines["_d28_record"][0], max(replay_asserts[:2]))


# p55: every detached worktree lives under one run-scoped directory inside the git common dir (shared
# by every worktree, inside none, so no tree census sees it). Its owner holds a flock on it until it
# exits; a run that dies before its `finally` leaves the directory + its registration behind, unlocked,
# and the next run (or `--clean`) removes it. A lock, never the PID: a run in the gate image shares the
# clone with the host's runs and sees none of their PIDs.
def _worktree_runs(root: pathlib.Path) -> pathlib.Path:
    common = _run(["git", "rev-parse", "--git-common-dir"], cwd=root, root=root)
    if common.returncode != 0:
        raise AssertionError(_result(common))
    return (root / common.stdout.strip()).resolve() / "cement-test-worktrees"


def _lock_run(run: pathlib.Path) -> int | None:
    """An fd holding `run`'s lock (close it = release), or None while another process holds it."""

    try:
        lock = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        return None
    return lock


def _clean_stale_worktrees(root: pathlib.Path) -> list[pathlib.Path]:
    removed: list[pathlib.Path] = []
    runs = _worktree_runs(root)
    for run in sorted(runs.glob("*-*")) if runs.is_dir() else []:
        lock = _lock_run(run)
        if lock is None:
            continue
        try:
            for tree in run.iterdir():
                _run(["git", "worktree", "remove", "--force", str(tree)], cwd=root, root=root)
            shutil.rmtree(run, ignore_errors=True)
            removed.append(run)
        finally:
            os.close(lock)
    pruned = _run(["git", "worktree", "prune"], cwd=root, root=root)
    if pruned.returncode != 0:
        raise AssertionError(_result(pruned))
    return removed


@contextlib.contextmanager
def _run_scoped_directory(root: pathlib.Path) -> Iterator[pathlib.Path]:
    _clean_stale_worktrees(root)
    runs = _worktree_runs(root)
    runs.mkdir(parents=True, exist_ok=True)
    while True:
        directory = pathlib.Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=runs))
        lock = _lock_run(directory)
        if lock is not None and directory.is_dir():
            break
        # A cleaner took the directory between its creation and its lock.
        if lock is not None:
            os.close(lock)
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)
        os.close(lock)


class WorktreeOrphanTests(unittest.TestCase):
    """p55: a run killed before `_detached_worktree`'s `finally` leaves no orphan behind it."""

    KILLED_CHILD = """
import os, pathlib, signal, sys
sys.path.insert(0, sys.argv[1])
from tests import test_migration_battery as battery
with battery._detached_worktree(pathlib.Path(sys.argv[1]), battery.BASELINE) as tree:
    print(tree, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)
"""

    # Mid-checkout: the registration and the directory exist, the checkout never finished.
    KILLED_MID_CHECKOUT = """
import os, pathlib, signal, sys
sys.path.insert(0, sys.argv[1])
from tests import test_migration_battery as battery
real = battery._run
def interrupted(command, **keywords):
    if command[:3] == ["git", "worktree", "add"]:
        real([*command[:4], "--no-checkout", *command[4:]], **keywords)
        print(command[4], flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    return real(command, **keywords)
battery._run = interrupted
with battery._detached_worktree(pathlib.Path(sys.argv[1]), battery.BASELINE):
    pass
"""

    LIVE_CHILD = """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
from tests import test_migration_battery as battery
with battery._run_scoped_directory(pathlib.Path(sys.argv[1])) as directory:
    print(directory, flush=True)
    sys.stdin.read()
"""

    def worktrees(self) -> set[str]:
        listed = _run(["git", "worktree", "list", "--porcelain"], cwd=ROOT, root=ROOT)
        self.assertEqual(listed.returncode, 0, _result(listed))
        return {line[len("worktree "):] for line in listed.stdout.splitlines() if line.startswith("worktree ")}

    def killed_run(self, child_source: str = KILLED_CHILD) -> pathlib.Path:
        before = self.worktrees()
        child = _run([sys.executable, "-c", child_source, str(ROOT)], cwd=ROOT, root=ROOT)
        self.assertEqual(child.returncode, -9, _result(child))
        orphan = pathlib.Path(child.stdout.strip())
        self.assertTrue(orphan.is_dir())
        self.assertEqual(self.worktrees() - before, {str(orphan)})
        return orphan

    def test_the_next_run_removes_a_killed_run_s_worktree(self) -> None:
        before = self.worktrees()
        orphan = self.killed_run()
        with _detached_worktree(ROOT, BASELINE) as tree:
            self.assertTrue(tree.is_dir())
        self.assertEqual(self.worktrees(), before - {str(orphan)})
        self.assertFalse(orphan.exists())
        self.assertFalse(orphan.parent.exists())

    def test_the_next_run_removes_a_run_killed_mid_checkout(self) -> None:
        before = self.worktrees()
        orphan = self.killed_run(self.KILLED_MID_CHECKOUT)
        self.assertEqual(list(orphan.iterdir()), [pathlib.Path(orphan, ".git")])
        with _detached_worktree(ROOT, BASELINE):
            pass
        self.assertEqual(self.worktrees(), before)
        self.assertFalse(orphan.parent.exists())

    def test_a_live_run_in_another_pid_namespace_keeps_its_directory(self) -> None:
        # The gate image: its processes share the clone with the host's and see none of its PIDs.
        child = subprocess.Popen(
            [sys.executable, "-c", self.LIVE_CHILD, str(ROOT)],
            cwd=ROOT,
            env=_environment(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert child.stdout is not None
        try:
            run = pathlib.Path(child.stdout.readline().strip())
            self.assertTrue(run.is_dir())
            with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
                removed = _clean_stale_worktrees(ROOT)
            self.assertNotIn(run, removed)
            self.assertTrue(run.is_dir())
        finally:
            child.communicate(timeout=60)
        self.assertEqual(child.returncode, 0)
        self.assertFalse(run.exists())

    def test_clean_reports_and_removes_a_killed_run_s_worktree(self) -> None:
        before = self.worktrees()
        orphan = self.killed_run()
        cleaned = _run(
            [sys.executable, "-m", "tests.test_migration_battery", "--clean"], cwd=ROOT, root=ROOT
        )
        self.assertEqual(cleaned.returncode, 0, _result(cleaned))
        self.assertIn(str(orphan.parent), cleaned.stdout)
        self.assertEqual(self.worktrees(), before)
        self.assertFalse(orphan.parent.exists())


if __name__ == "__main__":
    if sys.argv[1:] == ["--clean"]:
        for run in _clean_stale_worktrees(ROOT):
            print(f"removed {run}")
    else:
        unittest.main()
