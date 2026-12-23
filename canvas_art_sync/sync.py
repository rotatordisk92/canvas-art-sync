"""One sync run, and the scheduler that starts runs."""
import collections
import datetime as dt
import hashlib
import os
import threading
import time

from . import images, store
from .immich import Immich, ImmichError
from .tv import TV, TVError

LOG = collections.deque(maxlen=300)
RETRY_MINUTES = 15          # a scheduled run that found the TV busy/off tries again this often...
RETRY_HOURS = 4             # ...for this long, then waits for the next scheduled time
_running = threading.Lock()


def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    LOG.append(line)
    print(line, flush=True)


def library_files():
    out = []
    for root, _, files in os.walk(store.LIBRARY):
        for f in files:
            if f.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff")):
                p = os.path.join(root, f)
                out.append({"path": p, "name": f, "taken": dt.datetime.fromtimestamp(os.path.getmtime(p)).isoformat()})
    return out


def _file_key(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "file:" + h.hexdigest()


def wanted(s):
    """Everything the settings ask for, newest first, without duplicates."""
    items, seen = [], set()
    if s["immich_url"] and s["immich_key"] and (s["albums"] or s["latest_enabled"]):
        im = Immich(s["immich_url"], s["immich_key"])
        for a in s["albums"]:
            items += [{**x, "source": "immich"} for x in im.album_images(a)]
        if s["latest_enabled"]:
            items += [{**x, "source": "immich"} for x in im.latest_images(int(s["latest_n"]))]
    if s["library_enabled"]:
        items += [{**x, "key": _file_key(x["path"]), "source": "file"} for x in library_files()]
    out = []
    for x in sorted(items, key=lambda x: x.get("taken", ""), reverse=True):
        if x["key"] not in seen:
            seen.add(x["key"])
            out.append(x)
    return out


def pending(s=None):
    s = s or store.settings()
    sent = store.state()["sent"]
    return [x for x in wanted(s) if x["key"] not in sent]


def tv_name(key):
    """The file name a photo gets on the TV: the TV keeps it, so its log can confirm deletes."""
    return "cas-" + hashlib.sha1(key.encode()).hexdigest()[:16] + ".jpg"


def legacy_tv_name(name):          # photos sent by 0.1/0.2 kept their own name
    return os.path.splitext(name)[0][:60] + ".jpg"


def fp_from_source(key, s, im=None):
    """Fingerprint of a sent photo that has none stored, from its source (if it still exists)."""
    try:
        if key.startswith("immich:") and s["immich_url"] and s["immich_key"]:
            raw = (im or Immich(s["immich_url"], s["immich_key"])).original(key[7:])
        else:
            raw = next((open(x["path"], "rb").read() for x in library_files() if _file_key(x["path"]) == key), None)
        jpg = images.prepare(raw, portrait="fit") if raw else None
        return images.fingerprint(jpg) if jpg else None
    except Exception:
        return None


def queue_removal(key, name, fp=None, why="removed"):
    store.update_state(lambda st: st.setdefault("remove", {}).__setitem__(key, {"name": name, "fp": fp, "why": why}))


def removals(s, want_keys):
    """Photos to take off the TV: removed by hand, plus (if set) sent photos that are no longer chosen."""
    st = store.state()
    out = dict(st.get("remove", {}))
    if s.get("remove_unchosen") and want_keys is not None:
        for k, v in st["sent"].items():
            if k not in want_keys and k not in out and not v.get("skipped"):
                out[k] = {"name": v.get("name", "?"), "fp": None, "why": "no longer chosen"}
    return out


def run(manual=False):
    """-> 'done' | 'nothing' | 'skipped' | 'failed' (also stored as last_run)."""
    if not _running.acquire(blocking=False):
        log("a sync is already running")
        return "skipped"
    started = dt.datetime.now().isoformat(timespec="seconds")
    result, detail = "failed", ""
    try:
        s = store.settings()
        if not s["tv_ip"]:
            raise TVError("no TV set up yet")
        want = wanted(s)                       # raises if Immich can't be read: then nothing is removed either
        sent = store.state()["sent"]
        todo = [x for x in want if x["key"] not in sent][: int(s["max_per_run"])]
        gone = list(removals(s, {x["key"] for x in want}).items())[: int(s["max_per_run"])]
        if not todo and not gone:
            result, detail = "nothing", "the TV is up to date"
            log(detail)
            return result
        tv = TV(s["tv_ip"], log=log)
        st = tv.state()
        allowed = ("art_dark", "art_showing") if (manual or s["allow_when_lit"]) else ("art_dark",)
        if st["mode"] not in allowed:
            result = "skipped"
            detail = {"unreachable": "TV is off or not reachable", "unauthorized": "TV has not accepted this app (ADB)",
                      "standby": "TV is in standby", "in_use": f"TV is in use ({st.get('foreground')})",
                      "art_showing": "Art Mode is visible (someone may be looking); waiting for the screen to go dark",
                      }.get(st["mode"], st["mode"])
            log(f"skipped: {detail}")
            return result
        im = Immich(s["immich_url"], s["immich_key"]) if s["immich_url"] else None
        removed = 0
        for key, info in gone:                # removals first (frees space; one photo per Delete-mode visit)
            fp = sent.get(key, {}).get("fp") or info.get("fp") or fp_from_source(key, s, im)
            if not fp:
                log(f"can't recognise {info['name']} on the TV any more (no copy left to compare): delete it on the TV yourself")
            else:
                path = tv.delete_photo(fp, info["name"])
                if path:
                    removed += 1
                    expect = sent.get(key, {}).get("tv_name") or legacy_tv_name(info["name"])
                    got = os.path.basename(path)
                    if not got.startswith(os.path.splitext(expect)[0]):
                        # a look-alike was deleted instead: forget it so it is sent again
                        other = next((k for k, v in sent.items() if got.startswith(os.path.splitext(v.get("tv_name") or legacy_tv_name(v.get("name", "")))[0])), None)
                        log(f"warning: the TV deleted {got}, expected {expect}" + ("; it will be sent again" if other else ""))
                        if other:
                            store.update_state(lambda st: st["sent"].pop(other, None))
            store.update_state(lambda st: (st["sent"].pop(key, None), st.setdefault("remove", {}).pop(key, None)))
        # Prepare uploads first, so the TV's dialog is open as briefly as possible.
        ready, skipped = [], []
        for x in todo:
            try:
                raw = im.original(x["id"]) if x["source"] == "immich" else open(x["path"], "rb").read()
                jpg = images.prepare(raw, portrait=s["portrait"])
            except Exception as e:
                log(f"could not read {x['name']}: {e}")
                continue
            if jpg is None:
                skipped.append(x)
                continue
            ready.append((x, tv_name(x["key"]), jpg))
        if skipped:   # portrait photos the settings skip: remember them so they are not read again
            store.update_state(lambda st: st["sent"].update({x["key"]: {"name": x["name"], "skipped": "portrait"} for x in skipped}))
        ok = 0
        if ready:
            log(f"opening the TV's upload page for {len(ready)} photo(s)")
            base = tv.open_upload()
            try:
                byname = {n: (x, j) for x, n, j in ready}
                for name, good in TV.upload(base, [(n, j) for _, n, j in ready], log=log):
                    if good:
                        ok += 1
                        x, j = byname[name]
                        rec = {"name": x["name"], "at": dt.datetime.now().isoformat(timespec="seconds"),
                               "source": x["source"], "tv_name": name, "fp": images.fingerprint(j)}
                        store.update_state(lambda st: st["sent"].__setitem__(x["key"], rec))
            finally:
                tv.close_upload(base)
        parts = []
        if ready:
            parts.append(f"sent {ok} of {len(ready)}")
        if gone:
            parts.append(f"removed {removed} of {len(gone)}")
        detail = ", ".join(parts) or "nothing to do"
        result = "done" if ok == len(ready) else "failed"
        log(detail)
        return result
    except (TVError, ImmichError) as e:
        detail = str(e)
        log(f"failed: {detail}")
        return result
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        log(f"failed: {detail}")
        return result
    finally:
        store.update_state(lambda st: st.__setitem__("last_run", {"at": started, "result": result, "detail": detail, "manual": manual}))
        _running.release()


def run_in_background(manual=True):
    threading.Thread(target=run, kwargs={"manual": manual}, daemon=True).start()


def next_time(s, now):
    if s["schedule"] == "daily":
        h, m = map(int, s["time"].split(":"))
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return t if t > now else t + dt.timedelta(days=1)
    if s["schedule"] == "interval":
        return now + dt.timedelta(hours=float(s["every_hours"]))
    return None


def scheduler():
    """Starts scheduled runs; a run that found the TV busy or off retries for a few hours."""
    due, retry_until = None, None
    while True:
        try:
            s = store.settings()
            now = dt.datetime.now()
            if due is None or store.state().get("plan") != [s["schedule"], s["time"], s["every_hours"]]:
                due = next_time(s, now)
                store.update_state(lambda st: (st.__setitem__("plan", [s["schedule"], s["time"], s["every_hours"]]),
                                               st.__setitem__("next_run", due.isoformat(timespec="minutes") if due else None)))
            if due and now >= due:
                r = run(manual=False)
                if r == "skipped" and (retry_until is None or now < retry_until):
                    retry_until = retry_until or now + dt.timedelta(hours=RETRY_HOURS)
                    due = now + dt.timedelta(minutes=RETRY_MINUTES)
                else:
                    retry_until = None
                    due = next_time(s, now + dt.timedelta(minutes=1))
                store.update_state(lambda st: st.__setitem__("next_run", due.isoformat(timespec="minutes") if due else None))
        except Exception as e:
            log(f"scheduler: {e}")
        time.sleep(30)
