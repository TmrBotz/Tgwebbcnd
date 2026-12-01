"""Shared in-memory caches (kept here so the API and the admin panel see the same objects)."""
from collections import OrderedDict

thumb_cache: "OrderedDict[str, bytes]" = OrderedDict()
