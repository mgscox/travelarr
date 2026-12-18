"""Watched-state sync: keep what was watched the same on the selected Plex server
(the source) and a second Plex server that plays travelarr's copies (the target,
usually on this NAS).

Opt-in: nothing here runs unless Settings names a sync server, and only from the
Local Files button. Only titles travelarr copied are compared. Each copy is paired
with the target's item by the path travelarr wrote (the target's Plex scans that
file), cross-checked by Plex GUID; a GUID found once on the target pairs it when the
path does not (a renamed file).

Plex records no time for "marked unwatched", and marking watched stamps the time of
the request, so timestamps alone cannot say which side changed last. The store keeps
the state both servers last agreed on (the baseline) with each side's lastViewedAt at
that moment. A side changed when its state differs from the baseline or it has a
newer play than the baseline recorded for it (each side compared only with its own
clock). When only one side changed it wins; when both did, the preview shows a
conflict, defaulting to the side whose change has a time. With no baseline yet,
watched wins.

A check never writes to Plex; it records the agreements it sees. Apply checks again
and writes only the rows that are still out of step, then reads both items back and
records what they agree on.

With "delete watched episodes" on (and "also movies" for movies), the check also lists
the copies whose state after the sync is watched. Apply deletes one only after the
writes, and only once the source server, read again, reports it watched: a failed
write or an unreachable source deletes nothing, so a file and the record of having
watched it are never lost together.
"""
from __future__ import annotations

import logging
import os
import posixpath
import re

import requests
from plexapi.exceptions import NotFound, PlexApiException

from .paths import PathError, abs_path
from .resync import LOCK
from .store import label

log = logging.getLogger("travelarr.watchsync")
BATCH = 100        # rating keys per request to the source server
MAX_IDS = 5000
ACTIONS = ("toSource", "toTarget", "unwatch", "conflicts")
_AMBIGUOUS = object()  # a path suffix shared by several items of the target


class SyncError(Exception):
    def __init__(self, status: int, message: str, code: str = "watchsync"):
        super().__init__(message)
        self.status = status
        self.code = code


def enabled(store) -> bool:
    return bool(store.get("sync_server_id"))


def _require(store) -> None:
    if not enabled(store):
        raise SyncError(409, "Watched-state sync is off; choose a server for it in Settings", "sync_off")


def _state(v) -> dict:
    at = getattr(v, "lastViewedAt", None)
    return {"watched": bool(getattr(v, "viewCount", 0)), "at": int(at.timestamp()) if at else None}


def _copied(store, sid: str) -> dict[str, list[dict]]:
    """Rating key -> the done rows of each movie or episode copied from sid, earliest
    first (a title copied in several versions or parts has several)."""
    out: dict[str, list[dict]] = {}
    for r in store.rows("SELECT * FROM jobs WHERE status='done' AND server_id=? "
                        "AND kind IN ('movie','episode') ORDER BY id", (sid,)):
        out.setdefault(r["rating_key"], []).append(r)
    return out


