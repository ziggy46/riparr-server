#!/usr/bin/env python3
"""A whole season disc, end to end, through the real pipeline.

`tv-detect.test.py` proves the reasoning. This proves the plumbing: that a season disc
identified as one job produces *many* files, in the right folders, with the right names,
and that the film path did not change shape on the way past.

It runs the actual `_identify`, `_rip_season` and `_transfer_season` against the mock
drive and the mock share, with a throwaway database. Nothing here is stubbed except the
hardware, which is the same thing every other mock in this repository means.

Worth knowing what this catches that unit tests could not: the pipeline was written for
one job to produce one file, and that assumption is spread across five stages and a
dozen job columns. Ripping a season with it is the only way to find the places that
still believe it -- `local_path` holding a directory, `bytes_total` meaning the sum of
six things, staging cleanup running after the first episode and deleting the other five.
That last one was real, and `direct_mode_keeps_the_rest_of_the_season` is why.

Run: python3 server/tv-pipeline.test.py
"""
import os
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

_tmp = tempfile.mkdtemp(prefix="riparr-tv-test-")
os.environ["RIPARR_DB"] = os.path.join(_tmp, "test.db")
os.environ["RIPARR_MOCK_CONTENT"] = "tv"
os.environ["RIPARR_APPLIANCE"] = "0"
os.environ["RIPARR_MOCK_FAST"] = "1"   # skip the mock rip's deliberate pacing

from riparr import db, rip, shares as SH  # noqa: E402

failures = []


def check(name, got, want):
    if got == want:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s: got %r, wanted %r" % (name, got, want))
        failures.append(name)


def contains(name, haystack, needle):
    check(name, needle in haystack, True)


def share_files():
    """Every file under the mock share, share-relative and sorted."""
    out = []
    for root, _dirs, files in os.walk(SH.MOCK_SHARE_ROOT):
        for f in files:
            out.append(os.path.relpath(os.path.join(root, f), SH.MOCK_SHARE_ROOT))
    return sorted(out)


def fresh_share():
    shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
    for row in db.list_shares():
        db.delete_share(row["id"])
    return db.add_share("Media", "nas", "Media", None, None, make_default=True)


def run(job):
    """Identify and run one job to completion."""
    os.environ["RIPARR_MOCK_LABEL"] = job.get("disc_label") or ""
    s = rip._settings()
    job = rip._identify(job, s)
    if job is None:
        return None                     # parked on a question
    base = rip._rip_season(job, s, threading.Event())
    transport, folder, base = rip._transfer_season(job, s, base, threading.Event())
    rip._finish_season(job, s, transport, folder, base)
    return db.get_job(job["id"])


def new_job(label):
    """A queued job for a disc with this volume label, in the tray.

    The label goes on the mock drive as well as the job, because `_identify_season`
    reads the drive first -- that is where a real label comes from, and pointing the
    test at the job field instead would have exercised a path no disc ever takes.
    """
    os.environ["RIPARR_MOCK_LABEL"] = label
    job_id = db.create_job(state="queued", disc_label=label, fingerprint="fp-" + label)
    return db.get_job(job_id)


print("settings and schema came up")
db.init()
# Resuming and re-checking a season work from the kept copy; off by default.
db.set("keep_local_copy", True)
db.set("setup_complete", True)
db.set("tv_metadata", False)          # no network in a test; names come from numbers
db.set("on_season_disc", "auto")      # exercise the unattended path first
db.set("transfer_mode", "burst")      # stage on the card, then send
db.set("verify_mode", "quick")
check("tv columns exist", "episode_plan" in db.get_job(db.create_job(state="queued")), True)

# ── the unattended path ──────────────────────────────────────────────────────

print("a season disc rips as a season, unattended")
share = fresh_share()
job = run(new_job("THE_EXPANSE_S02_D01"))
check("the job finished", job["state"], "done")
check("it is a TV job", job["kind"], "tv")
check("season came off the label", job["season"], 2)
plan = db.episode_plan(job)
check("six episodes planned", len(plan["episodes"]), 6)
check("every one of them landed",
      [e["state"] for e in plan["episodes"]], ["done"] * 6)

files = share_files()
check("six files in the library, not one", len(files), 6)
check("named and foldered for Plex and Jellyfin", files,
      ["nas/Media/TV/The Expanse/Season 02/The Expanse - S02E%02d.mkv" % n
       for n in range(1, 7)])

print("the episodes are in the disc's order, not MakeMKV's")
check("title 3 is episode 1, as the play-all says",
      [(e["title_index"], e["episode"]) for e in plan["episodes"]],
      [(3, 1), (1, 2), (5, 3), (0, 4), (4, 5), (2, 6)])

