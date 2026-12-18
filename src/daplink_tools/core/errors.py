"""Errors the operator can act on. No Qt, USB or pyOCD imports."""

from __future__ import annotations


class ToolError(Exception):
    """A problem that can be explained to the operator.

    ``code`` and ``details`` let programs tell problems apart without parsing the message, for example
    ``PROBE_NOT_FOUND`` with the probe identity. Most errors have neither.
    """

    def __init__(self, message: str = "", *, code: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


class Cancelled(ToolError):
    pass
