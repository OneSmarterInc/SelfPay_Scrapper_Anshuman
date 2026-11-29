"""Compatibility launcher; prefer ``python -m clearprice.cloud.cli``."""

import runpy

if __name__ == "__main__":
    runpy.run_module("clearprice.cloud.cli", run_name="__main__")
