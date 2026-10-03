"""Prove that a candidate forecaster is a pure move of the reference monolith.

    python proof_verify.py --reference REF.py --shim caiso_dam_estimator.py [--package caiso_dam]
    python proof_verify.py --self-test

The candidate is the root script (the shim) plus, with `--package`, every module directly
under that directory. The verifier prints `OK` and exits 0 when all of these hold:

1. every top-level function of the reference exists exactly once among the candidate modules,
   with an equal AST and identical source text;
2. every top-level assignment of the reference exists exactly once, with an equal AST and
   identical source text (a tuple assignment moves as one statement);
3. the one top-level statement that is neither (`SESSION.headers.update({...})`) exists exactly
   once, in the module that defines `SESSION`;
4. a package module holds nothing else at top level except a docstring,
   `from __future__ import annotations` and imports, and imports nothing from the shim;
   `__init__.py` holds a docstring only;
5. the shim keeps the reference's module docstring and its import block, ends with the
   `if __name__ == "__main__": sys.exit(main())` block, and exports every moved name as the
   same object its defining module binds (checked by importing it);
6. `__file__` occurs nowhere under the package (every path stays relative to the cwd);
7. the binding rule: for every moved function and every global name its code loads (nested
   code objects included), the function's module binds that name to the object the shim
   exports (a moved name) or to the object the reference module binds (an import). Identical
   bodies with identical bindings behave the same on every path, including the network paths
   no offline run reaches: `import time` rewritten as `from datetime import time` in the module
   that calls `time.sleep` passes the offline differential and fails only in the retry branch.

Before the split the candidate is the monolith itself and every rule holds trivially; the
rules were written so that intermediate states (some names moved, some not) are judged the
same way. Standard library only, so it runs in the environment of the issue path.
"""

from __future__ import annotations

import argparse
import ast
import dis
import importlib.util
import json
import subprocess
import sys
import tempfile
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REFERENCE = HERE / "reference" / "caiso_dam_estimator_9fd8376.py"
FUTURE_IMPORT = "from __future__ import annotations"
LOAD_OPS = {"LOAD_GLOBAL", "LOAD_NAME", "LOAD_FROM_DICT_OR_GLOBALS"}


