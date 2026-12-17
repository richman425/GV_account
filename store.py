"""A small JSON-file table: a list of rows, each with an "id" and a fixed set of text fields.

Files are written atomically with mode 0600. Used for GV accounts and for clients.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Mapping


class RowStore:
    def __init__(self, path: Path, fields: tuple[str, ...], extras: Mapping[str, Any] | None = None) -> None:
        """`fields` are text columns; `extras` are other columns with their default values (e.g. active=True)."""
        self.path = path
        self.fields = fields
        self.extras = dict(extras or {})
        self._lock = threading.Lock()

    def _clean(self, data: Any) -> dict[str, str]:
        """Text fields from a dict or a pydantic model, stripped."""
        get = data.get if isinstance(data, Mapping) else (lambda key, default="": getattr(data, key, default))
        return {key: str(get(key, "") or "").strip() for key in self.fields}

    def _read(self) -> list[dict]:
        if not self.path.exists():
            return []
        rows = json.loads(self.path.read_text(encoding="utf-8") or "[]")
        out = []
        for row in rows:
            item = {key: str(row.get(key, "") or "") for key in self.fields}
            item["id"] = str(row.get("id") or uuid.uuid4().hex)
            for key, default in self.extras.items():
                value = row.get(key, default)
                item[key] = type(default)(value) if default is not None else value
            out.append(item)
        return out

    def _write(self, rows: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)

    def all(self) -> list[dict]:
        with self._lock:
            return self._read()

    def add(self, data: Any) -> dict:
        row = {"id": uuid.uuid4().hex, **self._clean(data), **self.extras}
        with self._lock:
            rows = self._read()
            rows.append(row)
            self._write(rows)
        return row

    def update(self, row_id: str, data: Any) -> dict | None:
        """Replace the text fields of one row; extras (like active) are kept."""
        return self._change(row_id, self._clean(data))

    def set(self, row_id: str, **values: Any) -> dict | None:
        """Change only the given columns of one row."""
        return self._change(row_id, values)

    def _change(self, row_id: str, values: Mapping[str, Any]) -> dict | None:
        with self._lock:
            rows = self._read()
            for row in rows:
                if row["id"] == row_id:
                    row.update(values)
                    self._write(rows)
                    return row
            return None

    def delete(self, row_id: str) -> bool:
        with self._lock:
            rows = self._read()
            kept = [row for row in rows if row["id"] != row_id]
            if len(kept) == len(rows):
                return False
            self._write(kept)
            return True
