"""
src_modules.py
Find the packages and modules under src/, for the tests that check every one of them
"""

#Standard Library
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"

def packages(src: Path = SRC) -> list:
    """Return the name of every package directly under src/"""
    return sorted(init.parent.name for init in src.glob("*/__init__.py"))

def module_names(src: Path = SRC) -> list:
    """Return the dotted name of every module under src/, packages by their own name"""
    names = []
    for path in sorted(src.rglob("*.py")):
        parts = path.relative_to(src).with_suffix("").parts
        name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        if name:
            names.append(name)
    return names
