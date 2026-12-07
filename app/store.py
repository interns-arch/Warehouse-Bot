"""State that survives a restart: one JSON file, written atomically after every change.

Namespaces ("slots") hold plain dicts: picking jobs, the round-robin pointer, kept messages, chat windows.
Nothing here expires by age — an open picking job is closed only when it is done.
"""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Iterator


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            self._data = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (FileNotFoundError, json.JSONDecodeError):
            self._data = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def slot(self, name: str) -> "Slot":
        return Slot(self, name)

    def reload(self) -> None:
        """Read the file again, as a restart would."""
        with self._lock:
            self._load()


class Slot:
    def __init__(self, store: Store, name: str):
        self._s = store
        self.name = name

    def _root(self) -> dict[str, Any]:
        return self._s._data.setdefault(self.name, {})

    def get(self, key: str, default: Any = None) -> Any:
        with self._s._lock:
            v = self._root().get(str(key))
            return copy.deepcopy(v) if v is not None else default

    def set(self, key: str, value: Any) -> None:
        with self._s._lock:
            self._root()[str(key)] = copy.deepcopy(value)
            self._s._save()

    def delete(self, key: str) -> bool:
        with self._s._lock:
            had = self._root().pop(str(key), None) is not None
            if had:
                self._s._save()
            return had

    def values(self) -> list[Any]:
        with self._s._lock:
            return [copy.deepcopy(v) for v in self._root().values()]

    def items(self) -> Iterator[tuple[str, Any]]:
        with self._s._lock:
            return iter([(k, copy.deepcopy(v)) for k, v in self._root().items()])

    def clear(self) -> None:
        with self._s._lock:
            self._s._data[self.name] = {}
            self._s._save()