def _on_disk(store, rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        try:
            if os.path.isfile(abs_path(store.media_root, r["dest_rel"])):
                out.append(r)
        except PathError:
            continue
    return out


def _delete_kinds(store) -> set[str]:
    """What 'delete watched' covers: nothing (off), episodes, or episodes and movies."""
    if not store.get("sync_delete_watched"):
        return set()
    return {"episode", "movie"} if store.get("sync_delete_movies") else {"episode"}


def _fetch(srv, keys: list[str]) -> dict[str, object]:
    """The source's items for these rating keys, BATCH to a request; gone ones are left out."""
    out = {}
    for i in range(0, len(keys), BATCH):
        try:
            items = srv.fetchItems("/library/metadata/" + ",".join(keys[i:i + BATCH]))
        except NotFound:
            continue
        for v in items:
            v._autoReload = False
            out[str(v.ratingKey)] = v
    return out


def _index(tsrv) -> tuple[dict, dict]:
    """The target's movies and episodes by every trailing part of their file paths
    ('Show/Season 01/ep.mkv', 'Season 01/ep.mkv', ...) and by GUID."""
    by_path: dict[str, object] = {}
    by_guid: dict[str, list] = {}
    for sec in tsrv.library.sections():
        if sec.type not in ("movie", "show"):
            continue
        for v in tsrv.fetchItems(f"/library/sections/{sec.key}/all?type={1 if sec.type == 'movie' else 4}"):
            v._autoReload = False
            for p in v.iterParts():
                bits = posixpath.normpath((p.file or "").replace("\\", "/")).strip("/").split("/")
                for i in range(len(bits)):
                    tail = "/".join(bits[i:])
                    seen = by_path.get(tail)
                    by_path[tail] = v if seen is None or seen is v else _AMBIGUOUS
            if getattr(v, "guid", None):
                by_guid.setdefault(v.guid, []).append(v)
    return by_path, by_guid


def _pair(row: dict, sv, by_path: dict, by_guid: dict) -> tuple[object | None, str | None]:
    """The target's item for a copy, or (None, 'mismatched' | 'unmatched')."""
    rel = row["dest_rel"]
    tv = None
    for tail in (rel, rel.split("/", 1)[1] if "/" in rel else None):  # with and without the library folder
        hit = by_path.get(tail) if tail else None
        if hit is not None and hit is not _AMBIGUOUS:
            tv = hit
            break
    sg = getattr(sv, "guid", None) or ""
    if tv is not None:
        tg = getattr(tv, "guid", None) or ""
        if sg.startswith("plex://") and tg.startswith("plex://") and sg != tg:
            return None, "mismatched"
        return tv, None
    hits = by_guid.get(sg) if sg else None
    if hits and len(hits) == 1:
        return hits[0], None
    return None, "unmatched"


def _changed(st: dict, base: dict, side: str) -> bool:
    if st["watched"] != bool(base["watched"]):
        return True
    then = base[f"{side}_at"]
    return st["watched"] and st["at"] is not None and (then is None or st["at"] > then)


def _merge(s: dict, t: dict, base: dict | None) -> tuple[str, str] | None:
    """(how, winner) for a pair that disagrees: how is 'one' (one side changed, or
    no baseline yet) or 'conflict'; None when they agree."""
    if s["watched"] == t["watched"]:
        return None
    watched_side = "source" if s["watched"] else "target"
    if base is None:
        return "one", watched_side
    sc, tc = _changed(s, base, "source"), _changed(t, base, "target")
    if sc and tc:
        return "conflict", watched_side  # the un-watch has no time; the watched side does
    if sc or tc:
        return "one", "source" if sc else "target"
    return "one", watched_side  # neither changed yet they differ: an old baseline


def _plan(store, gw, sync_gw) -> dict:
    srv, sid = gw.snapshot()
    if not sid:
        raise SyncError(409, "Choose a Plex server first", "no_server")
    _require(store)
    tsrv, tid = sync_gw.snapshot()
    if tid == sid:
        raise SyncError(409, "The sync server is the server you copy from; choose another in Settings")
    rows = _copied(store, sid)
    source = _fetch(srv, list(rows))
    by_path, by_guid = _index(tsrv)
    base = store.watch_baselines(sid, tid)
    groups: dict[str, list] = {k: [] for k in (*ACTIONS, "delete", "mismatched", "unmatched")}
    pairs: dict[str, dict] = {}
    kinds = _delete_kinds(store)
    agree = 0
    for rk, sv in source.items():
        row = rows[rk][0]
        item = {"id": rk, "label": label(row)}
        tv, why = _pair(row, sv, by_path, by_guid)
        if tv is None:
            groups[why].append(item)
            continue
        trk = str(tv.ratingKey)
        s, t = _state(sv), _state(tv)
        b = base.get(rk)
        b = b if b and b["target_rk"] == trk else None
        pair = {"rk": rk, "trk": trk, "s": s, "t": t, "sv": sv, "tv": tv}
        merged = _merge(s, t, b)
        after = s["watched"] if merged is None else (s if merged[1] == "source" else t)["watched"]
        files = _on_disk(store, rows[rk]) if after and row["kind"] in kinds else []
        if files:
            groups["delete"].append({**item, "size": sum(r["size"] for r in files)})
        if merged is None:
            agree += 1
            if b is None or (bool(b["watched"]), b["source_at"], b["target_at"]) != (s["watched"], s["at"], t["at"]):
                store.set_watch_baseline(sid, rk, tid, trk, s["watched"], s["at"], t["at"])
            continue
        how, winner = merged
        pair["winner"] = winner
        if how == "conflict":
            groups["conflicts"].append({**item, "pick": winner, "source": s, "target": t})
            pair["group"] = "conflicts"
        else:
            st = s if winner == "source" else t
            if st["watched"]:
                pair["group"] = "toTarget" if winner == "source" else "toSource"
                groups[pair["group"]].append({**item, "at": st["at"]})
            else:
                pair["group"] = "unwatch"
                groups["unwatch"].append({**item, "on": winner})
        pairs[rk] = pair
    return {"sid": sid, "tid": tid, "srv": srv, "tsrv": tsrv, "groups": groups, "pairs": pairs,
            "checked": len(source), "agree": agree}


def _token(store) -> str:
    return f"{store.get('server_id')}|{store.get('sync_server_id')}"


def check(store, gw, sync_gw) -> dict:
    _require(store)
    if not LOCK.acquire(blocking=False):
        raise SyncError(409, "A re-sync or watched-state sync is already running")
    try:
        p = _plan(store, gw, sync_gw)
    finally:
        LOCK.release()
    return {"token": f"{p['sid']}|{p['tid']}", "source": store.get("server_name"),
            "target": store.get("sync_server_name"), "checked": p["checked"], "agree": p["agree"],
            "groups": p["groups"]}


def _ids(value, what: str) -> list[str]:
    if not (isinstance(value, list) and len(value) <= MAX_IDS
            and all(isinstance(k, str) and re.fullmatch(r"[0-9]{1,12}", k) for k in value)
            and len(set(value)) == len(value)):
        raise SyncError(400, f"{what} must be different rating keys", "bad_request")
    return value


def _mark(v, watched: bool) -> None:
    if watched:
        v.markPlayed()
    else:
        v.markUnplayed()


def apply(store, gw, sync_gw, token, ids, flips, deletes=None, remove=None) -> dict:
    """ids: rows of the check to write; flips: conflicts whose direction the user turned
    around; deletes: titles to delete from the NAS once the source confirms them watched,
    each done row through `remove` (the Queue's removal: video, subtitles, History)."""
    _require(store)
    ids, flips = _ids(ids, "ids"), set(_ids(flips if flips is not None else [], "flips"))
    deletes = _ids(deletes if deletes is not None else [], "deletes")
    if deletes and not _delete_kinds(store):
        raise SyncError(409, "Deleting watched episodes is off; turn it on in Settings", "delete_off")
    if not LOCK.acquire(blocking=False):
        raise SyncError(409, "A re-sync or watched-state sync is already running")
    try:
        if token != _token(store):
            raise SyncError(409, "The servers changed since the check; check again", "changed")
        p = _plan(store, gw, sync_gw)
        out = {"toSource": 0, "toTarget": 0, "failed": 0, "skipped": 0, "deleted": 0, "bytes": 0, "kept": 0,
               "busy": 0}
        for rk in ids:
            pair = p["pairs"].get(rk)
            if pair is None:  # in step now, or no longer paired
                out["skipped"] += 1
                continue
            winner = pair["winner"]
            if pair["group"] == "conflicts" and rk in flips:
                winner = "target" if winner == "source" else "source"
            want = pair["s" if winner == "source" else "t"]["watched"]
            loser = "tv" if winner == "source" else "sv"
            try:
                _mark(pair[loser], want)
                s = _state(p["srv"].fetchItem(int(pair["rk"])))
                t = _state(p["tsrv"].fetchItem(int(pair["trk"])))
            except (PlexApiException, requests.RequestException) as e:
                log.warning("watched-state sync of %s failed: %s", rk, e)
                out["failed"] += 1
                continue
            if s["watched"] != t["watched"]:
                log.warning("watched-state sync of %s did not take: the servers still differ", rk)
                out["failed"] += 1
                continue
            store.set_watch_baseline(p["sid"], rk, p["tid"], pair["trk"], s["watched"], s["at"], t["at"])
            out["toTarget" if winner == "source" else "toSource"] += 1
        listed = {i["id"] for i in p["groups"]["delete"]}
        for rk in deletes:
            if rk not in listed:
                out["skipped"] += 1
                continue
            try:  # the source's word, read now, after the writes
                confirmed = _state(p["srv"].fetchItem(int(rk)))["watched"]
            except (PlexApiException, requests.RequestException) as e:
                log.warning("not deleting %s: the source could not confirm it is watched: %s", rk, e)
                confirmed = False
            if not confirmed:
                out["kept"] += 1
                continue
            files = _on_disk(store, store.rows("SELECT * FROM jobs WHERE status='done' AND server_id=? "
                                               "AND rating_key=? ORDER BY id", (p["sid"], rk)))
            if not files:  # gone since the check
                out["skipped"] += 1
                continue
            results = [(r, remove(r)) for r in files]
            gone = [r for r, res in results if res in ("removed", "deferred")]
            out["bytes"] += sum(r["size"] for r in gone)
            out["deleted" if gone and len(gone) == len(results) else "busy"] += 1
            log.info("deleted %s from the NAS: watched on the source", label(files[0]))
        return out
    finally:
        LOCK.release()
