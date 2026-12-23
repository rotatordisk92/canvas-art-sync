"""Web page + scheduler. Run: python -m canvas_art_sync.app

The page is written for someone who has never used it: a first-run guide (TV → photos → when),
then a home page that says in plain words what will happen next."""
import functools
import hashlib
import hmac
import os
import re
import threading
import urllib.request

from flask import Flask, Response, jsonify, redirect, render_template, request, url_for
from PIL import Image, ImageOps
from werkzeug.utils import secure_filename

from . import images, store, sync  # images registers HEIC support
from .immich import Immich, ImmichError
from .tv import TV, TVError

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
VERSION = os.environ.get("APP_VERSION", "dev")
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff")
STEPS = ["tv", "photos", "schedule"]


def guarded(view):
    """Optional HTTP basic auth (any user name, password = ADMIN_PASSWORD)."""
    @functools.wraps(view)
    def wrapper(*a, **kw):
        if PASSWORD:
            auth = request.authorization
            if not auth or not hmac.compare_digest(auth.password or "", PASSWORD):
                return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="canvas-art-sync"'})
        return view(*a, **kw)
    return wrapper


@app.context_processor
def common():
    s = store.settings()
    page = {"home": "home", "tv_page": "tv", "photos": "photos", "schedule": "schedule"}.get(request.endpoint, "")
    return {"version": VERSION, "onboarded": s.get("onboarded"), "steps": STEPS, "page": page}


def _library_path(name):
    root = os.path.realpath(store.LIBRARY)
    p = os.path.realpath(os.path.join(root, name))
    if not p.startswith(root + os.sep):
        raise ValueError("bad name")
    return p


def _immich(s):
    return Immich(s["immich_url"], s["immich_key"]) if s["immich_url"] and s["immich_key"] else None


def summary(s):
    """What the settings choose, what is already on the TV, what the next run sends."""
    try:
        want = sync.wanted(s)
    except Exception as e:
        return {"error": str(e)}
    sent = store.state()["sent"]
    todo = [x for x in want if x["key"] not in sent]
    skipped = sum(1 for x in want if sent.get(x["key"], {}).get("skipped"))
    remove = len(sync.removals(s, {x["key"] for x in want}))
    return {"chosen": len(want), "on_tv": len(want) - len(todo) - skipped, "todo": len(todo), "skipped": skipped, "remove": remove,
            "next_batch": min(len(todo), int(s["max_per_run"])), "error": ""}


@app.template_filter("when")
def when(iso):
    """'2026-12-23T03:00' -> 'tonight at 3:00 AM' / 'Wed 24 Dec at 3:00 AM' (plain words for the page)."""
    import datetime as dt
    if not iso:
        return ""
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    clock = t.strftime("%I:%M %p").lstrip("0")
    days = (t.date() - dt.date.today()).days
    if days == 0:
        return ("tonight" if t.hour >= 18 or t.hour < 5 else "today") + " at " + clock
    if days == 1:
        return ("tonight" if t.hour < 5 else "tomorrow") + " at " + clock
    if days == -1:
        return "yesterday at " + clock
    return t.strftime("%a %d %b") + " at " + clock


@app.get("/healthz")
def healthz():
    return "ok"


# ---- home -------------------------------------------------------------------------------
@app.get("/")
@guarded
def home():
    s = store.settings()
    if not s.get("onboarded"):
        # resume the guide at the first step not finished yet
        if not s["tv_ip"]:
            return redirect(url_for("welcome"))
        return redirect(url_for("photos") if s.get("tv_tested") else url_for("tv_page"))
    st = store.state()
    recent = sorted(([k, v] for k, v in st["sent"].items() if not v.get("skipped")), key=lambda kv: kv[1].get("at", ""), reverse=True)[:12]
    return render_template("home.html", s=s, st=st, sum=summary(s), recent=recent, log=list(sync.LOG)[-60:],
                           running=sync._running.locked(), captures=_captures())


def _captures():
    """Screens saved when a step on the TV failed (newest first)."""
    base = os.path.join(store.DATA, "debug")
    out = []
    for name in sorted(os.listdir(base), reverse=True) if os.path.isdir(base) else []:
        try:
            with open(os.path.join(base, name, "reason.txt")) as f:
                reason = f.read().strip()
        except OSError:
            reason = ""
        out.append({"name": name, "reason": reason, "png": os.path.exists(os.path.join(base, name, "screen.png"))})
    return out


@app.get("/debug/<name>/<file>")
@guarded
def debug_file(name, file):
    if file not in ("screen.png", "screen.xml", "reason.txt") or not re.fullmatch(r"[\w-]+", name):
        return "", 404
    p = os.path.join(store.DATA, "debug", name, file)
    if not os.path.exists(p):
        return "", 404
    with open(p, "rb") as f:
        return Response(f.read(), mimetype={"png": "image/png", "xml": "text/xml", "txt": "text/plain"}[file.rsplit(".", 1)[1]])


