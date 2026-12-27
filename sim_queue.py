"""
Laptop side of the simulation runner (Run-Simulation.ps1 + the 'SimulationRunner' scheduled task) on the sim PCs.
Every command takes --host NAME (an ssh alias in ~/.ssh/config, listed in config.json; default: the first). The first
host's queue is the queue folder itself, every other host's is a subfolder named after it.

    python sim_queue.py busy                    what the PC is running now (tth / inductex / python / gmsh, runner state)
    python sim_queue.py submit --kind tth --workdir DIR [--input settings_ix.json] [--parallel] [--rank R] [--note T]
    python sim_queue.py submit --kind bat --workdir DIR --bat run_shadow.bat [--args A B] [--parallel] [--rank R] [--note T]
    python sim_queue.py rank ID R               move a pending queued job to rank R (any real number)
    python sim_queue.py start                   trigger the task: the runner works through pending\\ and exits
    python sim_queue.py status [ID]             queue counts and the pending jobs in run order, or one job's status
    python sim_queue.py wait ID [--every 60]    block until the job is done or failed
    python sim_queue.py events [--follow]       job starts / finishes / failures on all PCs, plus messages posted by
                                                the bats themselves (events.log); --follow streams new ones
    python sim_queue.py device add DIR [...] --rank R [--step 1] [--ladder none] [--no-extras]
                                                list device folders for the rank-list scheduler (device_worker.py)
    python sim_queue.py device rank NAME R | remove NAME | list

Jobs are queued (one at a time) unless submitted with --parallel (started as soon as the runner sees them, beside
whatever runs). Queued jobs run in order of their rank, a real number in the manifest (lowest first), so a job can
always go between two others (2.5 between 2 and 3); submit without --rank puts it last (highest rank + 1). The runner
breaks ties by the manifest's modification time, then its name. The pending manifests' modification times are also
kept in rank order (by submit and rank), so a runner started before ranks existed (it sorts by modification time
only) follows the ranks as well. A running runner picks up new submissions by itself, so 'start' is only needed
when it isn't running (it is harmless otherwise). Bat args are passed quoted: use %~1 in the bat.
The sim PCs are shared machines: start only what the user asked to run on that machine. 'submit' only writes a
manifest (pending\\<id>.tmp, renamed to <id>.json); with no runner running, nothing runs until 'start'.
--lane side (legacy, 2026-10-13): the separate SimulationRunnerSide task on sim3, until it is removed. Workdirs may be given
as drive paths (Z:\\...); they are stored as UNC paths (config.json: share), which the runner uses. Inputs must
be complete before 'submit'.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

try:
    CFG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8-sig"))
except FileNotFoundError:
    sys.exit("no config.json next to sim_queue.py: copy config.example.json and fill it in")
HOSTS = tuple(CFG["hosts"])  # ssh aliases
UNC = CFG["share"]  # the server name the sim PCs hold credentials for
DRIVE = CFG["drive"]  # the drive letter the share is mapped to
SERVERS = [UNC, *CFG.get("share_aliases", [])]  # other names of the same share
QUEUE = Path(os.environ.get("SIM_QUEUE_DIR",  # override for tests
                            DRIVE + "\\" + CFG["queue"]))
SUBDIRS = ("pending", "running", "done", "failed", "status", "logs")
HOST = HOSTS[0]
LANE = ""


def queue():
    q = QUEUE if HOST == HOSTS[0] else QUEUE / HOST
    return q / LANE if LANE else q


def task_name():
    return "SimulationRunner" + LANE.title()


def ssh(cmd, timeout=120):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", HOST, cmd],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def to_unc(path):
    # resolve() can give another server name for the drive than the one the sim PCs hold credentials for
    return UNC + "\\" + share_rel(Path(path).resolve())


def replace(tmp, p):
    """Rename tmp to p; the share refuses a rename now and then: at most 3 attempts, 5 s apart."""
    for attempt in (1, 2, 3):
        try:
            os.replace(tmp, p)
            return
        except OSError:
            if attempt == 3:
                raise
            time.sleep(5)


def manifests(*dirs):
    """[(path, job)] of the manifests in these queue folders."""
    out = []
    for d in dirs:
        for p in (queue() / d).glob("*.json"):
            try:
                out.append((p, json.loads(p.read_text(encoding="utf-8-sig"))))
            except (OSError, ValueError):
                pass  # moved by the runner meanwhile, or half written
    return out


def run_order():
    """Pending queued jobs in the order the runner takes them: rank, then modification time, then name."""
    jobs = [(p, j) for p, j in manifests("pending") if j.get("mode") != "parallel"]
    return sorted(jobs, key=lambda pj: (float(pj[1].get("rank", "inf")), pj[0].stat().st_mtime, pj[0].name))


def sync_mtimes():
    """Pending queued manifests get modification times in rank order (a minute apart from 2001-01-01), for a runner
    that sorts by modification time only."""
    base = datetime.datetime(2001, 1, 1).timestamp()
    for k, (p, _) in enumerate(run_order()):
        try:
            os.utime(p, (base + 60 * k, base + 60 * k))
        except FileNotFoundError:
            pass  # started meanwhile


def print_order():
    print("pending, in run order (rank):")
    for p, j in run_order():
        print(f"  {float(j.get('rank', 'inf')):>8g}  {p.stem}  {j.get('note', '')[:70]}")


def busy(_):
    for exe in ("tth.exe", "inductex.exe", "python.exe", "gmsh.exe"):
        _, out = ssh(f'tasklist /fi "imagename eq {exe}" /fo csv /nh')
        rows = [l for l in out.splitlines() if l.startswith('"')]
        print(f"{exe:13s} {len(rows)} running" + "".join(f"\n    {l}" for l in rows))
    _, out = ssh(f'schtasks /Query /TN "{task_name()}" /FO LIST')
    print("\n".join(l for l in out.splitlines() if l.split(":")[0].strip() in ("TaskName", "Status", "Last Run Time", "Last Result")) or out.strip())


def submit(a):
    for d in SUBDIRS:
        (queue() / d).mkdir(parents=True, exist_ok=True)
    workdir = Path(a.workdir)
    if not workdir.is_dir():
        sys.exit(f"{workdir}: no such folder")
    target = a.input if a.kind == "tth" else a.bat
    if not target or not (workdir / target).exists():
        sys.exit(f"{workdir / str(target)}: not found")
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]  # ms: two jobs submitted in one second
    jid = f"{stamp}_{a.kind}_{re.sub(r'[^A-Za-z0-9.]+', '_', workdir.name)[-60:]}"
    if any((queue() / d / f"{jid}.json").exists() for d in SUBDIRS):
        sys.exit(f"job id {jid} exists already")
    if a.rank is None:  # last: after every queued job pending or running
        ranks = [float(j["rank"]) for _, j in manifests("pending", "running") if "rank" in j]
        a.rank = (max(ranks) if ranks else 0.0) + 1.0
    job = dict(id=jid, kind=a.kind, mode="parallel" if a.parallel else "queue", rank=a.rank, workdir=to_unc(workdir),
               submitted=datetime.datetime.now().isoformat(timespec="seconds"), note=a.note or "")
    if a.kind == "tth":
        job["input"] = a.input
    else:
        job.update(bat=a.bat, args=a.args or [])
    if a.hfss_project:
        project = a.hfss_project
        if project.lower().startswith(DRIVE.lower()):
            project = to_unc(project)
        job["hfss"] = dict(project_file=project)
        for key, value in (("design", a.hfss_design), ("setup", a.hfss_setup), ("design_results", a.hfss_results)):
            if value:
                job["hfss"][key] = value
    elif any((a.hfss_design, a.hfss_setup, a.hfss_results)):
        sys.exit("--hfss-design/--hfss-setup/--hfss-results require --hfss-project")
    tmp = queue() / "pending" / f"{jid}.tmp"
    tmp.write_text(json.dumps(job, indent=1))
    replace(tmp, queue() / "pending" / f"{jid}.json")
    sync_mtimes()
    print(f"submitted {jid} ({job['mode']}, rank {a.rank:g}); a running runner picks it up, otherwise 'start'")


def rank(a):
    p = queue() / "pending" / f"{a.id}.json"
    if not p.exists():
        sys.exit(f"{a.id}: not pending (only pending jobs can be re-ranked)")
    job = json.loads(p.read_text(encoding="utf-8-sig"))
    old = job.get("rank")
    job["rank"] = a.rank
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(job, indent=1))
    replace(tmp, p)
    if (queue() / "running" / p.name).exists():  # the runner took it while it was rewritten: drop the stray copy
        p.unlink(missing_ok=True)
        sys.exit(f"{a.id}: started meanwhile; rank not changed")
    sync_mtimes()
    print(f"{a.id}: rank {old} -> {a.rank:g}")
    print_order()


def start(_):
    pending = sorted((queue() / "pending").glob("*.json"))
    if not pending:
        sys.exit("nothing pending")
    rc, out = ssh(f'schtasks /Run /TN "{task_name()}"')
    print(out.strip())
    if rc:
        sys.exit(rc)
    print(f"runner triggered; {len(pending)} job(s) pending: " + ", ".join(p.stem for p in pending))


def status(a):
    if a.id:
        p = queue() / "status" / f"{a.id}.json"
        print(p.read_text(encoding="utf-8-sig") if p.exists() else f"{a.id}: no status yet (pending: "
              f"{(queue() / 'pending' / (a.id + '.json')).exists()})")
        return
    for d in ("running", "done", "failed"):
        jobs = sorted(p.stem for p in (queue() / d).glob("*.json"))
        print(f"{d:8s} {len(jobs)}" + "".join(f"\n    {j}" for j in jobs[-10:]))
    par = [p.stem for p, j in manifests("pending") if j.get("mode") == "parallel"]
    if par:
        print("pending parallel: " + ", ".join(par))
    print_order()


def wait(a):
    p = queue() / "status" / f"{a.id}.json"
    while True:
        try:
            s = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            s = {"state": None}  # not started, or being rewritten
        if s["state"] in ("done", "failed"):
            print(json.dumps(s, indent=1))
            return 0 if s["state"] == "done" else 1
        time.sleep(a.every)


def read_log(p):
    """A job's stdout log as text (the runner writes UTF-16 with a BOM; bat echoes are ANSI)."""
    b = p.read_bytes()
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16", errors="replace")
    return b.decode("utf-8-sig", errors="replace")


