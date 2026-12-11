"""
test_code_style.py
Unit tests that the code follows the docstring and import header rules in docs/code_style.md
"""

#Standard Library
from pathlib import Path
import ast
import re

#Third Party Libraries
import pytest

ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("src", "tests")
HEADERS = ("#Standard Library", "#Third Party Libraries", "#Local Imports")
HEADER_LIKE = re.compile(r"#\s*(?:standard|third|local)\b[\w ]*$", re.IGNORECASE)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.Lambda, ast.ClassDef)

GOOD = '''"""
module.py
What this module is for
"""

#Standard Library
import math

#Local Imports
from logger import db_log

class Rule:
    """A rule"""

    def __init__(self, size):
        self.size = size

    @property
    def area(self) -> int:
        """The rule's area"""
        return self.size ** 2

    def scale(self, factor: int) -> int:
        """Return the size times factor

        Parameters:
            factor (int): What to multiply by

        Returns:
            The scaled size
        """
        return self.size * factor

    def _check(self):
        """Check the size"""

def log(message: str, *, level: str = "info") -> None:
    """Log one message

    Parameters:
        message (str): The text
        level (str): The level
    """
    def nested():
        return message
    db_log.info(nested())
'''

def scanned_files(root: Path = ROOT) -> list:
    """Return every Python file under the scanned folders"""
    return [path for folder in SCANNED for path in sorted((root / folder).rglob("*.py"))]

def statements(node):
    """Yield the statements directly inside a compound statement, except handlers and match cases included"""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.ExceptHandler, ast.match_case)):
            yield from child.body
        elif isinstance(child, ast.stmt):
            yield child

def module_problems(tree: ast.Module, path: Path) -> list:
    """Return (line, problem) for the module docstring"""
    expected = path.parent.name if path.name == "__init__.py" else path.name
    docstring = ast.get_docstring(tree, clean=False)
    if docstring is None:
        return [(1, "no module docstring")]
    line = tree.body[0].lineno
    lines = docstring.split("\n")
    if lines[0] or lines[-1].strip() or len(lines) < 3:
        return [(line, "module docstring doesn't open and close on its own line")]
    body = [text.strip() for text in lines[1:-1]]
    found = []
    if body[0] != expected:
        found.append((line, f"module docstring starts with {body[0]!r}, expected {expected!r}"))
    summary = body[1:]
    if not summary or not all(summary):
        found.append((line, "module docstring needs one sentence after the name, with no second paragraph"))
    elif summary[-1].endswith("."):
        found.append((line, "module docstring summary ends with a period"))
    return found

def module_imports(body: list) -> list:
    """Return every import outside functions and classes, under if / try too"""
    found = []
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
        elif not isinstance(node, SCOPES):
            found += module_imports(list(statements(node)))
    return found

def unheaded(nodes: list, lines: list) -> list:
    """Return the first line of each import block whose nearest line above, past block openers, isn't a header"""
    ends = {node.end_lineno for node in nodes}
    found = []
    for node in nodes:
        above = node.lineno - 1
        while above > 0 and lines[above - 1].strip().endswith(":") and not lines[above - 1].lstrip().startswith("#"):
            above -= 1
        if above not in ends and (above == 0 or not HEADER_LIKE.match(lines[above - 1])):
            found.append(node.lineno)
    return found

def import_problems(tree: ast.Module, lines: list) -> list:
    """Return (line, problem) for the import headers"""
    nodes = sorted(module_imports(tree.body), key=lambda node: node.lineno)
    imports = [node.lineno for node in nodes]
    if not imports:
        return []
    headers = [(number, text) for number, text in enumerate(lines[:imports[-1]], start=1) if HEADER_LIKE.match(text)]
    found = [(number, f"import header {text!r}, expected one of {list(HEADERS)}") for number, text in headers
             if text not in HEADERS]
    known = [(number, HEADERS.index(text)) for number, text in headers if text in HEADERS]
    for (_, before), (number, after) in zip(known, known[1:]):
        if after <= before:
            found.append((number, f"import header {HEADERS[after]!r} repeated or out of order"))
    found += [(line, "imports without a header above them") for line in unheaded(nodes, lines)]
    ends =[number for number, _ in headers[1:]] + [len(lines) + 1]
    for (number, text), end in zip(headers, ends):
        if not any(number < line < end for line in imports):
            found.append((number, f"import header {text!r} has no imports under it"))
    return found