print("the next disc of the same season continues the numbering")
job2 = run(new_job("THE_EXPANSE_S02_D02"))
plan2 = db.episode_plan(job2)
check("disc two starts at episode 7", plan2["episodes"][0]["episode"], 7)
check("and runs to twelve", plan2["episodes"][-1]["episode_last"], 12)
check("twelve files in the library now", len(share_files()), 12)

# ── "unsure": stop once per season, not once per disc ────────────────────────

print("the default stops on the first disc of a season and not the rest")
# Reading the order off the disc is high confidence about the *sequence*. It says
# nothing about whether the numbering lines up with a broadcast-order episode guide,
# which is a different claim and the one that is wrong on Firefly. It cannot be
# detected, so it is shown -- once, on the disc where one control fixes all of them.
fresh_share()
db.set("on_season_disc", "unsure")
d1 = new_job("SOME_SHOW_S05_D01")
check("first disc asks even though the order is certain",
      rip._identify(d1, rip._settings()), None)
d1 = db.get_job(d1["id"])
check("...and it is the confident kind of question",
      db.episode_plan(d1)["confidence"], "high")
rip.answer(d1["id"], season=5, first_episode=1)
d1 = db.get_job(d1["id"])
d1["_device"], d1["_plan"] = "/dev/sr0", db.episode_plan(d1)
b = rip._rip_season(d1, rip._settings(), threading.Event())
tr, fo, b = rip._transfer_season(d1, rip._settings(), b, threading.Event())
rip._finish_season(d1, rip._settings(), tr, fo, b)

d2 = run(new_job("SOME_SHOW_S05_D02"))
check("the second disc does not ask", d2 is not None and d2["state"], "done")
check("and carries on from seven", db.episode_plan(d2)["episodes"][0]["episode"], 7)
db.set("on_season_disc", "auto")

# ── the film path is unchanged ───────────────────────────────────────────────

print("a film disc still rips as a film")
os.environ["RIPARR_MOCK_CONTENT"] = "movie"
fresh_share()
mjob = new_job("BLADE_RUNNER")
s = rip._settings()
mjob = rip._identify(mjob, s)
check("not taken by the season path", mjob is not None, True)
check("still a movie", mjob.get("kind") or "movie", "movie")
path = rip._rip(mjob, s, threading.Event())
transport, name, path = rip._transfer(mjob, s, path, threading.Event())
rip._finish(mjob, s, transport, name, path)
check("one file, in the movie folder", share_files(),
      ["nas/Media/Movies/Blade Runner/Blade Runner.mkv"])
os.environ["RIPARR_MOCK_CONTENT"] = "tv"

# ── the question, and the answer ─────────────────────────────────────────────

print("an unlabelled season disc stops and asks")
fresh_share()
db.set("on_season_disc", "unsure")
ask_job = new_job("DISC_1")            # no season anywhere
s = rip._settings()
check("parked, not ripped", rip._identify(ask_job, s), None)
ask_job = db.get_job(ask_job["id"])
check("waiting for a human", ask_job["state"], "needs_input")
contains("and says why", ask_job["question"], "nothing says which season")
proposed = db.episode_plan(ask_job)
check("with a plan already drawn up", len(proposed["episodes"]), 6)
check("no season on it yet", proposed["season"], None)

print("the answer is applied, and remembered")
ok, msg = rip.answer(ask_job["id"], season=3, first_episode=4, name="Twin Peaks")
check("accepted", ok, True)
answered = db.get_job(ask_job["id"])
check("back in the queue", answered["state"], "queued")
apl = db.episode_plan(answered)
check("season set", apl["season"], 3)
check("numbering starts where asked",
      [e["episode"] for e in apl["episodes"]], [4, 5, 6, 7, 8, 9])
disc = db.get_disc("fp-DISC_1")
check("and the disc remembers it, so it never asks twice",
      (disc["season"], disc["first_episode"]), (3, 4))

answered["_device"] = "/dev/sr0"
answered["_plan"] = apl
base = rip._rip_season(answered, rip._settings(), threading.Event())
tr, folder, base = rip._transfer_season(answered, rip._settings(), base,
                                        threading.Event())
rip._finish_season(answered, rip._settings(), tr, folder, base)
check("filed under the season the human gave it", share_files(),
      ["nas/Media/TV/Twin Peaks/Season 03/Twin Peaks - S03E%02d.mkv" % n
       for n in range(4, 10)])

