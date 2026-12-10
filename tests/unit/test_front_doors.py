"""
test_front_doors.py
Unit tests for the package structure: code outside data, strategies and watchlist imports only their front doors,
and every package and entry point imports from scratch without an import loop
"""

#Standard Library
import ast
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys

#Third Party Libraries
import pytest

#Local Imports
from tests.unit.src_modules import SRC, packages

FRONT_DOOR_PACKAGES = ("data", "strategies", "watchlist")
ENTRY_POINTS = ("main", "fill_stream", "watchdog")

def import_fresh(name: str, src: Path) -> str | None:
    """Import one module in a new Python started in src; return "name: the error's last line" when it fails"""
    result = subprocess.run([sys.executable, "-c", f"import {name}"], capture_output=True, text=True, cwd=src,
                            timeout=120)
    if result.returncode == 0:
        return None
    return f"{name}: {(result.stderr.strip().splitlines() or ['no error text'])[-1]}"

def import_each_fresh(names: list, src: Path = SRC) -> list:
    """Import each module in its own new Python, side by side, so no import can hide another's loop; return the
    failures in the order given"""
    with ThreadPoolExecutor() as pool:
        return [failure for failure in pool.map(lambda name: import_fresh(name, src), names) if failure]

def is_module(src: Path, name: str) -> bool:
    """Return whether a dotted name is a module file or package under src/, matching case even where the disk
    doesn't, so a constant like TIME_FRAMES isn't taken for time_frames.py"""
    *folders, last = name.split(".")
    folder = src.joinpath(*folders)
    if not folder.is_dir():
        return False
    entries = {entry.name for entry in folder.iterdir()}
    return f"{last}.py" in entries or (last in entries and (folder / last / "__init__.py").is_file())

def imported_names(node: ast.AST, src: Path) -> list:
    """Return the dotted module names one import statement brings in, counting `from package import module`"""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
        return []
    modules = [f"{node.module}.{alias.name}" for alias in node.names if is_module(src, f"{node.module}.{alias.name}")]
    return modules or [node.module]

def reaches_inside(path: Path, src: Path = SRC) -> list:
    """Return the imports in one source file that name a module inside a front-door package it isn't part of"""
    package = path.relative_to(src).parts[0]
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        for name in imported_names(node, src):
            parts = name.split(".")
            if len(parts) > 1 and parts[0] in FRONT_DOOR_PACKAGES and parts[0] != package:
                found.append(f"{path.relative_to(src)}:{node.lineno} imports {name}")
    return found

def test_code_outside_a_package_imports_only_its_front_door():
    """Import data, strategies and watchlist only through their __init__.py from anywhere else in src/"""
    found = [line for path in sorted(SRC.rglob("*.py")) for line in reaches_inside(path)]

    assert found == []

def test_reaching_inside_is_found_in_every_import_form(tmp_path):
    """Find a module inside a front-door package however it's imported, and leave names its front door exports,
    including a constant spelled like a module in another case"""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "__init__.py").write_text("from data.market_calendar import session_times\n")
    (tmp_path / "data" / "market_calendar.py").write_text("def session_times(): pass\n")
    (tmp_path / "engine").mkdir()
    caller = tmp_path / "engine" / "cycle.py"
    caller.write_text("import data.market_calendar\nfrom data.market_calendar import session_times\n"
                      "from data import market_calendar\nfrom data import session_times, MARKET_CALENDAR\nimport data\n")

    found = reaches_inside(caller, src=tmp_path)

    assert found == [f"{Path('engine', 'cycle.py')}:1 imports data.market_calendar",
                     f"{Path('engine', 'cycle.py')}:2 imports data.market_calendar",
                     f"{Path('engine', 'cycle.py')}:3 imports data.market_calendar"]

def test_a_package_reaching_inside_itself_is_allowed(tmp_path):
    """Leave imports inside one front-door package alone, since only the rest of the bot must use the front door"""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "__init__.py").write_text("from data import market_calendar\n")
    (tmp_path / "data" / "market_calendar.py").write_text("")

    assert reaches_inside(tmp_path / "data" / "__init__.py", src=tmp_path) == []

def test_every_package_and_entry_point_imports_from_scratch():
    """Import each package and entry point with nothing of src/ loaded yet, so an import loop fails here and never
    stops the bot at startup"""
    failures = import_each_fresh(packages() + list(ENTRY_POINTS))

    assert failures == []

def test_import_loop_is_found_whatever_was_imported_before(tmp_path):
    """Report a loop that only fails when its module is imported first, even when another name in the list imports
    the loop's other half first"""
    (tmp_path / "loop_a.py").write_text("import loop_b\nA = 1\n")
    (tmp_path / "loop_b.py").write_text("from loop_a import A\nB = 1\n")

    failures = import_each_fresh(["loop_b", "loop_a"], src=tmp_path)

    assert len(failures) == 1 and failures[0].startswith("loop_a: ImportError"), failures

@pytest.mark.parametrize("package", FRONT_DOOR_PACKAGES)
def test_front_door_packages_exist(package):
    """Keep FRONT_DOOR_PACKAGES naming real packages, so the guard above can't pass by checking nothing"""
    assert package in packages()
