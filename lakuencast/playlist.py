"""Wiedergabeliste für eigene Videodateien (z. B. 10 Folgen einer Serie).

Reihenfolge natürlich sortiert ("Folge 2" vor "Folge 10"), Liste, aktuelle Folge
und die Stelle in jeder Folge werden in der Konfiguration gespeichert.
"""

from __future__ import annotations

import os
import re
import threading

from .filecast import VIDEO_EXT, probe


def natural_key(text: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def expand(paths: list[str]) -> list[str]:
    """Dateien übernehmen, Ordner nach Videodateien durchsuchen (mit Unterordnern)."""
    out: list[str] = []
    for p in paths:
        p = os.path.abspath(os.path.expanduser(str(p)))
        if os.path.isdir(p):
            found = []
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                found += [os.path.join(root, f) for f in files if f.lower().endswith(VIDEO_EXT) and not f.startswith(".")]
            out += sorted(found, key=lambda f: natural_key(os.path.relpath(f, p)))
        elif os.path.isfile(p) and p.lower().endswith(VIDEO_EXT):
            out.append(p)
    return out


class Playlist:
    def __init__(self, config):
        self.config = config
        self.lock = threading.RLock()
        data = config["playlist"] or {}
        self.items: list[dict] = []
        for it in data.get("items", []):
            path = it.get("path") if isinstance(it, dict) else it
            if path and os.path.isfile(path):
                self.items.append({"path": path, "duration": (it.get("duration") if isinstance(it, dict) else 0) or 0})
        self.current = int(data.get("current", -1))
        if not 0 <= self.current < len(self.items):
            self.current = -1
        self.positions: dict[str, float] = {k: float(v) for k, v in (data.get("positions") or {}).items()}
        self.done: set[str] = set(data.get("done") or [])
        self._probe_missing()

    # ------------------------------------------------------------- Speichern
    def save(self) -> None:
        with self.lock:
            paths = {it["path"] for it in self.items}
            self.config.set(playlist={
                "items": [{"path": it["path"], "duration": it["duration"]} for it in self.items],
                "current": self.current,
                "positions": {k: round(v, 1) for k, v in self.positions.items() if k in paths},
                "done": [d for d in self.done if d in paths],
            })

    def _probe_missing(self) -> None:
        todo = [it for it in self.items if not it["duration"]]
        if not todo:
            return

        def work():
            for it in todo:
                try:
                    it["duration"] = round(probe(it["path"])["duration"], 1)
                except Exception:  # noqa: BLE001
                    it["duration"] = 0
            self.save()

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------- Bearbeiten
    def add(self, paths: list[str]) -> int:
        """Gibt den Index der ersten neu hinzugefügten Datei zurück (-1 = nichts neu)."""
        files = expand(paths)
        with self.lock:
            known = {it["path"] for it in self.items}
            new = [f for f in files if f not in known]
            # Einzeln gewählte Dateien natürlich sortieren (Ordner sind schon sortiert)
            if all(not os.path.isdir(os.path.expanduser(str(p))) for p in paths):
                new.sort(key=lambda f: natural_key(os.path.basename(f)))
            first = len(self.items) if new else -1
            self.items += [{"path": f, "duration": 0} for f in new]
        self._probe_missing()
        self.save()
        return first

    def remove(self, index: int) -> None:
        with self.lock:
            if not 0 <= index < len(self.items):
                return
            del self.items[index]
            if index == self.current:
                self.current = -1
            elif index < self.current:
                self.current -= 1
        self.save()

    def clear(self) -> None:
        with self.lock:
            self.items, self.current, self.positions, self.done = [], -1, {}, set()
        self.save()

    def path(self, index: int) -> str | None:
        with self.lock:
            return self.items[index]["path"] if 0 <= index < len(self.items) else None

    # ------------------------------------------------------------- Stelle merken
    def remember(self, index: int, seconds: float, duration: float | None = None) -> None:
        with self.lock:
            p = self.path(index)
            if not p:
                return
            dur = duration or self.items[index]["duration"]
            if dur and seconds > dur - 60:
                self.positions.pop(p, None)   # praktisch zu Ende geschaut
                self.done.add(p)
            elif seconds > 5:
                self.positions[p] = seconds

    def mark_done(self, index: int) -> None:
        with self.lock:
            p = self.path(index)
            if p:
                self.positions.pop(p, None)
                self.done.add(p)

    def resume_point(self, index: int) -> float:
        with self.lock:
            p = self.path(index)
            pos = self.positions.get(p, 0) if p else 0
            dur = self.items[index]["duration"] if p else 0
            return pos if pos > 30 and (not dur or pos < dur - 60) else 0

    # ------------------------------------------------------------- Anzeige
    @staticmethod
    def title_of(path: str) -> str:
        return os.path.splitext(os.path.basename(path))[0]

    def to_dict(self) -> dict:
        with self.lock:
            return {
                "current": self.current,
                "items": [{
                    "title": self.title_of(it["path"]),
                    "duration": it["duration"],
                    "position": round(self.positions.get(it["path"], 0)),
                    "done": it["path"] in self.done,
                } for it in self.items],
            }