print("unticking an episode renumbers the rest")
fresh_share()
j = new_job("SOMETHING_S01_D01")
rip._identify(j, rip._settings())
j = db.get_job(j["id"])
if j["state"] != "needs_input":
    db.update_job(j["id"], state="needs_input")
plan_before = db.episode_plan(db.get_job(j["id"]))
keep = [e["title_index"] for e in plan_before["episodes"]][2:]     # drop the first two
ok, _ = rip.answer(j["id"], season=1, first_episode=1, include=keep)
after = db.episode_plan(db.get_job(j["id"]))
kept = [e for e in after["episodes"] if e.get("include", True)]
check("four episodes kept", len(kept), 4)
check("numbered from one, with no gap",
      [e["episode"] for e in kept], [1, 2, 3, 4])
check("the dropped ones are marked skipped",
      [e["state"] for e in after["episodes"] if not e.get("include", True)],
      ["skipped", "skipped"])

# ── direct mode ──────────────────────────────────────────────────────────────

print("direct mode keeps the rest of the season")
# The bug this guards: `_place_directly` tidies the whole job directory when it is
# done, which on a season disc deletes every episode still waiting to be sent. The
# first episode landed and the other five vanished between stages.
fresh_share()
db.set("transfer_mode", "direct")
db.set("on_season_disc", "auto")
dj = run(new_job("DIRECT_SHOW_S01_D01"))
check("finished", dj["state"], "done")
check("all six survived the transfer", len(share_files()), 6)
db.set("transfer_mode", "burst")

# ── interrupted, then resumed ────────────────────────────────────────────────

print("a season interrupted mid-transfer resumes where it stopped")
# What a reboot leaves behind: some episodes in the library, some still on the card,
# and a plan that says which is which. The bug this guards is that a season job's
# `local_path` is a *directory*, and `_send_one` used to hand it to the single-file
# transfer -- which takes the size of a directory entry and uploads that.
fresh_share()
db.set("transfer_mode", "burst")
rj = run(new_job("INTERRUPTED_S04_D01"))
check("all six landed first time", len(share_files()), 6)

rplan = db.episode_plan(rj)
for e in rplan["episodes"][3:]:                 # pretend the last three never went
    os.remove(os.path.join(SH.MOCK_SHARE_ROOT, "nas", "Media", e["remote_name"]))
    e["state"] = "ripped"
    e.pop("remote_name", None)
db.update_job(rj["id"], episode_plan=rplan, state="transferring",
              finished_at=None, error=None)
check("three files left in the library", len(share_files()), 3)

rip._send_one(db.get_job(rj["id"]))
resumed = db.get_job(rj["id"])
check("the job finished on the second pass", resumed["state"], "done")
check("and all six are there again", len(share_files()), 6)
check("every row marked done",
      [e["state"] for e in db.episode_plan(resumed)["episodes"]], ["done"] * 6)

print("re-verification checks every episode, not a directory")
ok, msg = rip.reverify(rj["id"], mode="quick")
check("accepted", ok, True)
contains("and says how many", msg, "6 episodes")
for _ in range(80):
    if db.get_job(rj["id"])["state"] in ("done", "failed"):
        break
    time.sleep(0.05)
check("and they all pass", db.get_job(rj["id"])["state"], "done")

# ── specials ─────────────────────────────────────────────────────────────────

print("season zero goes where specials go")
fresh_share()
sj = new_job("SPECIALS_S00_D01")
rip._identify(sj, rip._settings())
sj = db.get_job(sj["id"])
if sj["state"] == "needs_input":
    rip.answer(sj["id"], season=0, first_episode=1)
    sj = db.get_job(sj["id"])
splan = db.episode_plan(sj)
check("rendered into Season 00",
      "/Season 00/" in rip._episode_name(sj, rip._settings(), splan,
                                         splan["episodes"][0]), True)
db.set("tv_specials_folder", "Specials")
check("or into Specials when that is the setting",
      "/Specials/" in rip._episode_name(sj, rip._settings(), splan,
                                        splan["episodes"][0]), True)

print("blank and unchanged name boxes aren't names somebody typed")
_real = rip.tv.episodes
rip.tv.episodes = lambda sid: [{"season": 2, "number": n, "name": "Ep %d" % n} for n in range(1, 9)]
try:
    p = {"series_id": -1, "season": None, "episodes": [
        {"title_index": i, "episode": i + 1, "episode_last": i + 1, "episode_title": ""}
        for i in range(3)]}
    p, _ = rip._apply_season_answer({}, p, 2, 1, -1, None, {"0": "", "1": "Mine", "2": ""}, None)
    check("the season fills in the names", [e["episode_title"] for e in p["episodes"]],
          ["Ep 1", "Mine", "Ep 3"])
    p, _ = rip._apply_season_answer({}, p, 2, 4, -1, None,
                                    {"0": "Ep 1", "1": "Mine", "2": "Ep 3"}, None)
    check("moving the start renames what wasn't typed",
          [e["episode_title"] for e in p["episodes"]][::2], ["Ep 4", "Ep 6"])
