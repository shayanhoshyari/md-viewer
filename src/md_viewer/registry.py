"""Running servers register in a shared folder; readers probe each entry's /_whoami and prune the dead ones."""

from __future__ import annotations

import http.client
import json
import os
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

PROBE_TIMEOUT = 0.3
RESTART_TIMEOUT = 15.0


def state_dir() -> Path:
    """md-viewer's state folder, holding the registry and the settings; `MD_VIEWER_STATE_DIR` overrides it."""
    override = os.environ.get("MD_VIEWER_STATE_DIR")
    if override is not None and override != "":
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "md-viewer"


def servers_dir() -> Path:
    """The registry folder: one entry per running server."""
    return state_dir() / "servers"


@dataclass(frozen=True)
class Server:
    id: str
    port: int
    root: str
    pid: int

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"


def register(root: Path, host: str, port: int) -> str:
    """Write this server's entry and return its id."""
    folder = servers_dir()
    folder.mkdir(parents=True, exist_ok=True)
    server_id = uuid.uuid4().hex
    entry = {
        "id": server_id,
        "pid": os.getpid(),
        "host": host,
        "port": port,
        "root": str(root),
        "started": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    fd, temp = tempfile.mkstemp(dir=folder, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(entry, file)
        os.replace(temp, folder / f"{server_id}.json")
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return server_id


def unregister(server_id: str) -> None:
    (servers_dir() / f"{server_id}.json").unlink(missing_ok=True)


def whoami(port: int, timeout: float = PROBE_TIMEOUT) -> str | None:
    """The id answered by `/_whoami` on this port, or None; raises TimeoutError when it doesn't answer in time."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", "/_whoami")
        body = json.loads(conn.getresponse().read())
    except TimeoutError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return str(body["id"]) if isinstance(body, dict) and body.get("id") is not None else None


def probe(port: int, server_id: str) -> Literal["alive", "dead", "busy"]:
    """Whether the md-viewer with this id answers on this port."""
    try:
        return "alive" if whoami(port) == server_id else "dead"
    except TimeoutError:
        return "busy"


def restart(server: Server) -> str | None:
    """Ask a server to restart and wait until its port answers with a new id; returns why it failed, or None."""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=2)
    try:
        conn.request("POST", "/_restart")
        response = conn.getresponse()
        response.read()
        if response.status != 202:
            return f"/_restart answered {response.status}"
    except (OSError, http.client.HTTPException):
        pass  # the process can be replaced before its answer arrives
    finally:
        conn.close()
    deadline = time.monotonic() + RESTART_TIMEOUT
    while time.monotonic() < deadline:
        try:
            answered = whoami(server.port)
        except TimeoutError:
            answered = None
        if answered is not None and answered != server.id:
            return None
        time.sleep(0.1)
    return f"no answer within {RESTART_TIMEOUT:g} s"


def read_entry(path: Path) -> Server | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Server(id=str(data["id"]), port=int(data["port"]), root=str(data["root"]), pid=int(data["pid"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def live_servers(self_id: str | None) -> list[Server]:
    """Every registered server that answers, this one included without a probe; dead entries are deleted."""
    folder = servers_dir()
    try:
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return []
    found: list[tuple[Path, Server]] = []
    for path in paths:
        entry = read_entry(path)
        if entry is None:
            path.unlink(missing_ok=True)
        else:
            found.append((path, entry))
    others = [(path, entry) for path, entry in found if entry.id != self_id]
    with ThreadPoolExecutor(max_workers=max(1, min(32, len(others)))) as pool:
        states = list(pool.map(lambda item: probe(item[1].port, item[1].id), others))
    alive = [entry for path, entry in found if entry.id == self_id]
    for (path, entry), state in zip(others, states, strict=True):
        if state == "alive":
            alive.append(entry)
        elif state == "dead":
            path.unlink(missing_ok=True)
    return sorted(alive, key=lambda s: s.root)
