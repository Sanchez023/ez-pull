#!/usr/bin/env python3
"""Ez Pull entry point.

The implementation now lives in the ``ez_pull`` package. This file is kept as
the launch artifact so existing startup scripts, the Docker image, and the
self-update control package keep working.
"""

import sys

from ez_pull.cli import main


if __name__ == "__main__":
    sys.exit(main())
