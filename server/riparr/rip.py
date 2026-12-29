"""
The rip engine: disc in the tray to verified file on the share.

One worker thread per drive, each ripping its own disc. State lives in
SQLite and every transition is written before it is acted on, so pulling the cable
mid-rip -- the expected operating condition (D4) -- leaves a job that can be read on
the next boot and honestly resolved rather than a process that vanished.

## What is and is not implemented

**Implemented:** identification and fingerprinting, duplicate refusal, preflight and
mode selection (D10/D11), driving `makemkvcon` in robot mode with real progress,
whole-file transfer with progress, read-back verification (D6), the retain-until-
pressure purge policy, and resume-or-fail of an interrupted job on boot.

**Not implemented: D11's byte-level follow-copy.** The uploader does not chase the
file as MakeMKV writes it, because two things have to be true first and neither is
established yet:

  1. **R8** -- whether MakeMKV writes an MKV linearly or seeks back at the end to
     finalise headers and Cues. If it rewrites, follow-copy is dead by construction.
  2. A transport that can write at an offset. `smbclient` cannot append, and taking a
     dependency that can costs a native build on this hardware (see the note in
     `shares.py`).

Until then a rip is transferred when it is complete, which makes burst and stream
differ only in when the tray opens. Preflight therefore still *refuses* a disc that
does not fit, which is D10 as originally written -- the refusal D11 was meant to
retire. `Transport.supports_follow_copy` is the seam; when it goes True, only
`_plan_transfer` below needs to change.
"""
import collections
import json
import os
import re
import shutil
import subprocess
import threading
import time

from . import db, tv, notify, platform as P, shares as SH, system as SY
from . import backup as BK
from . import naming
from . import makemkv as MK
from . import musicbrainz as MB
from . import music as MU
from . import optical as OPT
from . import tmdb as TM
from . import mediaserver as MS

log = SY.component("Rip")

# Where a rip lands before it goes anywhere. Same partition the capacity numbers in
# _capacity() are computed against, so "room for 2 DVDs" and "will this fit" agree.
STAGING = P.STAGING

# Below this much free space the box cannot rip anything safely, whatever the disc is.
WINDOW_BYTES = 4 * 2 ** 30

# Anything shorter than this is a menu, a logo sting or a copyright card.
DEFAULT_MIN_TITLE = 120

# A job's `output`: the film as one MKV, or the whole disc as its own folder. Chosen by
# the `rip_mode` setting when the job is identified, and recorded on the job because
# everything after that -- the transfer, the verification, a resume after a power cut,
# the purge -- has to know which shape it is holding without re-reading the settings,
# which may have changed since.
BACKUP = "backup"
MKV = "mkv"
MUSIC = "music"                  # an audio CD: a folder of FLAC tracks


def _already_have(known):
    """Whether a disc counts as already ripped *in the form being asked for now*.

    A disc ripped to an MKV last month is not a duplicate when it goes back in to be
    backed up -- that is the whole reason somebody would put it back in. The same disc
    backed up twice is.
    """
    if not known or not known.get("ripped_at"):
        return False
    prior = db.get_job(known["job_id"]) if known.get("job_id") else None
    done_as = (prior or {}).get("output") or MKV
    if done_as == MUSIC or known.get("kind") == "music":
        return True                      # a CD only ever becomes an album
    want = BACKUP if (_settings() or {}).get("rip_mode") == BACKUP else MKV
    return done_as == want

_wake = threading.Event()
_send_wake = threading.Event()
_stop = threading.Event()
_cancel = {}                    # job id -> threading.Event, for a cancel mid-flight

# "The next time you see this disc, rip it anyway." Set by Re-rip, consumed by whichever
# path gets to the disc first.
#
# Without this there is a race with a real consequence. Re-rip closes the tray; the disc
# watcher notices a disc three seconds later and calls `enqueue()` with no force; the
# duplicate check refuses it and ejects -- so pressing Re-rip spat the disc back out.
# Arming by *fingerprint* rather than by a bare flag also means it cannot leak onto a
# different disc that happens to go in first.
_ARM_SECONDS = 300
_arm = {"fingerprint": None, "at": 0}
_arm_lock = threading.Lock()


def arm_force(fingerprint):
    """Authorise one re-rip of one disc, for the next few minutes."""
    with _arm_lock:
        _arm["fingerprint"] = fingerprint or ""
        _arm["at"] = time.time()


def _consume_arm(fingerprint):
    """True if this disc was the one somebody asked to re-rip. Single use."""
    with _arm_lock:
        if not _arm["at"] or time.time() - _arm["at"] > _ARM_SECONDS:
            return False
        want = _arm["fingerprint"]
        # "" means "whatever is in the tray" -- a job that died before it ever got a
        # fingerprint has no other way to say which disc it meant.
        if want and want != fingerprint:
            return False
        _arm["fingerprint"] = None
        _arm["at"] = 0
        return True


# ─────────────────────────────── the disc watcher ───────────────────────────────

def _disc_signature(drive):
    """What "a different disc is in this tray" means, cheaply.

    Polling rather than udev: udev would be a rules file, a privilege bridge and a
    dependency on the board's kernel, to learn something a 3-second poll of /dev/sr0
    answers just as well on a box doing nothing else.
    """
    if not drive or not drive.get("present"):
        return None
    return "%s|%s" % (drive.get("device"), drive.get("label") or "?")


def _watch_discs():
    """Each drive is watched on its own: a disc going into one tray says nothing about
    the other, and each gets its own rip."""
    seen = {}
    while not _stop.wait(3):
        try:
            # Auto Rip's own state is part of what "changed" means. Otherwise the
            # obvious sequence -- put the disc in, notice nothing happens, go and turn
            # Auto Rip on -- does nothing, because the disc has not changed since the
            # switch flipped. Somebody doing exactly the right thing would be met with
            # silence and no way to tell which of the two steps had failed.
            auto = bool(db.get("auto_rip"))
            for d in P.optical_drives():
                dev = d.get("device")
                sig = (_disc_signature(d), auto)
                if seen.get(dev) == sig:
                    continue
                seen[dev] = sig
                if sig[0] is None:
                    continue
                if not auto:
                    log.info("Disc inserted (%s), but Auto Rip is off.", sig[0])
                    continue
                if not _autorip_ready(d):
                    continue
                # Its own thread: a scan is minutes, and the other drive's disc
                # shouldn't wait behind it to be noticed.
                threading.Thread(target=_auto_enqueue, args=(dev, sig[0]),
                                 name="riparr-auto-%s" % os.path.basename(dev or "sr"),
                                 daemon=True).start()
        except Exception as e:
            log.error("Disc watch failed: %s", e)


def _auto_enqueue(device, what):
    try:
        job_id, why = enqueue(device=device)
        if job_id:
            log.info("Auto Rip queued job %d for %s", job_id, what)
        else:
            log.info("Auto Rip did not queue this disc: %s", why)
    except Exception as e:
        log.error("Auto Rip couldn't queue %s: %s", what, e)


def drive_for(device=None, present=True):
    """The drive at `device` (or, without one, the first with a disc in it)."""
    drives = P.optical_drives()
    if device:
        d = next((x for x in drives if x.get("device") == device), None)
        return d if d and (d.get("present") or not present) else None
    return next((x for x in drives if x.get("present")), None)


def device_of(job):
    """Which drive a job's disc is in. Jobs from before there could be two have none
    recorded, and mean the only drive there was."""
    job = job or {}
    dev = job.get("device") or job.get("_device")
    if dev:
        return dev
    drives = P.optical_drives()
    return (drives[0].get("device") if drives else None) or "/dev/sr0"


def eject(job=None, device=None):
    """Open the tray this job's disc is in."""
    return P.eject(device or device_of(job))


def _autorip_ready(drive=None):
    """Auto Rip's own gate, without importing main (which imports this module). A CD
    needs a share but not MakeMKV."""
    if not P.optical_drives():
        return False
    if disc_family(drive or {}) != "cd" and not P.makemkv_status().get("installed"):
        return False
    if not db.default_share():
        return False
    return True


# ─────────────────────────────── queueing ───────────────────────────────

# One per drive: the Rip button and Auto Rip racing for the *same* disc is what needs
# stopping, and a slow check on one drive (a 4K disc's LibreDrive probe is two minutes)
# mustn't hold up the other.
_enqueue_locks = {}
_enqueue_locks_guard = threading.Lock()


def _drive_lock(device):
    with _enqueue_locks_guard:
        return _enqueue_locks.setdefault(device or "", threading.Lock())


def enqueue(force=False, expect=None, device=None):
    """Queue the disc in `device`'s tray. Returns (job_id, reason_if_not).

    Without a device, the first drive with a disc that isn't already ripping one.
    `force` is the "Re-rip" path: it skips the duplicate check, which is the only
    thing standing between a user and forty minutes they have already spent. `expect`
    is a fingerprint the caller believes is in the tray -- Re-rip supplies it so that
    asking to re-rip one film cannot start a rip of whatever disc actually went in.
    """
    if device:
        d = drive_for(device)
        if not d:
            return None, "There's no disc in that drive."
    else:
        loaded = [x for x in P.optical_drives() if x.get("present")]
        if not loaded:
            return None, "There's no disc in the tray."
        d = next((x for x in loaded if not db.drive_busy(x.get("device"))), loaded[0])
    dev = d.get("device")

    # Claiming the drive is one step, from the check to the job row that holds it: the
    # Rip button and Auto Rip can both reach here for the same disc within a second of
    # each other. Held only that long -- not through the scan, which is minutes.
    lock = _OnceLock(_drive_lock(dev))
    try:
        # The *drive*, not "anything in flight". A previous rip that is still uploading
        # from the card has already given the disc back, and holding the tray shut for
        # it would waste the very minutes early eject exists to reclaim.
        if db.drive_busy(dev):
            return None, "Riparr is already working on the disc in that drive."
        return _enqueue(d, dev, force, expect, lock.release)
    finally:
        lock.release()


class _OnceLock:
    """A held lock that can be let go early, and only once."""
    def __init__(self, lock):
        self._lock, self._held = lock, True
        lock.acquire()

    def release(self):
        if self._held:
            self._held = False
            self._lock.release()


def _enqueue(d, dev, force, expect, claimed):

    # Before anything expensive: can this drive read this disc at all? Refused here
    # rather than three minutes later inside MakeMKV, and the disc comes back out --
    # a job that exists only to fail is a worse answer than never taking the disc.
    #
    # LibreDrive is asked only for a 4K disc. It costs a `makemkvcon` run, it is
    # irrelevant to DVD and to 1080p Blu-ray, and paying for it on every disc would
    # put a minute of dead time in front of the common case to serve the rare one.
    # block=True: the refusal below has to be right, and a UHD disc is worth the wait.
    libredrive = P.libredrive_status(d, block=True) if disc_family(d) == "uhd" else None
    refusal = unreadable_reason(d, libredrive)
    if refusal:
        log.info("Refused a disc this drive cannot read: %s", refusal)
        notify.send("failed", title=d.get("label") or "A disc", body=refusal)
        eject(device=dev)
        return None, refusal

    label = d.get("label") or ""

    # Before anything else, including creating a row: is this simply a disc we already
    # have? The label and the size are both in hand within about fifteen seconds of the
    # tray closing, and together they identify a disc well enough to say so
    # (db.disc_by_label_size). The fingerprint below is the real identity and costs
    # three to nine minutes of spinning the drive -- a long time to make somebody wait
    # to be told a thing they already knew.
    #
    # No job row on this path. A refused duplicate is not an attempt at anything, and
    # History is a list of attempts: leaving a cancelled row behind every time a disc
    # went in and came out would inflate "try 4 of 7" with tries that never happened.
    #
    # Only ever a shortcut *out*. A disc not recognised here still gets the full scan,
    # so nothing is ripped on the strength of a label.
    if not force:
        quick = db.disc_by_label_size(label, d.get("size_bytes"))
        if quick and not _already_have(quick):
            quick = None
        if quick:
            # Consuming the arm must *grant* the force, not merely skip the refusal.
            # Skipping alone would fall through to the scan below, where the arm is
            # already spent and the post-scan check would refuse the very re-rip
            # somebody just asked for.
            if _consume_arm(quick.get("fingerprint")):
                force = True
            else:
                return None, _refuse_duplicate(quick, d, label)

    # The row exists *before* the slow part, not after. `fingerprint()` reads the disc
    # structure through makemkvcon, which is minutes on a real drive -- and while it
    # ran there was no job, so the queue had nothing to draw and sat on "Rip this disc"
    # for the whole identification. The click looked like it had done nothing, which is
    # the one impression an appliance cannot afford. `identifying` is a state the
    # interface already renders ("Reading the disc"), so this costs no new UI.
    job_id = db.create_job(
        title=None, disc_label=label, kind="movie", fingerprint="", device=dev,
        state="identifying", phase=_reading_phase(d),
        mode=None, bytes_total=int(d.get("size_bytes") or 0))
    claimed()                            # the row holds the drive now

    # The identify stage opens *here*, not in `_identify`. The scan is minutes long and
    # it happens inside enqueue -- the worker's later call is a cache hit -- so timing
    # it from the worker would record the slowest stage of the whole rip as zero
    # seconds, and the one stage that most needs a "usually about nine minutes" would
    # be the one stage that never got one.
    db.stage_enter(job_id, "identify")

    def _abandon(reason):
        """Take the row back down when the disc turns out not to be rippable."""
        db.stage_end(job_id)
        db.update_job(job_id, state="cancelled", phase=None,
                      finished_at=int(time.time()), error=reason)

    # The scan that costs the minutes happens here, inside enqueue -- the worker's later
    # call is a cache hit. Reporting from the worker therefore reported nothing, and the
    # first ten minutes of every rip stayed at "no idea". The row already exists by this
    # point, so it can carry the number.
    def scan_progress(frac, msg=None):
        fields = {}
        if frac is not None:
            fields["stage_pct"] = round(frac, 4)
        if msg:
            fields["phase"] = msg
        if fields:
            db.update_job(job_id, **fields)

    fp = fingerprint(d, on_progress=scan_progress)
    db.update_job(job_id, fingerprint=fp)

    if expect and fp != expect:
        msg = "The disc in the tray isn't the one you asked to re-rip."
        _abandon(msg)
        return None, msg

    # Whoever got here first -- this call, or the disc watcher three seconds ahead of
    # it -- the arm makes exactly one enqueue of this disc a forced one.
    if not force:
        force = _consume_arm(fp)

    if not force:
        known = db.get_disc(fp)
        if _already_have(known):
            return None, _refuse_duplicate(known, d, label, _abandon)
        # Exclude the row just created, which now carries this same fingerprint.
        existing = db.job_for_fingerprint(fp, states=db.ACTIVE_STATES)
        if existing and existing["id"] != job_id:
            _abandon("Already queued as job %d." % existing["id"])
            return existing["id"], None

    # Close identify before the job goes into the queue. A job that waits behind
    # another disc can sit at "queued" for half an hour, and leaving the stage open
    # across that would record the wait as scan time and poison the median with it.
    # `_identify` reopens it for its own pass, which is a cache hit and costs seconds;
    # the two runs sum to the truth.
    db.stage_end(job_id)
    db.update_job(job_id, state="queued", phase="Waiting to start")
    _wake.set()
    return job_id, None


# ─────────────────────────── "you already have this" ───────────────────────────
#
# A refused duplicate is the one outcome with nothing to show for it: no job, no file,
# no row in the queue. The disc goes in, something happens for ten seconds, the disc
# comes out. Without a record of it the interface has no way to explain what it just
# did, so the refusal is written down and the page picks it up on its next poll.
#
# Kept in settings rather than a table -- it is one small fact at a time, and the
# alternative is a table with one row in it.

DUPLICATE_FRESH = 600           # after ten minutes it is history, not news


def note_duplicate(fingerprint, title, label, ripped_at):
    db.set("last_duplicate", {
        "fingerprint": fingerprint, "title": title, "label": label,
        "ripped_at": ripped_at, "at": int(time.time()),
    })


def pending_duplicate():
    """The unacknowledged duplicate refusal, if there is a recent one.

    Recency matters: this is a nudge towards a page, and being marched to the Discs
    page by something that happened on Tuesday is not a nudge, it is a haunting.
    """
    got = db.get("last_duplicate")
    if not isinstance(got, dict) or got.get("seen"):
        return None
    if time.time() - (got.get("at") or 0) > DUPLICATE_FRESH:
        return None
    return got


def ack_duplicate():
    """The interface has shown it. Do not show it again."""
    got = db.get("last_duplicate")
    if isinstance(got, dict):
        got["seen"] = True
        db.set("last_duplicate", got)


def _refuse_duplicate(known, drive, label, abandon=None):
    """Give the disc back, and say so in every way the box can. Returns the message.

    One function for both the fast path and the post-scan one, because the two must be
    indistinguishable from outside: the same record, the same notification, the same
    light, the same words. `abandon` is only supplied by the slow path, which has a job
    row to take back down; the fast path never created one.
    """
    title = known.get("title") or pretty_label(label) or label
    when = time.strftime("%d %b %Y", time.localtime(known["ripped_at"]))
    log.info("Refused a duplicate: %s", title)
    # Learn the size while the disc is here. A disc recorded before `size_bytes`
    # existed can only be recognised the slow way -- so the slow way, having spent the
    # three minutes, writes down what it now knows and the next insertion is instant.
    if not known.get("size_bytes") and drive.get("size_bytes") and known.get("fingerprint"):
        db.record_disc(known["fingerprint"], size_bytes=int(drive["size_bytes"]))
    # Written down *before* the physical signal, because the signal takes about ten
    # seconds and the browser should already be on its way to the Discs page, pointing
    # at this film, by the time the tray opens.
    note_duplicate(known.get("fingerprint") or "", title, label, known.get("ripped_at"))
    notify.send("duplicate", title=title,
                body="Already ripped on %s. Ejected without re-reading it." % when)
    # Say it with the drive too, for whoever is not looking at a browser. The light is
    # blinked *before* the eject, because it works by reading the disc and there is
    # nothing to read once the tray is open.
    r = P.duplicate_signal(drive.get("device") or "/dev/sr0",
                           mode=_settings().get("duplicate_signal", "flash"))
    log.info("Duplicate signal: %s", r.get("message"))
    eject(device=drive.get("device"))
    msg = "You've already ripped %s." % title
    if abandon:
        abandon(msg)
    return msg


def cancel(job_id):
    job = db.get_job(job_id)
    if not job:
        return False, "No such job."
    if job["state"] in db.FINAL_STATES:
        return False, "That job has already finished."
    ev = _cancel.get(job_id)
    if ev:
        ev.set()
    db.update_job(job_id, state="cancelled", phase=None,
                  finished_at=int(time.time()), error="Cancelled")
    _cleanup_staging(job)
    return True, "Cancelled."


def answer(job_id, title_index=None, name=None, skip=False, season=None,
           first_episode=None, series_id=None, include=None, episode_titles=None,
           order=None, tmdb_id=None, release_id=None, artist=None, album=None):
    """Resolve a `needs_input` job -- the other half of `on_unknown_disc: ask`.

    The answer is written to the disc record as well as the job, because the whole
    point of the fingerprint cache is that a disc is corrected at most once, ever (R5).

    A season disc answers with more than a title index, and every part of it is
    optional: the season, where the numbering starts, which series it is, which episodes
    to keep, and -- when somebody has watched the first thirty seconds of each and knows
    better than the disc does -- the order itself. Whatever is supplied is applied to the
    stored plan and the rest is left as Riparr proposed it.
    """
    job = db.get_job(job_id)
    if not job or job["state"] != "needs_input":
        return False, "That job isn't waiting on an answer."
    if skip:
        db.update_job(job_id, state="cancelled", question=None,
                      finished_at=int(time.time()), error="Skipped")
        eject(job)
        return True, "Skipped, and the disc has been ejected."

    fields = {"state": "queued", "question": None, "phase": "Waiting to start",
              "candidates": None}
    if job.get("output") == MUSIC:
        # An audio CD: an album picked from MusicBrainz, or one named by hand.
        if release_id:
            fields.update(release_id=release_id, music=None)
        elif (artist or "").strip() or (album or "").strip():
            name, year = _split_year((album or "").strip())
            fields.update(release_id=None, music={"manual": {
                "artist": (artist or "").strip() or "Unknown Artist",
                "album": name or "Unknown Album", "year": year}})
        else:
            return False, "Pick the album, or type its artist and name."
        db.update_job(job_id, **fields)
        if release_id and job.get("fingerprint"):
            db.record_disc(job["fingerprint"], release_id=release_id)
        _wake.set()
        return True, "Thanks — ripping it now."
    if name:
        fields["title"] = name
    # A film picked from TMDb's suggestions. A typed name replaces any earlier pick, so
    # the rip doesn't keep IDs for a film it isn't.
    fields["tmdb_id"] = int(tmdb_id) if tmdb_id else None
    if title_index is not None:
        fields["chosen_title"] = int(title_index)

    plan = db.episode_plan(job)
    remember = {}
    if plan.get("episodes"):
        plan, message = _apply_season_answer(job, plan, season, first_episode,
                                             series_id, include, episode_titles, order)
        if message:
            return False, message
        fields["episode_plan"] = plan
        fields["season"] = plan.get("season")
        fields["series_id"] = plan.get("series_id")
        if plan.get("series"):
            fields["title"] = plan["series"]
        kept = [e for e in plan["episodes"] if e.get("include", True)]
        if not kept:
            return False, "Tick at least one episode, or skip the disc."
        remember = {"series_id": plan.get("series_id"), "season": plan.get("season"),
                    "series_name": plan.get("series"),
                    "first_episode": kept[0]["episode"]}

    db.update_job(job_id, **fields)
    if job.get("fingerprint"):
        remember.update({k: v for k, v in (("title", name),
                                           ("title_index", title_index),
                                           ("tmdb_id", int(tmdb_id) if tmdb_id else None))
                         if v is not None})
        fields_to_keep = {k: v for k, v in remember.items() if v is not None}
        # Typing a name is choosing "not the TMDb film from before" as well.
        if name and not tmdb_id:
            fields_to_keep["tmdb_id"] = None
        if fields_to_keep:
            db.record_disc(job["fingerprint"], **fields_to_keep)
    _wake.set()
    return True, "Thanks — starting the rip."