def definitions(body: list, in_class: bool = False):
    """Yield (node, in_class) for every class and every function not nested in a function, under if / try too"""
    for node in body:
        if isinstance(node, ast.ClassDef):
            yield node, in_class
            yield from definitions(node.body, in_class=True)
        elif isinstance(node, FUNCTIONS):
            yield node, in_class
        elif not isinstance(node, SCOPES):
            yield from definitions(list(statements(node)), in_class)

def own_nodes(function):
    """Yield the nodes in a function's body, not in functions, lambdas or classes nested in it"""
    waiting = list(function.body)
    while waiting:
        node = waiting.pop()
        yield node
        if not isinstance(node, SCOPES):
            waiting.extend(ast.iter_child_nodes(node))

def returns_value(function) -> bool:
    """Return whether a function gives back a value, by its annotation or else its return statements"""
    if function.returns is not None:
        return not (isinstance(function.returns, ast.Constant) and function.returns.value is None)
    return any(isinstance(node, ast.Return) and node.value is not None for node in own_nodes(function))

def parameters(function) -> list:
    """Return a function's parameters as written in its docstring (*args, **kwargs), without self and cls"""
    arguments = function.args
    names = [argument.arg for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)]
    if arguments.vararg:
        names.append(f"*{arguments.vararg.arg}")
    if arguments.kwarg:
        names.append(f"**{arguments.kwarg.arg}")
    return [name for name in names if name not in ("self", "cls")]

def docstring_problems(node, in_class: bool, in_tests: bool) -> list:
    """Return (line, problem) for one function's or class's docstring"""
    name = node.name
    if name.startswith("__") and name.endswith("__"):
        return []
    docstring = ast.get_docstring(node)
    optional = in_tests and in_class and isinstance(node, FUNCTIONS) and not name.startswith("test")
    if docstring is None:
        return [] if optional else [(node.lineno, f"{name} has no docstring")]
    found = []
    summary = docstring.split("\n\n")[0].rstrip()
    if summary.endswith("."):
        found.append((node.lineno, f"{name}'s summary ends with a period"))
    if in_tests:
        if "\n" in docstring.strip():
            found.append((node.lineno, f"{name} is in tests/, so its docstring is one line"))
        return found
    if isinstance(node, FUNCTIONS) and name.startswith("_"):
        if "\n" in docstring.strip():
            found.append((node.lineno, f"{name} is private, so its docstring is one line"))
        return found
    if "\n" in summary:
        found.append((node.lineno, f"{name}'s summary is more than one line"))
    if isinstance(node, ast.ClassDef):
        return found
    names = parameters(node)
    if names and "Parameters:" not in docstring:
        found.append((node.lineno, f"{name} has no Parameters: section"))
    elif names:
        missing = [item for item in names if not re.search(rf"^\s*{re.escape(item)} \(", docstring, re.MULTILINE)]
        if missing:
            found.append((node.lineno, f"{name}'s Parameters: section misses {', '.join(missing)}"))
    is_property = any(isinstance(decorator, ast.Name) and decorator.id == "property"
                      for decorator in node.decorator_list)
    if returns_value(node) and not is_property and "Returns:" not in docstring:
        found.append((node.lineno, f"{name} has no Returns: section"))
    return found

def problems(path: Path, root: Path = ROOT) -> list:
    """Return "file:line: problem" for each break of the docstring and import header rules in one file"""
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    found = module_problems(tree, path) + import_problems(tree, text.splitlines())
    in_tests = path.relative_to(root).parts[0] == "tests"
    for node, in_class in definitions(tree.body):
        found += docstring_problems(node, in_class, in_tests)
    name = path.relative_to(root).as_posix()
    return [f"{name}:{line}: {problem}" for line, problem in sorted(found)]

def write(tmp_path: Path, text: str, name: str = "module.py") -> Path:
    """Write sample source to a file under tmp_path and return its path"""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path

