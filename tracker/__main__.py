import sys

if sys.version_info < (3, 10):
    sys.exit(f"Steam Tracker wymaga Pythona 3.10 lub nowszego (masz {sys.version.split()[0]}).")

from .cli import main  # noqa: E402

sys.exit(main())