def events(a):
    """The back-channel from the sim PCs (user, 2026-11-02): the runners record every job's state in
    status\\<id>.json on the share, and bats can append their own lines to <queue>\\events.log (the runner gives each
    job the path in %SIM_EVENTS% and its id in %SIM_JOB_ID%). This prints, for all PCs, each job that starts,
    finishes or fails (failures with the exit code and the last lines of the job's log) and each new events.log line.
    Without --follow: the jobs that ended in the last --hours. With --follow: nothing old, then one line per new event
    as it appears, polling every --every seconds, until stopped (share outages are reported once, not fatal)."""
    queues = {h: QUEUE if h == HOSTS[0] else QUEUE / h for h in HOSTS}
    known, offsets, down = {}, {}, False

    def note(q, jid):
        m = next((q / d / f"{jid}.json" for d in ("pending", "running", "done", "failed") if (q / d / f"{jid}.json").exists()),
                 None)
        try:
            return json.loads(m.read_text(encoding="utf-8-sig")).get("note", "") if m else ""
        except (OSError, ValueError):
            return ""

    def report(host, q, s):
        t = (s.get("end") or s.get("start") or "")[11:16]
        jid, state = s["id"], s["state"]
        if state == "running":
            print(f"{t} {host} STARTED {jid}  {note(q, jid)[:90]}", flush=True)
            return
        dur = ""
        if s.get("start") and s.get("end"):
            sec = (datetime.datetime.fromisoformat(s["end"][:19]) - datetime.datetime.fromisoformat(s["start"][:19])).total_seconds()
            dur = f" after {sec / 60:.0f} min"
        if state == "done":
            print(f"{t} {host} DONE {jid}{dur}  {note(q, jid)[:90]}", flush=True)
            return
        print(f"{t} {host} FAILED {jid}{dur} (exit code {s.get('exit_code')}) {s.get('error') or ''}  "
              f"{note(q, jid)[:90]}", flush=True)
        log = q / "logs" / f"{jid}.stdout.txt"
        if log.exists():
            tail = [l.rstrip() for l in read_log(log).splitlines() if l.strip()][-a.tail:]
            for l in tail:
                print(f"      | {l[:200]}", flush=True)

    def poll(first):
        for host, q in queues.items():
            for p in (q / "status").glob("*.json"):
                key = (host, p.stem)
                mt = p.stat().st_mtime
                if known.get(key, (None, None))[0] == mt:
                    continue
                try:
                    s = json.loads(p.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    continue  # being rewritten: next poll
                old = known.get(key, (None, None))[1]
                known[key] = (mt, s["state"])
                if first:
                    if not a.follow and s["state"] in ("done", "failed") and s.get("end") and \
                            datetime.datetime.fromisoformat(s["end"][:19]) > datetime.datetime.now() - datetime.timedelta(hours=a.hours):
                        report(host, q, s)
                elif s["state"] != old:
                    report(host, q, s)
            ev = q / "events.log"
            if ev.exists():
                size = ev.stat().st_size
                start = offsets.get(host, size if (first and a.follow) else 0)
                if size > start:
                    with open(ev, "rb") as f:
                        f.seek(start)
                        for l in f.read().decode("utf-8", errors="replace").splitlines():
                            l = l.replace("\ufeff", "")  # a BOM where PowerShell started the file
                            if l.strip():
                                print(f"{host} EVENT {l.strip()}", flush=True)
                offsets[host] = size

    first = True
    while True:
        try:
            poll(first)
            if first and a.follow:
                run = [k for k, (_, st) in known.items() if st == "running"]
                print("following all queues; running now: " + (", ".join(f"{h} {j}" for h, j in run) or "nothing"),
                      flush=True)
            if down:
                print(f"{time.strftime('%H:%M')} share reachable again", flush=True)
            first, down = False, False
        except OSError as exc:
            if not down:
                print(f"{time.strftime('%H:%M')} share unreachable ({exc.__class__.__name__}); still trying", flush=True)
            down = True
        if not a.follow:
            return 0
        time.sleep(a.every)


# ---------------------------------------------------------------- rank-list device scheduler (user, 2026-11-08)
# Entries in <queue>\devices\<device>.json, served by a worker script that is not part of this repo (one worker
# job per PC). Paths are stored relative to the share
# root, so each PC resolves them on its own drive letter.

DEV = CFG.get("device_defaults", {})  # default code / extras folders (relative to the share), name prefix to hide


def devices_dir():
    return QUEUE / "devices"


def share_rel(path):
    p = str(Path(path).absolute())
    for root in (DRIVE, *SERVERS):
        if p.lower().startswith(root.lower() + "\\"):
            return p[len(root) + 1:]
    sys.exit(f"{path}: not on the share ({DRIVE} or {UNC})")


def device_entries():
    out = []
    for p in devices_dir().glob("*.json"):
        try:
            out.append((p, json.loads(p.read_text(encoding="utf-8-sig"))))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda pe: (float(pe[1].get("rank", "inf")), pe[1]["name"]))


