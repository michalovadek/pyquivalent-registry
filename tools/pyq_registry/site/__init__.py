"""The static site: plain HTML, CSS and a little JS, built from the registry's files."""

from .build import BuildReport, build

__all__ = ["BuildReport", "build"]
