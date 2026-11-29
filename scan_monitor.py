"""Compatibility launcher; prefer ``python -m clearprice.monitoring.scan``."""

import runpy

if __name__ == "__main__":
    runpy.run_module("clearprice.monitoring.scan", run_name="__main__")
