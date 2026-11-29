"""Compatibility launcher; prefer ``python -m clearprice.cloud.auto_import``."""

import runpy

if __name__ == "__main__":
    runpy.run_module("clearprice.cloud.auto_import", run_name="__main__")
