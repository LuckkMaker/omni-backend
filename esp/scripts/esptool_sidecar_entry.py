"""Entry point for the bundled esptool sidecar executable."""

import sys

from esptool import _main

if __name__ == "__main__":
    sys.exit(_main())
