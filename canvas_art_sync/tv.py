"""Talk to a Hisense CanvasTV over network ADB and its Art Mode phone-upload page.

How it works (found by reading the TV's Art Mode app, com.vt.arttv.artmode):
- Art Mode only accepts photos through its "Upload from mobile" dialog. Opening the dialog
  starts a small web server on port 19637 with a fresh random 6-digit path; the TV writes the
  address to its log ("generateServerUrl() serverUrl:http://IP:19637/NNNNNN/").
- Nothing else can start that server, so we open the dialog through the UI (found by label or
  view id, not by counting key presses), read the address from the log, upload, then close.
- Upload protocol (the page's own JavaScript): POST <base>start (fileCount), POST <base>upload
  (one file in field "data", answer "success."), GET <base>end, GET <base>exit.
"""
import os
import re
import subprocess
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET

ART_PKG = "com.vt.arttv.artmode"
UPLOAD_PORT = 19637
ADB_HOME = os.environ.get("ADB_HOME", "/data/adb")  # the ADB key lives here (the TV trusts it)


class TVError(Exception):
    pass


def _adb_env():
    os.makedirs(ADB_HOME, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = ADB_HOME
    env["ANDROID_USER_HOME"] = os.path.join(ADB_HOME, ".android")
    return env


def _multipart(fields, files):
    """fields: {name: value}; files: [(field, filename, bytes, content_type)]."""
    b = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for field, name, data, ctype in files:
        out.append(f'--{b}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                   f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")
    out.append(f"--{b}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={b}"


class TV:
    def __init__(self, ip, port=5555, log=print):
        self.ip = ip
        self.serial = f"{ip}:{port}"
        self.log = log

    # ---- ADB plumbing -------------------------------------------------------------------
    def _run(self, args, timeout=30, binary=False):
        try:
            p = subprocess.run(["adb", *args], capture_output=True, timeout=timeout, env=_adb_env())
        except subprocess.TimeoutExpired:
            raise TVError(f"adb {' '.join(args[:3])} timed out")
        return p.stdout if binary else p.stdout.decode(errors="replace") + p.stderr.decode(errors="replace")

    def adb(self, *args, timeout=30, binary=False):
        return self._run(["-s", self.serial, *args], timeout=timeout, binary=binary)

    def shell(self, cmd, timeout=30):
        return self.adb("shell", cmd, timeout=timeout)

    def connect(self):
        """-> 'device' (trusted), 'unauthorized' (accept the prompt on the TV), 'offline', 'unreachable'."""
        out = self._run(["connect", self.serial], timeout=15)
        if "cannot connect" in out or "failed to connect" in out or "No route" in out or "refused" in out:
            return "unreachable"
        for _ in range(3):
            devs = self._run(["devices"], timeout=10)
            m = re.search(re.escape(self.serial) + r"\s+(\w+)", devs)
            if m and m.group(1) != "offline":
                return m.group(1)
            time.sleep(2)
        return m.group(1) if m else "unreachable"

    def ready(self):
        st = self.connect()
        if st != "device":
            raise TVError({"unauthorized": "the TV has not accepted this app yet: accept 'Allow debugging?' on the TV",
                           "unreachable": "the TV does not answer (off, asleep, or Network debugging is off)",
                           }.get(st, f"ADB state: {st}"))

    # ---- what the TV is doing -----------------------------------------------------------
    def has_artmode(self):
        return "package:" in self.shell(f"pm path {ART_PKG}")

    def state(self):
        """-> dict with mode: unreachable | unauthorized | standby | in_use | art_dark | art_showing."""
        st = self.connect()
        if st != "device":
            return {"mode": st if st == "unauthorized" else "unreachable"}
        power = self.shell("dumpsys power | grep -E 'mWakefulness='")
        disp = self.shell("dumpsys display | grep -E 'mScreenState|mActualBacklight'")
        top = self.shell("dumpsys activity activities | grep -m1 mResumedActivity")
        wake = (re.search(r"mWakefulness=(\w+)", power) or [None, "?"])[1]
        screen = (re.search(r"mScreenState=(\w+)", disp) or [None, "?"])[1]
        bl = re.search(r"mActualBacklight=([\d.]+)", disp)
        backlight = float(bl.group(1)) if bl else None
        fg = (re.search(r"u0 ([\w.]+)/", top) or [None, ""])[1]
        if wake != "Awake":
            mode = "standby"
        elif fg != ART_PKG:
            mode = "in_use"
        elif screen != "ON" or (backlight is not None and backlight == 0):
            mode = "art_dark"
        else:
            mode = "art_showing"
        return {"mode": mode, "wakefulness": wake, "screen": screen, "backlight": backlight, "foreground": fg}

    # ---- UI -----------------------------------------------------------------------------
    def ui(self):
        # The old file is removed first: a dump taken during an animation fails, and cat would
        # otherwise return the previous screen.
        for _ in range(4):
            out = self.shell("rm -f /sdcard/canvas-art-sync-ui.xml; uiautomator dump /sdcard/canvas-art-sync-ui.xml >/dev/null 2>&1; "
                             "cat /sdcard/canvas-art-sync-ui.xml 2>/dev/null", timeout=40)
            i = out.find("<?xml")
            if i >= 0:
                try:
                    return ET.fromstring(out[i:].strip())
                except ET.ParseError:
                    pass
            time.sleep(1.5)
        raise TVError("could not read the TV screen (uiautomator)")

    @staticmethod
    def find(root, text=None, rid=None):
        for n in root.iter("node"):
            if text and not n.get("text", "").startswith(text):
                continue
            if rid and not n.get("resource-id", "").endswith(rid):
                continue
            x1, y1, x2, y2 = map(int, re.findall(r"\d+", n.get("bounds", "")))
            return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def wait_for(self, *targets, timeout=8):
        """Poll the screen until one of targets ({'text': ...} or {'rid': ...}) shows;
        -> (root, index of the target found, its centre) or (root, None, None)."""
        end = time.time() + timeout
        while True:
            root = self.ui()
            for i, t in enumerate(targets):
                xy = self.find(root, **t)
                if xy:
                    return root, i, xy
            if time.time() > end:
                return root, None, None
            time.sleep(0.7)

    # ---- the Art Mode menu: two rows that follow the remote's focus --------------------
    ROWS = {1: "top_category", 2: "second_category"}

    @staticmethod
    def _box(n):
        return tuple(map(int, re.findall(r"\d+", n.get("bounds", "")))) or (0, 0, 0, 0)

    @staticmethod
    def _inside(a, b):
        return a[0] >= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] <= b[3]

    def _row(self, root, n):
        """-> (row box, [(label, focused, selected)] left to right, focus box) or None if not shown."""
        row = next((x for x in root.iter("node") if x.get("resource-id", "").endswith("/" + self.ROWS[n])), None)
        if row is None:
            return None
        focus = next((x for x in root.iter("node") if x.get("focused") == "true"), None)
        fbox = self._box(focus) if focus is not None else None
        items = []
        for t in row.iter("node"):
            if t.get("text"):
                b = self._box(t)
                items.append((t.get("text").strip(), bool(fbox and self._inside(b, fbox)), t.get("selected") == "true"))
        items.sort(key=lambda it: 0)  # uiautomator lists them left to right already
        return self._box(row), items, fbox

    def _goto(self, n, label):
        """Make `label` the chosen item of menu row n (1 = tabs, 2 = sub-categories)."""
        woke = 0
        for _ in range(14):
            root = self.ui()
            got = self._row(root, n)
            if got is None:   # the menu hides after ~10 idle seconds: wake it again
                if woke >= 2:
                    raise TVError("the Art Mode menu keeps closing")
                woke += 1
                self.key("DPAD_CENTER"); time.sleep(1.5); continue
            rbox, items, fbox = got
            names = [it[0] for it in items]
            want = next((i for i, x in enumerate(names) if x.startswith(label)), None)
            if want is None:
                raise TVError(f"'{label}' is not in the Art Mode menu ({', '.join(names)})")
            in_row = bool(fbox and self._inside(fbox, rbox))
            cur = next((i for i, it in enumerate(items) if it[1]), None) if in_row else None
            if n == 1:
                # Tabs follow the focus. With the focus in this row, the focused tab is the open one
                # (the 'selected' flag is stale then); with the focus elsewhere, 'selected' is right.
                if not in_row:
                    sel = next((i for i, it in enumerate(items) if it[2]), None)
                    if sel == want:
                        return
                    self.key("DPAD_UP"); time.sleep(0.6); continue
                if cur == want:
                    return
            else:
                if in_row and cur == want:
                    return
                if not in_row:
                    self.key("DPAD_UP" if fbox and fbox[1] > rbox[3] else "DPAD_DOWN"); time.sleep(0.6); continue
            self.key("DPAD_RIGHT" if want > (cur or 0) else "DPAD_LEFT")
            self.log(f"menu: {names[cur] if cur is not None else '?'} → {label}")
            time.sleep(0.8)
        raise TVError(f"could not move to '{label}' in the Art Mode menu")

    def tap(self, xy, what):
        self.shell(f"input tap {xy[0]} {xy[1]}")
        self.log(f"tapped {what}")

    def key(self, name):
        self.shell(f"input keyevent KEYCODE_{name}")

    # ---- deleting one photo from My Photos ----------------------------------------------
    # Art Mode deletes through its own screen only: My Photos → full grid → Edit → Delete, then OK
    # on a tile deletes it at once (no question). Every risky press is checked on the screen first.
    def _screen(self):
        import io
        from PIL import Image
        png = self.adb("exec-out", "screencap -p", timeout=30, binary=True)
        return Image.open(io.BytesIO(png)).convert("RGB")

    def _focused(self, root):
        n = next((x for x in root.iter("node") if x.get("focused") == "true"), None)
        return (n.get("resource-id", ""), self._box(n)) if n is not None else ("", None)

    def _tiles(self, root):
        return [self._box(n) for n in root.iter("node") if n.get("resource-id", "").endswith("/image_view")]

    def _open_grid(self):
        root = self.ui()
        if self.find(root, rid="picture_gridview"):
            return
        if self.find(root, rid="phone_input_title"):
            self.key("BACK"); time.sleep(1.5); root = self.ui()
        if not (self.find(root, text="Photo Collections") or self.find(root, rid="add_photo")):
            self.key("DPAD_CENTER")
            _, i, _ = self.wait_for({"rid": "add_photo"}, {"text": "Photo Collections"})
            if i is None:
                raise TVError("Art Mode menu did not appear")
        root = self.ui()
        if not self.find(root, rid="add_photo"):
            self._goto(1, "Photo Collections")
            self._goto(2, "My Photos")
        for _ in range(4):                        # down from the menu rows into the strip, then the grid
            root = self.ui()
            if self.find(root, rid="picture_gridview"):
                return
            if self._row(root, 1) is None and not self.find(root, rid="picture_lineview"):
                self.key("DPAD_CENTER"); time.sleep(1.5); continue   # the menu hid meanwhile
            self.key("DPAD_DOWN"); time.sleep(1)
        raise TVError("could not open the My Photos grid")

    def _enter_delete_mode(self):
        for _ in range(8):                        # focus the Edit button: Up to the title row, then Right
            root = self.ui()
            rid, box = self._focused(root)
            if rid.endswith("/cl_spinner_root"):
                break
            self.key("DPAD_RIGHT" if box and box[1] < 200 else "DPAD_UP"); time.sleep(0.7)
        else:
            raise TVError("could not reach the Edit button")
        self.shell("logcat -c")
        self.key("DPAD_CENTER"); time.sleep(1.2)
        root = self.ui()
        rows = {n.get("text"): self._box(n) for n in root.iter("node") if n.get("resource-id", "").endswith("/item_spinner_text")}
        if "Delete" not in rows or "Delete All" not in rows:
            self.key("BACK")
            raise TVError(f"the Edit list looks different than expected ({', '.join(rows)})")
        img = self._screen().convert("L")

        def bright(b):   # the empty right end of a row: highlighted rows are light
            from PIL import ImageStat
            return ImageStat.Stat(img.crop((b[2] - 60, b[1] + 8, b[2] - 8, b[3] - 8))).mean[0]
        if not bright(rows["Delete"]) > bright(rows["Delete All"]) + 60:
            self.key("BACK")
            raise TVError("could not confirm that 'Delete' (not 'Delete All') is highlighted; nothing was chosen")
        self.key("DPAD_CENTER"); time.sleep(1.2)
        if "onSpinnerItemSelected text:Delete action:btn_delete" not in self.shell("logcat -d -s PictureBrowserView"):
            self.key("BACK")
            raise TVError("the TV did not switch to Delete mode")

    def _delete_matching(self, fp):
        """In Delete mode: find the tile that looks like fp, focus it, check it once more, press OK.
        -> the TV's path of the deleted file, or None if no tile looks like it."""
        from .images import MARGIN, SAME, TWIN, distance, fingerprint
        last_focus, stuck = None, 0
        for _ in range(80):
            root = self.ui()
            img = self._screen()
            tiles = self._tiles(root)
            _, fbox = self._focused(root)
            scores = sorted((distance(fp, fingerprint(img.crop((b[0] + 4, b[1] + 4, b[2] - 4, b[3] - 4)))), b) for b in tiles)
            if scores and scores[0][0] <= SAME:
                best, box = scores[0]
                if len(scores) > 1:
                    nxt = scores[1][0]
                    twins = best <= TWIN and nxt <= TWIN
                    if not twins and (nxt < best + MARGIN or nxt < 2 * best):
                        raise TVError(f"two photos on the TV look too alike to be sure ({best:.2f} vs {nxt:.2f}); nothing was deleted")
                if fbox and abs((fbox[0] + fbox[2]) - (box[0] + box[2])) < 40 and abs((fbox[1] + fbox[3]) - (box[1] + box[3])) < 40:
                    # the focused tile itself is the match (checked on this very screenshot): delete it
                    self.log(f"the focused tile matches ({best:.2f}; next best {scores[1][0] if len(scores) > 1 else '-'}): deleting it")
                    self.shell("logcat -c")
                    self.key("DPAD_CENTER"); time.sleep(2)
                    m = re.findall(r"delete --file:(\S+) --result:true", self.shell("logcat -d -s PictureBrowserView"))
                    if not m:
                        raise TVError("the TV did not confirm the delete")
                    return m[-1]
                cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
                fx, fy = ((fbox[0] + fbox[2]) / 2, (fbox[1] + fbox[3]) / 2) if fbox else (0, 0)
                self.key("DPAD_DOWN" if cy - fy > 60 else "DPAD_UP" if fy - cy > 60 else "DPAD_RIGHT" if cx > fx else "DPAD_LEFT")
                time.sleep(0.7)
                continue
            if scores and scores[0][0] < SAME + MARGIN:
                raise TVError(f"a photo on the TV looks similar but not the same ({scores[0][0]:.2f}); nothing was deleted")
            # not on this screen: move down a row (the grid scrolls); the end = focus stops moving
            stuck = stuck + 1 if fbox == last_focus else 0
            if stuck >= 2:
                return None
            last_focus = fbox
            self.key("DPAD_DOWN"); time.sleep(0.8)
        raise TVError("gave up looking for the photo")

    def _leave_menu(self):
        """Back out of Delete mode / the grid / the menu, without the 'exit Art Mode?' question."""
        for _ in range(4):
            root = self.ui()
            if self.find(root, text="Do you want to exit"):
                xy = self.find(root, text="No")
                if xy:
                    self.tap(xy, "No")
                continue
            if not (self.find(root, rid="picture_gridview") or self._row(root, 1) or self.find(root, rid="item_spinner_text")):
                return
            self.key("BACK"); time.sleep(1.2)

    def delete_photo(self, fp, what="photo"):
        """Delete the photo that looks like fp from Art Mode's My Photos.
        -> the TV's path of the deleted file, or None if it is not on the TV (any more)."""
        st = self.state()
        if st["mode"] not in ("art_dark", "art_showing"):
            raise TVError(f"Art Mode is not on screen (state: {st['mode']})")
        try:
            self._open_grid()
            self._enter_delete_mode()
            path = self._delete_matching(fp)
            self.log(f"deleted {what} from the TV ({os.path.basename(path)})" if path else f"{what} is not on the TV")
            return path
        except TVError as e:
            where = self.snapshot(f"deleting {what}: {e}")
            raise TVError(f"{e} (what the TV showed is saved in {where})" if where else str(e)) from None
        finally:
            self._leave_menu()

    # ---- the upload dialog --------------------------------------------------------------
    def open_upload(self):
        """Open Art Mode's 'Upload from mobile' dialog; -> base URL like http://IP:19637/123456/.
        On failure the TV's screen is saved (see snapshot) so the reason can be seen later."""
        try:
            return self._open_upload()
        except TVError as e:
            where = self.snapshot(str(e))
            raise TVError(f"{e} (what the TV showed is saved in {where})" if where else str(e)) from None

    def snapshot(self, reason, keep=10):
        """Save a screenshot + the screen's layout to DATA_DIR/debug/<time>/; keeps the newest `keep`.
        (Art Mode blacks out the art itself in screenshots; menus and dialogs are visible.)"""
        base = os.path.join(os.environ.get("DATA_DIR", "/data"), "debug")
        d = os.path.join(base, time.strftime("%Y-%m-%d_%H%M%S"))
        try:
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "reason.txt"), "w") as f:
                f.write(reason + "\n")
            self.connect()
            png = self.adb("exec-out", "screencap -p", timeout=30, binary=True)
            if png:
                with open(os.path.join(d, "screen.png"), "wb") as f:
                    f.write(png)
            root = self.ui()
            ET.ElementTree(root).write(os.path.join(d, "screen.xml"), encoding="utf-8")
        except Exception as e:
            self.log(f"could not save the TV screen: {e}")
        for old in sorted(os.listdir(base))[:-keep]:
            for f in os.listdir(os.path.join(base, old)):
                os.remove(os.path.join(base, old, f))
            os.rmdir(os.path.join(base, old))
        self.log(f"saved what the TV showed: debug/{os.path.basename(d)}")
        return "debug/" + os.path.basename(d)

    def _open_upload(self):
        st = self.state()
        if st["mode"] not in ("art_dark", "art_showing"):
            raise TVError(f"Art Mode is not on screen (state: {st['mode']})")
        # Tabs follow the remote's focus (a tap does not switch them); buttons and tiles take taps.
        # Every step is confirmed on screen; the menu hides after ~10 idle seconds, so no long waits.
        self.shell("logcat -c")
        root = self.ui()
        if self.find(root, rid="phone_input_title"):          # a dialog left open: its code is unknown
            self.key("BACK"); time.sleep(1.5); root = self.ui()
        if self.find(root, rid="picture_gridview"):           # the full-screen photo grid: Back closes the menu
            self.key("BACK"); time.sleep(1.5); root = self.ui()
        if not self.find(root, text="Upload from mob"):
            if not self.find(root, rid="add_photo"):
                if not self.find(root, text="Photo Collections"):
                    self.key("DPAD_CENTER")                     # wake the gallery menu
                    root, i, _ = self.wait_for({"rid": "add_photo"}, {"text": "Photo Collections"})
                    if i is None:
                        raise TVError("Art Mode menu did not appear (is the TV's language English?)")
                if not self.find(root, rid="add_photo"):
                    # Both menu rows follow the remote's focus, and the TV remembers the last choice,
                    # so read where we are and step there, confirming every press.
                    self._goto(1, "Photo Collections")
                    self._goto(2, "My Photos")
                    root, i, _ = self.wait_for({"rid": "add_photo"})
                    if i is None:
                        raise TVError("the + (add photos) button was not found")
                self.tap(self.find(root, rid="add_photo"), "+")
            root, i, _ = self.wait_for({"text": "Upload from mob"})
            if i is None:
                raise TVError("'Upload from mobile' not found")
        self.tap(self.find(root, text="Upload from mob"), "Upload from mobile")
        for _ in range(15):
            time.sleep(1)
            m = re.findall(r"serverUrl:(http://[\d.]+:%d/\d+/)" % UPLOAD_PORT, self.shell("logcat -d -s HttpServerManager--"))
            if m:
                return m[-1]
        raise TVError("the upload page did not start (no address in the TV log)")

    def close_upload(self, base):
        try:
            urllib.request.urlopen(base + "exit", timeout=10).read()
        except Exception:
            pass
        time.sleep(1.5)
        self.key("BACK")          # back from My Photos to the art; one more would ask to exit Art Mode

    @staticmethod
    def upload(base, files, log=print):
        """files: [(filename, jpeg bytes)]; yields (filename, accepted) per file."""
        body, ctype = _multipart({"fileCount": len(files)}, [])
        urllib.request.urlopen(urllib.request.Request(base + "start", body, {"Content-Type": ctype}), timeout=20).read()
        ok = failed = 0
        for name, data in files:
            body, ctype = _multipart({}, [("data", name, data, "image/jpeg")])
            try:
                ans = urllib.request.urlopen(urllib.request.Request(base + "upload", body, {"Content-Type": ctype}),
                                             timeout=90).read().decode(errors="replace").strip()
            except Exception as e:
                ans = str(e)
            if ans == "success.":
                ok += 1
            else:
                failed += 1
                log(f"TV refused {name}: {ans[:120]}")
            yield name, ans == "success."
        try:
            urllib.request.urlopen(base + "end", timeout=20).read()
        except Exception:
            pass