def test_good_module_has_no_problems(tmp_path):
    """Pass a module that follows every rule"""
    path = write(tmp_path, GOOD)

    assert problems(path, root=tmp_path) == []

def test_package_docstring_starts_with_the_package_name(tmp_path):
    """Accept a front door whose docstring starts with its package's name"""
    path = write(tmp_path, '"""\npkg\nWhat the package is for\n"""\n', name="pkg/__init__.py")

    assert problems(path, root=tmp_path) == []

def test_summary_may_wrap(tmp_path):
    """Accept a module summary that wraps onto a second line"""
    path = write(tmp_path, '"""\nmodule.py\nWhat this module is for, said at\nsome length\n"""\n')

    assert problems(path, root=tmp_path) == []

@pytest.mark.parametrize(("source", "expected"), [
    ("x = 1\n", "module.py:1: no module docstring"),
    ('"""module.py\nWhat it is for"""\n', "module.py:1: module docstring doesn't open and close on its own line"),
    ('"""\nother.py\nWhat it is for\n"""\n', "module.py:1: module docstring starts with 'other.py', expected 'module.py'"),
    ('"""\nmodule.py\n"""\n', "module.py:1: module docstring needs one sentence after the name"),
    ('"""\nmodule.py\nWhat it is for\n\nMore detail\n"""\n', "module.py:1: module docstring needs one sentence"),
    ('"""\nmodule.py\nWhat it is for.\n"""\n', "module.py:1: module docstring summary ends with a period"),
])
def test_module_docstring_problems(tmp_path, source, expected):
    """Name each way a module docstring breaks the format"""
    path = write(tmp_path, source)

    found = problems(path, root=tmp_path)

    assert len(found) == 1 and found[0].startswith(expected), found

HEADED = '"""\nmodule.py\nWhat it is for\n"""\n\n'

@pytest.mark.parametrize(("source", "expected"), [
    (HEADED + "import math\n", "module.py:6: imports without a header above them"),
    (HEADED + "#Third Party Library\nimport pandas\n", "module.py:6: import header '#Third Party Library', expected"),
    (HEADED + "#Local imports\nimport logger\n", "module.py:6: import header '#Local imports', expected"),
    (HEADED + "#Local Imports\nimport logger\n\n#Standard Library\nimport math\n",
     "module.py:9: import header '#Standard Library' repeated or out of order"),
    (HEADED + "#Local Imports\nimport logger\n\n#Local Imports\nimport storage\n",
     "module.py:9: import header '#Local Imports' repeated or out of order"),
    (HEADED + "#Standard Library\n\n#Local Imports\nimport logger\n",
     "module.py:6: import header '#Standard Library' has no imports under it"),
    (HEADED + "#Standard Library\nimport math\n\nimport logger\n", "module.py:9: imports without a header above them"),
    (HEADED + "#Standard Library\nimport math\n\n#Project Imports\nimport logger\n",
     "module.py:10: imports without a header above them"),
    (HEADED + "try:\n    import math\nexcept ImportError:\n    pass\n", "module.py:7: imports without a header above them"),
])
def test_import_header_problems(tmp_path, source, expected):
    """Name each way the import headers break the format"""
    path = write(tmp_path, source)

    found = problems(path, root=tmp_path)

    assert len(found) == 1 and found[0].startswith(expected), found

@pytest.mark.parametrize("source", [
    HEADED + "#Third Party Libraries\ntry:\n    import pandas\nexcept ImportError:\n    pandas = None\n",
    HEADED + "#Standard Library\nimport math\nfrom os import (path,\n                sep)\nimport re\n",
    HEADED + "#Standard Library\nimport math\n\ndef run():\n    \"\"\"Run once\"\"\"\n    import os\n",
])
def test_imports_that_need_no_more_headers(tmp_path, source):
    """Accept imports in a try under their header, a wrapped import, and an import inside a function"""
    path = write(tmp_path, source)

    assert problems(path, root=tmp_path) == []

def test_header_like_comment_after_the_imports_is_ignored(tmp_path):
    """Leave a comment that only looks like a header alone when it comes after the last import"""
    path = write(tmp_path, HEADED + "#Standard Library\nimport math\n\n# Local time is New York\nX = 1\n")

    assert problems(path, root=tmp_path) == []

