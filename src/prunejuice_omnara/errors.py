"""Shared failure type: stop with a message and an exit code (2 = refused or bad usage, 3 = API/tooling)."""

from __future__ import annotations


class Failure(Exception):
    """Stop with a message. Exit 2 = refused or bad usage, 3 = API, auth or tooling failure."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code
