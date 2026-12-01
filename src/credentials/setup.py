"""
setup.py
Put secrets into a store by hand (scripts/set_secrets.py): list what's set, then ask for each one; never shows a value
"""

#Standard Library
import getpass
import sys

#Third Party Libraries
from keyring.errors import KeyringError

#Local Imports
from config.constants import MIN_MASK_CHARS

def in_terminal() -> bool:
    """Return True when input comes from a real terminal, where getpass hides what's typed"""
    return sys.stdin is not None and sys.stdin is sys.__stdin__ and sys.stdin.isatty()

def run_setup(store, names, *, prompt=getpass.getpass, out=print, is_terminal=in_terminal) -> int:
    """List each secret as set or missing, then ask for each one with a hidden prompt; Enter keeps the stored one

    Nothing is written to disk and no value is ever printed. A typed value is saved trimmed. Nothing is asked outside
    a real terminal, and a value shorter than MIN_MASK_CHARS isn't saved (logs and alerts couldn't hide it).

    Parameters:
        store (KeyringStore): Where the secrets go
        names (iterable): The secret (or entry) names to ask for, in order
        prompt (callable): getpass.getpass or a fake; must not echo what's typed
        out (callable): print or a fake, one line per call
        is_terminal (callable): in_terminal or a fake

    Returns:
        0 when every secret is set at the end, 1 when it isn't run in a terminal, the store can't be read, a value
        was refused or failed to save, or one is still missing
    """
    if not is_terminal():
        out("Run this in a terminal window (PowerShell or Command Prompt): here typed values could show on screen")
        return 1
    names = list(names)
    try:
        stored = {name for name in names if (store.read(name) or "").strip()}
    except KeyringError as error:
        out(f"Couldn't read {store.where}: {type(error).__name__}: {error}")
        return 1
    out(f"Secrets in {store.where}:")
    for name in names:
        out(f"  {name}: {'set' if name in stored else 'missing'}")
    failed = False
    for name in names:
        state = "set" if name in stored else "missing"
        value = prompt(f"{name} ({state}; type a new value, or Enter to keep it): ").strip()
        if not value:
            continue
        if len(value) < MIN_MASK_CHARS:
            out(f"{name} is too short to hide in logs and alerts (under {MIN_MASK_CHARS} characters); not saved, use "
                "a longer one")
            failed = True
            continue
        try:
            store.write(name, value)
        except KeyringError as error:
            out(f"Couldn't save {name}: {type(error).__name__}: {error}")
            failed = True
            continue
        stored.add(name)
        out(f"Saved {name}")
    missing = [name for name in names if name not in stored]
    if missing:
        out(f"Still missing: {', '.join(missing)}")
    return 1 if failed or missing else 0
