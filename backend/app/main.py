"""Backward-compatible ASGI import for the public component API."""

from app.public_main import app

__all__ = ["app"]
