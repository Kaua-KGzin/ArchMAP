"""The package version: one literal, read by hatch and the release tag check.

Kept out of ``archmap/__init__.py`` so modules inside the package (the report
cache, the file index) can stamp their output with it without importing the
package root, which imports them.
"""

__version__ = "1.9.0"
