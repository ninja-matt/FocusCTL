"""Allow running `python3.13 -m ofctl`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
