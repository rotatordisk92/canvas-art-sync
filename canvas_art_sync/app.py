"""Web page + scheduler. Run: python -m canvas_art_sync.app"""
import functools
import hmac
import os
import re
import threading

from flask import Flask, Response, jsonify, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

from . import store, sync
from .immich import Immich, ImmichError
from .tv import TV, TVError

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
VERSION = os.environ.get("APP_VERSION", "dev")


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
    return {"version": VERSION}


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/")
@guarded
def home():
    s = store.settings()
    if not s["tv_ip"]:
        return redirect(url_for("setup"))
    st = store.state()
    try:
        todo = len(sync.pending(s))
        todo_err = ""
    except Exception as e:
        todo, todo_err = None, str(e)
    sent = [dict(v, key=k) for k, v in st["sent"].items() if not v.get("skipped")]
    sent.sort(key=lambda v: v.get("at", ""), reverse=True)
    return render_template("home.html", s=s, st=st, todo=todo, todo_err=todo_err, sent=sent[:30],
                           sent_count=len(sent), log=list(sync.LOG)[-40:], running=sync._running.locked())


@app.get("/api/tv")
@guarded
def api_tv():
    s = store.settings()
    if not s["tv_ip"]:
        return jsonify({"mode": "not set up"})
    try:
        return jsonify(TV(s["tv_ip"]).state())
    except TVError as e:
        return jsonify({"mode": "error", "error": str(e)})


@app.get("/api/status")
@guarded
def api_status():
    st = store.state()
    return jsonify({"last_run": st.get("last_run"), "next_run": st.get("next_run"),
                    "sent": sum(1 for v in st["sent"].values() if not v.get("skipped")),
                    "running": sync._running.locked(), "version": VERSION})


@app.post("/sync")
@guarded
def sync_now():
    sync.run_in_background(manual=True)
    return redirect(url_for("home"))


# ---- setup wizard: IP -> ADB trust -> Art Mode present -> test the upload page ----------
@app.route("/setup", methods=["GET", "POST"])
@guarded
def setup():
    s = store.settings()
    step, msg, ok = "ip", "", False
    if request.method == "POST":
        action = request.form.get("action")
        if action == "ip":
            ip = request.form.get("ip", "").strip()
            if not re.fullmatch(r"[\w.-]+", ip):
                msg = "Type the TV's IP address, for example 192.168.1.50."
            else:
                s = store.save_settings(tv_ip=ip)
                action = "connect"
        if action == "connect":
            st = TV(s["tv_ip"], log=sync.log).connect()
            if st == "device":
                step, action = "app", "app"
            elif st == "unauthorized":
                step, msg = "trust", "The TV shows “Allow USB debugging?” (or “Allow debugging?”). Tick “Always allow from this computer”, select Allow, then press Check again."
            else:
                step, msg = "trust", f"The TV does not answer on {s['tv_ip']}:5555 ({st}). Check the IP, that the TV is on, and that Network debugging is on in Developer options. Then press Check again."
        if action == "app":
            try:
                ok = TV(s["tv_ip"]).has_artmode()
            except TVError as e:
                ok, msg = False, str(e)
            step = "test" if ok else "app"
            if not ok:
                msg = msg or "This TV has no Hisense Art Mode app (com.vt.arttv.artmode). canvas-art-sync only works with Art Mode."
        if action == "test":
            tv = TV(s["tv_ip"], log=sync.log)
            try:
                base = tv.open_upload()
                tv.close_upload(base)
                step, ok, msg = "done", True, f"The upload page opened and closed again ({base.rsplit(':', 1)[0]}:…). Setup is complete."
            except TVError as e:
                step, msg = "test", f"{e}. Make sure Art Mode is on the screen, then try again."
    return render_template("setup.html", s=s, step=step, msg=msg, ok=ok)


# ---- sources: Immich albums / latest N / photos uploaded here --------------------------
@app.route("/sources", methods=["GET", "POST"])
@guarded
def sources():
    s, msg, albums = store.settings(), "", None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "immich":
            s = store.save_settings(immich_url=request.form.get("immich_url", "").strip(),
                                    immich_key=request.form.get("immich_key", "").strip() or s["immich_key"])
            msg = "Immich settings saved."
        elif action == "choose":
            s = store.save_settings(albums=request.form.getlist("album"),
                                    latest_enabled=bool(request.form.get("latest_enabled")),
                                    latest_n=max(1, min(2000, int(request.form.get("latest_n") or 50))),
                                    library_enabled=bool(request.form.get("library_enabled")),
                                    portrait=request.form.get("portrait", "fit"))
            msg = "Saved."
        elif action == "upload":
            n = 0
            os.makedirs(store.LIBRARY, exist_ok=True)
            for f in request.files.getlist("photos"):
                name = secure_filename(os.path.basename(f.filename or ""))
                if not name or not name.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff")):
                    continue
                dest, i = os.path.join(store.LIBRARY, name), 1
                while os.path.exists(dest):
                    stem, ext = os.path.splitext(name)
                    dest, i = os.path.join(store.LIBRARY, f"{stem}-{i}{ext}"), i + 1
                f.save(dest)
                n += 1
            msg = f"Added {n} photo(s) to the library."
    if s["immich_url"] and s["immich_key"]:
        try:
            albums = Immich(s["immich_url"], s["immich_key"]).albums()
        except ImmichError as e:
            msg = (msg + " " if msg else "") + str(e)
    return render_template("sources.html", s=s, msg=msg, albums=albums, library=sync.library_files())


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
