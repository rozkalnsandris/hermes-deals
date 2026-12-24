"""Production ASGI entrypoint.

The household (north-star) UI is served by app.main under /ui/home.
The legacy W3/W4 browser bundle and its asset-mode wrapper were
removed on 2026-12-24 (owner decision: the old UI is deleted,
everything the family needs lives in the new UI).
"""

from app.main import app

__all__ = ["app"]
