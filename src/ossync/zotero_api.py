"""Phase 5: writes to Zotero through its local API (Zotero 10+, desktop app running).

Only two kinds of write exist, and a ZoteroWritePolicy refuses anything else
before it is sent:
  * POST users/0/collections: create collections (name + parent);
  * PATCH users/0/items/<key>: set ``collections`` and/or ``tags`` to a list
    that contains everything the item had (read just before), plus additions.
Nothing is ever deleted or removed.

Authorizing: Zotero asks once in a dialog (choose "Always Allow"); the key is
kept in the macOS Keychain (``zotero.keychain_service``), never in a file.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .config import Config

APP_NAME = "OS Sync"


class ZoteroAPIError(RuntimeError):
    pass


class ZoteroWriteRefused(RuntimeError):
    pass


Transport = Callable[[str, str, Optional[dict], Dict[str, str]], Tuple[int, Dict[str, str], object]]


class ZoteroWritePolicy:
    def __init__(self):
        self.current: Dict[str, dict] = {}    # item key -> {"collections": set, "tags": set} read just before

    def check(self, method: str, path: str, body) -> None:
        method = method.upper()
        if method == "GET":
            return
        if method == "POST" and path == "local/authorize":
            return
        if method == "POST" and path == "users/0/collections":
            if not (isinstance(body, list) and body and all(
                    isinstance(c, dict) and set(c) <= {"name", "parentCollection"} and isinstance(c.get("name"), str)
                    and c["name"].strip() for c in body)):
                raise ZoteroWriteRefused("collection create: only name + parentCollection")
            return
        if method == "PATCH" and path.startswith("users/0/items/") and path.count("/") == 3:
            key = path.rsplit("/", 1)[1]
            cur = self.current.get(key)
            if cur is None or not isinstance(body, dict) or not body or not set(body) <= {"collections", "tags"}:
                raise ZoteroWriteRefused("item update: only collections/tags, after a fresh read")
            if "collections" in body and not cur["collections"] <= set(body["collections"]):
                raise ZoteroWriteRefused("item update would remove the item from a collection")
            if "tags" in body and not cur["tags"] <= {t.get("tag") for t in body["tags"]}:
                raise ZoteroWriteRefused("item update would remove a tag")
            return
        raise ZoteroWriteRefused(f"{method} {path} is not allowed")


def find_key(cfg: Config) -> Optional[str]:
    k = os.environ.get(cfg.zotero.key_env)
    if k:
        return k.strip()
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", cfg.zotero.keychain_service, "-w"],
                             capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def store_key(cfg: Config, key: str) -> bool:
    try:
        out = subprocess.run(["security", "add-generic-password", "-U", "-s", cfg.zotero.keychain_service,
                              "-a", "zotero-local", "-w", key], capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


class ZoteroLocal:
    def __init__(self, base: str = "http://localhost:23119/api/", key: Optional[str] = None,
                 transport: Optional[Transport] = None, min_interval: float = 0.05):
        self.base = base if base.endswith("/") else base + "/"
        self.key = key
        self.transport = transport or self._urllib
        self.policy = ZoteroWritePolicy()
        self.server_id: Optional[str] = None
        self.min_interval = min_interval
        self._last = 0.0

    def _urllib(self, method, path, body, headers):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode()
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    data = json.loads(raw) if raw.strip() else None
                except ValueError:
                    data = raw          # e.g. GET /api/ answers with plain text
                return resp.status, hdrs, data
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, detail
        except urllib.error.URLError as exc:
            raise ZoteroAPIError(f"Zotero is not reachable at {self.base} ({exc.reason}). Is the Zotero app "
                                 "running, with 'Allow other applications on this computer to communicate "
                                 "with Zotero' on (Settings > Advanced)?")

    def request(self, method: str, path: str, body=None, extra: Optional[Dict[str, str]] = None):
        self.policy.check(method, path, body)
        headers = {"Content-Type": "application/json", "Zotero-API-Version": "3"}
        if method != "GET":
            if self.server_id is None:
                self.hello()
            headers["Zotero-Server-ID"] = self.server_id or ""
            if path != "local/authorize":
                if not self.key:
                    raise ZoteroAPIError("no Zotero write key: run 'ossync zotero-authorize' first")
                headers["Zotero-API-Key"] = self.key
        headers.update(extra or {})
        wait = self.min_interval - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()
        status, hdrs, data = self.transport(method, path, body, headers)
        if "zotero-server-id" in hdrs:
            self.server_id = hdrs["zotero-server-id"]
        if status >= 400:
            raise ZoteroAPIError(f"{method} {path} -> HTTP {status}: {str(data)[:200]}")
        return status, hdrs, data

    def hello(self) -> None:
        status, hdrs, _ = self.transport("GET", "", None, {"Zotero-API-Version": "3"})
        self.server_id = hdrs.get("zotero-server-id")
        if not self.server_id:
            raise ZoteroAPIError("Zotero did not send a server ID; is this Zotero 10 or newer?")

    def authorize(self, app_name: str = APP_NAME) -> Tuple[str, bool]:
        _, _, data = self.request("POST", "local/authorize", {"appName": app_name})
        if not isinstance(data, dict) or not data.get("key"):
            raise ZoteroAPIError(f"authorization failed: {data}")
        self.key = data["key"]
        return data["key"], bool(data.get("remember"))

    def collections(self) -> List[dict]:
        out, start = [], 0
        while True:
            _, hdrs, data = self.request("GET", f"users/0/collections?limit=100&start={start}")
            out.extend(data or [])
            total = int(hdrs.get("total-results", len(out)))
            start += 100
            if start >= total or not data:
                return out

    def create_collection(self, name: str, parent: Optional[str]) -> str:
        body = [{"name": name, "parentCollection": parent or False}]
        if parent is None:
            body = [{"name": name}]
        _, _, data = self.request("POST", "users/0/collections", body)
        ok = (data or {}).get("success") or {}
        if "0" not in ok:
            raise ZoteroAPIError(f"collection '{name}' was not created: {(data or {}).get('failed')}")
        return ok["0"]

    def item(self, key: str) -> dict:
        _, _, data = self.request("GET", f"users/0/items/{urllib.parse.quote(key)}")
        if not isinstance(data, dict):
            raise ZoteroAPIError(f"item {key}: unexpected answer")
        return data

    def add_to(self, key: str, collections: Iterable[str] = (), tags: Iterable[str] = ()) -> List[str]:
        """Add the item to collections / tags. Returns what was actually added ([] if nothing)."""
        it = self.item(key)
        d = it.get("data") or {}
        cur_c: List[str] = list(d.get("collections") or [])
        cur_t: List[dict] = list(d.get("tags") or [])
        self.policy.current[key] = {"collections": set(cur_c), "tags": {t.get("tag") for t in cur_t}}
        body: Dict[str, list] = {}
        new_c = [c for c in collections if c not in cur_c]
        new_t = [t for t in tags if t not in self.policy.current[key]["tags"]]
        if new_c:
            body["collections"] = cur_c + new_c
        if new_t:
            body["tags"] = cur_t + [{"tag": t} for t in new_t]
        if not body:
            return []
        version = it.get("version") or d.get("version")
        self.request("PATCH", f"users/0/items/{key}", body,
                     {"If-Unmodified-Since-Version": str(version)} if version is not None else None)
        return [f"collection {c}" for c in new_c] + [f"tag '{t}'" for t in new_t]

    def ensure_collection(self, parts) -> Tuple[str, List[str]]:
        """Create the collection path (and any missing parent). Returns (key, created labels)."""
        from .names import nfc
        by_key = {c["key"]: c["data"] for c in self.collections()}

        def cpath(k):
            out = []
            while k:
                d = by_key[k]
                out.append(nfc(d["name"]))
                k = d.get("parentCollection") or None
            return tuple(out[::-1])

        path_key = {cpath(k): k for k in by_key}
        parts = tuple(nfc(p) for p in parts)
        created: List[str] = []
        for i in range(1, len(parts) + 1):
            sub = parts[:i]
            if sub not in path_key:
                path_key[sub] = self.create_collection(sub[-1], path_key.get(sub[:-1]) if i > 1 else None)
                created.append(" ▸ ".join(sub))
        return path_key[parts], created

