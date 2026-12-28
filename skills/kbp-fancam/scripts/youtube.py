#!/usr/bin/env python3
"""youtube.py - upload a finished fancam to YouTube.

Subcommands
  auth
      One-time sign-in. Opens the browser; approve with the Google account that owns the channel.
      Needs ~/.config/kbp-fancam/client_secret.json (OAuth "Desktop app" client downloaded from
      your own Google Cloud project with YouTube Data API v3 enabled). Writes token.json there.
      The first sign-in locks uploads to that channel (channel.json); a later sign-in to any
      other channel is discarded. To change channel, delete channel.json and run auth again.
  whoami
      Print the channel the saved sign-in uploads to.
  upload <folder> [--privacy private|unlisted|public] [--dry-run] [--again]
      Upload the newest render in <folder>/_fancam/ with its timestamps as the description and
      thumbnail.jpg as the thumbnail. Title = first line of the timestamps file.
      Default privacy is the youtube_privacy setting (private unless changed). Writes <folder>/_fancam/upload.json; refuses a second upload of
      the same render unless --again.

Credentials live outside the repo and are never copied by sync.sh.
"""
import argparse
import glob
import json
import os
import sys
import time
import warnings

warnings.filterwarnings("ignore")

CONF = os.path.expanduser("~/.config/kbp-fancam")
CLIENT = os.path.join(CONF, "client_secret.json")
TOKEN = os.path.join(CONF, "token.json")
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
CATEGORY_MUSIC = "10"
CHANNEL = os.path.join(CONF, "channel.json")   # {"channel_id": "UC...", "title": "...", "note": "..."}
SETTINGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.json")
PRIVACY = ("private", "unlisted", "public")
CHUNK = 16 * 1024 * 1024


def die(msg):
    sys.stderr.write("error: %s\n" % msg)
    sys.exit(1)


def save_token(creds):
    os.makedirs(CONF, exist_ok=True)
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())


def load_creds():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    if not os.path.exists(TOKEN):
        die("not signed in yet: run  youtube.py auth")
    creds = Credentials.from_authorized_user_file(TOKEN, SCOPES)
    if not creds.valid:
        if not creds.refresh_token:
            die("saved sign-in has no refresh token: run  youtube.py auth  again")
        try:
            creds.refresh(Request())
        except Exception as e:
            die("sign-in expired or was revoked (%s): run  youtube.py auth  again" % e)
        save_token(creds)
    return creds


def service(creds):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def locked_channel():
    if not os.path.exists(CHANNEL):
        return None
    return json.load(open(CHANNEL, encoding="utf-8"))


def my_channel(yt, lock=False):
    """The channel of the saved sign-in. Uploads are locked to the channel in channel.json:
    a sign-in to any other channel is discarded. With lock=True and no channel.json yet,
    the channel just signed in to becomes the locked one."""
    r = yt.channels().list(part="snippet", mine=True).execute()
    items = r.get("items", [])
    if not items:
        die("this Google account has no YouTube channel")
    cid, title = items[0]["id"], items[0]["snippet"]["title"]
    want = locked_channel()
    if want is None:
        if not lock:
            die("no channel locked yet: run  youtube.py auth")
        os.makedirs(CONF, exist_ok=True)
        json.dump({"channel_id": cid, "title": title}, open(CHANNEL, "w", encoding="utf-8"),
                  indent=2, ensure_ascii=False)
    elif cid != want["channel_id"]:
        if os.path.exists(TOKEN):
            os.unlink(TOKEN)
        die("signed in to the wrong channel: %s (%s), expected %s (%s). The sign-in was discarded. "
            "Run  youtube.py auth  again and pick the right channel in Google's account list. %s"
            % (title, cid, want.get("title", "?"), want["channel_id"], want.get("note", "")))
    return cid, title


def cmd_auth(a):
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not os.path.exists(CLIENT):
        die("missing %s (download the Desktop app OAuth client JSON from Google Cloud and save it there)" % CLIENT)
    os.chmod(CLIENT, 0o600)
    flow = InstalledAppFlow.from_client_secrets_file(CLIENT, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent",
                                  authorization_prompt_message="Approve in the browser: {url}")
    save_token(creds)
    cid, title = my_channel(service(creds), lock=True)
    print("signed in. uploads go to channel: %s (%s)" % (title, cid))


def cmd_whoami(a):
    cid, title = my_channel(service(load_creds()))
    print("%s (%s)" % (title, cid))