@pytest.mark.parametrize(("code", "expected"), [
    ("def run():\n    pass\n", "run has no docstring"),
    ("class Rule:\n    pass\n", "Rule has no docstring"),
    ('def run():\n    """Run once."""\n', "run's summary ends with a period"),
    ('class Rule:\n    """A rule."""\n', "Rule's summary ends with a period"),
    ('def _run():\n    """Run once\n\n    More detail\n    """\n', "_run is private, so its docstring is one line"),
    ('class Rule:\n    """A rule"""\n\n    def _run(self):\n        """Run\n\n        More\n        """\n',
     "_run is private, so its docstring is one line"),
    ('def run(size):\n    """Run once"""\n', "run has no Parameters: section"),
    ('def run(size, *, scale=1):\n    """Run once\n\n    Parameters:\n        size (int): The size\n    """\n',
     "run's Parameters: section misses scale"),
    ('def run() -> int:\n    """Run once"""\n    return 1\n', "run has no Returns: section"),
    ('def run():\n    """Run once"""\n    return 1\n', "run has no Returns: section"),
    ('class Rule:\n    """A rule"""\n\n    def run(self, size):\n        """Run once"""\n',
     "run has no Parameters: section"),
    ('def run(*sizes):\n    """Run once\n\n    Parameters:\n        sizes (int): The sizes\n    """\n',
     "run's Parameters: section misses *sizes"),
    ('def run(**options):\n    """Run once"""\n', "run has no Parameters: section"),
    ('def run():\n    """Run once and then\n    once more\n    """\n', "run's summary is more than one line"),
    ('class Rule:\n    """A rule and then\n    some more\n    """\n', "Rule's summary is more than one line"),
    ('class Rule:\n    """A rule"""\n\n    class Inner:\n        pass\n', "Inner has no docstring"),
    ('class Rule:\n    """A rule"""\n\n    class Inner:\n        """An inner rule"""\n\n'
     '        def run(self, size):\n            """Run once"""\n', "run has no Parameters: section"),
    ('if True:\n    def run():\n        pass\n', "run has no docstring"),
    ('try:\n    pass\nexcept ValueError:\n    def run():\n        pass\n', "run has no docstring"),
    ('if False:\n    pass\nelse:\n    def run():\n        pass\n', "run has no docstring"),
    ('try:\n    pass\nfinally:\n    def run():\n        pass\n', "run has no docstring"),
    ('try:\n    pass\nexcept ValueError:\n    pass\nelse:\n    def run():\n        pass\n', "run has no docstring"),
    ('for item in []:\n    def run():\n        pass\n', "run has no docstring"),
    ('while False:\n    def run():\n        pass\n', "run has no docstring"),
    ('with open("x") as file:\n    def run():\n        pass\n', "run has no docstring"),
    ('match 1:\n    case 1:\n        def run():\n            pass\n', "run has no docstring"),
    ('class Rule:\n    """A rule"""\n\n    if True:\n        def _run(self):\n            pass\n', "_run has no docstring"),
    ('async def run(size):\n    """Run once"""\n', "run has no Parameters: section"),
    ('class Rule:\n    """A rule"""\n\n    async def _run(self):\n        """Run\n\n        More\n        """\n',
     "_run is private, so its docstring is one line"),
])
def test_docstring_problems(tmp_path, code, expected):
    """Name each way a function's or class's docstring breaks the format"""
    path = write(tmp_path, HEADED + code)

    found = problems(path, root=tmp_path)

    assert len(found) == 1 and found[0].endswith(expected), found

