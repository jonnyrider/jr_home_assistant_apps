"""Real-Debrid -> pyLoad bridge, run as a Home Assistant app (add-on).

Every `poll_interval` seconds:
  1. List the torrents on your Real-Debrid account.
  2. For each torrent RD has finished downloading that we haven't handled yet,
     unrestrict its hoster links into direct download links.
  3. Send those links to pyLoad as one package (named after the torrent).
  4. Remember the torrent ID so it is never sent twice; optionally delete it from RD.

Status is published to Home Assistant as sensor.realdebrid_pyload.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone

import requests

from classify import analyse, classify
from organise import organise_download

OPTIONS_FILE = "/data/options.json"
STATE_FILE = "/data/processed.json"
RD_API = "https://api.real-debrid.com/rest/1.0"
HA_API = "http://supervisor/core/api"
HTTP_TIMEOUT = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("rd-pyload")


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state():
    """State kept in /data so it survives restarts:
    processed      - Real-Debrid torrent IDs already sent to pyLoad
    pending        - pyLoad package id -> details, for packages still downloading
    last_completed - the most recent finished download
    last_failed    - the most recent failed download"""
    empty = {"initialised": False, "processed": set(), "pending": {},
             "last_completed": None, "last_failed": None}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return {"initialised": data.get("initialised", False),
                "processed": set(data.get("processed", [])),
                "pending": data.get("pending", {}),
                "last_completed": data.get("last_completed"),
                "last_failed": data.get("last_failed")}
    except FileNotFoundError:
        return empty
    except (OSError, ValueError) as e:
        log.warning("Could not read state file (%s); starting fresh", e)
        return empty


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"initialised": state["initialised"],
                   "processed": sorted(state["processed"]),
                   "pending": state["pending"],
                   "last_completed": state["last_completed"],
                   "last_failed": state["last_failed"]}, f)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------- #
# Real-Debrid
# --------------------------------------------------------------------------- #
class RealDebrid:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _req(self, method, path, **kw):
        for attempt in range(3):
            r = self.s.request(method, RD_API + path, timeout=HTTP_TIMEOUT, **kw)
            if r.status_code == 429:  # rate limited (250 req/min)
                wait = 5 * (attempt + 1)
                log.warning("Real-Debrid rate limit hit, waiting %ss", wait)
                time.sleep(wait)
                continue
            if r.status_code == 401:
                raise RuntimeError("Real-Debrid rejected the API token (401). "
                                   "Check rd_api_token in the app configuration.")
            r.raise_for_status()
            return r
        r.raise_for_status()
        return r

    def user(self):
        return self._req("GET", "/user").json()

    def torrents(self):
        out, page = [], 1
        while True:
            r = self._req("GET", "/torrents", params={"page": page, "limit": 100})
            if r.status_code == 204 or not r.content:
                break
            batch = r.json()
            out.extend(batch)
            total = int(r.headers.get("X-Total-Count", len(out)))
            if not batch or len(out) >= total:
                break
            page += 1
        return out

    def unrestrict(self, link):
        return self._req("POST", "/unrestrict/link", data={"link": link}).json()

    def delete_torrent(self, torrent_id):
        self._req("DELETE", f"/torrents/delete/{torrent_id}")


# --------------------------------------------------------------------------- #
# pyLoad (works with pyload-ng and classic pyLoad 0.4.x)
# --------------------------------------------------------------------------- #
class PyLoad:
    def __init__(self, url, username, password, api_key="", verify_ssl=True):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.api_key = (api_key or "").strip()
        self.s = requests.Session()
        self.s.verify = verify_ssl
        self.session_id = None
        if self.api_key:
            # Current pyload-ng: API key in a header, arguments as a JSON body.
            # It does not accept username/password on the API at all.
            self.s.headers["X-API-Key"] = self.api_key

    def login(self):
        r = self.s.post(f"{self.url}/api/login",
                        data={"username": self.username, "password": self.password},
                        timeout=HTTP_TIMEOUT)
        if r.status_code in (404, 405):
            raise RuntimeError(
                "This pyLoad version does not allow logging in to its API with a "
                "username and password. Create an API key in pyLoad's web interface "
                "and put it in the app's 'pyLoad API key' setting.")
        r.raise_for_status()
        result = r.json()
        if result is False or result is None:
            raise RuntimeError("pyLoad login failed - check username/password")
        # Classic pyLoad returns a session id string; pyload-ng uses a cookie.
        self.session_id = result if isinstance(result, str) else None

    def _call(self, variants):
        """Call an API method. `variants` is a list of (method_name, params) to try
        in order, because pyload-ng and classic pyLoad name methods and arguments
        differently (add_package/addPackage, package_id/pid)."""
        if self.api_key:
            return self._call_with_key(variants)
        if self.session_id is None and not self.s.cookies:
            self.login()
        last = None
        for name, params in variants:
            # pyLoad parses each form value as a Python/JSON literal.
            data = {k: json.dumps(v) for k, v in params.items()}
            if self.session_id:
                data["session"] = self.session_id
            r = self.s.post(f"{self.url}/api/{name}", data=data, timeout=HTTP_TIMEOUT)
            if r.status_code in (401, 403):
                # Session expired - log in again once and retry.
                self.login()
                if self.session_id:
                    data["session"] = self.session_id
                r = self.s.post(f"{self.url}/api/{name}", data=data, timeout=HTTP_TIMEOUT)
            if r.status_code == 404:
                last = r
                continue
            r.raise_for_status()
            return r.json() if r.content else None
        raise RuntimeError(f"pyLoad API method not found: {[v[0] for v in variants]} "
                           f"(HTTP {last.status_code if last else '?'})")

    def _call_with_key(self, variants):
        # Only the pyload-ng spelling applies here (the first variant).
        name, params = variants[0]
        r = self.s.post(f"{self.url}/api/{name}", json=params, timeout=HTTP_TIMEOUT)
        if r.status_code == 405:
            # Read-only methods may only allow GET.
            r = self.s.get(f"{self.url}/api/{name}",
                           params={k: json.dumps(v) for k, v in params.items()},
                           timeout=HTTP_TIMEOUT)
        if r.status_code == 401:
            raise RuntimeError(f"pyLoad rejected the API key (HTTP 401: "
                               f"{r.text.strip()[:200]}). Check the key, and that its "
                               f"user is an admin or has Add and Modify permissions.")
        r.raise_for_status()
        return r.json() if r.content else None

    def add_package(self, name, links, folder=None):
        """Add links as a package. With `folder`, the package is created in the
        Collector, given its folder, then moved to the Queue so no file starts
        downloading before the folder is set. Returns the package id."""
        if not folder:
            # dest=1 -> Queue (starts downloading immediately).
            return self._call([("add_package", {"name": name, "links": links, "dest": 1}),
                               ("addPackage", {"name": name, "links": links, "dest": 1})])

        pid = self._call([("add_package", {"name": name, "links": links, "dest": 0}),
                          ("addPackage", {"name": name, "links": links, "dest": 0})])
        try:
            # pyload-ng: the attribute is "_folder" ("folder" is a read-only property,
            # which is what caused HTTP 500). pyload-ng also runs it through
            # secure_filename, which flattens "a/b" into "a_b" and turns spaces into
            # underscores, so only the top-level folder (TV / Movies / Other) is used.
            ng_folder = folder.split("/")[0]
            self._call([("set_package_data", {"package_id": pid,
                                              "data": {"_folder": ng_folder}}),
                        ("setPackageData", {"pid": pid, "data": {"folder": folder}})])
            if self.api_key and ng_folder != folder:
                log.info("pyload-ng only supports one folder level; '%s' goes in '%s'",
                         name, ng_folder)
        except Exception as e:  # still download it, just into the default folder
            log.warning("Could not set pyLoad folder for '%s' (%s); "
                        "it will download to pyLoad's default folder", name, e)
        try:
            self._call([("move_package", {"destination": 1, "package_id": pid}),
                        ("movePackage", {"destination": 1, "pid": pid})])
        except Exception as e:  # don't raise: the package exists, re-adding would duplicate it
            log.error("Added '%s' to pyLoad but could not move it to the Queue (%s). "
                      "Start it from pyLoad's Collector.", name, e)
        return pid

    def packages(self):
        """All packages in pyLoad's Queue and Collector, with their links."""
        out = []
        for variants in ([("get_queue_data", {}), ("getQueueData", {})],
                         [("get_collector_data", {}), ("getCollectorData", {})]):
            try:
                out.extend(self._call(variants) or [])
            except Exception as e:
                if variants[0][0] == "get_queue_data":
                    raise  # the queue is required; the collector is a bonus
                log.debug("Could not read pyLoad collector: %s", e)
        return out


