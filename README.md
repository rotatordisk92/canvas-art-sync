# canvas-art-sync

Keep your own photos in the **Art Mode** of a **Hisense CanvasTV**, automatically: from
[Immich](https://immich.app) albums, the latest N photos of your Immich library, or photos you
upload in the browser. A small Docker container with a web page.

Hisense has no API for Art Mode. Its only way in is the "Upload from mobile" QR code. This app
does what you would do with the remote and your phone, over the TV's own network debugging (ADB):
open that dialog, read its address from the TV's log, upload, close. No root, nothing installed
on the TV.

## What it does

- **A guided first run** for people who have never used it: connect the TV (the page waits while you accept the trust prompt on the TV), choose photos, pick a time. Afterwards the home page says in plain words what happens next.
- **Photos:** pick Immich albums, and/or "latest N from the library", and/or upload a folder from
  your computer. Landscape photos are cropped to fill 3840×2160; portrait photos are shown whole on
  black (or skipped). iPhone HEIC works.
- **Schedule:** daily at a time, every N hours, or manual only. **A scheduled run only starts when
  Art Mode is on and its screen is dark** (the TV's presence sensor turned it off), so nobody sees
  the upload screen. It never switches the TV on and never interrupts something you are watching.
  If the TV is off or in use, it retries every 15 minutes for 4 hours. *Sync now* runs whenever
  Art Mode is on screen (the upload screen shows for ~15 s).
- **Remembers what it sent:** each photo is uploaded once.
- **Removes too:** delete a photo on the page, untick an album, or let a photo drop out of your newest N,
  and it is taken off the TV at the next sync (switch this off under *Keeping the TV in step*). Only
  photos this app sent are ever removed.
- **Shows what went wrong:** when a step on the TV fails, it saves a screenshot and the screen layout (Home → Technical details). Please attach them to bug reports.

Limits (honest list):
- Tested on one Hisense CanvasTV (Google TV / Android 12, Art Mode `com.vt.arttv.artmode`
  1.08.01) with its **language set to English** (it finds buttons by their labels).
- Photos go to **Photo Collections → My Photos**.
- It drives the TV's menus. A firmware update that changes them can break it; please open an issue.

## Run it

```yaml
services:
  canvas-art-sync:
    image: ghcr.io/rotatordisk92/canvas-art-sync:latest
    restart: unless-stopped
    ports: ["8080:8080"]
    environment:
      TZ: Europe/London            # the schedule uses it
      # ADMIN_PASSWORD: change-me  # set this if the page is reachable beyond your own network
    volumes:
      - ./data:/data
```

Open `http://<host>:8080` and follow the wizard. Before that, on the TV:

1. Give the TV a fixed IP (DHCP reservation in your router).
2. **Settings → System → About →** select **Build** 7 times (developer mode).
3. **Settings → System → Developer options → Network debugging:** on.
4. When the wizard connects, the TV asks **"Allow debugging?"**: tick *Always allow from this
   computer* and allow. The key it trusts is kept in `/data/adb`; keep that folder.

For Immich, make an API key (*Account Settings → API Keys*) with **asset.read, asset.view, asset.download,
album.read**.

## Data and settings

Everything lives in `/data`: `settings.json` (what you set on the page, incl. the Immich key),
`state.json` (what was sent), `adb/` (the key the TV trusts), `library/` (photos uploaded through
the page; mount your own folder there if you like). Environment variables: `PORT` (8080),
`TZ`, `ADMIN_PASSWORD` (optional HTTP basic auth, any user name), `MAX_UPLOAD_MB` (2048).

The page controls a device in your home: keep it on your LAN/VPN, or set `ADMIN_PASSWORD`.

## How it works

Found by reading the Art Mode app: its "Upload from mobile" dialog starts a web server on port
19637 under a fresh random 6-digit path and logs `generateServerUrl() serverUrl:...`. Nothing
else can start that server, so the app opens the dialog (menu tabs by D-pad, buttons by tap, every
step confirmed with `uiautomator`), reads the address from `logcat`, then uses the page's own
protocol: `POST start` (fileCount), `POST upload` (one JPEG in field `data`, answer `success.`),
`GET end`, `GET exit`. The TV's state comes from `dumpsys power/display/activity`.

**Deleting** goes through Art Mode's own screen (My Photos → grid → Edit → Delete → OK on a tile, which
deletes at once). The TV gives tiles no names, so the app recognises a photo by how its thumbnail looks
(a small fingerprint stored when it was sent, compared after normalising brightness, since tiles are
dimmed in Delete mode). Safety checks: "Delete" is chosen only after the screenshot shows it
highlighted (never "Delete All"); the tile is checked again while focused, right before OK, and must be
clearly the best match by a wide margin, otherwise nothing is deleted; one photo per Delete-mode visit;
afterwards the TV's log must name the file this app uploaded it as (`cas-<id>.jpg`), and if a look-alike
was hit instead, that one is sent again.

Not affiliated with Hisense. MIT licensed.