def _film_buttons(job_id, candidates):
    """The two best-known of TMDb's picks, and Open. Two, not three, so there's room to
    open the page when it's neither -- and no Skip, which ejects the disc on a mis-tap."""
    best = sorted(candidates or [], key=lambda c: c.get("votes") or 0, reverse=True)[:2]
    return notify.actions(*[notify.answer_action(job_id, TM.display_name(c),
                                                 {"tmdb_id": int(c["id"])})
                            for c in best], notify.open_action())


def _season_buttons(job_id, plan, unsure_series):
    """A season disc can be answered from the notification once its season is known:
    with the show it's unsure between, or, when only the order needs a look, as it is."""
    # A guessed season or an unticked title needs looking at, not one tap.
    if plan.get("season") is None or plan.get("needs_look"):
        return notify.actions(notify.open_action())
    if unsure_series:
        options = [o for o in plan.get("series_options") or []
                   if o.get("id") is not None][:2]
        picks = [notify.answer_action(job_id, tv.describe(o), {"series_id": int(o["id"])})
                 for o in options]
    else:
        picks = [notify.answer_action(job_id, "Looks right, rip it", {})]
    return notify.actions(*picks, notify.open_action())


def season_preview(job_id, season, series_id=None, first_episode=None, order=None,
                   ticked=None):
    """What a waiting season disc would be filed as under `season`, without saving it.

    `ticked` is only the boxes the user has set by hand, {title index: bool}. With none,
    a double-length title is ticked or not by whether the season has room for it.
    Returns None when the job has no season plan waiting.
    """
    job = db.get_job(job_id)
    plan = db.episode_plan(job) if job and job["state"] == "needs_input" else {}
    rows = [dict(r) for r in plan.get("episodes") or []]
    if not rows:
        return None
    if order:
        place = {int(ti): i for i, ti in enumerate(order)}
        rows.sort(key=lambda r: place.get(int(r["title_index"]), len(place)))
    ticked = {int(k): bool(v) for k, v in (ticked or {}).items()}

    if series_id is None:
        series_id = plan.get("series_id")
    chosen = next((c for c in plan.get("series_options") or []
                   if c["id"] == series_id), None)
    name = (chosen or {}).get("name") or plan.get("series")
    guide = tv.episodes(series_id) if series_id else []
    first = first_episode or db.next_episode(series_id, season, series_name=name) or 1

    names = {(e["season"], e["number"]): e.get("name") or "" for e in guide}
    n = first
    for r in rows:
        span = r["episode_last"] - r["episode"]
        r["include"] = ticked.get(int(r["title_index"]), True)
        r["episode"], r["episode_last"] = n, n + span
        r["episode_title"] = names.get((season, n), "") if r["include"] else ""
        if r["include"]:
            n += span + 1
    preview = {"season": season, "episodes": rows}
    if not ticked:
        tv.fit_to_season(preview, guide, first)
    return {"episode_count": tv.season_length(guide, season), "first_episode": first,
            "rows": [{k: r[k] for k in ("title_index", "include", "episode",
                                        "episode_last", "episode_title")} for r in rows]}


def _apply_season_answer(job, plan, season, first_episode, series_id, include,
                         episode_titles, order):
    """Fold a human's corrections into a stored season plan. Returns (plan, error).

    Renumbering happens *after* reordering and after the inclusion list is applied, so
    the numbers always describe the episodes that are actually going to be written. An
    earlier version numbered first and filtered second, which meant unticking episode
    one left the rest as E02..E06 with nothing called E01 -- technically consistent, and
    not at all what somebody who unticked a duplicate meant.
    """
    rows = plan.get("episodes") or []
    by_index = {int(r["title_index"]): r for r in rows}

    if order:
        try:
            wanted = [int(i) for i in order]
        except (TypeError, ValueError):
            return plan, "That episode order isn't a list of title numbers."
        if sorted(wanted) != sorted(by_index):
            return plan, ("That order doesn't list the same episodes the disc has, so "
                          "Riparr can't apply it.")
        rows = [by_index[i] for i in wanted]

    if include is not None:
        keep = {int(i) for i in include}
        for r in rows:
            r["include"] = int(r["title_index"]) in keep

    # Titles the user typed by hand. Tracked so the metadata refresh below does not
    # overwrite them: somebody who corrected an episode name meant it.
    typed = set()
    if episode_titles:
        for k, v in episode_titles.items():
            row = by_index.get(int(k))
            v = (v or "").strip()
            # The form sends every box back, so only a changed, filled one was typed.
            # Counting the blank ones left a disc with no season yet without names.
            if row is not None and v and v != (row.get("episode_title") or ""):
                row["episode_title"] = v
                typed.add(int(k))

    # Compared to None, not to a sentinel: a TMDb show is stored as its negated id, so
    # -1 is a real show.
    if series_id is not None and (plan.get("series_id") is None
                                  or int(series_id) != int(plan["series_id"])):
        # A different series means different episode names. Re-fetch rather than keeping
        # the old ones, which would be the previous show's titles on this show's files.
        chosen = next((c for c in plan.get("series_options") or []
                       if c["id"] == int(series_id)), None)
        plan["series_id"] = int(series_id)
        plan["ids"] = tv.ids(int(series_id))
        if chosen:
            plan["series"] = chosen.get("name") or plan.get("series")
            plan["series_year"] = chosen.get("year")
        typed = set()
        for r in rows:
            r["episode_title"] = ""

    if season is not None:
        plan["season"] = int(season)

    # Renumber from the start point, over the episodes that survived, preserving the
    # two-number span of any double-length title.
    start = int(first_episode) if first_episode is not None else None
    if start is None:
        kept = [r for r in rows if r.get("include", True)]
        start = int(kept[0]["episode"]) if kept else 1
    n = start
    for r in rows:
        if not r.get("include", True):
            r["state"] = "skipped"
            continue
        r["state"] = "pending"
        span = 2 if int(r.get("episode_last") or r["episode"]) > int(r["episode"]) else 1
        r["season"] = plan.get("season")
        r["episode"] = n
        r["episode_last"] = n + span - 1
        n += span

    plan["episodes"] = rows
    # Names are looked up again by the numbers we just assigned. This is the step that
    # makes "the disc is not in aired order" a one-control fix: shift the start, and
    # every episode picks up the name that belongs to its new number.
    if plan.get("series_id") and plan.get("season") is not None:
        known = {(e["season"], e["number"]): e
                 for e in tv.episodes(plan["series_id"])}
        for r in rows:
            if not r.get("include", True):
                continue
            if int(r["title_index"]) in typed:
                continue
            meta = known.get((plan["season"], r["episode"]))
            # A number the guide lacks must not keep the name from the old number.
            if known:
                r["episode_title"] = (meta or {}).get("name") or ""
    return plan, None


# ────────────────────────── what this drive can do with this disc ──────────────────────────

# A BD-ROM dual layer tops out at 50 GB. UHD Blu-ray uses 66 GB and 100 GB media, so
# anything above 50 GB is certainly UHD -- but the converse does not hold: 50 GB UHD
# discs exist and are indistinguishable by size. This constant therefore proves UHD
# and never disproves it, which is exactly how `disc_family()` uses it.
BD_DL_BYTES = 50 * 2 ** 30

# What to call each family when talking to a person. "BD-ROM" is what the drive says;
# it is not what is printed on the box the disc came in.
DISC_WORD = {"dvd": "DVD", "bluray": "Blu-ray", "uhd": "4K UHD disc", "cd": "audio CD"}


def disc_family(drive):
    """Riparr's three families -- "dvd", "bluray", "uhd" -- or None.

    Not the same question as the MMC profile, and the gap is the point: **there is no
    UHD profile**. A UHD disc reports BD-ROM exactly like a 1080p one (`optical.py`),
    so the only thing that separates them without decrypting anything is capacity, and
    capacity only separates them in one direction. A disc reported as "bluray" here may
    still be UHD; a disc reported as "uhd" certainly is.
    """
    kind = drive.get("media_kind")
    if kind == "bluray" and (drive.get("size_bytes") or 0) > BD_DL_BYTES:
        return "uhd"
    return kind


def unreadable_reason(drive, libredrive=None):
    """Why this drive cannot rip the disc that is in it, or None if it can try.

    Only certainties refuse. "This drive has no Blu-ray support and there is a Blu-ray
    in it" is a certainty, and so is MakeMKV itself reporting that LibreDrive is
    unavailable on a 4K disc -- that one is worth forty minutes, which is why it is
    asked for here despite costing a `makemkvcon` run.

    "This drive is not on Riparr's UHD list" is **not** a certainty. The list is finite
    and the world is not, so that case warns through `uhd_warning()` and lets MakeMKV
    have its say: being told no by software that was guessing is the one failure mode
    worse than a slow failure.

    Note that LibreDrive says nothing about 1080p Blu-ray, which is AACS 1.0 and needs
    none of this. Only the UHD branch may consult it.
    """
    family = disc_family(drive)
    if family == "cd":
        # Every optical drive reads CDs, so the only questions are whether this one has
        # music on it and whether the tools to rip it are here.
        if not drive.get("audio_tracks"):
            return "This is a data CD, with no music or film on it to rip."
        return MU.missing_tools_reason()
    if family == "dvd" and not drive.get("reads_dvd"):
        return "There's a DVD in the tray and this drive can't read DVDs."
    if family in ("bluray", "uhd") and not drive.get("reads_bluray"):
        return ("There's a %s in the tray and this drive only reads DVDs — "
                "ripping it needs a Blu-ray drive. See the drive list in the setup "
                "guide." % DISC_WORD[family])
    if family == "uhd" and drive.get("uhd") == "no":
        return ("This is a 4K UHD disc and this drive can't read UHD media. 4K needs "
                "one of a small number of specific drives — see the drive list "
                "in the setup guide.")
    if family == "uhd" and libredrive == "no":
        return ("This is a 4K UHD disc, and MakeMKV reports it can't get underneath "
                "this drive's firmware — which is the only way to read 4K on this "
                "hardware. The disc won't decode in this drive. See the drive list "
                "in the setup guide.")
    return None


def uhd_warning(drive, libredrive=None):
    """The honest hedge for a UHD disc in a drive nobody has confirmed, or None.

    Surfaced rather than acted on. Riparr starts the rip anyway: MakeMKV is the only
    thing that truly knows, and its answer arrives in about a minute.
    """
    if disc_family(drive) != "uhd":
        return None
    if libredrive == "enabled":
        return None
    if libredrive == "no":
        return ("MakeMKV reports it can't get underneath this drive's firmware, so a "
                "4K disc will almost certainly fail to decode. It's being tried "
                "anyway, because MakeMKV is the only thing that can say for certain.")
    if drive.get("uhd") in ("unknown", "firmware"):
        return ("This is a 4K UHD disc. 4K needs a drive on MakeMKV's LibreDrive "
                "list, often on particular firmware, and this one hasn't been "
                "confirmed. Riparr is trying it — if it fails to decode, "
                "that is why.")
    return None


# ─────────────────────────────── identification ───────────────────────────────

def fingerprint(drive, on_progress=None):
    """A stable identity for a disc, without reading the whole thing.

    The volume label alone is not enough: DVDs ship labels like `LOGICAL_VOLUME_ID`
    and several different discs in a box set frequently share one. Structure --
    how many titles and how long each runs -- separates them, and is cheap because
    MakeMKV has to read the disc header anyway.
    """
    if disc_family(drive) == "cd":
        # A CD's identity is its track layout, which MusicBrainz names: no scan needed.
        sess = OPT.audio_session(drive.get("toc"))
        if sess:
            return "cd:" + MB.disc_id(*sess)
    parts = [drive.get("label") or "", drive.get("media") or ""]
    try:
        for t in read_titles(drive.get("device"), drive, on_progress=on_progress):
            parts.append("%d:%d" % (t["index"], t["seconds"]))
    except Exception:
        pass
    import hashlib
    return hashlib.sha1("|".join(parts).encode("utf-8", "replace")).hexdigest()


TINFO = re.compile(r'^TINFO:(\d+),(\d+),\d+,"(.*)"\s*$')
# SINFO:title,stream,attribute,code,"value" -- one line per fact about one stream.
SINFO = re.compile(r'^SINFO:(\d+),(\d+),(\d+),\d+,"(.*)"\s*$')
_DURATION = re.compile(r"^(?:(\d+):)?(\d+):(\d+)$")


def _seconds(text):
    m = _DURATION.match((text or "").strip())
    if not m:
        return 0
    h, mm, ss = m.group(1) or 0, m.group(2), m.group(3)
    return int(h) * 3600 + int(mm) * 60 + int(ss)


# One disc gets read once. `fingerprint()` needs the title structure to tell two discs
# with the same label apart, and the worker needs it again a moment later to choose
# what to rip -- and each read is a ~2.5 minute `makemkvcon` run on a real drive, so
# doing it twice put five minutes of silence in front of every rip. Keyed on the same
# cheap signature the disc watcher uses, so swapping discs invalidates it.
# Per drive, all of it: each tray holds its own disc, scanned on its own.
_titles_cache = {}              # _titles_key(disc) -> {"titles", "at"}
_last_scan = {}                 # device -> {"key", "at", "raw"}
_scan_states = {}               # device -> {"running", "error", "progress", "started"}


def _scan_state(device):
    return _scan_states.setdefault(device or "", {"running": False, "error": None,
                                                  "progress": None, "started": None})


# MakeMKV's own running commentary, for the rip card's "What MakeMKV is doing". Kept off
# the card itself -- "...failed" in a healthy rip's commentary reads as an alarm -- and
# behind a disclosure for whoever wants to see exactly what it's seeing. Each line says
# which drive it came from, so two rips' commentaries stay on their own cards.
_mk_recent = collections.deque(maxlen=80)


def _mk_note(text, device=None):
    _mk_recent.append({"at": time.time(), "text": text, "device": device})


def makemkv_recent(limit=12, device=None):
    lines = [x for x in _mk_recent if device is None or x.get("device") in (device, None)]
    return [{"at": x["at"], "text": x["text"]} for x in lines[-limit:]]


def makemkv_recent_by_device(devices, limit=12):
    return {d: makemkv_recent(limit, d) for d in devices}
TITLES_TTL = 1800
# Ceiling for one `makemkvcon info` scan. See the note at the subprocess call.
TITLES_TIMEOUT = 1800


def _titles_key(disc):
    if not disc:
        return None
    return "%s|%s|%s" % (disc.get("device"), disc.get("label") or "?",
                         disc.get("size_bytes") or 0)


def _mock_titles():
    """The disc the mock drive is pretending to hold.

    `RIPARR_MOCK_CONTENT=tv` swaps the film for a television season disc, because every
    interesting thing about TV support is a property of the *title list* and none of it
    can be exercised off-hardware otherwise. The fixture is deliberately nasty rather
    than tidy -- it carries the four things that break naive episode detection, all of
    which are documented on the MakeMKV forums and all of which are on real discs:

    * a **play-all** title as long as the whole disc, which longest-wins picks every
      time and which must not be ripped as an episode;
    * **duplicate playlists**, one per episode -- the disc authors ship an episode both
      with and without its "next time on" trailer, so six episodes appear as twelve;
    * **.mpls source files that do not sort with the title index** (title 3 is 00800,
      title 1 is 00803), which is exactly why title order cannot be trusted; and
    * a **short special** that is not an episode and must not be numbered as one.

    The segment maps are consistent with the play-all, so `tv.py` has a correct answer
    to find. `RIPARR_MOCK_CONTENT=tv-noplayall` removes the play-all to exercise the
    .mpls fallback, and `tv-blob` is the single-giant-title disc we can only warn about.
    """
    disc = (os.environ.get("RIPARR_MOCK_CONTENT") or "movie").strip().lower()
    gb = float(os.environ.get("RIPARR_MOCK_DISC_GB", "7.8"))

    if disc.startswith("tv"):
        if disc == "tv-blob":
            # Every episode welded into one title. Nothing on this box can split it, so
            # the only honest behaviour is to say so. 24 chapters, 6 episodes.
            return [_mt(0, 15120, 21.0, source="00001.mpls", segments="1", chapters=24),
                    _mt(1, 96, 0.2, source="00100.mpls", segments="40", chapters=1)]

        # Six episodes, ~42 minutes, in broadcast order 1..6. The .mpls numbers are in
        # episode order; the title indexes deliberately are not.
        eps = [(3, "00800.mpls", "1", 2540), (1, "00801.mpls", "2", 2551),
               (5, "00802.mpls", "3", 2534), (0, "00803.mpls", "4", 2549),
               (4, "00804.mpls", "5", 2528), (2, "00805.mpls", "6", 2545)]
        out = [_mt(i, secs, 3.9, source=src, segments=seg, chapters=6)
               for i, src, seg, secs in eps]
        # The same six episodes again, without the trailer segment: a few seconds
        # shorter, same segment, and a higher .mpls block. This is the duplicate set.
        out += [_mt(10 + n, secs - 22, 3.8, source="009%02d.mpls" % n,
                    segments=seg, chapters=5)
                for n, (i, src, seg, secs) in enumerate(eps)]
        # A featurette. Long enough to clear the floor, far too short to be an episode.
        out.append(_mt(20, 612, 0.6, source="00950.mpls", segments="40", chapters=1))
        if disc != "tv-noplayall":
            # Play-all: the six episodes end to end, and the segment map that says so.
            out.append(_mt(21, sum(e[3] for e in eps), 23.4, source="00700.mpls",
                           segments="1,2,3,4,5,6", chapters=36))
        return sorted(out, key=lambda t: t["index"])

    # A DVD-sized main title by default, because the mock card reports ~16 GiB free
    # and the happy path has to be reachable. RIPARR_MOCK_DISC_GB=28 turns this
    # into a Blu-ray and exercises the preflight refusal instead.
    return [
        _mt(0, 7860, gb, name="The Matrix", source="00001.mpls", segments="1",
            chapters=32),
        _mt(1, 132, 0.39, name="Trailer", source="00002.mpls", segments="20"),
        _mt(3, 1452, 1.1, name="Making of", source="00004.mpls", segments="30"),
        _mt(2, 61, 0.09, name="Menu loop", source="00003.mpls", segments="21"),
    ]


# Streams for a mock title, per RIPARR_MOCK_DISC, so the media tokens in a naming
# template have something to show off-hardware. Shaped like read_titles' SINFO output.
_MOCK_STREAMS = {
    "uhd": [{"type": "Video", "codec_short": "MpegH", "codec_long": "MpegH HEVC Main10@L5.1",
             "video_size": "3840x2160"},
            {"type": "Video", "codec_short": "MpegH", "name": "Dolby Vision",
             "video_size": "1920x1080"},
            {"type": "Audio", "codec_short": "TrueHD", "codec_long": "TrueHD Atmos",
             "layout": "7.1", "channels": "8", "lang": "eng"}],
    "bluray": [{"type": "Video", "codec_short": "Mpeg4", "codec_long": "Mpeg4 AVC High@L4.1",
                "video_size": "1920x1080"},
               {"type": "Audio", "codec_short": "DTS-HD MA", "layout": "5.1",
                "channels": "6", "lang": "eng"}],
    "dvd": [{"type": "Video", "codec_short": "Mpeg2", "video_size": "720x480"},
            {"type": "Audio", "codec_short": "DD", "codec_long": "Dolby Digital",
             "layout": "5.1", "channels": "6", "lang": "eng"}],
}


def _mt(index, seconds, gb, name="", source="", segments="", chapters=1):
    """One mock title, in the shape `read_titles` returns."""
    disc = os.environ.get("RIPARR_MOCK_DISC", "bluray")
    return {"index": index, "seconds": int(seconds), "bytes": int(gb * 2 ** 30),
            "name": name, "file": "title_t%02d.mkv" % index, "source": source,
            "segments": segments, "chapters": chapters,
            "streams": [dict(x) for x in _MOCK_STREAMS.get(disc, [])]}


