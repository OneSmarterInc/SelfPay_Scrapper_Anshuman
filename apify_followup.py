"""Compatibility launcher; prefer ``python -m clearprice.cloud.followup``."""

import runpy

if __name__ == "__main__":
    runpy.run_module("clearprice.cloud.followup", run_name="__main__")