# pyLoad download status codes (the same in pyload-ng and classic pyLoad).
STATUS_NAMES = {"finished": 0, "offline": 1, "skipped": 4, "failed": 8, "aborted": 9}
DONE_STATUSES = {0, 4}      # finished, skipped
FAILED_STATUSES = {1, 8, 9}  # offline, failed, aborted


def package_progress(p):
    """Return (links done, links failed, links total) for a pyLoad package."""
    statuses = []
    for link in p.get("links") or []:
        if isinstance(link, dict):
            s = link.get("status")
            if isinstance(s, str):
                s = STATUS_NAMES.get(s.lower(), -1)
            statuses.append(s)
    if statuses:
        return (sum(s in DONE_STATUSES for s in statuses),
                sum(s in FAILED_STATUSES for s in statuses),
                len(statuses))
    return int(p.get("linksdone") or 0), 0, int(p.get("linkstotal") or 0)


# --------------------------------------------------------------------------- #
# Home Assistant status sensor
# --------------------------------------------------------------------------- #
S6_ENV_DIR = "/run/s6/container_environment"
_sensor_warned = False


def supervisor_token():
    """The Supervisor token. The base image's startup system (s6-overlay) can strip
    environment variables before starting the app, but it keeps a copy of each one
    as a file in S6_ENV_DIR, so fall back to reading it from there."""
    for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
        token = os.environ.get(name)
        if token:
            return token.strip()
        try:
            with open(os.path.join(S6_ENV_DIR, name), encoding="utf-8") as f:
                token = f.read().strip()
            if token:
                return token
        except OSError:
            pass
    return None


