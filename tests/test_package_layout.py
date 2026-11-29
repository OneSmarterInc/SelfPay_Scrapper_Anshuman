"""Guard the filesystem and command boundaries of the organized source layout."""

import importlib
import os
import subprocess
import sys

import pytest

from clearprice.paths import DATA_DIR, PROJECT_ROOT, STATIC_DIR


def test_package_paths_keep_runtime_data_outside_the_source_package():
    from clearprice import web
    from clearprice.cloud import cli
    from clearprice.monitoring import scan
    from clearprice.scraping import browser

    assert DATA_DIR == PROJECT_ROOT / "data"
    assert STATIC_DIR == PROJECT_ROOT / "static"
    assert web.ROOT == cli.ROOT == scan.ROOT == PROJECT_ROOT
    assert web.DATA == DATA_DIR
    assert browser.BROWSER_DIR == DATA_DIR / "browsers"


def test_legacy_asgi_entrypoint_uses_the_packaged_application():
    from clearprice import web

    assert importlib.import_module("app").app is web.app


@pytest.mark.parametrize(
    "arguments",
    [
        ["-m", "clearprice", "--help"],
        ["apify_cli.py", "--help"],
        ["scan_monitor.py", "--help"],
        ["apify_auto_import.py", "--help"],
        ["apify_followup.py", "--help"],
    ],
)
def test_documented_launchers_resolve_from_the_project_root(arguments):
    result = subprocess.run(
        [sys.executable, *arguments],
        cwd=PROJECT_ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()
