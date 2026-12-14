"""SEC Ownership Agent."""
import sys

if sys.version_info < (3, 11):  # checked first, so an old Python gets a plain message, not a TypeError
    sys.exit(
        f"This program needs Python 3.11 or newer, but it is running on Python "
        f"{sys.version_info.major}.{sys.version_info.minor}.\n"
        "Install a newer Python (SETUP.md, Step 1), then delete the .venv folder and redo Step 3:\n"
        "  rm -rf .venv\n"
        "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
    )