class Inventory:
    """The top-level statements of one module, keyed by the names they define."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.source = self.path.read_text()
        self.tree = ast.parse(self.source, filename=str(self.path))
        self.functions: dict[str, ast.FunctionDef] = {}
        self.assigns: dict[tuple[str, ...], ast.Assign] = {}
        self.statements: list[ast.Expr] = []
        self.imports: list[ast.stmt] = []
        self.others: list[ast.stmt] = []
        self.docstring = ast.get_docstring(self.tree, clean=False)
        body = self.tree.body
        if body and _is_docstring(body[0]):
            body = body[1:]
        for node in body:
            if isinstance(node, ast.FunctionDef):
                self.functions.setdefault(node.name, node)
                if self.functions[node.name] is not node:
                    self.others.append(node)
            elif isinstance(node, ast.Assign):
                self.assigns[_targets(node)] = node
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self.imports.append(node)
            elif isinstance(node, ast.Expr):
                self.statements.append(node)
            else:
                self.others.append(node)

    def text(self, node: ast.AST) -> str:
        return ast.get_source_segment(self.source, node) or ""

    def import_names(self) -> dict[str, ast.stmt]:
        names = {}
        for node in self.imports:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                names[bound] = node
        return names


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _targets(node: ast.Assign) -> tuple[str, ...]:
    out = []
    for target in node.targets:
        for leaf in ast.walk(target):
            if isinstance(leaf, ast.Name):
                out.append(leaf.id)
    return tuple(out)


def _root_name(node: ast.Expr) -> str | None:
    expr = node.value
    while isinstance(expr, (ast.Call, ast.Attribute)):
        expr = expr.func if isinstance(expr, ast.Call) else expr.value
    return expr.id if isinstance(expr, ast.Name) else None


def _dump(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _collect_candidates(shim: Path, package: Path | None) -> list[Inventory]:
    candidates = [Inventory(shim)]
    if package is not None:
        for path in sorted(package.glob("*.py")):
            if path.name != "__init__.py":
                candidates.append(Inventory(path))
    return candidates


def static_checks(reference: Inventory, shim: Path, package: Path | None) -> list[str]:
    problems: list[str] = []
    candidates = _collect_candidates(shim, package)
    shim_inv = candidates[0]
    rel = {
        inv.path: (inv.path.name if inv.path == shim else f"{package.name}/{inv.path.name}")
        for inv in candidates
    }
    moved_functions = set(reference.functions)
    moved_assigns = set(reference.assigns)
    moved_names = moved_functions | {n for key in moved_assigns for n in key}

    # 1. functions: exactly once, equal AST, identical text
    for name, ref_node in reference.functions.items():
        holders = [inv for inv in candidates if name in inv.functions]
        if len(holders) != 1:
            where = [rel[inv.path] for inv in holders] or ["nowhere"]
            problems.append(f"function {name}: defined {len(holders)} times ({', '.join(where)})")
            continue
        inv = holders[0]
        node = inv.functions[name]
        if _dump(node) != _dump(ref_node):
            problems.append(f"function {name}: body differs from the reference in {rel[inv.path]}")
        elif inv.text(node) != reference.text(ref_node):
            problems.append(f"function {name}: source text differs in {rel[inv.path]}")

    # 2. assignments: exactly once, equal AST, identical text
    for key, ref_node in reference.assigns.items():
        label = ", ".join(key)
        holders = [inv for inv in candidates for k in inv.assigns if set(k) & set(key)]
        if len(holders) != 1 or key not in holders[0].assigns:
            where = [rel[inv.path] for inv in holders] or ["nowhere"]
            problems.append(f"constant {label}: assigned {len(holders)} times ({', '.join(where)})")
            continue
        inv = holders[0]
        node = inv.assigns[key]
        if _dump(node) != _dump(ref_node):
            problems.append(
                f"constant {label}: value differs from the reference in {rel[inv.path]}"
            )
        elif inv.text(node) != reference.text(ref_node):
            problems.append(f"constant {label}: source text differs in {rel[inv.path]}")

    # 3. the remaining top-level statements: once, next to the name they act on
    for ref_stmt in reference.statements:
        root = _root_name(ref_stmt)
        holders = [inv for inv in candidates for s in inv.statements if _dump(s) == _dump(ref_stmt)]
        label = reference.text(ref_stmt).splitlines()[0]
        if len(holders) != 1:
            problems.append(f"statement `{label}`: found {len(holders)} times, expected once")
        elif root is not None and not any(root in k for k in holders[0].assigns):
            problems.append(
                f"statement `{label}`: sits in {rel[holders[0].path]}, which does not define {root}"
            )

    # 4. nothing else at top level; package modules import nothing from the shim
    for inv in candidates:
        extra = [n for n in inv.functions.values() if n.name not in moved_functions]
        extra += [n for k, n in inv.assigns.items() if not set(k) <= moved_names]
        extra += [
            s for s in inv.statements if not any(_dump(s) == _dump(r) for r in reference.statements)
        ]
        extra += inv.others
        if inv is shim_inv and extra and _dump(extra[-1]) == _dump(reference.tree.body[-1]):
            extra = extra[:-1]  # the main block, checked under 5
        for node in extra:
            problems.append(
                f"{rel[inv.path]}:{node.lineno}: extra top-level statement "
                f"`{inv.text(node).splitlines()[0]}`"
            )
        if inv is not shim_inv:
            for node in inv.imports:
                modules = (
                    [node.module or ""]
                    if isinstance(node, ast.ImportFrom)
                    else [a.name for a in node.names]
                )
                if any(m.split(".")[0] == shim.stem for m in modules):
                    problems.append(f"{rel[inv.path]}:{node.lineno}: imports the shim {shim.stem}")
    if package is not None:
        init = package / "__init__.py"
        if not init.is_file():
            problems.append(f"{package.name}/__init__.py is missing")
        else:
            body = ast.parse(init.read_text()).body
            if not (len(body) == 1 and _is_docstring(body[0])):
                problems.append(f"{package.name}/__init__.py must hold a docstring only")
        # 6. no __file__ under the package
        for path in sorted(package.rglob("*.py")):
            if "__file__" in path.read_text():
                problems.append(f"{package.name}/{path.relative_to(package)}: uses __file__")

    # 5. the shim: docstring, import block, main block (the exports are checked dynamically)
    if shim_inv.docstring != reference.docstring:
        problems.append("shim: module docstring differs from the reference")
    ref_imports = {k: _dump(v) for k, v in reference.import_names().items()}
    shim_imports = {k: _dump(v) for k, v in shim_inv.import_names().items()}
    for name, dumped in ref_imports.items():
        if shim_imports.get(name) != dumped:
            problems.append(f"shim: import of {name} missing or changed")
    last = shim_inv.tree.body[-1] if shim_inv.tree.body else None
    if last is None or _dump(last) != _dump(reference.tree.body[-1]):
        problems.append('shim: must end with `if __name__ == "__main__": sys.exit(main())`')
    return problems


# ---------------------------------------------------------------------------
# Dynamic checks, run in a fresh interpreter: export identity and the binding rule
# ---------------------------------------------------------------------------


def _load_by_path(name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _global_loads(code: types.CodeType) -> set[str]:
    names = set()
    for instruction in dis.get_instructions(code):
        if instruction.opname in LOAD_OPS:
            names.add(instruction.argval)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _global_loads(const)
    return names


def dynamic_checks(reference_path: Path, shim: Path, package: Path | None) -> dict:
    """Load the reference under a private name and the shim under its own, then compare
    objects by identity: modules, classes and functions are singletons."""
    reference_inv = Inventory(reference_path)
    moved_functions = set(reference_inv.functions)
    moved_names = moved_functions | {n for key in reference_inv.assigns for n in key}
    defined_in = {}
    if package is not None:
        for path in sorted(package.glob("*.py")):
            if path.name == "__init__.py":
                continue
            inv = Inventory(path)
            for name in list(inv.functions) + [n for key in inv.assigns for n in key]:
                defined_in[name] = f"{package.name}.{path.stem}"

    reference = _load_by_path("_proof_reference", reference_path)
    sys.path.insert(0, str(shim.parent))
    shim_module = _load_by_path(shim.stem, shim)

    problems, bindings = [], 0
    for name in sorted(moved_names):
        if not hasattr(shim_module, name):
            problems.append(f"shim: does not export {name}")
            continue
        owner = defined_in.get(name)
        if owner is not None:
            module = sys.modules.get(owner)
            if module is None or getattr(shim_module, name) is not getattr(module, name, None):
                problems.append(f"shim: {name} is not the object defined in {owner}")
    for name in reference_inv.import_names():
        if getattr(shim_module, name, None) is not reference.__dict__.get(name):
            problems.append(f"shim: {name} is not bound to what the reference imports")

    for name in sorted(moved_functions):
        f_ref = getattr(reference, name)
        f_new = getattr(shim_module, name, None)
        if not isinstance(f_ref, types.FunctionType) or not isinstance(f_new, types.FunctionType):
            continue
        for g in sorted(_global_loads(f_ref.__code__)):
            if g not in reference.__dict__:
                continue  # a builtin
            bindings += 1
            want = getattr(shim_module, g, None) if g in moved_names else reference.__dict__[g]
            actual = f_new.__globals__.get(g, None)
            if actual is not want:
                problems.append(
                    f"binding: {f_new.__module__}.{name} resolves {g!r} to "
                    f"{actual!r}, reference binds {reference.__dict__[g]!r}"
                )
    return {"problems": problems, "bindings": bindings}


def verify(reference_path: Path, shim: Path, package: Path | None) -> tuple[list[str], dict]:
    reference = Inventory(reference_path)
    problems = static_checks(reference, shim, package)
    counts = {
        "functions": len(reference.functions),
        "constants": sum(len(k) for k in reference.assigns),
        "statements": len(reference.statements),
        "bindings": 0,
    }
    if problems:
        return problems, counts
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--dynamic",
        "--reference",
        str(reference_path),
        "--shim",
        str(shim),
    ]
    if package is not None:
        cmd += ["--package", str(package)]
    run = subprocess.run(cmd, capture_output=True, text=True)
    if run.returncode != 0:
        tail = run.stderr.strip().splitlines()[-3:]
        return [f"dynamic check failed to run: {' | '.join(tail)}"], counts
    result = json.loads(run.stdout)
    counts["bindings"] = result["bindings"]
    return result["problems"], counts


def _mutations(reference_path: Path) -> list[tuple[str, str, str]]:
    """(label, old, new) textual edits that each must change the reference."""
    return [
        ("one constant changed", "OASIS_CHUNK_DAYS = 25", "OASIS_CHUNK_DAYS = 26"),
        ("one function body edited", 'index_label="ts_utc"', 'index_label="ts"'),
        (
            "one function missing",
            "def load_cache(path: Path) -> pd.DataFrame | None:\n"
            '    """Public alias used by battery_sim.py (library consumers)."""\n'
            "    return _load_cache(path)\n\n\n",
            "",
        ),
        (
            "`import time` rewritten as `from datetime import time`",
            "import time\n",
            "from datetime import time\n",
        ),
    ]


def self_test(reference_path: Path) -> int:
    """The reference against itself (OK) and against four mutated copies (FAIL each)."""
    source = reference_path.read_text()
    expected = ["OK", "FAIL", "FAIL", "FAIL", "FAIL"]
    verdicts = []
    with tempfile.TemporaryDirectory(prefix="proof-self-test-") as tmp:
        cases = [("identical copy", source)]
        for label, old, new in _mutations(reference_path):
            if source.count(old) < 1:
                raise SystemExit(f"self-test: mutation {label!r} does not apply to the reference")
            cases.append((label, source.replace(old, new, 1)))
        for i, (label, text) in enumerate(cases):
            case_dir = Path(tmp) / f"case{i}"
            case_dir.mkdir()
            shim = case_dir / "caiso_dam_estimator.py"
            shim.write_text(text)
            problems, _ = verify(reference_path, shim, None)
            verdict = "FAIL" if problems else "OK"
            verdicts.append(verdict)
            detail = f" ({problems[0]})" if problems else ""
            print(f"self-test: {label} -> {verdict}{detail}")
    if verdicts != expected:
        print(f"self-test FAILED: verdicts {verdicts}, expected {expected}")
        return 1
    print("self-test OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--shim", type=Path, help="the root script of the candidate")
    parser.add_argument(
        "--package",
        type=Path,
        default=None,
        help="the package directory of the candidate, when it exists",
    )
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--dynamic", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test(args.reference.resolve())
    if args.shim is None:
        parser.error("--shim is required")
    shim = args.shim.resolve()
    package = args.package.resolve() if args.package is not None else None
    if args.dynamic:
        print(json.dumps(dynamic_checks(args.reference.resolve(), shim, package)))
        return 0
    problems, counts = verify(args.reference.resolve(), shim, package)
    if problems:
        for problem in problems:
            print(f"FAIL: {problem}")
        return 1
    print(
        f"OK: {counts['functions']} functions, {counts['constants']} constants, "
        f"{counts['statements']} statement, {counts['bindings']} bindings"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