@app.get("/welcome")
@guarded
def welcome():
    return render_template("welcome.html")


@app.post("/send")
@guarded
def send_now():
    sync.run_in_background(manual=True)
    return redirect(url_for("home"))


@app.get("/api/status")
@guarded
def api_status():
    st = store.state()
    return jsonify({"last_run": st.get("last_run"), "next_run": st.get("next_run"), "running": sync._running.locked(),
                    "sent": sum(1 for v in st["sent"].values() if not v.get("skipped")), "version": VERSION})


@app.get("/api/tv")
@guarded
def api_tv():
    s = store.settings()
    if not s["tv_ip"]:
        return jsonify({"mode": "not_set_up"})
    try:
        return jsonify(TV(s["tv_ip"]).state())
    except TVError as e:
        return jsonify({"mode": "error", "error": str(e)})


# ---- step 1: the TV ---------------------------------------------------------------------
@app.route("/tv", methods=["GET", "POST"])
@guarded
def tv_page():
    s, msg = store.settings(), ""
    if request.method == "POST":
        ip = request.form.get("ip", "").strip()
        if re.fullmatch(r"[A-Za-z0-9.-]+", ip):
            s = store.save_settings(tv_ip=ip, tv_tested=False)
        else:
            msg = "That doesn't look like an address. It looks like 192.168.1.50."
    return render_template("tv.html", s=s, msg=msg, bad=bool(msg))


@app.get("/api/tv/check")
@guarded
def api_tv_check():
    """Polled by the TV page: connection state, then whether Art Mode is there."""
    s = store.settings()
    if not s["tv_ip"]:
        return jsonify({"state": "no_ip"})
    tv = TV(s["tv_ip"])
    try:
        st = tv.connect()
        out = {"state": st}
        if st == "device":
            out["artmode"] = tv.has_artmode()
            out["mode"] = tv.state()["mode"]
        return jsonify(out)
    except TVError as e:
        return jsonify({"state": "error", "error": str(e)})


@app.post("/api/tv/test")
@guarded
def api_tv_test():
    s = store.settings()
    tv = TV(s["tv_ip"], log=sync.log)
    try:
        base = tv.open_upload()
        tv.close_upload(base)
        store.save_settings(tv_tested=True)
        return jsonify({"ok": True})
    except TVError as e:
        return jsonify({"ok": False, "error": str(e)})


# ---- step 2: photos ---------------------------------------------------------------------
@app.route("/photos", methods=["GET", "POST"])
@guarded
def photos():
    s, msg, bad = store.settings(), "", False
    if request.method == "POST":
        action = request.form.get("action")
        if action == "immich_connect":
            url = request.form.get("immich_url", "").strip().rstrip("/")
            key = request.form.get("immich_key", "").strip() or s["immich_key"]
            try:
                n = len(Immich(url, key).albums())
                s = store.save_settings(immich_url=url, immich_key=key)
                msg = f"Connected to Immich. {n} albums found: pick the ones you want below."
            except ImmichError as e:
                msg, bad = f"Couldn't connect to Immich: {e}", True
        elif action == "immich_disconnect":
            s = store.save_settings(immich_url="", immich_key="", albums=[], latest_enabled=False)
            msg = ("Disconnected from Immich. Its photos are removed from your TV at the next sync." if s.get("remove_unchosen")
                   else "Disconnected from Immich. Photos already on your TV stay there.")
        elif action == "immich_choose":
            s = store.save_settings(albums=request.form.getlist("album"),
                                    latest_enabled=bool(request.form.get("latest_enabled")),
                                    latest_n=max(1, min(2000, int(request.form.get("latest_n") or 50))))
            msg = "Saved."
        elif action == "library_toggle":
            s = store.save_settings(library_enabled=bool(request.form.get("library_enabled")))
            msg = "Saved."
        elif action == "remove":
            try:
                path = _library_path(request.form.get("name", ""))
                key = sync._file_key(path)
                rec = store.state()["sent"].get(key)
                if rec and not rec.get("skipped"):     # on the TV: queue it, with what it looks like
                    fp = rec.get("fp")
                    if not fp:
                        jpg = images.prepare(open(path, "rb").read(), portrait="fit")
                        fp = images.fingerprint(jpg) if jpg else None
                    sync.queue_removal(key, rec.get("name", os.path.basename(path)), fp)
                    msg = "Deleted here. It is removed from your TV at the next sync (or click Sync now on Home)."
                else:
                    msg = "Deleted here. It was never on your TV."
                os.remove(path)
            except (ValueError, OSError) as e:
                msg, bad = f"Couldn't remove that photo: {e}", True
        elif action == "keep_in_step":
            s = store.save_settings(remove_unchosen=bool(request.form.get("remove_unchosen")))
            msg = "Saved."
        elif action == "portrait":
            s = store.save_settings(portrait=request.form.get("portrait", "fit"))
            if s["portrait"] == "fit":   # tall photos skipped earlier become eligible again
                store.update_state(lambda st: st.__setitem__("sent", {k: v for k, v in st["sent"].items() if not v.get("skipped")}))
            msg = "Saved."
    im = None
    if _immich(s):
        try:
            im = {"albums": _immich(s).albums(), "error": ""}
        except ImmichError as e:
            im = {"albums": [], "error": str(e)}
    sent = store.state()["sent"]
    lib = sorted(sync.library_files(), key=lambda x: x["taken"], reverse=True)
    for x in lib:
        x["rel"] = os.path.relpath(x["path"], store.LIBRARY)
        rec = sent.get(sync._file_key(x["path"]))
        x["sent_at"] = rec.get("at") if rec and not rec.get("skipped") else None
        x["skipped"] = bool(rec and rec.get("skipped"))
    return render_template("photos.html", s=s, msg=msg, bad=bad, immich=im, library=lib, sum=summary(s))


