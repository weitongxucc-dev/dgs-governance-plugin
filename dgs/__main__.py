"""Allow `python3 -m dgs` execution."""

import sys
from dgs.cli import main

if __name__ == "__main__":
    sys.exit(main())