def publish_status(state_value, attrs):
    global _sensor_warned
    token = supervisor_token()
    if not token:
        if not _sensor_warned:
            log.warning("No Home Assistant token found, so sensor.realdebrid_pyload "
                        "can't be updated. Check 'homeassistant_api: true' is in "
                        "config.yaml, then reinstall the app.")
            _sensor_warned = True
        return
    try:
        r = requests.post(
            f"{HA_API}/states/sensor.realdebrid_pyload",
            headers={"Authorization": f"Bearer {token}"},
            json={"state": state_value,
                  "attributes": {"friendly_name": "Real-Debrid to pyLoad",
                                 "icon": "mdi:cloud-download", **attrs}},
            timeout=10,
        )
        if r.status_code >= 400:
            raise requests.HTTPError(f"HTTP {r.status_code}: {r.text.strip()[:200]}")
        if _sensor_warned:
            log.info("Home Assistant sensor is updating again")
        _sensor_warned = False
    except requests.RequestException as e:
        if not _sensor_warned:  # warn once, not every cycle
            log.warning("Could not update sensor.realdebrid_pyload: %s", e)
            _sensor_warned = True


def fire_event(event_type, data):
    """Fire a Home Assistant event, e.g. for a 'download finished' automation."""
    token = supervisor_token()
    if not token:
        return
    try:
        r = requests.post(f"{HA_API}/events/{event_type}",
                          headers={"Authorization": f"Bearer {token}"},
                          json=data, timeout=10)
        if r.status_code >= 400:
            log.warning("Could not fire HA event %s: HTTP %s", event_type, r.status_code)
    except requests.RequestException as e:
        log.warning("Could not fire HA event %s: %s", event_type, e)


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
def sync_once(rd, pyload, opts, state, stats):
    torrents = rd.torrents()
    done = [t for t in torrents if t.get("status") == "downloaded"]
    stats["torrents_on_rd"] = len(torrents)

    if not state["initialised"]:
        if opts["skip_existing_on_first_run"]:
            state["processed"].update(t["id"] for t in done)
            log.info("First run: marked %d existing finished torrent(s) as already "
                     "handled. Only new ones will be sent to pyLoad.", len(done))
        state["initialised"] = True
        save_state(state)
        if opts["skip_existing_on_first_run"]:
            return

    new = [t for t in done if t["id"] not in state["processed"]]
    if new:
        log.info("%d new finished torrent(s) to send", len(new))

    for t in new:
        name = t.get("filename") or t["id"]
        links = t.get("links") or []
        if not links:
            log.warning("'%s' has no links yet, will retry next cycle", name)
            continue

        direct, filenames = [], []
        for link in links:
            try:
                info = rd.unrestrict(link)
                direct.append(info["download"])
                filenames.append(info.get("filename") or "")
            except (requests.RequestException, KeyError) as e:
                log.error("Failed to unrestrict a link for '%s': %s", name, e)
                direct = None
                break
        if not direct:
            log.warning("Skipping '%s' this cycle; will retry", name)
            continue

        folder = None
        if opts.get("sort_downloads", True):
            kind, folder, title = classify(name, filenames, opts)
            log.info("'%s' looks like %s -> %s", name,
                     {"tv": "a TV show", "film": "a film"}.get(kind, "neither TV nor film"),
                     folder)
        else:
            a = analyse(name, filenames)
            kind, title = a["kind"], a["title"]
        pid = pyload.add_package(name, direct, folder)
        log.info("Sent '%s' to pyLoad as '%s' (%d file(s))", name, title, len(direct))
        state["processed"].add(t["id"])
        if isinstance(pid, int):
            state["pending"][str(pid)] = {
                "title": title, "kind": kind, "torrent": name,
                "folder": folder, "files": filenames,
                "sent_at": datetime.now(timezone.utc).isoformat()}
        else:
            log.warning("pyLoad didn't return a package id for '%s', so its "
                        "completion can't be tracked", name)
        save_state(state)
        stats["sent_total"] += 1
        stats["last_sent"] = name
        stats["last_sent_at"] = datetime.now(timezone.utc).isoformat()

        if opts["delete_torrent_after_send"]:
            try:
                rd.delete_torrent(t["id"])
                state["processed"].discard(t["id"])  # gone from RD, no need to remember
                save_state(state)
                log.info("Deleted '%s' from Real-Debrid", name)
            except requests.RequestException as e:
                log.warning("Could not delete '%s' from Real-Debrid: %s", name, e)

    # Forget IDs no longer on RD so the state file doesn't grow forever.
    current_ids = {t["id"] for t in torrents}
    if state["processed"] - current_ids:
        state["processed"] &= current_ids
        save_state(state)


