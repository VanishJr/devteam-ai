"""Smoke test: the package imports and exposes a version."""

import devteam


def test_package_imports() -> None:
    assert devteam.__version__
