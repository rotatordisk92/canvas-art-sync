"""The few Immich API calls we need (works with an API key that has asset.read, asset.download,
album.read)."""
import json
import urllib.request


class ImmichError(Exception):
    pass


class Immich:
    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key

    def _req(self, path, body=None, raw=False, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + "/api" + path, data,
                                     {"x-api-key": self.key, "Accept": "application/json",
                                      **({"Content-Type": "application/json"} if data else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = r.read()
        except urllib.error.HTTPError as e:
            raise ImmichError(f"Immich answered {e.code} for {path}: {e.read()[:200].decode(errors='replace')}")
        except Exception as e:
            raise ImmichError(f"Immich is not reachable: {e}")
        return out if raw else json.loads(out or b"null")

    def albums(self):
        return sorted(({"id": a["id"], "name": a["albumName"], "count": a.get("assetCount", 0)}
                       for a in self._req("/albums")), key=lambda a: a["name"].lower())

    def album_images(self, album_id):
        a = self._req(f"/albums/{album_id}")
        return [self._asset(x) for x in a.get("assets", []) if x.get("type") == "IMAGE"]

    def latest_images(self, n):
        out, page = [], 1
        while len(out) < n:
            r = self._req("/search/metadata", {"type": "IMAGE", "order": "desc", "size": min(250, n - len(out)), "page": page})
            items = (r.get("assets") or {}).get("items", [])
            out += [self._asset(x) for x in items]
            if not items or not (r.get("assets") or {}).get("nextPage"):
                break
            page += 1
        return out[:n]

    def original(self, asset_id):
        return self._req(f"/assets/{asset_id}/original", raw=True, timeout=300)

    @staticmethod
    def _asset(x):
        return {"key": "immich:" + x["id"], "id": x["id"], "name": x.get("originalFileName") or x["id"],
                "taken": x.get("fileCreatedAt") or x.get("localDateTime") or ""}