def read_titles(device, disc=None, on_progress=None):
    """Every title on the disc, with its runtime and size.

    Codes are MakeMKV's own AP_ItemAttributeId: 2 name, 8 chapter count, 9 duration,
    10 size as text, 11 size in bytes, 16 the source file, 26 the segment map, 27 the
    output filename. Reading them by number is unpleasant and is what the tool gives;
    the alternative is parsing its human output, which is localised.

    16 and 26 exist for television. A season disc carries six playlists of the same
    length and nothing in the runtime tells you which is episode one -- but the disc
    knows, in two places. `source` is the .mpls filename (00800.mpls, 00801.mpls...),
    which sorts into episode order on almost every Blu-ray, and `segments` is the list
    of stream segments a title is built from. A "play all" title's segment map is the
    ordered list of its episodes, which is the one authoritative answer on the disc.
    See `tv.py`, which does the reasoning; this only has to carry the numbers out.
    """
    if P.MOCK:
        return _mock_titles()
    key = _titles_key(disc)
    hit = _titles_cache.get(key) if key else None
    if hit and hit["titles"] and time.time() - hit["at"] < TITLES_TTL:
        return hit["titles"]

    binary = shutil.which("makemkvcon") or "/usr/local/bin/makemkvcon"
    if not os.path.exists(binary):
        return []
    # Before MakeMKV's first look at this drive: catch its SDF hang and work round it.
    note = MK.ensure_drive_ready(_disc_arg(device))
    if note:
        _mk_note(note, device)
    # 300s was killing real discs mid-scan. An encrypted retail DVD makes MakeMKV do
    # the decryption work in software, and on four A53 cores that is CPU-bound for
    # minutes -- measured on the reference board with nothing else touching the drive:
    # over two minutes of user CPU and still adding titles. The scan is interruptible
    # from the interface, so a generous ceiling costs nothing and a tight one cost
    # every rip attempted on this box.
    # Streamed rather than captured whole, so the scan can say how far along it is.
    # makemkvcon emits PRGV throughout `info`; it was being thrown away, which is why
    # reading an encrypted disc looked like nine minutes of nothing happening.
    proc = subprocess.Popen(
        [binary, "-r", "--cache=1", "info", _disc_arg(device)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    out_lines = []
    found = [0]
    deadline = time.time() + TITLES_TIMEOUT
    try:
        for raw in proc.stdout:
            out_lines.append(raw)
            if time.time() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(binary, TITLES_TIMEOUT)
            # MakeMKV's own words ("Using direct disc access mode", read errors...)
            # go to the log, so a slow scan can be followed on System > Log Files.
            mmsg = MSG.match(raw.strip())
            if mmsg:
                log.info("MakeMKV (%s): %s", device, mmsg.group(2))
                _mk_note(mmsg.group(2), device)
            if on_progress:
                # `makemkvcon info` emits no PRGV at all -- a full scan of a real disc
                # is 172 MSG lines and 16 DRV lines and nothing else, so there is no
                # percentage to be had here however much one is wanted. What it does do
                # is announce each title as it finds it (MSG 3028), and a rising count
                # is honest evidence of motion where a fabricated percentage would not
                # be. The scan is CPU-bound for minutes; this is what keeps it company.
                mm = MSG.match(raw.strip())
                if mm and mm.group(1) == "3028":
                    found[0] += 1
                    # "titles" is DVD jargon and reads as "films" to everyone else --
                    # a disc reporting "17 titles found" sounds like it is about to rip
                    # seventeen movies. It is menus, trailers, idents and chapter stubs;
                    # exactly one of them, the longest, becomes the film.
                    on_progress(None, "Reading the disc \u2014 %d track%s catalogued"
                                % (found[0], "" if found[0] == 1 else "s"))
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        proc.wait()

    class _P:
        stdout = "".join(out_lines)
    p = _P()
    titles = {}
    streams = {}
    for line in (p.stdout or "").splitlines():
        sm = SINFO.match(line)
        if sm:
            # What each stream is -- codec, resolution, channels, language -- which is
            # what the media tokens in a naming template are made from.
            field = naming.SINFO_FIELDS.get(int(sm.group(3)))
            if field:
                streams.setdefault(int(sm.group(1)), {}).setdefault(
                    int(sm.group(2)), {})[field] = sm.group(4)
            continue
        m = TINFO.match(line)
        if not m:
            continue
        idx, code, value = int(m.group(1)), int(m.group(2)), m.group(3)
        t = titles.setdefault(idx, {"index": idx, "seconds": 0, "bytes": 0,
                                    "name": "", "file": "", "source": "",
                                    "segments": "", "chapters": 0})
        if code == 9:
            t["seconds"] = _seconds(value)
        elif code == 11:
            t["bytes"] = int(value or 0)
        elif code == 2:
            t["name"] = value
        elif code == 27:
            t["file"] = value
        elif code == 16:
            t["source"] = value
        elif code == 26:
            t["segments"] = value
        elif code == 8:
            t["chapters"] = int(value or 0)
    for idx, by_stream in streams.items():
        if idx in titles:
            titles[idx]["streams"] = [by_stream[k] for k in sorted(by_stream)]
    out = [titles[k] for k in sorted(titles)]
    # The raw scan, for the disc details panel and the diagnostics download: when a
    # name comes out wrong, this is what says whether MakeMKV or Riparr got it wrong.
    _last_scan[device or ""] = {"key": key, "at": time.time(), "raw": p.stdout[-500000:]}
    if key and out:
        _titles_cache[key] = {"titles": out, "at": time.time()}
    return out


def _disc_arg(device):
    """How MakeMKV is told which drive: by its /dev path.

    Its own index (disc:N) is the order it happens to enumerate drives in, which needn't
    match srN -- in a container it can see drives in /sys it can't open. dev:/dev/srN
    names the drive Riparr actually means.
    """
    if not device:
        return "disc:0"
    return "dev:%s" % device if device.startswith("/dev/") else "disc:0"


_JUNK_LABEL = re.compile(r"^(?:logical_volume_id|dvd_video|bluray|untitled|unknown)$", re.I)


def pretty_label(label):
    """Turn a volume label into something a person would accept as a film title.

    Deliberately conservative. A label is evidence, not an answer, and a wrong name
    quietly pollutes a library -- which R5 says is worse than no name at all.
    """
    s = (label or "").strip()
    if not s or _JUNK_LABEL.match(s):
        return ""
    s = s.replace("_", " ").replace(".", " ")
    s = re.sub(r"\s*\b(disc|disk)\s*\d+\b", "", s, flags=re.I)
    s = re.sub(r"\b(bd|dvd|uhd|4k|1080p|2160p|remux|ntsc|pal)\b", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" -")
    if not s:
        return ""
    return s.title() if s.isupper() or s.islower() else s


# Two titles this close in runtime are the same film, not two different ones. Six
# seconds is deliberately tight: a 3D disc's two cuts are frame-identical, and decoy
# playlists on an obfuscated disc sit minutes apart, not seconds.
SAME_FILM_SECONDS = 6


def choose_title(titles, min_seconds, mode="main", prefer_3d=False):
    """Which title is the film.

    Longest-wins, with a floor. This is knowingly the naive answer: major-studio discs
    ship ~100 near-identical decoy playlists specifically to defeat it (R5). The
    defence is not a cleverer heuristic here, it is that the choice is remembered per
    fingerprint, so a disc that picks wrong is corrected once and never again.

    The one tiebreak: **among titles of the same runtime, the smaller file wins.** A
    3D Blu-ray carries the 2D and 3D cuts of one film at the same length, and the 3D
    (MVC) one is roughly twice the size -- so longest-wins alone picks 3D, every time,
    on every 3D disc. Most players will not use that stream and nobody asked for twice
    the bytes. `prefer_3d` flips the tiebreak for somebody who did.

    Size is the discriminator rather than anything MakeMKV reports, because what it
    reports about 3D is a stream attribute we do not read and this is one number we
    already have (read_titles collects code 11 for every title).
    """
    usable = [t for t in titles if t["seconds"] >= min_seconds]
    if not usable:
        usable = list(titles)
    if not usable:
        return None
    tied = _same_length(usable)
    # The tiebreak fires *only* on a 2D/3D-sized gap. An obfuscated disc's decoys are
    # also within seconds of each other, but they are within a rounding error of each
    # other's size -- and picking the smallest of those means picking a decoy, which
    # is a worse answer than the longest-wins it replaced. Measured the hard way: the
    # first version of this quietly changed the pick on every obfuscated disc.
    if _splits_on_size(tied):
        # Split the tie into the two cuts and keep the wanted one, rather than simply
        # taking the smallest -- a disc can carry two 2D playlists of nearly the same
        # size, and "smallest" would pick between them on a rounding error. Inside the
        # group the ordinary rule applies again.
        small = min(t.get("bytes") or 0 for t in tied)
        want_big = prefer_3d
        group = [t for t in tied
                 if ((t.get("bytes") or 0) >= small * _3D_SIZE_RATIO) == want_big]
        # `_splits_on_size` guarantees both groups are populated, so this cannot empty
        # the list today. Guarded anyway: the cost is one comparison and the failure it
        # prevents is a ValueError out of min() in the middle of a rip.
        if group:
            tied = group
    # Longest wins, lowest index breaks a draw so the same disc picks the same title on
    # every scan. Unchanged from before the tiebreak existed.
    return min(tied, key=lambda t: (-t["seconds"], t["index"]))


def _identify_question(ask_name, titles, min_seconds):
    """The sentence at the top of the prompt. Say which thing is actually unclear.

    "This disc has several titles of almost the same length" was the only wording
    there was, and it went out over a 3D Blu-ray -- where the near-identical lengths
    are not a studio hiding anything, they are the 2D and 3D cuts of one film. Being
    told the wrong reason is worse than being told nothing, because it sends somebody
    looking for a problem that is not there.
    """
    if ask_name:
        return "Riparr couldn't work out what this disc is."
    if _looks_like_3d(titles, min_seconds):
        return ("This disc carries two versions of the same film at the same length, "
                "one about twice the size — usually the 2D and the 3D cut. The "
                "smaller one is the 2D version.")
    return ("This disc has several titles of almost the same length, which usually "
            "means the studio is hiding the real one. Pick the film.")


# A 3D cut is roughly twice the size of the 2D one at identical runtime. Well clear of
# the few percent that separates two encodes of the same thing, and well under 2x so a
# disc that is merely generous still counts.
_3D_SIZE_RATIO = 1.5


def _same_length(titles):
    """The titles that are the same film: as long as the longest, within a few seconds."""
    longest = max(t["seconds"] for t in titles)
    return [t for t in titles if longest - t["seconds"] <= SAME_FILM_SECONDS]


def _splits_on_size(tied):
    """Same runtime, one title far bigger than another. That shape is a 2D/3D pair.

    Inferred from what MakeMKV reports about size, **not** confirmed against a 3D disc
    in a drive. It decides a tiebreak and the wording of a question, and the choice it
    makes is remembered per fingerprint -- so being wrong costs one correction.
    """
    sizes = [t.get("bytes") or 0 for t in tied]
    if len(sizes) < 2 or not min(sizes):
        return False
    return max(sizes) / min(sizes) >= _3D_SIZE_RATIO


def _looks_like_3d(titles, min_seconds):
    """`_splits_on_size`, asked of the long titles only. Used to word the prompt."""
    usable = [t for t in titles if t["seconds"] >= max(min_seconds, 1800)]
    if len(usable) < 2:
        return False
    return _splits_on_size(_same_length(usable))


def looks_obfuscated(titles, min_seconds):
    """Several long titles within a couple of minutes of each other.

    That is the signature of playlist obfuscation, and it is worth telling the user
    about even though we still have to guess: it converts "why is my film 4 minutes
    of a menu" into "Riparr said this disc was ambiguous and let me pick".
    """
    long_ones = sorted((t["seconds"] for t in titles if t["seconds"] >= max(min_seconds, 1800)),
                       reverse=True)
    if len(long_ones) < 3:
        return False
    return (long_ones[0] - long_ones[2]) < 120


# ─────────────────────────────── the pipeline ───────────────────────────────

def _settings():
    s = db.all_settings()
    s["min_title_seconds"] = int(s.get("min_title_seconds") or DEFAULT_MIN_TITLE)
    return s


def _staging_free():
    st = P.storage_status()
    return int(st.get("free_bytes") or 0)


def purge_staging(need_bytes=0, keep_newest=0):
    """Reclaim space by deleting staged copies that are safely in the library (D6).

    D6 keeps a verified rip on the card so a downstream problem is a re-copy rather
    than a re-rip, and says "not now" is the only correct time to delete something that
    took forty minutes to make. The unsaid half is *when* now arrives: it arrives when
    the next disc will not fit, and until this existed it never arrived at all --
    `rip.py`'s own docstring has claimed a "retain-until-pressure purge policy" since
    the beginning and there was no such code. Staging filled up and stayed full, and a
    Blu-ray was refused for space next to 14 GB of films already on the NAS.

    Oldest first, and **only** copies whose remote counterpart is confirmed to exist at
    the same size, right now, over the network. A local file is not redundant because a
    database column says the upload finished; it is redundant when the other copy is
    actually there. Anything that cannot be confirmed is kept -- the cost of keeping it
    is disk, and the cost of the other mistake is somebody's forty minutes.

    Returns (freed_bytes, [descriptions]).
    """
    # One transport per destination share, opened once and reused. A job is only
    # purged if *its own* destination confirms the copy, so a sleeping TV share cannot
    # cause a film to be deleted off the card on the strength of the film share saying
    # yes.
    transports = {}
    for kind in db.KINDS:
        share, _ = db.destination(kind)
        if not share or share["id"] in transports:
            continue
        try:
            t = SH.Transport(share)
            if not t.reachable():
                log.info("Not purging anything bound for %s: it is not answering, so "
                         "nothing there can be confirmed as safely stored.",
                         share["host"])
                continue
            transports[share["id"]] = t
        except Exception as e:
            log.warning("Not purging anything bound for %s: %s", share["host"], e)
    if not transports:
        return 0, []

    # Oldest first: the least recently finished rip is the one least likely to be
    # wanted back. `keep_newest` protects the last few regardless.
    done = [j for j in db.list_jobs(states=["done"], limit=100)
            if j.get("local_path") and os.path.exists(j["local_path"])]
    done.sort(key=lambda j: j.get("finished_at") or 0)
    if keep_newest:
        done = done[:-keep_newest] or []

    freed, notes = 0, []
    for job in done:
        if need_bytes and freed >= need_bytes:
            break
        local = job["local_path"]
        # In direct mode the "local" copy *is* the library copy -- there is no second
        # one to reclaim, and a size comparison would be the file against itself. There
        # is nothing here to free and everything to lose.
        if local.startswith(P.LIBRARY_MOUNT):
            continue
        share, _ = db.destination(job.get("kind") or "movie")
        transport = transports.get(share["id"]) if share else None
        if not transport:
            continue                       # its destination could not be confirmed
        name = _remote_name(job)
        if job.get("output") == BACKUP:
            # A folder is redundant only when every file in it is on the share at the
            # same size -- the same test `_verify_backup` passed, asked again now.
            try:
                size = BK.tree_size(local)
                ok = bool(name) and SH.verify_remote_tree(transport, name, local,
                                                          mode="quick").get("ok")
            except Exception:
                continue
            remote = size if ok else None
        else:
            try:
                size = os.path.getsize(local)
                remote = transport.size(name) if name else None
            except OSError:
                continue
        if remote != size:
            log.info("Keeping job %d's staged copy: %s.", job["id"],
                     "it isn't on the share yet" if remote is None else
                     "the copy on the share is %d MiB, not %d MiB"
                     % (remote // 2 ** 20, size // 2 ** 20))
            continue
        _cleanup_staging(job)
        db.update_job(job["id"], local_path=None)
        freed += size
        notes.append("%s (%d MiB)" % (job.get("title") or job["id"], size // 2 ** 20))
        log.info("Purged the staged copy of %s; it is on the share at %s.",
                 job.get("title") or job["id"], name)
    return freed, notes


_plan_lock = threading.Lock()
WAIT_FOR_ROOM = "Waiting for room in staging \u2014 the other drive's rip is using it"


def _plan_or_wait(job, cancel_ev):
    """Plan the transfer, recorded before the next rip is planned: two drives finishing
    their scans together must not both count the same free space.

    When it won't fit only because of the other drive's rip -- still writing, or written
    and waiting to go up to the library -- this disc waits in its tray and starts when
    that file has left staging. Refusing it would make somebody come back and press
    Retry for a disc that was never the problem.
    """
    need = int(job.get("bytes_total") or 0) + _extras_bytes(job)
    kind = job.get("kind") or "movie"
    waited = False
    while True:
        with _plan_lock:
            mode, refusal = _plan_transfer(need, kind, job_id=job["id"])
            if not refusal:
                db.update_job(job["id"], mode=mode,
                              **({"phase": "Starting the rip"} if waited else {}))
                return mode
        holders = _staging_holders(job["id"])
        # Only worth waiting for if it would fit once all of them had gone.
        if not holders or need + WINDOW_BYTES > _staging_free() + sum(
                int(h.get("bytes_total") or 0) for h in holders):
            raise RipFailed(refusal)
        if not waited:
            log.info("Job %d: waiting for the other drive's rip to free staging.", job["id"])
            db.update_job(job["id"], phase=WAIT_FOR_ROOM)
            waited = True
        # Planned again (which may ask the share what it can free) each time one of
        # them moves on, and not every five seconds in between.
        seen = _holders_key(holders)
        while True:
            if cancel_ev.wait(5) or _stop.is_set():
                raise Cancelled()
            if _holders_key(_staging_holders(job["id"])) != seen:
                break


def _staging_holders(job_id=None):
    """The other rips with a claim on staging: writing to it, or written and waiting to
    be sent from it. A finished rip's kept copy isn't one -- the purge reclaims that."""
    out = []
    for j in db.list_jobs(states=["identifying", "ripping", "transferring", "verifying"],
                          limit=20):
        if j["id"] == job_id:
            continue
        if j["state"] in ("identifying", "ripping") and j.get("mode") not in ("burst", "stream"):
            continue
        if j["state"] in ("transferring", "verifying") and not j.get("local_path"):
            continue
        out.append(j)
    return out


def _holders_key(holders):
    return sorted((h["id"], h["state"]) for h in holders)


def _reserved_staging(job_id=None):
    """Staging space another rip still has to write: what it's expected to take, less
    what it has written already, which free space already counts."""
    held = 0
    for j in db.list_jobs(states=["ripping", "identifying", "queued"], limit=20):
        if j["id"] == job_id or j.get("mode") not in ("burst", "stream"):
            continue
        held += max(0, int(j.get("bytes_total") or 0) - int(j.get("bytes_ripped") or 0))
    return held


def kept_copies():
    """Finished rips whose staged copy is still here, kept so a problem on the share is
    a re-copy rather than a re-rip: (bytes, how many). `purge_staging` deletes them as
    soon as a disc needs the room, so they count as room. Read from the database and a
    stat per file, cheap enough for every status poll; whether the share still has
    each one is only asked when it's time to delete it."""
    total = count = 0
    for j in db.list_jobs(states=["done"], limit=100):
        local = j.get("local_path")
        if not local or local.startswith(P.LIBRARY_MOUNT):
            continue
        try:
            total += BK.tree_size(local) if os.path.isdir(local) else os.path.getsize(local)
            count += 1
        except OSError:
            continue
    return total, count


def _plan_transfer(needed_bytes, kind="movie", job_id=None):
    """Mode selection (D11), honest about what this build can actually do.

    With follow-copy unavailable the whole title has to fit in staging, so this is
    D10's original refuse-before-starting check rather than D11's mode switch. The
    branch that is missing is the interesting one: when `supports_follow_copy` is
    True, "does not fit" stops being a refusal and becomes `stream`.

    Refusing is the last resort, not the first. Before saying no, take back the space
    that is only being held as a convenience -- see `purge_staging`.
    """
    # Direct mode writes to the share, so the card's size stops being the question.
    # This is the branch D10's refusal was always waiting for -- not D11's follow-copy,
    # but the simpler answer that the destination is already a filesystem we can write
    # to, and on this hardware it is twice as fast as the card as well.
    if use_direct(kind=kind):
        free = 0
        try:
            share, _ = db.destination(kind)
            free = P.library_status(share).get("free_bytes") or 0
        except Exception:
            pass
        if needed_bytes and free and free < needed_bytes:
            return None, ("This disc needs about %d GB and your library has %d GB "
                          "free." % (needed_bytes // 2 ** 30, free // 2 ** 30))
        return "direct", None

    # The other drive's rip, still writing, will need its share of what's free now.
    reserved = _reserved_staging(job_id)
    free = _staging_free() - reserved
    short = (needed_bytes + WINDOW_BYTES - free) if needed_bytes else (WINDOW_BYTES - free)
    if short > 0:
        freed, notes = purge_staging(need_bytes=short)
        if freed:
            log.info("Freed %d MiB from staging to make room: %s",
                     freed // 2 ** 20, ", ".join(notes))
            free = _staging_free() - reserved
    if free < WINDOW_BYTES:
        return None, ("There's not enough room in staging to rip anything safely. "
                      "Free some space, then try again.")
    if needed_bytes and free < needed_bytes + WINDOW_BYTES:
        if SH.Transport.supports_follow_copy:
            return "stream", None
        # Two different problems reach this line, and only one of them is about the
        # card. Rips normally go straight to the library, where a disc this size is a
        # non-question -- so if we are counting card space at all, either the user
        # chose to stage or the share is away. Telling somebody to buy a bigger card
        # when their NAS is simply asleep sends them to the wrong shop.
        # The working room is said out loud: "needs 7 GB, 8 GB free" reads as a broken
        # rule when the unstated 4 GB margin is what doesn't fit.
        short = ("This disc needs about %d GB, plus %d GB of working room, and there's %d GB "
                 "free in staging%s." % (
                     -(-needed_bytes // 2 ** 30), WINDOW_BYTES // 2 ** 30,
                     max(0, free) // 2 ** 30,
                     " once the other drive's rip has the room it needs" if reserved else ""))
        if (_settings() or {}).get("transfer_mode") == "direct":
            return None, (short + " Rips normally go straight to your library, which "
                          "has no such limit — reconnect the share and this disc will "
                          "fit.")
        return None, (short + " Let the queue drain, switch rips to go straight to "
                      "your library, or give the staging volume more space.")
    return "burst", None


def use_direct(s=None, kind="movie"):
    """Should this rip be written straight to the library instead of to the card?

    Three things have to be true: the user asked for it, the share this *kind* of disc
    goes to is mounted, and it is writable *now*. The third is checked per job rather
    than trusted, because a NAS that went away leaves the mount point behind as an
    ordinary directory -- and writing 22 GiB into what is really the root filesystem is
    how the appliance fills its own card and dies.

    Per kind, because films and television can be on different machines. One of them
    being unreachable is not a reason to stage the other on the card.
    """
    s = s or _settings()
    if s.get("transfer_mode") != "direct":
        return False
    share, _ = db.destination(kind)
    return P.library_mounted(share)


def _library_root(kind="movie"):
    """Where finished files of this kind live, as a local path through the mount.

    The share row's `path` is "SHARE/subdir"; the mount is the share, so everything
    after the first segment is a directory inside it.
    """
    share, _ = db.destination(kind)
    share = share or {}
    sub = (share.get("path") or "").strip("/").partition("/")[2]
    root = P.library_mount(share)
    return os.path.join(root, sub) if sub else root


def _job_dir(job_id, direct=False, kind="movie"):
    """Where MakeMKV writes. On the card normally; on the share in direct mode.

    In direct mode this is still a scratch directory rather than the film's final
    folder: MakeMKV names the file itself, and a half-written MKV must never appear in
    somebody's library where a media server will index it. The move into place happens
    at the end and is a rename within one filesystem, so it is instant.
    """
    if direct:
        d = os.path.join(_library_root(kind), ".riparr-incoming", "job-%d" % job_id)
    else:
        d = os.path.join(STAGING, "job-%d" % job_id)
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_staging(job):
    """Remove a job's scratch directory, wherever it was.

    Both candidates are tried rather than deciding from settings: `transfer_mode` can
    change between a rip starting and this running, and the one thing that must not
    happen is leaving a half-written MKV inside somebody's library.
    """
    bases = [STAGING] + [os.path.join(_library_root(k), ".riparr-incoming")
                         for k in db.KINDS]
    for base in bases:
        d = os.path.join(base, "job-%d" % job["id"])
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)


# Names are built by naming.py, which reads Riparr's own templates and Radarr's.
sanitise = naming.sanitise
SOURCE_TAG = naming.SOURCE_TAG


def _render_template(template, title, year=None, source=None, season=None,
                     episode=None, episode_last=None, episode_title=None, media=None):
    """Fill a naming template. See naming.py for the language."""
    return naming.render(template, naming.values_for(
        title, year, source=source, season=season, episode=episode,
        episode_title=episode_title, media=media), episode_last=episode_last)


def _media_for(job, index, backup=False):
    """Media tokens for one title of this job's disc, from what MakeMKV said about it."""
    titles = job.get("titles") or []
    if isinstance(titles, str):
        try:
            titles = json.loads(titles)
        except ValueError:
            titles = []
    t = next((x for x in titles if index is not None and x.get("index") == int(index)), None)
    media = naming.media_info(t, job.get("disc_family"), backup=backup) if t else {}
    if job.get("tmdb_id"):
        media["tmdb_id"] = str(job["tmdb_id"])
    if job.get("imdb_id"):
        media["imdb_id"] = job["imdb_id"]
    return media


# Only a *bracketed* year counts, and the last one wins.
#
# Both rules are the same lesson from "Blade Runner 2049 (2017)". Taking the first
# year-shaped token gives "Blade Runner (2017) (2049)"; accepting a bare trailing
# number turns a disc labelled BLADE_RUNNER_2049 into "Blade Runner (2049)" -- a
# confident, wrong answer. Volume labels are uppercase with underscores and never
# contain brackets, so in practice a label yields no year at all and the file is named
# "Blade Runner 2049.mkv", which Plex matches and which claims nothing untrue. A year
# only appears when a human typed one into the identify prompt. R5: get it right most
# of the time, make it easy to fix, and never assert what you do not know.
_YEAR_BRACKETED = re.compile(r"[\(\[](19\d{2}|20\d{2})[\)\]]")


def _split_year(name):
    name = (name or "").strip()
    m = None
    for m in _YEAR_BRACKETED.finditer(name):
        pass                                  # keep the last
    if m is None:
        return name, None
    cleaned = (name[:m.start()] + " " + name[m.end():])
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -")
    return cleaned, m.group(1)


# ── stage 1a: is this a season disc, and which title is which episode ──

def _identify_season(job, s, d, titles, remembered):
    """Read the disc as a television season. Returns (handled, job_or_None).

    `handled` False means this is not a season disc and the film path should run. True
    with a job means go and rip it; True with None means the job is parked waiting for
    a human, which is the same contract `_identify` already has with its caller.
    """
    if not s.get("tv_detect", True):
        return False, None

    # A remembered or explicit single-title choice settles it. Somebody who answered
    # the identify prompt by pointing at one title has said this disc is one thing, and
    # re-deciding that on their behalf every time would make the correction worthless.
    if job.get("chosen_title") is not None or remembered.get("title_index") is not None:
        return False, None

    answered = db.episode_plan(job)
    if answered.get("episodes"):
        # The user has been asked and has answered. Their plan is the answer; none of it
        # is re-derived, because re-deriving it is how a correction gets quietly undone.
        return True, _commit_season(job, s, d, titles, answered)

    found = tv.analyse(titles, s["min_title_seconds"])
    if not found:
        # Not a season -- but a disc holding one welded four-hour title is worth a word,
        # because the rip will succeed and produce something the user has to cut up.
        if tv.looks_like_blob(titles, s["min_title_seconds"]):
            db.update_job(job["id"], warning=(
                "This looks like a whole season welded into one title, which some "
                "box sets are authored as. Riparr will rip it as a single file — it "
                "has nothing that can split it into episodes."))
        return False, None

    label = d.get("label") or job.get("disc_label") or ""
    season, _disc_no = tv.season_from_label(label)
    if remembered.get("season") is not None:
        season = remembered["season"]

    series_name = (remembered.get("series_name") or tv.series_name_from_label(label)
                   or pretty_label(label) or "")

    series, episode_list, options = None, [], []
    unsure_series = False
    if s.get("tv_metadata", True) and series_name:
        options = tv.search_series(series_name)
        # Which show, in order of how sure we are: chosen for this disc before; chosen
        # for an earlier disc of the same box set; the one search result that clearly
        # is it. Anything less is a guess -- the top result is still used to fill in a
        # plan, but the disc stops and asks, whatever disc of the set it is.
        known = remembered.get("series_id") or db.last_series_id(series_name)
        if known:
            series = (next((c for c in options if c["id"] == known), None)
                      or {"id": known, "name": series_name})
        else:
            series = tv.pick_series(series_name, options)
            if not series and options:
                series, unsure_series = options[0], True
        if series:
            episode_list = tv.episodes(series["id"])

    # A series with exactly one season needs no label to tell us which season it is.
    # Cheap, correct, and it rescues every single-season box set whose disc is labelled
    # only with a disc number.
    if season is None and episode_list:
        seasons = {e["season"] for e in episode_list if not e["special"]}
        if len(seasons) == 1:
            season = seasons.pop()

    # Otherwise guess: carry on with the season last ripped, or start at the first, so
    # the names and the episode count are there to check the moment the disc is read.
    guessed = False
    if season is None and episode_list:
        name = (series or {}).get("name") or series_name
        guess = db.latest_season((series or {}).get("id"), name)
        if guess is None:
            guess = 1
        else:
            done = db.next_episode((series or {}).get("id"), guess, series_name=name)
            if done and done > (tv.season_length(episode_list, guess) or done):
                guess += 1
        if tv.season_length(episode_list, guess):
            season, guessed = guess, True

    first = remembered.get("first_episode")
    continued = False
    if first is None:
        first = db.next_episode((series or {}).get("id"), season,
                                series_name=(series or {}).get("name") or series_name)
        continued = first is not None
    if first is None:
        first = 1
    # Whether anything about this season has been settled before. The first disc is the
    # one worth stopping on: a correction made there propagates to every disc after it.
    first_of_season = not continued and remembered.get("first_episode") is None

    plan = tv.build_plan(found, season=season, first_episode=first, series=series,
                         episode_list=episode_list)
    # With metadata off, or with no internet, there is no series record -- but there is
    # still a name, read off the volume label, and it is the one every downstream step
    # uses: the folder, the filename, and the key that lets the next disc of this season
    # continue the numbering. Leaving it empty here is what put a raw volume label in
    # the library and made every disc of a box set start again at episode one.
    plan["series"] = plan.get("series") or series_name
    # The show's TMDb, TVDB and IMDb IDs, for naming schemes that put them in the
    # folder name. Kept on the plan, since that's what every episode is filed from.
    plan["ids"] = tv.ids(series["id"]) if series else {}
    tv.fit_to_season(plan, episode_list, first)
    kept = [e for e in plan["episodes"] if e.get("include", True)]
    unticked = len(kept) < len(plan["episodes"])
    plan["needs_look"] = guessed or unticked
    plan["warnings"] = tv.plan_warnings(plan, found, episode_list or None)
    if guessed:
        plan["warnings"].insert(0, (
            "The disc doesn\u2019t say which season it is, so season %d is a guess. "
            "Change it if that\u2019s wrong." % season))
    if first_of_season and any(e["episode_title"] for e in plan["episodes"]):
        # The one thing no amount of reading the disc can settle. TVmaze and TVDB both
        # publish *aired* order, and a handful of shows were released on disc in
        # production order instead -- Firefly being the standard example, where the disc
        # opens with "Serenity" and every guide numbers "The Train Job" as episode one.
        # Riparr cannot tell which kind of show this is, so it says so, once, on the
        # disc where fixing it is one control.
        plan["warnings"].insert(0, (
            "These names are in broadcast order. A few shows were released on disc in "
            "a different order \u2014 if the first episode here isn't what actually "
            "plays first, change \u201cfirst episode\u201d and the whole disc "
            "renumbers."))
    plan["series_options"] = options
    plan["extras"] = [{"title_index": t["index"], "seconds": t["seconds"],
                       "bytes": t.get("bytes") or 0} for t in found["extras"]]
    for row in plan["episodes"]:
        row["include"] = row.get("include", True)
        row["state"] = "pending" if row["include"] else "skipped"

    # When to stop and show this. "unsure" -- the shipped answer -- asks only when the
    # order came from something weaker than the disc's own play-all segment map, which
    # is the line between a fact and a good guess.
    #
    # A missing season number overrides all of that and always asks, including under
    # "auto". It is not a preference being ignored: there is no answer to proceed with.
    # Ripping anyway would write `Season {Season:00}` into the library as a literal
    # folder name, and the setting says how much to trust Riparr's judgement, not
    # whether to accept an obviously broken one.
    #
    # "unsure" also stops on the *first* disc of a season, even when the order is read
    # straight off the disc. High confidence there means confidence in the *sequence*,
    # which is a different claim from confidence in the *numbering*: the sequence comes
    # from the disc and the numbers come from an episode guide, and on a show released
    # in production order those two are correct individually and wrong together. That
    # cannot be detected, only shown -- so it is shown once per season, on the disc
    # where one control fixes every disc after it. Which is what the guide has been
    # promising about season discs since before any of this was built.
    behaviour = s.get("on_season_disc", "unsure")
    ask = (season is None
           or guessed
           or unticked
           or behaviour == "ask"
           or (behaviour == "unsure"
               and (found["confidence"] != "high" or first_of_season or unsure_series)))
    if unsure_series and not ask:
        # "Never ask" is honoured, but the guess is said out loud on the job.
        plan["series_warning"] = (
            "Riparr wasn't sure which show \u201c%s\u201d is and used %s. If that's "
            "wrong, re-rip the disc and pick the right one."
            % (series_name, tv.describe(series)))

    db.update_job(job["id"], kind="tv", titles=titles, episode_plan=plan,
                  season=season, series_id=(series or {}).get("id"),
                  title=(series or {}).get("name") or series_name or None,
                  disc_label=label or None, disc_family=disc_family(d),
                  disc_bytes=int(d.get("size_bytes") or 0),
                  bytes_total=sum(e["bytes"] for e in kept))

    if ask:
        n = len(kept)
        if unsure_series:
            question = ("Riparr isn't sure which show “%s” is — it picked "
                        "%s. Check the series and the order before it rips."
                        % (series_name, tv.describe(series)))
        elif season is None:
            question = ("This looks like a season disc — %d episode%s — but nothing "
                        "says which season. Set it and check the order."
                        % (n, "" if n == 1 else "s"))
        else:
            question = ("This looks like season %d, with %d episode%s. Check the order "
                        "before Riparr rips it." % (season, n, "" if n == 1 else "s"))
        if guessed:
            question += " Season %d is a guess." % season
        db.stage_end(job["id"])
        db.update_job(job["id"], state="needs_input", question=question,
                      phase="Waiting for you")
        log.info("Job %d needs a human: %s", job["id"], question)
        notify.send("needs_you", title=plan.get("series") or label or "A disc",
                    body=question, actions=_season_buttons(job["id"], plan, unsure_series))
        return True, None

    return True, _commit_season(job, s, d, titles, plan)


def _commit_season(job, s, d, titles, plan):
    """Settle a season plan onto the job and hand it to the rip stage."""
    rows = [e for e in plan.get("episodes") or [] if e.get("include", True)]
    if not rows:
        raise RipFailed("Nothing on this disc was ticked, so there is nothing to rip.")

    warning = uhd_warning(d, P.libredrive_status(d, block=True))
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
    warning = " ".join(w for w in (plan.get("series_warning"), warning) if w) or None
    db.stage_end(job["id"])
    db.update_job(job["id"], kind="tv", titles=titles, episode_plan=plan,
                  season=plan.get("season"), series_id=plan.get("series_id"),
                  title=plan.get("series") or job.get("title"),
                  warning=warning, disc_family=disc_family(d),
                  disc_bytes=int(d.get("size_bytes") or 0),
                  bytes_total=sum(e.get("bytes") or 0 for e in rows),
                  disc_label=d.get("label") or job.get("disc_label"))
    job = db.get_job(job["id"])
    job["_device"] = d.get("device")
    job["_plan"] = plan
    job["_year"] = plan.get("series_year")
    return job


# ── stage 1: work out what this disc is ──

def _reading_phase(drive):
    if disc_family(drive or {}) == "cd":
        return "Looking the CD up on MusicBrainz"
    return "Reading the disc \u2014 a few minutes on an encrypted DVD"


def _identify(job, s):
    db.update_job(job["id"], state="identifying",
                  phase=_reading_phase(drive_for(device_of(job))),
                  started_at=job.get("started_at") or int(time.time()))
    db.stage_enter(job["id"], "identify")
    d = drive_for(device_of(job))
    if not d:
        raise RipFailed("The disc was removed before Riparr could read it.")
    job["_device"] = d.get("device")

    if disc_family(d) == "cd":
        return _identify_music(job, s, d)

    # Full-disc backup takes the whole disc, so there is no title to choose and no
    # season to work out -- and no reason to spend minutes scanning for them. All it
    # needs is a name. If the disc cannot be backed up right now (a DVD on a box whose
    # DVD tools have not installed yet), it is ripped as a film instead and the user is
    # told: on an auto-ripping box a refused disc is one somebody has to come back for.
    fallback = None
    if s.get("rip_mode") == BACKUP:
        ok, why = BK.can_backup(disc_family(d))
        if ok:
            return _identify_backup(job, s, d)
        fallback = ("Rips are set to full-disc backup, but %s, so this disc was ripped "
                    "as a film file instead." % why)
        log.warning("Job %d: %s", job["id"], fallback)
        db.update_job(job["id"], warning=fallback, output=MKV)

    # Report the scan as it goes. Nine minutes of "Reading the disc" with a sweeping
    # bar is honest but it is not company: makemkvcon knows how far through it is, and
    # the user should too.
    def identify_progress(frac, msg=None):
        fields = {}
        if frac is not None:
            fields["stage_pct"] = round(frac, 4)
        if msg:
            fields["phase"] = msg
        if fields:
            db.update_job(job["id"], **fields)

    titles = read_titles(d.get("device"), d, on_progress=identify_progress)
    if not titles:
        raise RipFailed("Riparr couldn't read any titles from this disc. "
                        "If it's dirty or scratched, clean it and try again.")

    remembered = db.get_disc(job.get("fingerprint") or "") or {}
    chosen_index = job.get("chosen_title")
    if chosen_index is None:
        chosen_index = remembered.get("title_index")

    # Television is decided before the film path runs, because the two answers are
    # different shapes: a film disc resolves to one title and a season disc resolves to
    # a list of them. Once `_identify_season` has taken the disc, nothing below here
    # applies to it -- `choose_title` in particular would pick the play-all.
    handled, season_job = _identify_season(job, s, d, titles, remembered)
    if handled:
        return season_job

    if chosen_index is not None:
        chosen = next((t for t in titles if t["index"] == int(chosen_index)), None)
    else:
        chosen = choose_title(titles, s["min_title_seconds"], s.get("rip_mode", "main"),
                              prefer_3d=s.get("title_3d") == "3d")
    if not chosen:
        raise RipFailed("Nothing on this disc is longer than %d seconds, so there is "
                        "nothing worth ripping." % s["min_title_seconds"])

    name = job.get("title")
    if not name and remembered.get("title"):
        # The disc remembers the bare title and the year apart; put them back together
        # so _split_year below finds the year again.
        name = remembered["title"]
        if remembered.get("year") and not _split_year(name)[1]:
            name = "%s (%s)" % (name, remembered["year"])
    name = name or pretty_label(d.get("label"))

    # Two separate questions, and they were one setting until a 3D Blu-ray walked into
    # it. "What do I call this" is answered by the volume label; "which title is the
    # film" is answered by the runtimes. A disc can need either, both or neither, and
    # conflating them meant that answering the naming question with "use the label"
    # also silently answered the title question -- with longest-wins, which on a 3D
    # disc is the wrong cut.
    ask_name = not name
    ask_title = (chosen_index is None
                 and looks_obfuscated(titles, s["min_title_seconds"])
                 and s.get("on_ambiguous_title", "auto") == "ask")

    if ask_name:
        behaviour = s.get("on_unknown_disc", "label")
        if behaviour == "skip":
            db.stage_end(job["id"])
            db.update_job(job["id"], state="cancelled", finished_at=int(time.time()),
                          error="Couldn't identify the disc, and the setting is to skip.")
            eject(job)
            return None
        # "label" with no label to use is not an answer, so it falls through and asks.
        if behaviour == "label" and d.get("label"):
            name = pretty_label(d.get("label")) or d.get("label")
            ask_name = False

    # TMDb, when there's a key: the film's real title, year and IDs. A film somebody
    # chose (or chose before, for this disc) is looked up by ID; otherwise by name, and
    # only a confident match is used. When TMDb has candidates but no confident match,
    # `tmdb_unsure` decides between asking and carrying on with the name we had.
    film, candidates, tmdb_question = None, [], None
    chosen_film = job.get("tmdb_id") or remembered.get("tmdb_id")
    if chosen_film:
        film = TM.details(chosen_film)
    elif name and TM.configured():
        found = TM.identify(name)
        film, candidates = found["match"], found["candidates"]
        if not film and candidates and s.get("tmdb_unsure", "label") == "ask":
            ask_name = True
            tmdb_question = ("TMDb isn't sure which film \"%s\" is. Pick it, or type "
                             "the name." % (found["query"] or name))
    if film:
        name = TM.display_name(film)
        ask_name = False

    if ask_name or ask_title:
        question = (tmdb_question if tmdb_question and not ask_title else
                    _identify_question(ask_name, titles, s["min_title_seconds"]))
        db.stage_end(job["id"])
        db.update_job(job["id"], state="needs_input", question=question,
                      phase="Waiting for you",
                      titles=titles, title=name or None,
                      chosen_title=chosen["index"], candidates=candidates,
                      disc_label=d.get("label") or job.get("disc_label"))
        log.info("Job %d needs a human: %s", job["id"], question)
        # TMDb's picks can answer "which film is this?" from the notification. When the
        # question is also which title is the film, that needs the page.
        picks = candidates if tmdb_question and not ask_title else []
        notify.send("needs_you", title=name or d.get("label") or "A disc",
                    body=question, actions=_film_buttons(job["id"], picks))
        return None

    title_name, year = _split_year(name)
    # The UHD hedge is recorded, not acted on: MakeMKV is the only thing that can say
    # for certain whether this drive will decode the disc, and it answers in a minute.
    warning = uhd_warning(d, P.libredrive_status(d, block=True))
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
    warning = " ".join(w for w in (fallback, warning) if w) or None
    db.stage_end(job["id"])
    db.update_job(job["id"], title=title_name, chosen_title=chosen["index"], output=MKV,
                  year=year,
                  tmdb_id=film["id"] if film else None,
                  imdb_id=(film or {}).get("imdb_id") or None,
                  titles=titles, bytes_total=chosen.get("bytes") or 0,
                  warning=warning, disc_family=disc_family(d),
                  # The whole disc, not the title. `bytes_total` is the film; this is
                  # what the drive says is in the tray, and it is half of how the disc
                  # gets recognised next time without a three-minute scan.
                  disc_bytes=int(d.get("size_bytes") or 0),
                  disc_label=d.get("label") or job.get("disc_label"))
    job = db.get_job(job["id"])
    job["_title"] = chosen
    job["_year"] = year
    job["_device"] = d.get("device")
    return job


# ── stage 2: get it off the disc ──

PRGV = re.compile(r"^PRGV:(\d+),(\d+),(\d+)")
PRGC = re.compile(r'^PRGC:\d+,\d+,"(.*)"')
MSG = re.compile(r'^MSG:(\d+),\d+,\d+,"(.*?)"')


def _output_size(out_dir):
    """How big the MKV being written is right now, or 0 before it exists.

    MakeMKV names the file from the title, so this takes whatever .mkv turned up
    rather than assuming a name.
    """
    try:
        return max((os.path.getsize(os.path.join(out_dir, f))
                    for f in os.listdir(out_dir) if f.endswith(".mkv")), default=0)
    except OSError:
        return 0


def _rip(job, s, cancel_ev):
    kind = job.get("kind") or "movie"
    direct = use_direct(s, kind)
    out_dir = _job_dir(job["id"], direct=direct, kind=kind)
    title = job["_title"]
    # Remember the disc now that we know what it is. record_disc used to happen only in
    # _finish(), after verification -- so a disc that ripped, uploaded and landed in the
    # library but failed the read-back left no trace anywhere, and the Discs page stayed
    # empty after a rip the user watched happen. `ripped_at` is still set only by
    # _finish(), so duplicate refusal continues to mean "verified", not "attempted".
    if job.get("fingerprint"):
        film = {}
        if kind == "movie":
            # The year and the TMDb film, so a re-rip is named exactly like the first
            # rip rather than from the bare title alone.
            film = {"year": job.get("year") or job.get("_year") or None}
            if job.get("tmdb_id"):
                film["tmdb_id"] = job["tmdb_id"]
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind=kind,
                       size_bytes=job.get("disc_bytes") or 0,
                       disc_family=job.get("disc_family"),
                       title_index=job.get("chosen_title"), **film)
    db.update_job(job["id"], state="ripping",
                  phase="Reading the disc",
                  local_path=None, bytes_ripped=0, stage_pct=0)
    # Two stages wearing one state. MakeMKV analyses and decrypts for minutes before it
    # opens the output file, and that silent stretch is the one users read as a hang --
    # so it is timed separately, and the split point is the moment a byte lands.
    db.stage_start(job["id"], "decrypt")
    job["_rules"] = _track_rules(job, s, title.get("streams"))

    if P.MOCK:
        path = _mock_rip(job, out_dir, cancel_ev)
        _rip_extras(job, s, out_dir, cancel_ev)
        return path

    total = job.get("bytes_total") or title.get("bytes") or 0

    def progress(done, eta, phase):
        db.update_job(job["id"], bytes_ripped=done, eta_seconds=eta,
                      stage_pct=round((done / total) if total else 0, 4),
                      phase=phase)

    path = _run_makemkv(job, s, title["index"], out_dir, cancel_ev, total,
                        on_progress=progress,
                        on_first_byte=lambda: db.stage_start(job["id"], "save"))
    db.stage_end(job["id"])
    db.update_job(job["id"], local_path=path, bytes_ripped=os.path.getsize(path),
                  bytes_total=os.path.getsize(path), eta_seconds=None)
    _rip_extras(job, s, out_dir, cancel_ev)
    return path


def _job_extras(job):
    """A job's extras as a list, read back from the database when the job in hand
    doesn't carry them (a send resumed after a restart)."""
    extras = job.get("extras")
    if extras is None:
        extras = (db.get_job(job["id"]) or {}).get("extras")
    if isinstance(extras, str):
        try:
            extras = json.loads(extras)
        except ValueError:
            extras = []
    return [e for e in extras or [] if isinstance(e, dict)]


def _job_titles(job):
    """The disc's titles as a list, whether the job came from the database (decoded) or
    was built in memory with the JSON still a string."""
    titles = job.get("titles") or []
    if isinstance(titles, str):
        try:
            titles = json.loads(titles)
        except ValueError:
            titles = []
    return [t for t in titles if isinstance(t, dict)]


def _add_warning(job_id, text):
    """One more sentence on the job's warning, keeping what was already said."""
    row = db.get_job(job_id) or {}
    have = row.get("warning") or ""
    if text and text not in have:
        db.update_job(job_id, warning=(have + " " + text).strip())


# ── which tracks ──

def _track_rules(job, s, streams=None):
    """MakeMKV selection rules for this rip, or None to leave MakeMKV's own choice.

    The film's original language comes from TMDb, so a Japanese film keeps its
    Japanese audio for somebody who listed only English. When none of the disc's audio
    is in a wanted language the rules would leave a silent film, so every track is kept
    instead and the job says why."""
    if not s.get("tracks_filter"):
        return None
    wanted = list(s.get("audio_languages") or [])
    audio = MK.lang_codes(wanted)
    if not audio:
        _add_warning(job["id"], "No audio languages are set in Settings → Ripping, "
                                "so every track was kept.")
        return None
    if s.get("keep_original_audio", True) and job.get("tmdb_id") \
            and (job.get("kind") or "movie") == "movie":
        orig = (TM.details(job["tmdb_id"]) or {}).get("original_language")
        audio |= MK.lang_codes([orig])
    on_disc = [(x.get("lang") or "").lower() for x in streams or []
               if (x.get("type") or "").lower().startswith("audio")]
    if on_disc and not any(not l or l in audio for l in on_disc):
        _add_warning(job["id"], "None of this disc's audio is in your languages (it has "
                                "%s), so every track was kept."
                     % ", ".join(sorted(set(on_disc))))
        return None
    first = sorted(MK.lang_codes(wanted[:1]))
    return MK.selection_string(
        audio, MK.lang_codes(s.get("subtitle_languages")),
        forced=s.get("keep_forced_subtitles", True),
        commentary=s.get("keep_commentary", False),
        keep_3d=s.get("title_3d") == "3d", first=first[0] if first else None)


# ── a film's extras ──
#
# "The film and its extras" rips the other titles on the disc too -- featurettes,
# deleted scenes, trailers -- into a Featurettes folder beside the film, which Plex and
# Jellyfin both show as the film's extras. A disc doesn't say what each title is, so
# they're named by number and length. Extras never fail the film: one that can't be
# read is left out and the job says so.

EXTRAS_FOLDER = "Featurettes"
MAX_EXTRAS = 40


def pick_extras(titles, main, min_seconds):
    """The titles worth keeping as extras: not the film, not another cut or a decoy
    copy of it, not a "play all" of the others, and each only once."""
    if not main or looks_obfuscated(titles, min_seconds):
        return []
    cands = [t for t in tv.comparable_segments(titles)
             if t["index"] != main["index"] and t["seconds"] >= min_seconds
             and t["seconds"] < main["seconds"] * 0.6]

    def segs(t):
        return [x.strip() for x in (t.get("segments") or "").split(",") if x.strip()]
    singles = {x for t in cands if len(segs(t)) == 1 for x in segs(t)}
    cands = [t for t in cands
             if not (len(segs(t)) > 1 and all(x in singles for x in segs(t)))]
    seen, out = set(), []
    for t in sorted(cands, key=lambda t: t["index"]):
        key = (("segments", t["segments"]) if t.get("segments")
               else ("length", t["seconds"], (t.get("bytes") or 0) >> 20))
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out[:MAX_EXTRAS]


def _wants_extras(job, s=None):
    s = s or _settings()
    return (s.get("rip_mode") == "all" and (job.get("kind") or "movie") == "movie"
            and (job.get("output") or MKV) == MKV)


def _extras_bytes(job):
    """What this film's extras will take in staging, so it's planned for with the film."""
    if not _wants_extras(job):
        return 0
    s = _settings()
    titles = _job_titles(job)
    main = job.get("_title") or next(
        (t for t in titles if t["index"] == job.get("chosen_title")), None)
    return sum(int(t.get("bytes") or 0)
               for t in pick_extras(titles, main, s["min_title_seconds"]))


def _extra_name(n, t):
    secs = int(t.get("seconds") or 0)
    length = "%d min" % round(secs / 60.0) if secs >= 90 else "%d s" % secs
    return "Extra %02d (%s).mkv" % (n, length)


def _rip_extras(job, s, out_dir, cancel_ev):
    if not _wants_extras(job, s):
        return
    titles = _job_titles(job)
    picks = pick_extras(titles, job.get("_title"), s["min_title_seconds"])
    if not picks:
        if looks_obfuscated(titles, s["min_title_seconds"]):
            _add_warning(job["id"], "This disc hides its film among look-alike titles, "
                                    "so no extras were ripped from it.")
        return
    extras, failed = [], 0
    # Reading the extras is more saving off the disc, and History's breakdown should
    # say where those minutes went rather than lose them between stages.
    db.stage_start(job["id"], "save")
    for n, t in enumerate(picks, 1):
        if cancel_ev.is_set():
            raise Cancelled()
        d = os.path.join(out_dir, "extras", "%02d" % n)
        os.makedirs(d, exist_ok=True)
        where = "Extra %d of %d" % (n, len(picks))
        db.update_job(job["id"], phase=where, eta_seconds=None)
        try:
            if P.MOCK:
                path = _mock_extra(d, t, cancel_ev)
            else:
                path = _run_makemkv(job, s, t["index"], d, cancel_ev, t.get("bytes") or 0,
                                    on_progress=lambda *_a, _w=where:
                                        db.update_job(job["id"], phase=_w))
        except RipFailed as e:
            log.warning("Job %d: extra %d (title %d) couldn't be read: %s",
                        job["id"], n, t["index"], e)
            failed += 1
            continue
        extras.append({"index": t["index"], "seconds": t["seconds"],
                       "bytes": os.path.getsize(path), "path": path,
                       "state": "ripped", "name": _extra_name(n, t)})
    db.stage_end(job["id"])
    job["extras"] = extras
    db.update_job(job["id"], extras=extras)
    log.info("Job %d: %d extra%s read", job["id"], len(extras), "" if len(extras) == 1 else "s")
    if failed:
        _add_warning(job["id"], "%d extra%s couldn't be read and %s left out."
                     % (failed, "" if failed == 1 else "s",
                        "was" if failed == 1 else "were"))


def _mock_extra(out_dir, t, cancel_ev):
    path = os.path.join(out_dir, "title_t%02d.mkv" % t["index"])
    with open(path, "wb") as f:
        for _ in range(4):
            if cancel_ev.is_set():
                raise Cancelled()
            f.write(b"\0" * (256 * 1024))
            _mock_pause(0.2)
    return path


def _extras_folder(name, folder):
    """Where a film's extras go, beside it -- or None when the film has no folder of its
    own, because Featurettes straight inside Movies/ would belong to every film."""
    film_dir = os.path.dirname(name).strip("/")
    if not film_dir or film_dir == (folder or "").strip("/"):
        return None
    return "%s/%s" % (film_dir, EXTRAS_FOLDER)


def _send_extras(job, transport, name, cancel_ev=None, direct_root=None):
    """File the extras next to the film: a rename in direct mode, an upload otherwise.
    Each is size-checked; one that doesn't arrive is reported, not fatal."""
    extras = _job_extras(job)
    if not extras:
        return
    _share, folder = db.destination(job.get("kind") or "movie")
    dest = _extras_folder(name, folder)
    if not dest:
        _add_warning(job["id"], "Extras need the film in a folder of its own, and your "
                                "naming template puts films straight into %s, so they "
                                "weren't kept." % (folder or "the library"))
        return
    todo = [e for e in extras if e.get("state") != "done"]
    failed = 0
    for n, e in enumerate(todo, 1):
        if cancel_ev is not None and cancel_ev.is_set():
            raise Cancelled()
        remote = "%s/%s" % (dest, e["name"])
        db.update_job(job["id"], phase="Filing the extras (%d of %d)" % (n, len(todo)))
        ok = False
        if e.get("path") and os.path.exists(e["path"]):
            if direct_root:
                target = os.path.join(direct_root, remote)
                try:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    shutil.move(e["path"], target)
                    ok = os.path.getsize(target) == e["bytes"]
                except OSError as err:
                    log.warning("Job %d: couldn't file %s: %s", job["id"], remote, err)
            else:
                r = transport.put(e["path"], remote, cancel=cancel_ev)
                if cancel_ev is not None and cancel_ev.is_set():
                    raise Cancelled()
                try:
                    ok = bool(r.get("ok")) and transport.size(remote) == e["bytes"]
                except Exception:
                    ok = False
        e["state"] = "done" if ok else "failed"
        e["remote"] = remote
        failed += not ok
    db.update_job(job["id"], extras=extras)
    log.info("Job %d: %d extra%s filed in %s", job["id"], len(todo) - failed,
             "" if len(todo) - failed == 1 else "s", transport.describe(dest))
    if failed:
        _add_warning(job["id"], "%d extra%s didn't arrive in %s." % (
            failed, "" if failed == 1 else "s", transport.describe(dest)))


def _run_makemkv(job, s, title_index, out_dir, cancel_ev, total_bytes,
                 on_progress=None, on_first_byte=None):
    """One `makemkvcon` run for one title. Returns the .mkv it wrote.

    Extracted from `_rip` when television arrived and one job started producing more
    than one file. Everything about driving the process is identical for a film and for
    an episode -- what differs is only how the numbers are reported, which is why the
    two progress callbacks are the whole of the interface.
    """
    binary = shutil.which("makemkvcon") or "/usr/local/bin/makemkvcon"
    note = MK.ensure_drive_ready(_disc_arg(job.get("_device")))
    if note:
        _mk_note(note, job.get("_device"))
    cmd = [binary, "-r", "--progress=-same",
           "--minlength=%d" % s["min_title_seconds"],
           "mkv", _disc_arg(job.get("_device")), str(title_index), out_dir]
    log.info("Job %d: %s", job["id"], " ".join(cmd))
    rules = job.get("_rules")
    if rules:
        log.info("Job %d: keeping tracks by %s", job["id"], rules)

    # The track rules live in MakeMKV's settings.conf, which every makemkvcon reads as
    # it starts. Held until this one has read it, so a second drive starting a film in
    # another language can't swap the rules underneath it.
    with MK.SELECTION_LOCK:
        MK.apply_selection(rules)
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        time.sleep(2)
    last_msg = ""
    first_byte_at = None
    try:
        for line in proc.stdout:
            if cancel_ev.is_set():
                proc.terminate()
                raise Cancelled()
            line = line.strip()
            m = PRGV.match(line)
            if m:
                # Progress comes from the file that is actually growing, not from
                # MakeMKV's operation counter. Neither PRGV field can drive one
                # continuous bar: field 1 restarts on every sub-operation (title sets,
                # contents, decrypt, save) and field 2 restarts once, when the save
                # begins. Both read past 90% while the process had written literally
                # zero bytes and staging was empty -- a bar that is smooth and wrong.
                #
                # The output file's size against the title's expected size is what a
                # person means by "how far along is it". PRGV still drives this branch
                # because it is MakeMKV's heartbeat; it just no longer supplies the
                # number. Before the file exists this reports 0, which the interface
                # already renders as an indeterminate sweep.
                done = _output_size(out_dir)
                if done and not first_byte_at:
                    first_byte_at = time.time()
                    if on_first_byte:
                        on_first_byte()
                # `total_bytes` is MakeMKV's estimate, so the finished file can
                # overshoot it. Hold just short of full until the process has actually
                # exited: a bar that sits at 100% while work continues is the same lie
                # as one that sits at zero while work happens.
                if total_bytes and done > total_bytes:
                    done = int(total_bytes * 0.99)
                # Rate is measured from the first byte on disk, so the minutes of
                # decryption before the save do not drag the estimate down.
                eta = None
                frac = (done / total_bytes) if total_bytes else 0
                if first_byte_at and frac > 0.01:
                    writing = time.time() - first_byte_at
                    if writing > 5:
                        eta = int(writing / frac - writing)
                if on_progress:
                    on_progress(done, eta, last_msg or "Reading the disc")
                continue
            m = PRGC.match(line)
            if m:
                if m.group(1) != last_msg:
                    _mk_note(m.group(1), job.get("_device"))
                last_msg = m.group(1)
                continue
            # MSG lines are MakeMKV's running commentary -- "Automatic SDF downloading
            # is disabled or failed", "Title #22 has length of 33 seconds which is less
            # than minimum". Accurate, addressed to somebody debugging MakeMKV, and
            # alarming on an appliance: the word "failed" during a healthy rip is how
            # you get someone pulling the cable. PRGC (the operation name) is what the
            # phase line shows; MSG stays in the log where it is useful.
            m = MSG.match(line)
            if m:
                log.info("Job %d: %s", job["id"], m.group(2))
                _mk_note(m.group(2), job.get("_device"))
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
    rc = proc.wait()

    produced = sorted(f for f in os.listdir(out_dir) if f.lower().endswith(".mkv"))
    if rc != 0 or not produced:
        raise RipFailed(last_msg or "MakeMKV couldn't read this disc. If it's dirty "
                                    "or scratched, clean it and try again.")
    return os.path.join(out_dir, produced[0])


def episode_label(row):
    """`S01E03`, or `S01E03-E04` for a two-episode file. For progress lines and logs."""
    season = row.get("season")
    head = "S%02dE%02d" % (int(season), int(row["episode"])) if season is not None \
        else "E%02d" % int(row["episode"])
    if row.get("episode_last") and int(row["episode_last"]) > int(row["episode"]):
        head += "-E%02d" % int(row["episode_last"])
    return head


def _rip_season(job, s, cancel_ev):
    """Read every ticked episode off the disc, one `makemkvcon` run each.

    One run per episode rather than one run for the whole disc, which MakeMKV would
    also do. The disc is re-opened each time and that costs a few seconds per episode,
    and it buys three things worth more than the seconds: a cancel that takes effect
    within one episode instead of at the end of the disc, a progress bar that can say
    which episode it is on, and -- the one that matters -- a failure that loses one
    episode instead of the whole season. A scratch that kills episode four still leaves
    one, two, three, five and six in the library.

    Each episode writes into its own directory so `_output_size` has exactly one file to
    look at, and so a retry can tell what is already done from what is not.
    """
    plan = job["_plan"]
    rows = [e for e in plan["episodes"] if e.get("include", True)]
    kind = "tv"
    direct = use_direct(s, kind)
    base = _job_dir(job["id"], direct=direct, kind=kind)

    if job.get("fingerprint"):
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind="tv",
                       size_bytes=job.get("disc_bytes") or 0,
                       disc_family=job.get("disc_family"),
                       series_id=plan.get("series_id"), season=plan.get("season"),
                       series_name=plan.get("series"),
                       first_episode=rows[0]["episode"] if rows else None)

    db.update_job(job["id"], state="ripping", phase="Reading the disc",
                  local_path=base, bytes_ripped=0, stage_pct=0)
    db.stage_start(job["id"], "decrypt")
    by_index = {t["index"]: t for t in _job_titles(job)}
    job["_rules"] = _track_rules(
        job, s, (by_index.get(rows[0]["title_index"]) or {}).get("streams") if rows else None)

    total = sum(e.get("bytes") or 0 for e in rows) or 1
    done_before = [0]
    saved = [False]

    for n, row in enumerate(rows, 1):
        if cancel_ev.is_set():
            raise Cancelled()
        if row.get("state") == "done":
            done_before[0] += row.get("bytes") or 0
            continue
        out_dir = os.path.join(base, "ep-%02d" % int(row["episode"]))
        os.makedirs(out_dir, exist_ok=True)
        where = "Episode %d of %d — %s" % (n, len(rows), episode_label(row))

        def progress(done, eta, phase, _where=where):
            overall = done_before[0] + done
            db.update_job(job["id"], bytes_ripped=overall, eta_seconds=eta,
                          stage_pct=round(overall / float(total), 4), phase=_where)

        def first_byte():
            if not saved[0]:
                saved[0] = True
                db.stage_start(job["id"], "save")

        db.update_job(job["id"], phase=where)
        if P.MOCK:
            path = _mock_rip_episode(job, out_dir, cancel_ev, row, progress, first_byte)
        else:
            path = _run_makemkv(job, s, row["title_index"], out_dir, cancel_ev,
                                row.get("bytes") or 0, on_progress=progress,
                                on_first_byte=first_byte)
        row["state"] = "ripped"
        row["path"] = path
        row["bytes"] = os.path.getsize(path)
        done_before[0] += row["bytes"]
        db.update_job(job["id"], episode_plan=plan, bytes_ripped=done_before[0])
        log.info("Job %d: %s read (%s)", job["id"], episode_label(row), path)

    db.stage_end(job["id"])
    db.update_job(job["id"], episode_plan=plan, eta_seconds=None,
                  bytes_ripped=done_before[0],
                  bytes_total=sum(e.get("bytes") or 0 for e in rows))
    return base


def _mock_rip(job, out_dir, cancel_ev):
    """A rip that takes a believable amount of time and produces a real file.

    Small (32 MiB) but genuinely written, hashed and transferred, so every stage
    downstream of here is exercised for real off-hardware rather than stubbed.
    """
    # Simulated commentary, so "What MakeMKV is doing" has something to show off-hardware.
    for line in ("Using direct disc access mode",
                 "Title #1 was added (28 cell(s), 2:11:14)",
                 "Title #2 has length of 33 seconds which is less than minimum title length of 120 seconds and was therefore skipped",
                 "Saving 1 titles into directory file://%s" % out_dir):
        _mk_note(line, device_of(job))
    path = os.path.join(out_dir, "title_t00.mkv")
    # `_rip` already opened "decrypt". Stand in for MakeMKV's silent analysis pass so
    # the stage breakdown off-hardware has the same shape it has on the box.
    _mock_pause(1.5)
    db.stage_start(job["id"], "save")
    total = 32 * 2 ** 20
    chunk = total // 40
    written = 0
    started = time.time()
    with open(path, "wb") as f:
        while written < total:
            if cancel_ev.is_set():
                raise Cancelled()
            n = min(chunk, total - written)
            f.write(b"\0" * n)
            f.flush()
            written += n
            elapsed = time.time() - started
            frac = written / total
            db.update_job(job["id"], bytes_ripped=written, bytes_total=total,
                          stage_pct=round(frac, 4),
                          phase="Saving the film",
                          eta_seconds=int(elapsed / frac - elapsed) if frac > 0.05 else None)
            _mock_pause(0.25)
    db.stage_end(job["id"])
    db.update_job(job["id"], local_path=path, bytes_ripped=total, bytes_total=total,
                  eta_seconds=None)
    return path


# The mock rips sleep so that the interface can be watched behaving like a real rip --
# progress that climbs, an ETA that settles. A test does not want that: the pipeline
# suite rips seven seasons and the pacing was most of two minutes of it.
MOCK_FAST = bool(os.environ.get("RIPARR_MOCK_FAST"))


def _mock_pause(seconds):
    if not MOCK_FAST:
        time.sleep(seconds)


def _mock_rip_episode(job, out_dir, cancel_ev, row, progress, first_byte):
    """One mock episode. Smaller and quicker than the film mock -- there are six."""
    path = os.path.join(out_dir, "title_t%02d.mkv" % int(row["title_index"]))
    _mock_pause(0.4)
    first_byte()
    total = 8 * 2 ** 20
    chunk = total // 12
    written = 0
    started = time.time()
    with open(path, "wb") as f:
        while written < total:
            if cancel_ev.is_set():
                raise Cancelled()
            n = min(chunk, total - written)
            f.write(b"\0" * n)
            f.flush()
            written += n
            elapsed = time.time() - started
            frac = written / total
            progress(written, int(elapsed / frac - elapsed) if frac > 0.1 else None,
                     "Reading %s" % episode_label(row))
            _mock_pause(0.12)
    return path


# ── stage 3: get it onto the share ──

# Which template and which default folder each kind uses. The share and the folder
# come from db.destination(); this is only the naming half.
_TEMPLATES = {
    "movie": ("movie_template", "{Title} ({Year})/{Title} ({Year}).mkv"),
    "tv":    ("tv_template",
              "{Title} ({Year})/Season {Season:00}/"
              "{Title} - S{Season:00}E{Episode:00} - {EpisodeTitle}.mkv"),
}


def disc_details(device=None):
    """What MakeMKV reported about the disc in `device`, for the details panel.

    From the job working on it when there is one -- that's the title list the rip
    actually used -- otherwise from the last scan of the disc that's in the tray now.
    Each title carries its streams and what Riparr made of them for naming. Without a
    device, the first drive with a disc in it.
    """
    drive = drive_for(device) if device else drive_for()
    dev = device or (drive and drive.get("device"))
    job = db.drive_busy(dev) if dev else db.active_job()
    titles, chosen, family, source = None, None, None, None
    if job and job.get("titles"):
        try:
            titles = json.loads(job["titles"]) if isinstance(job["titles"], str) else job["titles"]
        except ValueError:
            titles = None
        chosen, family, source = job.get("chosen_title"), job.get("disc_family"), "job"
    if not titles and drive and disc_family(drive) == "cd":
        # A CD's tracks are in its table of contents: nothing to scan.
        sess = OPT.audio_session(drive.get("toc"))
        if sess:
            first, _last, leadout, starts = sess
            ends = starts[1:] + [leadout]
            titles = [{"index": first + i, "seconds": sec, "chapters": 0,
                       "bytes": (ends[i] - starts[i]) * MU.SECTOR, "name": ""}
                      for i, sec in enumerate(MB.track_seconds(leadout, starts))]
            family, source = "cd", "toc"
    if not titles and drive:
        key = _titles_key(drive)
        hit = _titles_cache.get(key) or {}
        if P.MOCK:
            titles = _mock_titles()
        elif hit.get("titles"):
            titles = hit["titles"]
        family, source = disc_family(drive), "scan" if titles else None
    out = []
    for t in titles or []:
        out.append(dict(t, media=naming.media_info(t, family),
                        chosen=chosen is not None and t.get("index") == int(chosen)))
    last = _last_scan.get(dev or "") or {}
    raw_ok = bool(last.get("raw")) and (source == "job" or (
        drive and last.get("key") == _titles_key(drive)))
    st = _scan_state(dev)
    return {"drive": drive and {k: drive.get(k) for k in
                                ("device", "vendor", "model", "label", "media")},
            "device": dev,
            "family": family, "source": source, "titles": out,
            "scanning": st["running"], "scan_error": st["error"],
            "scan_progress": st["progress"],
            "scan_seconds": (int(time.time() - st["started"])
                             if st["running"] and st["started"] else None),
            "raw": raw_ok, "job_id": job and job.get("id")}


def scan_disc(device=None):
    """Read the disc in `device`'s tray in the background, for the details panel.

    Refused while a rip needs that drive: a second makemkvcon fighting the first for the
    disc is how a rip that was fine becomes one that fails."""
    drive = drive_for(device) if device else drive_for()
    if not drive:
        return False, "There's no disc in the tray."
    dev = drive.get("device")
    if disc_family(drive) == "cd":
        return True, "A CD's tracks are listed already; there's nothing more to read."
    st = _scan_state(dev)
    if st["running"]:
        return True, "Already reading the disc."
    if db.drive_busy(dev):
        return False, "A rip is using the drive. Its details are shown already."

    def progress(_frac, msg=None):
        if msg:
            st["progress"] = msg

    def go():
        st.update(running=True, error=None, progress=None, started=time.time())
        try:
            read_titles(dev, drive, on_progress=progress)
        except Exception as e:
            st["error"] = str(e)
        finally:
            st["running"] = False
    threading.Thread(target=go, name="riparr-disc-scan", daemon=True).start()
    return True, "Reading the disc. A few minutes on a real drive."


def last_scan_raw(device=None):
    if device:
        return (_last_scan.get(device) or {}).get("raw") or ""
    newest = max(_last_scan.values(), key=lambda x: x["at"], default=None)
    return (newest or {}).get("raw") or ""


def planned_destination(job, s=None):
    """Where this job's rip will be written, for the queue to show before it happens.

    {"path": "//host/share/Movies/Film (2021)/Film (2021) [...].mkv", "count": 1}, or
    None until there's a name and a share. Built by the same functions the transfer
    uses, so it can't disagree with them -- except that a name already taken on the
    share gets a suffix at transfer time, which this can't know without asking it.
    """
    s = s or _settings()
    kind = job.get("kind") or "movie"
    share, _folder = db.destination(kind)
    title = job.get("title") or job.get("disc_label")
    if not share or not title:
        return None
    if job.get("_year") is None and job.get("year"):
        job = dict(job, _year=job["year"])
    transport = SH.Transport(share)
    try:
        if kind == "tv":
            plan = db.episode_plan(job)
            rows = [e for e in plan.get("episodes") or [] if e.get("include", True)]
            if not rows:
                return None
            return {"path": transport.describe(_episode_name(job, s, plan, rows[0])),
                    "count": len(rows), "kind": "tv"}
        if job.get("output") == MUSIC:
            plan = db.music_plan(job)
            return {"path": transport.describe(_music_name(job)) + "/",
                    "count": len(plan.get("tracks") or []), "kind": "music"}
        if job.get("output") == BACKUP:
            return {"path": transport.describe(_backup_name(job, s)) + "/",
                    "count": 1, "kind": "backup"}
        key, fallback = _TEMPLATES["movie"]
        rel = _render_template(s.get(key) or fallback, title, job.get("_year"),
                               source=job.get("disc_family"),
                               media=_media_for(job, job.get("chosen_title")))
        name = "%s/%s" % (_folder, rel) if _folder else rel
        return {"path": transport.describe(name), "count": 1, "kind": "movie"}
    except Exception:
        return None


def _transfer(job, s, local_path, cancel_ev):
    kind = job.get("kind") or "movie"
    share, folder = db.destination(kind)
    if not share:
        raise RipFailed("There's no library share configured, so the rip has nowhere "
                        "to go. It's still in staging.")

    title = job.get("title") or job.get("disc_label") or "Unknown"
    year = job.get("_year")
    key, fallback = _TEMPLATES.get(kind) or _TEMPLATES["movie"]
    rel = _render_template(s.get(key) or fallback,
                           title, year, source=job.get("disc_family"),
                           media=_media_for(job, job.get("chosen_title")))
    name = "%s/%s" % (folder, rel) if folder else rel

    transport = SH.Transport(share)

    # Direct mode: the film is already on the share -- MakeMKV wrote it there. What is
    # left is a rename inside one filesystem, which is instant, instead of pushing 22
    # gigabytes back over a network they are already on. `_library_root(kind)` has to
    # be the same root `_job_dir` wrote into, or this silently falls through to a full
    # re-upload of a file that is already where it needs to be.
    if use_direct(s, kind) and local_path.startswith(_library_root(kind)):
        return _place_directly(job, s, local_path, name, transport, kind)


    name, warning = _avoid_clobbering(transport, name, job, s)
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
        _add_warning(job["id"], warning)

    total = os.path.getsize(local_path)
    db.stage_start(job["id"], "upload")
    db.update_job(job["id"], state="transferring", phase="Sending to your library",
                  dest_path=transport.describe(name), remote_name=name,
                  bytes_sent=0, bytes_total=total)

    started = time.time()

    def progress(sent, of):
        elapsed = time.time() - started
        frac = (sent / of) if of else 0
        # Put the phase back. A share that went away sets "Waiting for your library to
        # come back", and nothing cleared it once bytes started moving again -- so the
        # box sat there claiming to be waiting while the bar climbed past 10%.
        db.update_job(job["id"], bytes_sent=sent, phase="Sending to your library",
                      stage_pct=round(frac, 4),
                      eta_seconds=int(elapsed / frac - elapsed) if frac > 0.02 else None)

    # D11's backpressure, in the form this build can honour: the rip is already safe on
    # the card, so a sleeping NAS is a wait, never a failure. The disc is not held --
    # it has already been read -- so the user can carry on feeding the machine.
    waited = 0
    while not transport.reachable():
        if cancel_ev.is_set():
            raise Cancelled()
        if waited == 0:
            log.info("Job %d: the share is unreachable; waiting.", job["id"])
            notify.send("share_lost", title=title,
                        body="Your library share isn't answering. The rip is safe in "
                             "staging and will finish on its own when the share is back.")
            db.update_job(job["id"], phase="Waiting for your library to come back")
        if waited > 6 * 3600:
            raise RipFailed("Your library share hasn't answered in six hours. The rip "
                            "is safe in staging — fix the share and retry this job.")
        time.sleep(min(60, 5 + waited // 10))
        waited += 30

    r = transport.put(local_path, name, progress=progress, cancel=cancel_ev)
    if cancel_ev.is_set():
        raise Cancelled()
    if not r.get("ok"):
        raise RipFailed("Couldn't write to your library: %s" % r.get("error"))
    _send_extras(job, transport, name, cancel_ev)
    db.stage_end(job["id"])
    db.update_job(job["id"], bytes_sent=total, eta_seconds=None)
    # The third value is where the file is *now*. In direct mode the transfer moves it,
    # and everything downstream -- verification especially -- was still being handed
    # the path it used to be at. That is how a finished 23 GiB rip failed with
    # "No such file or directory" pointing at its own staging directory.
    return transport, name, local_path


def _avoid_clobbering(transport, name, job, s):
    """Never overwrite somebody else's copy of the film. Returns (name, warning).

    The destination is built from the *title*, so the DVD and the Blu-ray of the same
    film render to exactly the same path -- and an SMB write to an existing path simply
    replaces it. Ripping one after the other silently destroyed the first, with nothing
    anywhere saying so. That is the worst class of bug this project can have: it looks
    like success.

    Overwriting is right in one case and one only: the same disc, ripped again, which
    is what Re-rip is for. Anything else gets a source tag on the end -- Plex and
    Jellyfin both read several files in one movie folder as versions of the same film,
    so the two copies sit side by side and the user picks.
    """
    try:
        if transport.size(name) is None:
            return name, None                      # nothing there; nothing to protect
    except Exception:
        return name, None                          # cannot ask: proceed as before

    prior = db.job_for_remote_name(name)
    mine = job.get("fingerprint") or ""
    if prior and (prior.get("fingerprint") or "") == mine and mine:
        return name, None                          # the same disc, ripped again

    tag = SOURCE_TAG.get(job.get("disc_family") or "")
    if not tag:
        # An unknown family cannot be tagged usefully, and a numbered suffix is a
        # filename nobody can read. Say what is happening and let it replace: the user
        # started this rip deliberately, and the alternative is a file called "(2)".
        return name, ("There was already a file at %s. It has been replaced."
                      % transport.describe(name))

    stem, dot, ext = name.rpartition(".")
    tagged = "%s - %s%s%s" % (stem, tag, dot, ext) if dot else "%s - %s" % (name, tag)
    if tagged == name:
        return name, None
    prior_what = (prior.get("title") if prior else None) or "another copy"
    return tagged, ("Your library already has %s at this name, from a different disc. "
                    "This one has been saved as \u201c%s\u201d instead, so both are kept."
                    % (prior_what, os.path.basename(tagged)))


def _place_directly(job, s, local_path, name, transport, kind="movie"):
    """Move a rip that is already on the share into its final folder.

    The whole transfer stage collapses to a rename, so this reports the truth about
    that -- an upload that takes no time is not a bug and the interface should not
    claim six minutes of work that did not happen.
    """
    total = os.path.getsize(local_path)
    db.stage_start(job["id"], "upload")
    db.update_job(job["id"], state="transferring",
                  phase="Filing it in your library", bytes_sent=0, bytes_total=total)

    name, warning = _avoid_clobbering(transport, name, job, s)
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
        _add_warning(job["id"], warning)

    # `name` is relative to the *configured library path*, which is
    # "SHARE/subdirectory" -- and the mount is only the share. Joining it to the mount
    # root drops the subdirectory and files the film one level too high: a 23 GiB
    # Blu-ray landed in //host/OTHER/Movies instead of //host/OTHER/RiparrDumps/Movies,
    # next to the user's own folders. `_library_root()` is the same path `_job_dir`
    # writes into, which is why the two must agree.
    dest = os.path.join(_library_root(kind), name)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        os.replace(local_path, dest)
    except OSError as e:
        # Different filesystems, or a share that went away mid-rename. Copying is the
        # honest fallback and is still cheaper than a re-rip.
        log.warning("Job %d: could not rename into place (%s); copying instead.",
                    job["id"], e)
        try:
            shutil.move(local_path, dest)
        except OSError as e2:
            raise RipFailed("The rip finished but couldn't be filed in your library: %s"
                            % e2)

    _send_extras(job, transport, name, direct_root=_library_root(kind))
    db.stage_end(job["id"])
    db.update_job(job["id"], bytes_sent=total, eta_seconds=None,
                  local_path=dest, remote_name=name,
                  dest_path=transport.describe(name))
    _cleanup_staging(job)               # the empty .riparr-incoming/job-N
    log.info("Job %d written straight to the library: %s", job["id"], dest)
    return transport, name, dest


def _episode_name(job, s, plan, row):
    """The share-relative path one episode lands at."""
    _share, folder = db.destination("tv")
    title = plan.get("series") or job.get("title") or job.get("disc_label") or "Unknown"
    rel = _render_template(
        s.get("tv_template") or _TEMPLATES["tv"][1], title,
        plan.get("series_year"), source=job.get("disc_family"),
        season=row.get("season"), episode=row.get("episode"),
        episode_last=row.get("episode_last"), episode_title=row.get("episode_title"),
        media=dict(_media_for(job, row.get("title_index")),
                   **{k: str(v) for k, v in (plan.get("ids") or {}).items() if v}))
    # Season zero is where both Plex and Jellyfin file a special, but the folder they
    # show it under is a matter of taste and Jellyfin's own documentation uses
    # "Specials". The template has already rendered "Season 00"; swap that one segment
    # rather than making the user maintain a second template for the case.
    want = (s.get("tv_specials_folder") or "Season 00").strip()
    if row.get("season") == 0 and want and want != "Season 00":
        rel = rel.replace("/Season 00/", "/%s/" % sanitise(want))
    return "%s/%s" % (folder, rel) if folder else rel


def _transfer_season(job, s, base, cancel_ev):
    """Put every ripped episode into the library, one at a time.

    Each episode is transferred and verified on its own and its row is marked done
    before the next one starts. That is what makes a season resumable: a share that
    disappears after episode three leaves three episodes in the library, three files on
    the card, and a plan that says exactly which is which -- so a retry sends the
    remaining three and does not re-send the ones already there.
    """
    plan = job["_plan"]
    rows = [e for e in plan["episodes"] if e.get("include", True)]
    share, _folder = db.destination("tv")
    if not share:
        raise RipFailed("There's no library share configured, so the rip has nowhere "
                        "to go. It's still in staging.")
    transport = SH.Transport(share)
    direct = use_direct(s, "tv")
    root = _library_root("tv")

    pending = [r for r in rows if r.get("state") != "done"]
    for n, row in enumerate(pending, 1):
        if cancel_ev.is_set():
            raise Cancelled()
        local = row.get("path")
        if not local or not os.path.exists(local):
            raise RipFailed("%s went missing from staging before it could be sent."
                            % episode_label(row))
        name = _episode_name(job, s, plan, row)
        where = "Sending %s — %d of %d" % (episode_label(row), n, len(pending))

        db.stage_start(job["id"], "upload")
        db.update_job(job["id"], state="transferring", phase=where,
                      bytes_sent=0, bytes_total=os.path.getsize(local),
                      dest_path=transport.describe(name), remote_name=name)

        if direct and local.startswith(root):
            # Already on the share -- MakeMKV wrote it there. A rename inside one
            # filesystem, not a re-upload. `_place_directly` is not reused here because
            # it tidies the whole job directory afterwards, which on a season disc
            # would delete the episodes still waiting to be sent.
            dest = os.path.join(root, name)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            try:
                os.replace(local, dest)
            except OSError:
                shutil.move(local, dest)
            row["path"] = dest
            local = dest
            log.info("Job %d: %s filed directly (%s)", job["id"],
                     episode_label(row), dest)
        else:
            name, warning = _avoid_clobbering(transport, name, job, s)
            if warning:
                log.warning("Job %d: %s", job["id"], warning)
            total = os.path.getsize(local)
            started = time.time()

            def progress(sent, of, _where=where, _started=started):
                frac = (sent / of) if of else 0
                db.update_job(job["id"], bytes_sent=sent, phase=_where,
                              stage_pct=round(frac, 4),
                              eta_seconds=int((time.time() - _started) / frac
                                              - (time.time() - _started))
                              if frac > 0.02 else None)

            waited = 0
            while not transport.reachable():
                if cancel_ev.is_set():
                    raise Cancelled()
                if waited == 0:
                    log.info("Job %d: the share is unreachable; waiting.", job["id"])
                    db.update_job(job["id"],
                                  phase="Waiting for your library to come back")
                if waited > 6 * 3600:
                    raise RipFailed("Your library share hasn't answered in six hours. "
                                    "The episodes are safe in staging — fix the share "
                                    "and retry this job.")
                time.sleep(min(60, 5 + waited // 10))
                waited += 30

            r = transport.put(local, name, progress=progress, cancel=cancel_ev)
            if cancel_ev.is_set():
                raise Cancelled()
            if not r.get("ok"):
                raise RipFailed("Couldn't write %s to your library: %s"
                                % (episode_label(row), r.get("error")))
            db.update_job(job["id"], bytes_sent=total)
        db.stage_end(job["id"])

        _verify(job, s, transport, name, local)

        row["state"] = "done"
        row["remote_name"] = name
        row["dest"] = transport.describe(name)
        db.update_job(job["id"], episode_plan=plan)
        log.info("Job %d: %s is in the library (%s)", job["id"],
                 episode_label(row), name)

    return transport, _season_folder(job, s, plan, rows), base


def _season_folder(job, s, plan, rows):
    """The folder the season landed in, for History and the finished notification.

    A season job has no single destination file, and reporting the last episode's path
    as though it were the job's answer reads as though only one thing was written.
    """
    if not rows:
        return ""
    name = rows[0].get("remote_name") or _episode_name(job, s, plan, rows[0])
    return os.path.dirname(name) or name


# ── stage 4: prove it arrived ──

def _verify(job, s, transport, name, local_path):
    # Old boolean setting, honoured so an upgrade does not silently change behaviour.
    mode = s.get("verify_mode") or ("deep" if s.get("verify_after_transfer", True)
                                    else "off")
    if mode == "off":
        db.update_job(job["id"], verified_mode="off")
        return

    # Direct mode has only one copy of the film, so "read it back and compare" has
    # nothing to compare against -- deep verification would hash the file against
    # itself and report a triumphant success it did not earn. The size check still
    # means something, because smbclient asks the server independently of the mount
    # the file was written through, so a truncated write shows up. Say which one
    # actually ran rather than quietly doing less than was asked.
    if local_path.startswith(P.LIBRARY_MOUNT) and mode == "deep":
        log.info("Job %d: deep verification is not possible on a direct rip; "
                 "checking the size instead.", job["id"])
        _add_warning(job["id"], "Written straight to your library, so there "
                                         "is no second copy to hash. Riparr checked "
                                         "the size instead.")
        mode = "quick"

    db.stage_start(job["id"], "verify")
    db.update_job(job["id"], state="verifying", bytes_verified=0,
                  phase=("Checking the size on your library" if mode == "quick"
                         else "Reading it back to check every byte"))

    def progress(done, total):
        db.update_job(job["id"], bytes_verified=done,
                      stage_pct=round(done / total, 4) if total else None)

    r = SH.verify_remote(transport, name, local_path, progress=progress, mode=mode)
    db.stage_end(job["id"])
    if not r.get("ok"):
        raise RipFailed("The file reached your library but didn't verify: %s"
                        % r.get("error"))
    db.update_job(job["id"], verified_mode=r.get("mode") or mode,
                  **({"sha256": r["sha256"]} if r.get("sha256") else {}))


# ── stage 5: tidy up ──

def _finish(job, s, transport, name, local_path, sent_from_card=False):
    now = int(time.time())
    db.stage_end(job["id"], at=now)
    if job.get("fingerprint"):
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind=job.get("kind") or "movie",
                       ripped_at=now, size_bytes=job.get("disc_bytes") or 0,
                       disc_family=job.get("disc_family"), year=job.get("year"),
                       title_index=job.get("chosen_title"), job_id=job["id"],
                       release_id=job.get("release_id"))

    # Verified and in the library, so the staged copy goes now. What it was -- size,
    # checksum, where it went -- stays on the job for History. Keeping the copy until
    # the room is needed is a setting (keep_local_copy), off by default.
    if not s.get("keep_local_copy", False):
        _cleanup_staging(job)
        db.update_job(job["id"], local_path=None)

    db.update_job(job["id"], state="done", phase=None, finished_at=now,
                  eta_seconds=None, error=None,
                  dest_path=transport.describe(name))
    # In cache mode the tray was opened the moment the disc was read, and the disc is
    # very likely already back on a shelf -- or replaced by the next one, which would
    # be spat out by an eject that thinks it is being helpful.
    if not sent_from_card:
        eject(job)
    log.info("Job %d finished: %s", job["id"], transport.describe(name))
    # A film's name is its file; an album or a backup is already a folder.
    MS.after_rip(job.get("kind") or "movie",
                 os.path.dirname(name) if name.lower().endswith(".mkv") else name)
    what = ("Backed up, menus and all, and verified" if job.get("output") == BACKUP
            else "Every track ripped and verified" if job.get("output") == MUSIC
            else "Ripped and verified")
    notify.send("done", title=job.get("title") or job.get("disc_label") or "A disc",
                body="%s. It's in your library at %s." % (what, transport.describe(name)))


def _finish_season(job, s, transport, folder, base, sent_from_card=False):
    now = int(time.time())
    plan = job["_plan"]
    rows = [e for e in plan["episodes"] if e.get("include", True)]
    db.stage_end(job["id"], at=now)
    if job.get("fingerprint"):
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind="tv", ripped_at=now,
                       size_bytes=job.get("disc_bytes") or 0,
                       disc_family=job.get("disc_family"),
                       series_id=plan.get("series_id"), season=plan.get("season"),
                       series_name=plan.get("series"),
                       first_episode=rows[0]["episode"] if rows else None,
                       job_id=job["id"])
    if not s.get("keep_local_copy", False):
        _cleanup_staging(job)
        db.update_job(job["id"], local_path=None)

    db.update_job(job["id"], state="done", phase=None, finished_at=now,
                  eta_seconds=None, error=None, episode_plan=plan,
                  dest_path=transport.describe(folder))
    # A resumed season was sent from the card long after the disc came out, and very
    # likely with the next disc of the box set already loaded -- which an eject that
    # thinks it is being helpful would spit onto the tray mid-rip.
    if not sent_from_card:
        eject(job)
    span = ""
    if rows:
        first, last = rows[0], rows[-1]
        span = (" (%s)" % episode_label(first) if len(rows) == 1
                else " (%s to %s)" % (episode_label(first), episode_label(last)))
    log.info("Job %d finished: %d episodes into %s", job["id"], len(rows), folder)
    MS.after_rip("tv", folder)
    notify.send("done", title=plan.get("series") or job.get("title") or "A disc",
                body="%d episode%s ripped and verified%s. They're in your library at %s."
                     % (len(rows), "" if len(rows) == 1 else "s", span,
                        transport.describe(folder)))


# ─────────────────────────── full-disc backup ───────────────────────────
#
# The disc's own folder -- VIDEO_TS or BDMV, menus and all -- instead of one MKV. The
# tools are driven by backup.py; what lives here is the same five stages a film goes
# through, reshaped for a job whose output is a folder of a few hundred files rather
# than one. The rules do not change shape: nothing half-written appears in a library,
# nothing belonging to another disc is overwritten, and "done" means it was checked.
#
# A backup always files as a film. It is the whole disc, so there is no episode list
# to split it into, and naming a box-set disc after its label is more honest than
# guessing which episodes a folder of menus holds.

def _identify_backup(job, s, d):
    """The film path's identify, minus everything about titles. Returns the job, or
    None when it is waiting for a name or was skipped."""
    remembered = db.get_disc(job.get("fingerprint") or "") or {}
    name = job.get("title")
    if not name and remembered.get("title"):
        # The disc remembers the bare title and the year apart; put them back together
        # so _split_year below finds the year again.
        name = remembered["title"]
        if remembered.get("year") and not _split_year(name)[1]:
            name = "%s (%s)" % (name, remembered["year"])
    name = name or pretty_label(d.get("label"))
    family = disc_family(d)

    if not name:
        behaviour = s.get("on_unknown_disc", "label")
        if behaviour == "skip":
            db.stage_end(job["id"])
            db.update_job(job["id"], state="cancelled", finished_at=int(time.time()),
                          error="Couldn't identify the disc, and the setting is to skip.")
            eject(job)
            return None
        if behaviour == "label" and d.get("label"):
            name = d.get("label")
    if not name:
        question = _identify_question(True, [], s["min_title_seconds"])
        db.stage_end(job["id"])
        db.update_job(job["id"], state="needs_input", question=question,
                      phase="Waiting for you", titles=[], output=BACKUP,
                      disc_family=family,
                      disc_label=d.get("label") or job.get("disc_label"))
        log.info("Job %d needs a human: %s", job["id"], question)
        notify.send("needs_you", title=d.get("label") or "A disc", body=question,
                    actions=notify.actions(notify.open_action()))
        return None

    title_name, year = _split_year(name)
    warning = uhd_warning(d, P.libredrive_status(d, block=True))
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
    disc_bytes = int(d.get("size_bytes") or 0)
    db.stage_end(job["id"])
    db.update_job(job["id"], title=title_name, output=BACKUP, kind="movie", year=year,
                  chosen_title=None, bytes_total=disc_bytes, warning=warning,
                  disc_family=family, disc_bytes=disc_bytes,
                  disc_label=d.get("label") or job.get("disc_label"))
    job = db.get_job(job["id"])
    job["_year"] = year
    job["_device"] = d.get("device")
    return job


def _rip_backup(job, s, cancel_ev):
    """Copy the whole disc into the job's scratch folder. Returns the folder."""
    direct = use_direct(s, "movie")
    job_dir = _job_dir(job["id"], direct=direct, kind="movie")
    if job.get("fingerprint"):
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind="movie",
                       size_bytes=job.get("disc_bytes") or 0,
                       disc_family=job.get("disc_family"))
    db.update_job(job["id"], state="ripping", phase="Reading the disc",
                  local_path=None, bytes_ripped=0, stage_pct=0)
    db.stage_start(job["id"], "decrypt")

    total = job.get("disc_bytes") or job.get("bytes_total") or 0

    def progress(done, eta, phase):
        db.update_job(job["id"], bytes_ripped=done, eta_seconds=eta,
                      stage_pct=round((done / total) if total else 0, 4), phase=phase)

    try:
        folder, warning = BK.run(job.get("disc_family") or "bluray", job.get("_device"),
                                 job_dir, cancel_ev, total, on_progress=progress,
                                 on_first_byte=lambda: db.stage_start(job["id"], "save"),
                                 log=log)
    except BK.BackupCancelled:
        raise Cancelled()
    except BK.BackupFailed as e:
        raise RipFailed(str(e))

    size = BK.tree_size(folder)
    db.stage_end(job["id"])
    fields = {"local_path": folder, "bytes_ripped": size, "bytes_total": size,
              "eta_seconds": None}
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
        fields["warning"] = " ".join(w for w in (job.get("warning"), warning) if w)
    db.update_job(job["id"], **fields)
    return folder


# ─────────────────────────────── audio CDs ───────────────────────────────
#
# An album rather than a film: no MakeMKV, no titles to choose. The CD's track layout
# identifies it on MusicBrainz, cdparanoia reads each track and flac encodes it, and the
# album is filed as a folder of tracks -- music.py has the details.

def _cd_session(d):
    sess = OPT.audio_session((d or {}).get("toc"))
    if not sess:
        raise RipFailed("There's no music on this CD.")
    return sess


def _manual_release(music, sess):
    """An album somebody named by hand: their artist and album, and the CD's own track
    lengths, with "Track 01" for the names nobody has."""
    first, last, leadout, starts = sess
    secs = MB.track_seconds(leadout, starts)
    return {"id": None, "title": music.get("album") or "Unknown Album",
            "artist": music.get("artist") or "Unknown Artist", "date": "",
            "year": music.get("year"), "disc": 1, "discs": 1, "country": "",
            "tracks": [{"number": first + i, "title": "Track %02d" % (first + i),
                        "artist": music.get("artist") or "", "seconds": secs[i]}
                       for i in range(len(starts))]}


def _music_question(job, d, candidates, question):
    db.stage_end(job["id"])
    db.update_job(job["id"], state="needs_input", question=question,
                  phase="Waiting for you", kind="music", output=MUSIC,
                  disc_family="cd", candidates=candidates)
    log.info("Job %d needs a human: %s", job["id"], question)
    picks = [notify.answer_action(job["id"], MB.describe(c), {"release_id": c["id"]})
             for c in candidates[:2]]
    notify.send("needs_you", title="An audio CD", body=question,
                actions=notify.actions(*picks, notify.open_action()))


def _identify_music(job, s, d):
    """Name the CD, from MusicBrainz or from whoever answered. Returns the job, or None
    when it's waiting for somebody to say which album it is."""
    sess = _cd_session(d)
    first, last, leadout, starts = sess
    disc = MB.disc_id(*sess)
    remembered = db.get_disc(job.get("fingerprint") or "") or {}
    asked = db.music_plan(job).get("manual")
    rid = job.get("release_id") or remembered.get("release_id")

    rel = None
    if asked:
        rel = _manual_release(asked, sess)
    elif rid:
        rel = MB.get_release(rid, disc)
    if not rel:
        found = MB.lookup(disc, MB.toc_string(*sess))
        if found and (len(found) == 1 or MB.same_album(found)):
            rel = found[0]
        else:
            cands = [{k: c.get(k) for k in ("id", "title", "artist", "year", "country",
                                           "track_count", "discs")} for c in found[:6]]
            _music_question(job, d, cands,
                            "MusicBrainz has %d albums with this CD in them. Which is it?"
                            % len(found) if found else
                            "MusicBrainz doesn't know this CD. Search for the album, or "
                            "type its artist and name.")
            return None

    # The CD's own layout decides how many tracks there are and how long each is; the
    # names come from MusicBrainz, matched by track number.
    secs = MB.track_seconds(leadout, starts)
    ends = starts[1:] + [leadout]
    by_number = {t["number"]: t for t in rel.get("tracks") or []}
    tracks = []
    for i, start in enumerate(starts):
        n = first + i
        t = by_number.get(n) or {}
        tracks.append({"number": n, "title": t.get("title") or "Track %02d" % n,
                       "artist": t.get("artist") or rel["artist"], "seconds": secs[i],
                       "bytes": (ends[i] - start) * MU.SECTOR + MU.WAV_HEADER,
                       "recording_id": t.get("recording_id"),
                       "track_id": t.get("track_id"), "state": "pending"})
    music = {"release_id": rel.get("id"), "artist": rel["artist"], "album": rel["title"],
             "year": rel.get("year"), "date": rel.get("date") or "",
             "original_date": rel.get("original_date") or "",
             "disc": rel.get("disc") or 1, "discs": rel.get("discs") or 1,
             "disc_id": disc, "tracks": tracks,
             "cover": MB.cover_url(rel["id"], 250) if rel.get("id") else None}
    total = sum(t["bytes"] for t in tracks)
    db.stage_end(job["id"])
    db.update_job(job["id"], title=rel["title"], year=rel.get("year"), kind="music",
                  output=MUSIC, disc_family="cd", music=music, release_id=rel.get("id"),
                  chosen_title=None, bytes_total=total, disc_bytes=total,
                  titles=[{"index": t["number"], "seconds": t["seconds"],
                           "bytes": t["bytes"], "name": t["title"]} for t in tracks],
                  question=None, candidates=None)
    job = db.get_job(job["id"])
    job["_year"] = rel.get("year")
    job["_device"] = d.get("device")
    return job


def _rip_music(job, s, cancel_ev):
    """Read and encode every track into the job's folder. Returns the album folder."""
    music = db.music_plan(job)
    direct = use_direct(s, "music")
    job_dir = _job_dir(job["id"], direct=direct, kind="music")
    album_dir = os.path.join(job_dir, "album")
    os.makedirs(album_dir, exist_ok=True)
    if job.get("fingerprint"):
        db.record_disc(job["fingerprint"], label=job.get("disc_label"),
                       title=job.get("title"), kind="music",
                       size_bytes=job.get("disc_bytes") or 0, disc_family="cd")
    db.update_job(job["id"], state="ripping", phase="Reading the CD",
                  local_path=None, bytes_ripped=0, stage_pct=0)
    db.stage_start(job["id"], "save")

    cover = None
    if music.get("release_id"):
        art = MB.cover(music["release_id"])
        if art:
            cover = os.path.join(album_dir, "cover.jpg")
            with open(cover, "wb") as f:
                f.write(art)

    tracks = music["tracks"]
    total = sum(t["bytes"] for t in tracks) or 1
    done, skipped = 0, []
    encoder = MU.Encoder()
    started = time.time()
    try:
        for i, t in enumerate(tracks):
            if cancel_ev.is_set():
                raise Cancelled()
            where = "Reading track %d of %d — %s" % (i + 1, len(tracks), t["title"])

            def progress(got, _base=done, _where=where):
                at = _base + got
                frac = at / total
                el = time.time() - started
                db.update_job(job["id"], bytes_ripped=at, phase=_where,
                              stage_pct=round(frac, 4),
                              eta_seconds=int(el / frac - el) if frac > 0.03 else None)

            db.update_job(job["id"], phase=where)
            wav = os.path.join(job_dir, "track%02d.wav" % t["number"])
            try:
                skips = MU.rip_track(job.get("_device") or device_of(job), t["number"],
                                     wav, t["bytes"], cancel_ev, on_bytes=progress)
            except MU.TrackFailed as e:
                if cancel_ev.is_set():
                    raise Cancelled()
                raise RipFailed(str(e))
            if skips:
                skipped.append(t["number"])
            encoder.submit(wav, os.path.join(album_dir, MU.track_file(music, t)),
                           MU.tags(music, t), cover)
            t["state"] = "ripped"
            done += t["bytes"]
            db.update_job(job["id"], music=music)
        db.update_job(job["id"], phase="Finishing the last track")
        encoder.wait()
    except MU.TrackFailed as e:
        raise RipFailed(str(e))
    finally:
        try:
            encoder.wait()
        except Exception:
            pass

    size = BK.tree_size(album_dir)
    db.stage_end(job["id"])
    fields = {"local_path": album_dir, "bytes_ripped": size, "bytes_total": size,
              "eta_seconds": None}
    if skipped:
        warning = ("cdparanoia couldn't fully correct %s, so %s may have a click or a "
                   "gap. Cleaning the disc and ripping it again may help."
                   % (_tracks_phrase(skipped), "it" if len(skipped) == 1 else "they"))
        log.warning("Job %d: %s", job["id"], warning)
        fields["warning"] = " ".join(w for w in (job.get("warning"), warning) if w)
    db.update_job(job["id"], **fields)
    return album_dir


def _tracks_phrase(numbers):
    if len(numbers) == 1:
        return "track %d" % numbers[0]
    return "tracks %s and %d" % (", ".join(str(n) for n in numbers[:-1]), numbers[-1])


def _music_name(job):
    """The share-relative album folder: 'Music/Fleetwood Mac/Rumours (1977)'."""
    _share, folder = db.destination("music")
    rel = MU.album_folder(db.music_plan(job))
    return "%s/%s" % (folder, rel) if folder else rel


def _music_destination(name, job, exists):
    """Where the album goes. Its folder is shared with the other discs of the same set,
    and a re-rip of the same CD writes over its own tracks -- but an album folder that
    holds something else entirely gets the album beside it, not mixed in."""
    mine = job.get("release_id") or ""
    for n in range(1, 10):
        cand = name if n == 1 else "%s (%d)" % (name, n)
        if not exists(cand):
            return cand, None if n == 1 else (
                "Your library already has a different album at “%s”, so this one went "
                "into “%s” beside it." % (os.path.basename(name), os.path.basename(cand)))
        prior = db.job_for_remote_name(cand)
        if prior and prior.get("output") == MUSIC and (
                (mine and prior.get("release_id") == mine)
                or (not mine and prior.get("fingerprint") == job.get("fingerprint"))):
            return cand, None
    raise RipFailed("Every folder name Riparr would use for this album is already taken "
                    "in your library. The album is still in staging.")


def _transfer_music(job, s, local_dir, cancel_ev):
    """Put the album's tracks in the library. Returns (transport, name, where they are).

    Track by track either way, into a folder that may already hold the set's other
    discs: a folder rename would replace them."""
    share, _ = db.destination("music")
    if not share:
        raise RipFailed("There's no library share configured, so the album has nowhere "
                        "to go. It's still in staging.")
    transport = SH.Transport(share)
    base = _music_name(job)
    root = _library_root("music")
    files = BK.tree_files(local_dir)
    total = sum(size for _, size in files)

    if use_direct(s, "music") and local_dir.startswith(root):
        name, warning = _music_destination(
            base, job, lambda n: os.path.exists(os.path.join(root, n)))
        dest = os.path.join(root, name)
        db.stage_start(job["id"], "upload")
        db.update_job(job["id"], state="transferring", phase="Filing it in your library",
                      bytes_sent=0, bytes_total=total)
        try:
            for rel, _size in files:
                target = os.path.join(dest, *rel.split("/"))
                os.makedirs(os.path.dirname(target), exist_ok=True)
                os.replace(os.path.join(local_dir, *rel.split("/")), target)
        except OSError as e:
            raise RipFailed("The album finished but couldn't be filed in your library: %s" % e)
        db.stage_end(job["id"])
        fields = {"bytes_sent": total, "eta_seconds": None, "local_path": dest,
                  "remote_name": name, "dest_path": transport.describe(name)}
        if warning:
            fields["warning"] = " ".join(w for w in (job.get("warning"), warning) if w)
        db.update_job(job["id"], **fields)
        _cleanup_staging(job)
        return transport, name, dest

    _wait_for_share(job, transport, job.get("title") or "The album", cancel_ev)
    name, warning = _music_destination(base, job, lambda n: transport.size(n) is not None)
    if warning:
        db.update_job(job["id"],
                      warning=" ".join(w for w in (job.get("warning"), warning) if w))
    db.stage_start(job["id"], "upload")
    db.update_job(job["id"], state="transferring", phase="Sending to your library",
                  dest_path=transport.describe(name), remote_name=name,
                  bytes_sent=0, bytes_total=total)
    started, sent = time.time(), 0
    for n, (rel, size) in enumerate(files, 1):
        if cancel_ev.is_set():
            raise Cancelled()
        where = "Sending to your library — file %d of %d" % (n, len(files))

        def progress(got, _of, _base=sent, _where=where):
            at = _base + got
            frac = (at / total) if total else 0
            el = time.time() - started
            db.update_job(job["id"], bytes_sent=at, phase=_where, stage_pct=round(frac, 4),
                          eta_seconds=int(el / frac - el) if frac > 0.02 else None)

        r = transport.put(os.path.join(local_dir, *rel.split("/")),
                          "%s/%s" % (name, rel), progress=progress, cancel=cancel_ev)
        if cancel_ev.is_set():
            raise Cancelled()
        if not r.get("ok"):
            raise RipFailed("Couldn't write %s to your library: %s" % (rel, r.get("error")))
        sent += size
    db.stage_end(job["id"])
    db.update_job(job["id"], bytes_sent=total, eta_seconds=None)
    return transport, name, local_dir


def _backup_name(job, s):
    """The share-relative folder a backup lands in: the film's folder from the movie
    template, so a backup sits where the MKV would have -- `Movies/The Matrix (1999)`
    holding `VIDEO_TS` or `BDMV`, which is the layout Jellyfin and Kodi read as a disc.
    A template with no folder in it uses the file's name, without the extension."""
    _share, folder = db.destination("movie")
    title = job.get("title") or job.get("disc_label") or "Unknown"
    rel = _render_template(s.get("movie_template") or _TEMPLATES["movie"][1],
                           title, job.get("_year"), source=job.get("disc_family"),
                           media=_media_for(job, job.get("chosen_title"), backup=True))
    base = os.path.dirname(rel) or os.path.splitext(rel)[0] or sanitise(title)
    return "%s/%s" % (folder, base) if folder else base


def _backup_destination(name, job, exists):
    """Never put a backup in a folder that already holds something. Returns
    (name, warning, replace).

    Stricter than `_avoid_clobbering`, and on purpose. Two files can share a film's
    folder as versions; a disc folder cannot share it with anything -- a media server
    that finds VIDEO_TS in a folder treats the whole folder as that disc, and the MKV
    beside it is hidden. So an occupied folder is left alone unless it is this same
    disc's earlier backup, which is what Re-rip is for, and `replace` says so.
    """
    tag = SOURCE_TAG.get(job.get("disc_family") or "")
    candidates = [name]
    if tag:
        candidates.append("%s - %s" % (name, tag))
    candidates += ["%s - Backup" % name] + ["%s - Backup %d" % (name, n)
                                            for n in range(2, 10)]
    mine = job.get("fingerprint") or ""
    for cand in candidates:
        if not exists(cand):
            if cand == name:
                return cand, None, False
            return cand, ("Your library already has a folder called “%s”. "
                          "This backup went into “%s” beside it, so nothing "
                          "was overwritten." % (os.path.basename(name),
                                                os.path.basename(cand))), False
        prior = db.job_for_remote_name(cand)
        if (mine and prior and prior.get("output") == BACKUP
                and (prior.get("fingerprint") or "") == mine):
            return cand, None, True
    raise RipFailed("Every folder name Riparr would use for this backup is already taken "
                    "in your library. The backup is still in staging.")


def _wait_for_share(job, transport, title, cancel_ev):
    """D11's backpressure for a backup: the copy is safe in staging, so a sleeping NAS
    is a wait, never a failure. The same patience `_transfer` has."""
    waited = 0
    while not transport.reachable():
        if cancel_ev.is_set():
            raise Cancelled()
        if waited == 0:
            log.info("Job %d: the share is unreachable; waiting.", job["id"])
            notify.send("share_lost", title=title,
                        body="Your library share isn't answering. The backup is safe in "
                             "staging and will finish on its own when the share is back.")
            db.update_job(job["id"], phase="Waiting for your library to come back")
        if waited > 6 * 3600:
            raise RipFailed("Your library share hasn't answered in six hours. The backup "
                            "is safe in staging — fix the share and retry this job.")
        time.sleep(min(60, 5 + waited // 10))
        waited += 30


def _transfer_backup(job, s, local_dir, cancel_ev):
    """Put the backup folder in the library. Returns (transport, name, where it is now).

    Direct mode is one rename of the whole folder -- it is already on the share. Staged
    mode sends it a file at a time, with one progress bar across all of them.
    """
    share, _ = db.destination("movie")
    if not share:
        raise RipFailed("There's no library share configured, so the backup has nowhere "
                        "to go. It's still in staging.")
    transport = SH.Transport(share)
    title = job.get("title") or job.get("disc_label") or "Unknown"
    base = _backup_name(job, s)
    root = _library_root("movie")
    total = BK.tree_size(local_dir)

    if use_direct(s, "movie") and local_dir.startswith(root):
        name, warning, replace = _backup_destination(
            base, job, lambda n: os.path.exists(os.path.join(root, n)))
        db.stage_start(job["id"], "upload")
        db.update_job(job["id"], state="transferring", phase="Filing it in your library",
                      bytes_sent=0, bytes_total=total)
        dest = os.path.join(root, name)
        if replace and os.path.isdir(dest):
            shutil.rmtree(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            os.replace(local_dir, dest)
        except OSError as e:
            log.warning("Job %d: could not rename the backup into place (%s); copying.",
                        job["id"], e)
            try:
                shutil.move(local_dir, dest)
            except OSError as e2:
                raise RipFailed("The backup finished but couldn't be filed in your "
                                "library: %s" % e2)
        db.stage_end(job["id"])
        fields = {"bytes_sent": total, "eta_seconds": None, "local_path": dest,
                  "remote_name": name, "dest_path": transport.describe(name)}
        if warning:
            log.warning("Job %d: %s", job["id"], warning)
            fields["warning"] = " ".join(w for w in (job.get("warning"), warning) if w)
        db.update_job(job["id"], **fields)
        _cleanup_staging(job)
        log.info("Job %d backup filed straight into the library: %s", job["id"], dest)
        return transport, name, dest

    _wait_for_share(job, transport, title, cancel_ev)
    name, warning, _replace = _backup_destination(
        base, job, lambda n: transport.size(n) is not None)
    if warning:
        log.warning("Job %d: %s", job["id"], warning)
        db.update_job(job["id"],
                      warning=" ".join(w for w in (job.get("warning"), warning) if w))

    files = BK.tree_files(local_dir)
    db.stage_start(job["id"], "upload")
    db.update_job(job["id"], state="transferring", phase="Sending to your library",
                  dest_path=transport.describe(name), remote_name=name,
                  bytes_sent=0, bytes_total=total)
    started, sent = time.time(), 0
    for n, (rel, size) in enumerate(files, 1):
        if cancel_ev.is_set():
            raise Cancelled()
        where = "Sending to your library — file %d of %d" % (n, len(files))

        def progress(got, _of, _base=sent, _where=where):
            done = _base + got
            frac = (done / total) if total else 0
            el = time.time() - started
            db.update_job(job["id"], bytes_sent=done, phase=_where,
                          stage_pct=round(frac, 4),
                          eta_seconds=int(el / frac - el) if frac > 0.02 else None)

        r = transport.put(os.path.join(local_dir, *rel.split("/")),
                          "%s/%s" % (name, rel), progress=progress, cancel=cancel_ev)
        if cancel_ev.is_set():
            raise Cancelled()
        if not r.get("ok"):
            raise RipFailed("Couldn't write %s to your library: %s" % (rel, r.get("error")))
        sent += size
    db.stage_end(job["id"])
    db.update_job(job["id"], bytes_sent=total, eta_seconds=None)
    return transport, name, local_dir


def _backup_verify_mode(mode, local_dir):
    """Deep needs two copies. A direct backup has one, so it is checked by size --
    asked of the server over smbclient, independently of the mount it was written
    through, which is what makes even that check mean something."""
    if mode == "deep" and local_dir.startswith(P.LIBRARY_MOUNT):
        return "quick"
    return mode


def _verify_backup(job, s, transport, name, local_dir):
    mode = s.get("verify_mode") or ("deep" if s.get("verify_after_transfer", True)
                                    else "off")
    if mode == "off":
        db.update_job(job["id"], verified_mode="off")
        return
    if _backup_verify_mode(mode, local_dir) != mode:
        log.info("Job %d: deep verification is not possible on a direct backup; "
                 "checking every file's size instead.", job["id"])
        mode = "quick"
        db.update_job(job["id"], warning=" ".join(w for w in (
            (db.get_job(job["id"]) or {}).get("warning"),
            "Written straight to your library, so there is no second copy to hash. "
            "Riparr checked every file's size instead.") if w))

    db.stage_start(job["id"], "verify")
    db.update_job(job["id"], state="verifying", bytes_verified=0,
                  phase=("Checking every file arrived" if mode == "quick"
                         else "Reading every file back to check every byte"))

    def progress(done, total):
        db.update_job(job["id"], bytes_verified=done,
                      stage_pct=round(done / total, 4) if total else None)

    r = SH.verify_remote_tree(transport, name, local_dir, progress=progress, mode=mode)
    db.stage_end(job["id"])
    if not r.get("ok"):
        raise RipFailed("The %s reached your library but didn't verify: %s"
                        % ("album" if job.get("output") == MUSIC else "backup",
                           r.get("error")))
    db.update_job(job["id"], verified_mode=r.get("mode") or mode)


class RipFailed(Exception):
    pass


class Cancelled(Exception):
    pass


def _run_job(job):
    s = _settings()
    job_id = job["id"]                   # `job` is rebound below; the id must not be
    cancel_ev = threading.Event()
    _cancel[job_id] = cancel_ev
    try:
        job = _identify(job, s)
        if job is None:
            return                       # needs_input, skipped, or ejected

        mode = _plan_or_wait(job, cancel_ev)
        job["mode"] = mode

        # A season disc is one job with many files, which is a different shape all the
        # way down -- so it gets its own three stages rather than being threaded through
        # the film's. It also does not take the cache-mode early eject below: every
        # episode has to come off the disc before anything is sent, so there is no
        # moment mid-job where the tray is free.
        if job.get("kind") == "tv" and job.get("_plan"):
            base = _rip_season(job, s, cancel_ev)
            eject(job)
            transport, folder, base = _transfer_season(job, s, base, cancel_ev)
            _finish_season(job, s, transport, folder, base)
            return

        backup = job.get("output") == BACKUP
        album = job.get("output") == MUSIC
        local_path = (_rip_music if album else _rip_backup if backup else _rip)(
            job, s, cancel_ev)

        # The disc has been read. In cache mode everything left to do happens from the
        # card, so the tray opens *now* rather than twenty minutes from now -- the user
        # can load the next disc while this one is still crossing the Wi-Fi. That is
        # D11's "burst", and it is the whole reason burst was ever a mode.
        #
        # Direct mode gets no such moment: the film is being written to the library as
        # it is read, so there is nothing to hand off and `_finish` ejects as before.
        if not use_direct(s, job.get("kind") or "movie"):
            db.update_job(job["id"], state="transferring", bytes_sent=0,
                          phase="Waiting to send to your library")
            eject(job)
            log.info("Job %d: disc read and ejected; sending in the background.",
                     job["id"])
            notify.send("ripped", title=job.get("title") or "A disc",
                        body="Read and ejected. It's crossing to your library now — "
                             "you can put the next disc in.")
            _send_wake.set()
            return

        if album:
            transport, name, local_path = _transfer_music(job, s, local_path, cancel_ev)
            _verify_backup(job, s, transport, name, local_path)
        elif backup:
            transport, name, local_path = _transfer_backup(job, s, local_path, cancel_ev)
            _verify_backup(job, s, transport, name, local_path)
        else:
            transport, name, local_path = _transfer(job, s, local_path, cancel_ev)
            _verify(job, s, transport, name, local_path)
        _finish(job, s, transport, name, local_path)

    except Cancelled:
        log.info("Job %d cancelled.", job_id)
        db.stage_end(job_id)
        db.update_job(job_id, state="cancelled", phase=None,
                      finished_at=int(time.time()), error="Cancelled")
        _cleanup_staging({"id": job_id})
    except RipFailed as e:
        log.error("Job %d failed: %s", job_id, e)
        db.stage_end(job_id)
        row = db.get_job(job_id) or {}
        db.update_job(job_id, state="failed", phase=None,
                      finished_at=int(time.time()), error=str(e))
        eject(row or job)
        notify.send("failed",
                    title=row.get("title") or row.get("disc_label") or "A disc",
                    body=str(e))
    except Exception as e:
        log.exception("Job %d hit an unexpected error", job_id)
        db.stage_end(job_id)
        row = db.get_job(job_id) or {}
        db.update_job(job_id, state="failed", phase=None,
                      finished_at=int(time.time()),
                      error="Something went wrong: %s" % e)
        notify.send("failed", title=row.get("title") or "A disc", body=str(e))
    finally:
        _cancel.pop(job_id, None)


# ─────────────────────────────── boot recovery ───────────────────────────────

def recover():
    """Resolve anything that was mid-flight when the power went (D4).

    A rip cannot be resumed -- MakeMKV has no such notion -- but a *transfer* can be
    retried, because the file it was sending is still in staging. Distinguishing the
    two is the difference between "we lost your forty minutes" and "carrying on".
    """
    for job in db.list_jobs(states=db.INTERRUPTIBLE, limit=50):
        local = job.get("local_path")
        if job["state"] in ("transferring", "verifying") and local and os.path.exists(local):
            log.info("Job %d was interrupted mid-transfer; the sender will pick it up.",
                     job["id"])
            db.update_job(job["id"], state="transferring",
                          phase="Waiting to send to your library",
                          bytes_sent=0, bytes_verified=0,
                          attempts=(job.get("attempts") or 0) + 1)
            continue
        log.info("Job %d was interrupted mid-rip and can't be resumed.", job["id"])
        db.update_job(
            job["id"], state="failed", phase=None, finished_at=int(time.time()),
            error="The power went out partway through. Nothing was left in your "
                  "library — put the disc back in to start it again.")
        _cleanup_staging(job)


def resume_transfer(job_id):
    """Retry a failed job whose rip is still in staging. Cheap; no re-read."""
    job = db.get_job(job_id)
    if not job:
        return False, "No such job."
    local = job.get("local_path")
    if not local or not os.path.exists(local):
        return False, "That rip is no longer in staging, so it has to be re-ripped."
    # Straight to the sender. Routing this through the rip worker's queue would make
    # a re-send block the drive, which is exactly what early eject exists to prevent.
    db.update_job(job_id, state="transferring", phase="Waiting to send to your library",
                  error=None, bytes_sent=0, bytes_verified=0, finished_at=None,
                  attempts=(job.get("attempts") or 0) + 1)
    _send_wake.set()
    return True, "Retrying the transfer."


def _reverify_season(job, plan, share, mode):
    """Re-check every episode of a season against the share.

    Reports as one stage covering the lot rather than one per episode: History has one
    row for this job, and six `verify` entries against it would make the stage timings
    meaningless for every other job they are averaged with.
    """
    rows = [e for e in plan["episodes"]
            if e.get("state") == "done" and e.get("remote_name")]
    if not rows:
        return False, "Riparr doesn't know where the episodes on this one landed."
    job_id = job["id"]

    def run():
        transport = SH.Transport(share)
        db.stage_start(job_id, "verify")
        failed = []
        for n, row in enumerate(rows, 1):
            db.update_job(job_id, state="verifying", error=None, bytes_verified=0,
                          phase="Checking %s — %d of %d"
                                % (episode_label(row), n, len(rows)))
            local = row.get("path")
            if not local or not os.path.exists(local):
                failed.append("%s is no longer in staging" % episode_label(row))
                continue
            try:
                r = SH.verify_remote(transport, row["remote_name"], local, mode=mode)
            except Exception as e:
                r = {"ok": False, "error": str(e)}
            if not r.get("ok"):
                failed.append("%s: %s" % (episode_label(row), r.get("error")))
            db.update_job(job_id, stage_pct=round(n / float(len(rows)), 4))
        db.stage_end(job_id)
        done_at = job.get("finished_at") or int(time.time())
        if failed:
            db.update_job(job_id, state="failed", phase=None, stage_pct=None,
                          finished_at=done_at,
                          error="Verification failed again: %s" % "; ".join(failed))
            log.warning("Job %d failed re-verification: %s", job_id, "; ".join(failed))
            return
        db.update_job(job_id, state="done", phase=None, error=None, stage_pct=None,
                      verified_mode=mode, finished_at=done_at)
        if job.get("fingerprint"):
            db.record_disc(job["fingerprint"], ripped_at=done_at, job_id=job_id,
                           title=job.get("title"), label=job.get("disc_label"))
        log.info("Job %d: %d episodes re-verified (%s).", job_id, len(rows), mode)

    threading.Thread(target=run, name="riparr-reverify", daemon=True).start()
    return True, ("Checking %d episodes against your library." % len(rows))


def reverify(job_id, mode="quick"):
    """Re-check a job's file against the share. No disc, no re-rip.

    Runs on its own thread and writes its progress to the job like any other stage, so
    the History row shows it happening and the timings gain another `verify` run. The
    job's recorded state is left alone until it finishes: a `done` job being re-checked
    is still done, and a `failed` one becomes done only if the check now passes.
    """
    job = db.get_job(job_id)
    if not job:
        return False, "No such job."
    local = job.get("local_path")
    if not local or not os.path.exists(local):
        return False, ("The staged copy is gone, so there is nothing to compare "
                       "against. Re-rip the disc to check it.")
    share, _ = db.destination(job.get("kind") or "movie")
    if not share:
        return False, "There's no library share configured."
    if db.active_job():
        return False, "Riparr is busy with a disc. Try again when it's finished."

    # A season job has many files and one row in History, so re-checking it means
    # re-checking all of them. Each episode carries the name it was written under, so
    # this needs no template rendering and cannot drift from where the files went.
    plan = db.episode_plan(job)
    if (job.get("kind") == "tv") and plan.get("episodes"):
        return _reverify_season(job, plan, share, mode)

    name = _remote_name(job)
    if not name:
        return False, "Riparr doesn't know where this one landed."

    def run():
        transport = SH.Transport(share)
        db.stage_start(job_id, "verify")
        db.update_job(job_id, state="verifying", bytes_verified=0, error=None,
                      phase=("Checking the size on your library" if mode == "quick"
                             else "Reading it back to check every byte"))

        def progress(done, total):
            db.update_job(job_id, bytes_verified=done,
                          stage_pct=round(done / total, 4) if total else None)

        try:
            if job.get("output") == BACKUP:
                r = SH.verify_remote_tree(transport, name, local, progress=progress,
                                          mode=_backup_verify_mode(mode, local))
            else:
                r = SH.verify_remote(transport, name, local, progress=progress,
                                     mode=mode)
        except Exception as e:
            r = {"ok": False, "error": str(e)}
        db.stage_end(job_id)
        # `finished_at` is when the *rip* finished, and it is what History dates the row
        # by. Re-checking a rip from last week does not make it a rip from just now, so
        # this only fills it in when it was never set.
        done_at = job.get("finished_at") or int(time.time())
        if r.get("ok"):
            db.update_job(job_id, state="done", phase=None, error=None,
                          verified_mode=r.get("mode") or mode,
                          finished_at=done_at, stage_pct=None)
            # Reaching `done` has to mean the same thing however a job got here.
            # `_finish` marks the disc as ripped and this did not, so a job rescued by
            # Retry verification left its disc recorded but never *ripped* -- and
            # putting that disc back in would have started the whole rip again instead
            # of being refused. Found on the Blu-ray of Arthur Christmas, which spent
            # 26 minutes ripping and was still offering to do it a second time.
            if job.get("fingerprint"):
                db.record_disc(job["fingerprint"], ripped_at=done_at,
                               job_id=job_id, title=job.get("title"),
                               label=job.get("disc_label"))
            log.info("Job %d re-verified (%s).", job_id, mode)
        else:
            db.update_job(job_id, state="failed", phase=None, stage_pct=None,
                          finished_at=done_at,
                          error="Verification failed again: %s" % r.get("error"))
            log.warning("Job %d failed re-verification: %s", job_id, r.get("error"))

    threading.Thread(target=run, name="riparr-reverify", daemon=True).start()
    return True, ("Checking the size on your library."
                  if mode == "quick" else
                  "Reading the whole file back. This takes about as long as the "
                  "upload did.")


def _remote_name(job):
    """The share-relative path this job's file was written to.

    Recorded by `_transfer`, because it is the only place that knows it for certain.
    Jobs that predate the column fall back to the tail of `dest_path`, which is the
    same string with the share prefix on the front -- correct for every transport
    whose `describe()` is "//host/share/" + name.
    """
    name = job.get("remote_name")
    if name:
        return name
    dest = job.get("dest_path") or ""
    _, folder = db.destination(job.get("kind") or "movie")
    at = dest.find("/%s/" % folder) if folder else -1
    return dest[at + 1:] if at >= 0 else None


# ─────────────────────────────── the worker ───────────────────────────────

# job id -> its drive, for every rip running right now. One per drive at a time, each
# on its own thread, so two drives rip two discs at once.
_running = {}
_running_lock = threading.Lock()


def _loop():
    while not _stop.is_set():
        for job in db.queued_jobs():
            dev = job.get("device")
            with _running_lock:
                if job["id"] in _running:
                    continue
                held = set(_running.values())
                # A job with no drive recorded is from before there could be two, and
                # can't be told apart from one on either drive: it runs alone.
                if dev in held or (held and (dev is None or None in held)):
                    continue
                _running[job["id"]] = dev
            threading.Thread(target=_run_one, args=(job,),
                             name="riparr-rip-%s" % os.path.basename(dev or "sr"),
                             daemon=True).start()
        _wake.wait(5)
        _wake.clear()


def _run_one(job):
    try:
        _run_job(job)
    except Exception as e:
        log.exception("Worker error on job %s: %s", job.get("id"), e)
        db.update_job(job["id"], state="failed", finished_at=int(time.time()),
                      error="Something went wrong: %s" % e)
    finally:
        with _running_lock:
            _running.pop(job["id"], None)
        _wake.set()                      # a job waiting on this drive can start now


def _send_loop():
    """Push finished rips from the card to the library, alongside whatever is ripping.

    A second worker, and only a second one: the drive can read one disc at a time and
    the network can sensibly push one file at a time, but those are different
    resources and tying them together is what made a user wait twenty minutes with
    their next disc in hand. The rip worker hands over here the moment the tray opens.
    """
    while not _stop.is_set():
        job = db.next_sending_job()
        if not job:
            _send_wake.wait(5)
            _send_wake.clear()
            continue
        _send_one(job)


def _send_one(job):
    s = _settings()
    cancel_ev = threading.Event()
    _cancel[job["id"]] = cancel_ev
    local = job.get("local_path")
    try:
        if not local or not os.path.exists(local):
            raise RipFailed("The rip is no longer in staging, so it has to be "
                            "re-ripped.")
        # A season job's `local_path` is the directory the episodes are in, not a file.
        # Handing that to `_transfer` gets the size of a directory entry and uploads it,
        # which is how a resumed season disc would have "succeeded" with a 96-byte MKV.
        # `_transfer_season` skips the rows already marked done, so a reboot in the
        # middle of a season sends only what is left.
        plan = db.episode_plan(job)
        if (job.get("kind") == "tv") and plan.get("episodes"):
            job["_plan"] = plan
            transport, folder, local = _transfer_season(job, s, local, cancel_ev)
            _finish_season(job, s, transport, folder, local, sent_from_card=True)
            return
        job["_year"] = job.get("year") or _split_year(job.get("title") or "")[1]
        if job.get("output") == MUSIC:
            transport, name, local = _transfer_music(job, s, local, cancel_ev)
            _verify_backup(job, s, transport, name, local)
        elif job.get("output") == BACKUP:
            transport, name, local = _transfer_backup(job, s, local, cancel_ev)
            _verify_backup(job, s, transport, name, local)
        else:
            transport, name, local = _transfer(job, s, local, cancel_ev)
            _verify(job, s, transport, name, local)
        _finish(job, s, transport, name, local, sent_from_card=True)
    except Cancelled:
        log.info("Job %d cancelled while sending.", job["id"])
        db.stage_end(job["id"])
        db.update_job(job["id"], state="cancelled", phase=None,
                      finished_at=int(time.time()), error="Cancelled")
    except RipFailed as e:
        log.error("Job %d failed while sending: %s", job["id"], e)
        db.stage_end(job["id"])
        db.update_job(job["id"], state="failed", phase=None,
                      finished_at=int(time.time()), error=str(e))
        notify.send("failed", title=job.get("title") or "A disc", body=str(e))
    except Exception as e:
        log.exception("Job %d hit an unexpected error while sending", job["id"])
        db.stage_end(job["id"])
        db.update_job(job["id"], state="failed", phase=None,
                      finished_at=int(time.time()),
                      error="Something went wrong: %s" % e)
        notify.send("failed", title=job.get("title") or "A disc", body=str(e))
    finally:
        _cancel.pop(job["id"], None)


def start():
    os.makedirs(STAGING, exist_ok=True)
    recover()
    threading.Thread(target=_loop, name="riparr-rip", daemon=True).start()
    threading.Thread(target=_send_loop, name="riparr-send", daemon=True).start()
    threading.Thread(target=_watch_discs, name="riparr-disc-watch", daemon=True).start()
    log.info("Rip engine started.")


def stop():
    _stop.set()
    _wake.set()
    _send_wake.set()