def check_completions(pyload, state, opts):
    """See which packages we sent have finished (or failed) in pyLoad."""
    if not state["pending"]:
        return
    by_id = {}
    for p in pyload.packages():
        pid = p.get("pid", p.get("id"))
        if pid is not None:
            by_id[str(pid)] = p

    now = datetime.now(timezone.utc).isoformat()
    for pid, info in list(state["pending"].items()):
        p = by_id.get(pid)
        if p is None:
            log.info("'%s' is no longer in pyLoad (removed before it finished?); "
                     "no longer tracking it", info["title"])
            del state["pending"][pid]
            save_state(state)
            continue

        done, failed, total = package_progress(p)
        if total and done == total:
            log.info("Download complete: %s", info["title"])
            if opts.get("organise_files", True) and info.get("kind") in ("tv", "film"):
                try:
                    organise_download(info, opts.get("media_path", "/media/Media"))
                except OSError as e:
                    log.warning("Could not move the files for '%s': %s", info["title"], e)
            state["last_completed"] = {"title": info["title"], "kind": info["kind"],
                                       "torrent": info["torrent"], "at": now}
            del state["pending"][pid]
            save_state(state)
            fire_event("realdebrid_pyload_download_complete", state["last_completed"])
        elif total and failed and done + failed == total:
            log.warning("Download failed: %s (%d of %d file(s) failed)",
                        info["title"], failed, total)
            state["last_failed"] = {"title": info["title"], "kind": info["kind"],
                                    "torrent": info["torrent"], "at": now}
            del state["pending"][pid]
            save_state(state)
            fire_event("realdebrid_pyload_download_failed", state["last_failed"])


def sensor_attributes(state, stats):
    lc = state["last_completed"] or {}
    lf = state["last_failed"] or {}
    return {
        **stats,
        "last_completed": lc.get("title"),
        "last_completed_type": lc.get("kind"),
        "last_completed_at": lc.get("at"),
        "last_failed": lf.get("title"),
        "last_failed_at": lf.get("at"),
        "downloading": [i["title"] for i in state["pending"].values()],
        "downloading_count": len(state["pending"]),
        "last_check": datetime.now(timezone.utc).isoformat(),
    }


def main():
    with open(OPTIONS_FILE, encoding="utf-8") as f:
        opts = json.load(f)

    if not opts.get("rd_api_token"):
        log.error("rd_api_token is empty. Get yours from "
                  "https://real-debrid.com/apitoken and add it in the app's Configuration tab.")
        publish_status("not configured", {})
        while True:
            time.sleep(3600)

    rd = RealDebrid(opts["rd_api_token"])
    pyload = PyLoad(opts["pyload_url"], opts.get("pyload_username", ""),
                    opts.get("pyload_password", ""), opts.get("pyload_api_key", ""),
                    opts.get("verify_ssl", True))
    state = load_state()
    stats = {"sent_total": 0, "last_sent": None, "last_sent_at": None,
             "torrents_on_rd": None}

    try:
        me = rd.user()
        log.info("Connected to Real-Debrid as %s (%s, premium until %s)",
                 me.get("username"), me.get("type"), me.get("expiration"))
    except Exception as e:  # keep running; the loop will report errors
        log.error("Real-Debrid check failed: %s", e)

    interval = int(opts.get("poll_interval", 300))
    while True:
        error = None
        try:
            sync_once(rd, pyload, opts, state, stats)
        except Exception as e:
            log.error("Sync failed: %s", e)
            error = str(e)
        try:
            check_completions(pyload, state, opts)
        except Exception as e:
            log.warning("Could not check pyLoad download progress: %s", e)
            error = error or f"pyLoad progress check failed: {e}"
        attrs = sensor_attributes(state, stats)
        if error:
            publish_status("error", {**attrs, "error": error})
        else:
            publish_status("ok", attrs)
        time.sleep(interval)


if __name__ == "__main__":
    main()