def write_entry(e):
    devices_dir().mkdir(parents=True, exist_ok=True)
    p = devices_dir() / f"{e['name']}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(e, indent=1))
    replace(tmp, p)


def device_add(a):
    names = {e["name"] for _, e in device_entries()}
    for k, sim in enumerate(a.sims):
        sim = Path(sim)
        if not (sim / "tag.txt").exists():
            sys.exit(f"{sim}: not a prepared device folder (no tag.txt)")
        if sim.name in names and not a.replace:
            sys.exit(f"{sim.name}: listed already (--replace to overwrite)")
        e = dict(name=sim.name, sim=share_rel(sim), code=share_rel(a.code), rank=a.rank + k * a.step, hmin=a.hmin,
                 initial=a.initial, until_pct=a.until_pct, max_passes=a.max_passes, solve=not a.no_solve,
                 ladder=False if a.ladder == "none" else a.ladder, extras=not a.no_extras,
                 extras_code=share_rel(a.extras_code), extras_out=share_rel(a.extras_out),
                 added=datetime.datetime.now().isoformat(timespec="seconds"), note=a.note or "")
        write_entry(e)
        print(f"added {e['name']} at rank {e['rank']:g} (ladder {e['ladder']}, extras {e['extras']})")
    print("a running worker picks these up at its next loop; with none running, submit "
          "the worker job")