def default_privacy():
    """youtube_privacy from the skill settings (/kbp-fancam-setting); private when unset or invalid."""
    try:
        v = str(json.load(open(SETTINGS)).get("youtube_privacy", "private")).strip().lower()
    except (OSError, ValueError):
        return "private"
    return v if v in PRIVACY else "private"


def newest_render(fc):
    files = glob.glob(os.path.join(fc, "render*.json"))
    if not files:
        die("no render.json in %s (render first)" % fc)
    path = max(files, key=os.path.getmtime)
    r = json.load(open(path))
    return path, r


def cmd_upload(a):
    from googleapiclient.http import MediaFileUpload
    from googleapiclient.errors import HttpError
    folder = os.path.abspath(a.folder)
    fc = os.path.join(folder, "_fancam")
    if not a.privacy:
        a.privacy = default_privacy()
    rpath, r = newest_render(fc)
    video, ts = r["output"], r["timestamps"]
    thumb = os.path.join(fc, "thumbnail.jpg")
    for p in (video, ts):
        if not os.path.exists(p):
            die("missing " + p)
    text = open(ts, encoding="utf-8").read().strip()
    title = text.split("\n", 1)[0].strip()
    if not title or len(title) > 100:
        die("title must be 1-100 characters, got %d: %r" % (len(title), title))
    if len(text) > 5000:
        die("description is over 5000 characters")
    upath = os.path.join(fc, "upload.json")
    done = json.load(open(upath)) if os.path.exists(upath) else []
    prior = [d for d in done if d.get("video_file") == video]

    print("video      : %s (%.2f GB)" % (video, os.path.getsize(video) / 1e9))
    print("title      : " + title)
    print("privacy    : " + a.privacy)
    print("thumbnail  : " + (thumb if os.path.exists(thumb) else "none (no thumbnail.jpg)"))
    print("description:\n" + text)
    if prior and not a.again:
        die("this render was already uploaded: %s  (use --again to upload it a second time)" % prior[-1]["url"])
    if a.dry_run:
        print("dry run: nothing uploaded")
        return

    yt = service(load_creds())
    cid, ctitle = my_channel(yt)
    print("channel    : %s (%s)" % (ctitle, cid))
    body = {
        "snippet": {"title": title, "description": text, "categoryId": CATEGORY_MUSIC},
        "status": {"privacyStatus": a.privacy, "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(video, mimetype="video/mp4", chunksize=CHUNK, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media, notifySubscribers=False)
    resp, fails, t0, last = None, 0, time.time(), -1
    while resp is None:
        try:
            status, resp = req.next_chunk()
            fails = 0
            if status:
                pct = int(status.progress() * 100)
                if pct != last:
                    last = pct
                    sys.stderr.write("upload %3d%%  elapsed %ds\n" % (pct, time.time() - t0))
                    sys.stderr.flush()
        except HttpError as e:
            if e.resp.status in (500, 502, 503, 504) and fails < 8:
                fails += 1
                time.sleep(2 ** fails)
                continue
            die("YouTube refused the upload: %s" % e)
        except (OSError, IOError) as e:
            if fails < 8:
                fails += 1
                time.sleep(2 ** fails)
                continue
            die("network error during upload: %s" % e)
    vid = resp["id"]
    url = "https://youtu.be/" + vid
    rec = {"video_id": vid, "url": url, "studio": "https://studio.youtube.com/video/%s/edit" % vid,
           "channel_id": cid, "title": title, "privacy": a.privacy, "video_file": video,
           "render": os.path.basename(rpath), "uploaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "thumbnail": None}
    done.append(rec)
    json.dump(done, open(upath, "w"), indent=2)
    print("uploaded in %ds -> %s" % (time.time() - t0, url))

    if os.path.exists(thumb):
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(thumb, mimetype="image/jpeg")).execute()
            rec["thumbnail"] = "set"
            print("thumbnail set")
        except HttpError as e:
            rec["thumbnail"] = "failed: %s" % e
            print("thumbnail NOT set (%s). Set it by hand in Studio: %s" % (e, rec["studio"]))
        json.dump(done, open(upath, "w"), indent=2)
    print("studio     : " + rec["studio"])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth").set_defaults(fn=cmd_auth)
    sub.add_parser("whoami").set_defaults(fn=cmd_whoami)
    u = sub.add_parser("upload")
    u.add_argument("folder")
    u.add_argument("--privacy", choices=list(PRIVACY),
                   help="default: the youtube_privacy setting (private unless changed)")
    u.add_argument("--dry-run", action="store_true")
    u.add_argument("--again", action="store_true")
    u.set_defaults(fn=cmd_upload)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