@pytest.mark.parametrize("code", [
    'def run() -> None:\n    """Run once"""\n',
    'def run():\n    """Run once"""\n    return\n',
    'def run():\n    """Run once"""\n    def inner():\n        return 1\n    inner()\n',
    'def run():\n    """Run once"""\n    check = lambda: 1\n    check()\n',
    'def run(self):\n    """Run once"""\n',
    'class Rule:\n    """A rule"""\n\n    def __repr__(self):\n        return "Rule"\n',
    'async def run():\n    """Run once"""\n',
    'def run(*args, **kwargs):\n    """Run once\n\n    Parameters:\n        *args (int): The sizes\n        **kwargs (str): The options\n    """\n',
    'def run():\n    """Run once\n\n    More detail on\n    two lines\n    """\n',
])
def test_docstrings_that_need_no_sections(tmp_path, code):
    """Ask nothing more of a function with no parameters and no value, or of a dunder method"""
    path = write(tmp_path, HEADED + code)

    assert problems(path, root=tmp_path) == []

GOOD_TEST = '''"""
test_module.py
Unit tests for the module
"""

#Third Party Libraries
import pytest

class FakeBroker:
    """A broker that accepts every order"""

    def __init__(self, orders):
        self.orders = orders

    def submit(self, order):
        self.orders.append(order)
        return order

    def cancel(self, order_id) -> bool:
        """Cancel nothing and say it worked"""
        return True

@pytest.fixture
def broker():
    """Return a broker with no orders"""
    return FakeBroker([])

def make_order(size, *, side="buy") -> dict:
    """Return a sample order"""
    return {"size": size, "side": side}

def test_submit_keeps_the_order(broker):
    """Keep every submitted order"""
    broker.submit(make_order(1))

    assert broker.orders
'''

def test_good_test_module_has_no_problems(tmp_path):
    """Pass a test module that follows every rule, with no sections and fake methods left bare"""
    path = write(tmp_path, GOOD_TEST, "tests/test_module.py")

    assert problems(path, root=tmp_path) == []

@pytest.mark.parametrize(("code", "expected"), [
    ("def test_run():\n    pass\n", "test_run has no docstring"),
    ("def make_order():\n    pass\n", "make_order has no docstring"),
    ("class FakeBroker:\n    pass\n", "FakeBroker has no docstring"),
    ('def test_run():\n    """Run once."""\n', "test_run's summary ends with a period"),
    ('def test_run():\n    """Run once\n\n    More\n    """\n', "test_run is in tests/, so its docstring is one line"),
    ('class FakeBroker:\n    """A broker\n\n    More\n    """\n', "FakeBroker is in tests/, so its docstring is one line"),
    ('class FakeBroker:\n    """A broker"""\n\n    def submit(self):\n        """Submit\n\n        More\n        """\n',
     "submit is in tests/, so its docstring is one line"),
    ('class TestRun:\n    """Runs"""\n\n    def test_once(self):\n        pass\n', "test_once has no docstring"),
])
def test_test_file_docstring_problems(tmp_path, code, expected):
    """Name each way a docstring in tests/ breaks the format"""
    path = write(tmp_path, HEADED + code, "tests/module.py")

    found = problems(path, root=tmp_path)

    assert len(found) == 1 and found[0].endswith(expected), found

def test_scans_only_python_files_in_src_and_tests(tmp_path):
    """Scan the Python files under src/ and tests/, in subfolders too, and nothing else"""
    source = write(tmp_path, GOOD, "src/package/module.py")
    test = write(tmp_path, GOOD_TEST, "tests/unit/test_module.py")
    write(tmp_path, GOOD, "scripts/script.py")
    write(tmp_path, "notes", "src/notes.txt")

    assert scanned_files(tmp_path) == [source, test]

def test_scans_the_real_folders():
    """Find known files and every file under src/ and tests/, so a moved folder can't make the scan pass empty"""
    files = scanned_files()

    assert ROOT / "src" / "main.py" in files
    assert ROOT / "src" / "storage" / "connections.py" in files
    assert ROOT / "tests" / "conftest.py" in files
    assert ROOT / "tests" / "unit" / "test_code_style.py" in files
    assert len([path for path in files if path.is_relative_to(ROOT / "src")]) > 100
    assert len([path for path in files if path.is_relative_to(ROOT / "tests")]) > 100

def test_code_follows_the_style_guide():
    """Find no break of the docstring and import header rules in any scanned file"""
    found = [problem for path in scanned_files() for problem in problems(path)]

    assert not found, f"{len(found)} style problems:\n" + "\n".join(found)