@app.post("/upload")
@guarded
def upload():
    """Photos from the browser (file picker, folder picker or drag and drop)."""
    n = 0
    os.makedirs(store.LIBRARY, exist_ok=True)
    for f in request.files.getlist("photos"):
        name = secure_filename(os.path.basename(f.filename or ""))
        if not name or not name.lower().endswith(PHOTO_EXT):
            continue
        dest, i = os.path.join(store.LIBRARY, name), 1
        while os.path.exists(dest):
            stem, ext = os.path.splitext(name)
            dest, i = os.path.join(store.LIBRARY, f"{stem}-{i}{ext}"), i + 1
        f.save(dest)
        n += 1
    return jsonify({"added": n})


def _thumb_response(cache, make):
    if not os.path.exists(cache):
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        try:
            im = ImageOps.exif_transpose(make()).convert("RGB")
            im.thumbnail((360, 360))
            im.save(cache, "JPEG", quality=80)
        except Exception:
            return "", 404
    with open(cache, "rb") as f:
        return Response(f.read(), mimetype="image/jpeg", headers={"Cache-Control": "max-age=86400"})


@app.get("/thumb/file/<path:name>")
@guarded
def thumb_file(name):
    try:
        src = _library_path(name)
    except ValueError:
        return "", 404
    if not os.path.exists(src):
        return "", 404
    key = hashlib.sha1(f"{src}{os.path.getmtime(src)}".encode()).hexdigest()
    return _thumb_response(os.path.join(store.DATA, "thumbs", key + ".jpg"), lambda: Image.open(src))


@app.get("/thumb/key/<path:key>")
@guarded
def thumb_key(key):
    """Thumbnail of something already sent: an Immich photo, or an uploaded file still here."""
    cache = os.path.join(store.DATA, "thumbs", hashlib.sha1(key.encode()).hexdigest() + ".jpg")
    if key.startswith("immich:"):
        s = store.settings()
        if not os.path.exists(cache) and not _immich(s):
            return "", 404
        import io

        def fetch():
            req = urllib.request.Request(f"{s['immich_url']}/api/assets/{key[7:]}/thumbnail", headers={"x-api-key": s["immich_key"]})
            return Image.open(io.BytesIO(urllib.request.urlopen(req, timeout=20).read()))
        return _thumb_response(cache, fetch)
    for x in sync.library_files():
        if sync._file_key(x["path"]) == key:
            return _thumb_response(cache, lambda: Image.open(x["path"]))
    return "", 404


# ---- step 3: when -----------------------------------------------------------------------
@app.route("/schedule", methods=["GET", "POST"])
@guarded
def schedule():
    s, msg = store.settings(), ""
    if request.method == "POST":
        t = request.form.get("time", "03:00")
        s = store.save_settings(schedule=request.form.get("schedule", "daily"),
                                time=t if re.fullmatch(r"\d\d:\d\d", t) else "03:00",
                                every_hours=max(1, min(168, int(request.form.get("every_hours") or 6))),
                                allow_when_lit=bool(request.form.get("allow_when_lit")),
                                max_per_run=max(1, min(200, int(request.form.get("max_per_run") or 30))))
        if request.form.get("finish"):
            store.save_settings(onboarded=True)
            return redirect(url_for("home"))
        msg = "Saved."
    return render_template("schedule.html", s=s, msg=msg, st=store.state())


def main():
    from waitress import serve
    threading.Thread(target=sync.scheduler, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    sync.log(f"canvas-art-sync {VERSION} on port {port}")
    serve(app, host="0.0.0.0", port=port, threads=8)


if __name__ == "__main__":
    main()