finally:
    rip.tv.episodes = _real

print("a double-length title beyond the end of the season is left out")
guide = [{"season": 1, "number": n, "name": "Ep %d" % n, "special": False}
         for n in range(1, 7)]


def office():
    rows = [{"title_index": i, "episode": i + 1, "episode_last": i + 1,
             "episode_title": ""} for i in range(6)]
    rows.append({"title_index": 6, "episode": 7, "episode_last": 8, "episode_title": ""})
    return {"season": 1, "episodes": rows}


p = office()
rip.tv.fit_to_season(p, guide)
check("six ticked, the long one not",
      [r.get("include", True) for r in p["episodes"]], [True] * 6 + [False])
check("and named", p["episodes"][0]["episode_title"], "Ep 1")
p = office()
rip.tv.fit_to_season(p, guide + [dict(guide[0], number=n) for n in (7, 8)])
check("kept when the season has room for it",
      all(r.get("include", True) for r in p["episodes"]), True)

print("a disc with no season on its label gets a guess, and says so")
_tv = (rip.tv.search_series, rip.tv.episodes, rip.tv.ids)
# Two shows of one name, neither far better known: the unsure case.
rip.tv.search_series = lambda n: [
    {"id": -i, "name": "Guess Show", "year": y, "score": 100, "source": "tmdb"}
    for i, y in ((71, "2001"), (72, "2005"))]
rip.tv.episodes = lambda sid, *a: [
    {"season": sn, "number": n, "name": "S%dE%d" % (sn, n), "special": False}
    for sn in (1, 2) for n in range(1, 7)]
rip.tv.ids = lambda sid: {}


def guess_disc():
    titles = [{"index": i, "seconds": 1320 + i, "bytes": 1000, "segments": "1",
               "source": "", "chapters": 1} for i in range(6)]
    titles.append({"index": 6, "seconds": 2686, "bytes": 2000, "segments": "1,2,3",
                   "source": "", "chapters": 3})
    jid = db.create_job(disc_label="GUESS_SHOW", state="identifying")
    rip._identify_season(db.get_job(jid), rip._settings(),
                         {"label": "GUESS_SHOW", "device": "/dev/sr0"}, titles, {})
    return db.get_job(jid), db.episode_plan(db.get_job(jid))


_actions = rip.notify.actions
rip.notify.actions = lambda *a: [x or {"label": "Open", "url": "x", "kind": "open"} for x in a]
_meta = db.get("tv_metadata")
db.set("tv_metadata", True)
try:
    gj, gp = guess_disc()
    check("season one first", (gp["season"], gj["state"]), (1, "needs_input"))
    check("the question admits the guess", "Season 1 is a guess" in gj["question"], True)
    check("named, with the long title left out",
          [e["episode_title"] for e in gp["episodes"] if e["include"]][::5],
          ["S1E1", "S1E6"])
    check("no one-tap answer", len(rip._season_buttons(gj["id"], gp, True)), 1)
    look = rip.season_preview(gj["id"], 2)
    check("picking a season gives its count and names",
          (look["episode_count"], look["rows"][0]["episode_title"]), (6, "S2E1"))
    check("a season with no room leaves the long title off",
          look["rows"][6]["include"], False)
    look = rip.season_preview(gj["id"], 2, ticked={"6": True})
    check("unless it was ticked by hand",
          (look["rows"][6]["include"], look["rows"][6]["episode"]), (True, 7))
    check("and nothing was saved", db.episode_plan(db.get_job(gj["id"]))["season"], 1)
    db.update_job(gj["id"], state="done", title="Guess Show", season=1,
                  series_id=gp["series_id"])
    check("a full season moves on to the next", guess_disc()[1]["season"], 2)
finally:
    rip.tv.search_series, rip.tv.episodes, rip.tv.ids = _tv
    rip.notify.actions = _actions
    db.set("tv_metadata", _meta)

print("")
shutil.rmtree(_tmp, ignore_errors=True)
shutil.rmtree(SH.MOCK_SHARE_ROOT, ignore_errors=True)
if failures:
    print("%d FAILED: %s" % (len(failures), ", ".join(failures)))
    sys.exit(1)
print("all good")