def device_rank(a):
    p = devices_dir() / f"{a.name}.json"
    if not p.exists():
        sys.exit(f"{a.name}: not listed")
    e = json.loads(p.read_text(encoding="utf-8-sig"))
    old, e["rank"] = e.get("rank"), a.rank
    write_entry(e)
    print(f"{a.name}: rank {old} -> {a.rank:g}")


def device_remove(a):
    p = devices_dir() / f"{a.name}.json"
    if not p.exists():
        sys.exit(f"{a.name}: not listed")
    (devices_dir() / "removed").mkdir(exist_ok=True)
    os.replace(p, devices_dir() / "removed" / p.name)
    print(f"{a.name}: removed from the list (entry kept in devices\\removed)")


def device_list(_):
    for _, e in device_entries():
        sim = Path(DRIVE + "\\") / e["sim"]
        try:
            st = json.loads((sim / "STATE.json").read_text())
            state = f"{st['state']}" + (f" (pass {st['pass']})" if st.get("pass") is not None else "") + f" {st['host']} {st['since'][5:16]}"
        except (OSError, ValueError, KeyError):
            state = "-"
        flags = ",".join(f for f in ("HOLD.txt", "SCHEDULER_FAILED.txt", "NOISE_FAILED.txt", "LADDER_FAILED.txt",
                                     "EXTRAS_FAILED.txt") if (sim / f).exists())
        if not e.get("solve", True):
            flags += " (solved by another job)"
        print(f"{float(e['rank']):>8g}  {e['name'].removeprefix(DEV.get('name_prefix', '')):42s} {state} {flags}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", choices=HOSTS, default=HOSTS[0], help=f"sim PC (default {HOSTS[0]})")
    ap.add_argument("--lane", choices=("", "side"), default="", help=argparse.SUPPRESS)  # legacy side lane on sim3
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("busy").set_defaults(f=busy)
    s = sub.add_parser("submit")
    s.add_argument("--kind", choices=("tth", "bat"), required=True)
    s.add_argument("--workdir", required=True)
    s.add_argument("--input", default="settings_ix.json")
    s.add_argument("--bat")
    s.add_argument("--args", nargs="*")
    s.add_argument("--parallel", action="store_true", help="start as soon as the runner sees it, beside other jobs")
    s.add_argument("--rank", type=float, help="queue position, any real number (default: last)")
    s.add_argument("--note")
    s.add_argument("--hfss-project", help="optional AEDT project path for status details when a custom wrapper hides it")
    s.add_argument("--hfss-design", help="HFSS design name (with --hfss-project)")
    s.add_argument("--hfss-setup", help="HFSS setup name (with --hfss-project)")
    s.add_argument("--hfss-results", help="native design results directory, if not next to the project")
    s.set_defaults(f=submit)
    s = sub.add_parser("rank")
    s.add_argument("id")
    s.add_argument("rank", type=float)
    s.set_defaults(f=rank)
    sub.add_parser("start").set_defaults(f=start)
    s = sub.add_parser("status")
    s.add_argument("id", nargs="?")
    s.set_defaults(f=status)
    s = sub.add_parser("wait")
    s.add_argument("id")
    s.add_argument("--every", type=float, default=60)
    s.set_defaults(f=wait)
    s = sub.add_parser("events")
    s.add_argument("--follow", action="store_true", help="stream new events until stopped")
    s.add_argument("--every", type=float, default=20, help="poll interval, s (default 20)")
    s.add_argument("--hours", type=float, default=12, help="without --follow: jobs ended in the last N hours")
    s.add_argument("--tail", type=int, default=8, help="log lines shown for a failure (default 8)")
    s.set_defaults(f=events)
    d = sub.add_parser("device", help="the rank-list device scheduler's list (sim_queue\\devices)").add_subparsers(
        dest="dcmd", required=True)
    s = d.add_parser("add", help="list device folders, the first at --rank, the next at rank + --step ...")
    s.add_argument("sims", nargs="+")
    s.add_argument("--rank", type=float, required=True)
    s.add_argument("--step", type=float, default=1.0)
    s.add_argument("--code", default=DRIVE + "\\" + DEV.get("code", ""))
    s.add_argument("--hmin", type=float, default=0.1)
    s.add_argument("--initial", nargs="+", default=["grow:0.2"])
    s.add_argument("--until-pct", type=float, default=0.5)
    s.add_argument("--max-passes", type=int, default=10)
    s.add_argument("--ladder", choices=("reduced", "full", "none"), default="reduced",
                   help="none: the ladder is done by another job")
    s.add_argument("--no-extras", action="store_true", help="the extras are done by another job")
    s.add_argument("--no-solve", action="store_true",
                   help="solved by another job: the solving worker leaves it alone, the noise worker still takes it")
    s.add_argument("--extras-code", default=DRIVE + "\\" + DEV.get("extras_code", ""))
    s.add_argument("--extras-out", default=DRIVE + "\\" + DEV.get("extras_out", ""))
    s.add_argument("--replace", action="store_true")
    s.add_argument("--note")
    s.set_defaults(f=device_add)
    s = d.add_parser("rank")
    s.add_argument("name")
    s.add_argument("rank", type=float)
    s.set_defaults(f=device_rank)
    s = d.add_parser("remove")
    s.add_argument("name")
    s.set_defaults(f=device_remove)
    d.add_parser("list").set_defaults(f=device_list)
    a = ap.parse_args()
    global HOST, LANE
    HOST, LANE = a.host, a.lane
    sys.exit(a.f(a))


if __name__ == "__main__":
    main()
