r"""
Status tables of the simulations on the sim PCs: one table per PC, one row per device (or per job without a device
list), read from the queue and device folders on the share. Above them, in red, any program the runner did not start
that uses more than 15 GB of RAM on a sim PC (asked over SSH). Nothing is written.

    python sim_status.py               print the tables once
    python sim_status.py --watch [M]   keep them on screen, updated every M minutes (default 10), until Ctrl+C
                                       (status.bat does this)
    python sim_status.py --all         also what finished or failed more than a day ago

Finished and failed ones stay in the tables for 24 hours, or until they are launched again. HFSS jobs have a table of
their own, one row per design: pass and last change from HFSS's own result files (sim_hfss_status.py).

Columns
    Pass         the pass being worked on; before a device starts, blank
    Type         start = pass 0 on the first mesh, grow = remesh that refines and coarsens, refine = refine only
                 (the check that a stable result holds)
    Now, Since   the current step and how long ago it began (blank once finished); "checks left" = ladder and
                 extras to do
    Total        time the device's tasks have run so far (meshing, solves, noise, ladder, extras), without any waiting;
                 blank for devices whose first solve was before the workers recorded this (RUNTIME.csv);
                 for HFSS and for jobs without a device list, how long the job has run
    Noise, Tets  latest computed noise (uPhi0/rtHz at 1 Hz), the pass it belongs to and that pass's mesh size
    d noise, d I  its change and that of the loop current from the pass before, in %; green when under the device's
                 convergence limit
Devices come from the scheduler's device lists: sim_queue\devices (first PC in config.json) and any folder of device
entries that a job is given as its argument (that job's PC). Needs rich.
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

try:
    import msvcrt
except ImportError:  # not Windows: no scrolling with the keys
    msvcrt = None

from rich import box
from rich.console import Console, Group
from rich.table import Table
from rich.text import Text

from sim_queue import DEV, DRIVE, HOSTS, QUEUE, SERVERS, read_log
from sim_hfss_status import current_rows, hfss_rows

KEEP = timedelta(hours=24)  # finished and failed ones leave the tables after this
RECENT = timedelta(days=3)  # held, stopped and waiting devices after this; with --all, also how far back jobs go
FOREIGN_GB = 15  # a program not started by the runner gets a warning above this (its processes together)
PROGRAMS = {"hf3d": "hfss", "hfsscomengine": "hfss"}
# every process not started by the runner, by program: a process is the runner's if the runner is among its ancestors
# (a parent younger than its child is a reused process id, not the parent); cpu over 2 s, in % of the whole PC
FOREIGN = r"""
$a = @(Get-CimInstance Win32_Process); $t = Get-Date
Start-Sleep 2
$b = @(Get-CimInstance Win32_Process); $dt = ((Get-Date) - $t).TotalSeconds
$old = @{}; foreach ($p in $a) { $old[$p.ProcessId] = $p }
$now = @{}; foreach ($p in $b) { $now[$p.ProcessId] = $p }
$n = [Environment]::ProcessorCount
$out = foreach ($p in $b) {
    $q = $p; $ours = $false
    for ($i = 0; $i -lt 40 -and $q; $i++) {
        if ("$($q.CommandLine)" -like '*Run-Simulation.ps1*') { $ours = $true; break }
        $up = $now[$q.ParentProcessId]
        if ($up -and ($up.ProcessId -eq $q.ProcessId -or $up.CreationDate -gt $q.CreationDate)) { $up = $null }
        $q = $up
    }
    $o = $old[$p.ProcessId]; $cpu = 0
    if ($o -and $o.CreationDate -eq $p.CreationDate) {
        $cpu = ($p.KernelModeTime + $p.UserModeTime - $o.KernelModeTime - $o.UserModeTime) / 1e5 / $dt / $n }
    if ($p.ProcessId -gt 4) { [pscustomobject]@{ name = $p.Name -replace '\.exe$'; ours = $ours; gb = $p.WorkingSetSize / 1GB; cpu = $cpu } }
}
ConvertTo-Json -Compress @($out | Group-Object name, ours | ForEach-Object { [pscustomobject]@{
    name = $_.Group[0].name; ours = $_.Group[0].ours; gb = ($_.Group | Measure-Object gb -Sum).Sum
    cpu = ($_.Group | Measure-Object cpu -Sum).Sum } } | Where-Object { $_.gb -gt 0.2 })
"""
WORDS = {"solving": "cyan", "meshing": "cyan", "noise": "magenta", "waiting": "yellow", "ready": "yellow",
         "queued": "bright_black", "ladder": "blue", "extras": "blue", "finished": "green", "converged": "green",
         "FAILED": "bold red", "held": "red", "stopped": "red", "running": "cyan"}


def load(p):
    """A json file, or None if it is missing or being rewritten."""
    for _ in range(2):
        try:
            return json.loads(p.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            time.sleep(0.3)
    return None


def local(path):
    """A UNC path of the share as a path on this PC's drive letter."""
    for s in SERVERS:
        if path.lower().startswith(s.lower()):
            return Path(DRIVE + path[len(s):])
    return Path(path)


def ago(t):
    return "" if t is None else span((datetime.now() - t).total_seconds() / 60)


def span(minutes):
    m = max(0, int(minutes))
    return f"{m} min" if m < 60 else f"{m // 60}h {m % 60:02d}" if m < 2880 else f"{m // 1440} days"


# ---------------------------------------------------------------- jobs

def when(text):
    return datetime.fromisoformat(text[:19]) if text else None


def jobs(host, keep=KEEP):
    """The host's running and pending jobs, then the ones that ended within KEEP and were not launched again since."""
    q = QUEUE if host == HOSTS[0] else QUEUE / host
    out = []
    try:  # a job's status file was last written when it ended
        ended = {f.name for f in os.scandir(q / "status") if time.time() - f.stat().st_mtime < keep.total_seconds()}
    except OSError:
        ended = set()
    for where in ("running", "pending", "done", "failed"):
        for f in sorted((q / where).glob("*.json")):
            if where in ("done", "failed") and f.name not in ended:
                continue
            m = load(f)
            if m:
                st = (load(q / "status" / f.name) or {}) if where != "pending" else {}
                out.append(dict(m, where=where, q=q, start=when(st.get("start")), end=when(st.get("end"))))
    return without_relaunched(out)


def without_relaunched(js):
    """The jobs without the ended ones that were submitted again later (same folder, command and arguments)."""
    task = lambda j: (j["workdir"].lower(), j.get("bat"), j.get("input"), tuple(map(str, j.get("args") or [])))
    newest = {}
    for j in js:
        newest[task(j)] = max(newest.get(task(j), ""), j["id"])
    return [j for j in js if j["where"] in ("running", "pending") or j["id"] == newest[task(j)]]


def device_list(job):
    """The folder of device entries a job was given as an argument, if any."""
    for a in job.get("args") or []:
        d = local(job["workdir"]) / str(a)
        if d.is_dir() and any("sim" in (load(f) or {}) for f in list(d.glob("*.json"))[:1]):
            return d
    return None


# ---------------------------------------------------------------- one device

def noise_table(sim):
    """{pass: (total noise, loop current, tets)} from noise_vs_pass_offset1nm.csv."""
    try:
        lines = (sim / "noise_vs_pass_offset1nm.csv").read_text().splitlines()
    except OSError:
        return {}
    out = {}
    for ln in lines:
        c = [x.strip() for x in ln.split(",")]
        if c[0].isdigit() and len(c) > 3:
            out[int(c[0])] = (float(c[3]), float(c[2]), int(c[1]))
    return out


def runtime(sim):
    """Minutes the device's ended tasks ran (RUNTIME.csv, written by the workers), None if not recorded from pass 0 on."""
    try:
        rows = [ln.split(",") for ln in (sim / "RUNTIME.csv").read_text().splitlines()[1:]]
        return sum(float(c[5]) for c in rows) if any(c[:2] == ["solve", "0"] for c in rows) else None
    except (OSError, ValueError, IndexError):
        return None


def change(tab, n):
    """% change (noise, current) of pass n from pass n-1, or None."""
    if n not in tab or n - 1 not in tab:
        return None
    a, b = tab[n], tab[n - 1]
    return 100 * (a[0] - b[0]) / b[0], 100 * (a[1] - b[1]) / abs(b[1])


def pass_type(sim, n, tab, e):
    """start / grow / refine: read from the pass's folder, or by the scheduler's rule before that exists."""
    if n == 0:
        return "start"
    r = load(sim / f"adapt{n}" / "report.json")
    if r and r.get("strategy"):
        return r["strategy"]
    if n <= len(e.get("initial") or []):
        return str(e["initial"][n - 1]).split(":")[0]
    c = change(tab, n - 1)
    if c is None:
        return "grow"
    before = pass_type(sim, n - 1, tab, e)
    return "refine" if before != "refine" and max(map(abs, c)) < e.get("until_pct", 0.5) else "grow"


def solving_step(sim, n, since):
    """'meshing' until pass n's mesh has been written, then 'solving'."""
    mesh = sim / ("ix_shadow.msh" if n == 0 else f"ix{n}_shadow.msh")
    try:
        ready = (sim / f"adapt{n}" / "MESH_READY.json").exists()
        return "solving" if ready or mesh.stat().st_mtime >= since.timestamp() else "meshing"
    except OSError:
        return "meshing"


def device(e, job):
    """The row of one device entry: dict(name, pass, type, now, since, ...), or None if its folder is gone."""
    sim = Path(DRIVE + os.sep + e["sim"])
    try:
        files = {p.name for p in sim.iterdir()}
    except OSError:
        return None
    st = load(sim / "STATE.json") or {}
    since = datetime.fromisoformat(st["since"]) if st.get("since") else None
    tab = noise_table(sim)
    solved = [int(f[9:]) for f in files if re.fullmatch(r"output_ix\d+", f) and (sim / f / "COPIED.txt").exists()]
    last, state, n = max(solved, default=-1), st.get("state"), st.get("pass")
    live = job is not None and job["where"] == "running"
    limit = e.get("until_pct", 0.5)

    if "SCHEDULER_FAILED.txt" in files or "NOISE_FAILED.txt" in files:
        now, n = "FAILED", last if n is None else n
        since = datetime.fromtimestamp((sim / ("SCHEDULER_FAILED.txt" if "SCHEDULER_FAILED.txt" in files
                                               else "NOISE_FAILED.txt")).stat().st_mtime)
    elif "HOLD.txt" in files:
        now, n = "held", last
    elif state in ("ladder", "extras") and live:
        now, n = {"ladder": "ladder (grid + pad checks)", "extras": "extras (lead current + parts)"}[state], last
    elif "ADAPTIVE_DONE.txt" in files:
        extras = state == "extras_done" or not e.get("extras")
        failed = [k for k in ("LADDER", "EXTRAS") if f"{k}_FAILED.txt" in files]
        n = last
        now = f"FAILED: {failed[0].lower()}" if failed else "finished" if extras or not live and state is None \
            else "converged, checks left"
    elif state is None and last < 0:
        now, n = "queued", None
    elif not live:
        now, n = f"stopped (was: {state})", last if n is None else n
    elif state in ("solving", "meshing"):
        now = solving_step(sim, n, since) if state == "solving" else "meshing"
    elif state == "noise":
        now = "noise"
    else:  # between steps: what the next one needs
        need = [k for k in ((last,) if last < 1 else (last - 1, last)) if k not in tab]
        n = last
        if need and last >= len(e.get("initial") or []):
            now = f"waiting: noise p{' p'.join(map(str, need))}"
        else:
            now = "ready for next pass"
    k, total = max(tab, default=None), runtime(sim) if "RUNTIME.csv" in files else None
    if total is not None and live and since and state in ("solving", "meshing", "noise", "ladder", "extras"):
        total += (datetime.now() - since).total_seconds() / 60  # the task that is running now
    return dict(name=e["name"], n=n, type=pass_type(sim, n, tab, e) if n is not None and n >= 0 else "", now=now,
                since=since, total=total, k=k, noise=tab[k][0] if tab else None, change=change(tab, k) if tab else None,
                tets=tab[k][2] if tab else None, limit=limit, rank=e.get("rank", 0),
                old=since is not None and datetime.now() - since > (KEEP if now.startswith(("finished", "FAILED")) else RECENT))


def shorten(names):
    """(short names, what was left out): the configured prefix and what all the names share at both ends."""
    p = DEV.get("name_prefix", "")
    names = [n[len(p):] if p and n.startswith(p) else n for n in names]
    if len(names) < 2:
        return names, ""
    a = os.path.commonprefix(names)
    a = a[:a.rfind("_") + 1]
    z = os.path.commonprefix([n[len(a):][::-1] for n in names])[::-1]
    z = z[min((i for i in (z.find("x"), z.find("_")) if i >= 0), default=len(z)):]
    short = [n[len(a):len(n) - len(z)] for n in names]
    return (short, f"{a}…{z}") if a or z else (names, "")


# ---------------------------------------------------------------- tables

def job_step(job):
    """The step of a job without a device list, from the last lines of its log."""
    if job["where"] != "running":
        return {"pending": "queued", "done": "finished"}.get(job["where"], "FAILED")
    try:
        lines = [x.strip() for x in read_log(job["q"] / "logs" / f"{job['id']}.stdout.txt").splitlines() if x.strip()]
    except OSError:
        lines = []
    for ln in reversed(lines[-40:]):
        if re.search(r"grid_res|obs_pad|evaluating field|surface built|loaded \+ tree", ln):
            return "noise"
        if re.search(r"\btthc?\b|gmres|iteration", ln, re.I):
            return "solving"
    return "running"


def ran(row):
    """How long a job has run, or ran; blank before it starts."""
    return "" if row["start"] is None else span(((row["end"] or datetime.now()) - row["start"]).total_seconds() / 60)


def styled(now):
    return Text(now, style=next((s for w, s in WORDS.items() if now.startswith(w)), ""))


def percent(v, limit):
    return Text(f"{v:+.2f}", style="green" if abs(v) < limit else "yellow")


def hfss_table(rows):
    t = Table(box=box.ROUNDED, title="HFSS", title_justify="left", header_style="bold")
    for name, options in (("Design / stage", dict(overflow="fold", max_width=42)),
                          ("Now", dict(no_wrap=True)), ("Total", dict(justify="right", no_wrap=True)),
                          ("Pass", dict(justify="right")),
                          ("Last Δ", dict(no_wrap=True, justify="right")),
                          ("Project path", dict(overflow="fold", min_width=25))):
        t.add_column(name, **options)
    for row in rows:
        delta = "—"
        if row.get("delta") is not None:
            delta = f"{row['delta']:.5g}" + ("% (f)" if row["metric"] == "f %" else " (S)")
            if row.get("delta_pass") and row.get("delta_pass") != row.get("n"):
                delta += f" p{row['delta_pass']}"
        name = row["name"]
        if row["stage"] and row["stage"] not in name:
            name += "\n" + row["stage"]
        t.add_row(Text(name), styled(row["now"]), ran(row), str(row.get("n", "")), Text(delta), Text(row["project"]))
    t.caption = Text("Δf is percent frequency change; ΔS is dimensionless. Latest measured delta, not the target.", style="dim")
    return t


def host_table(host, main_entries, everything, pool):
    js = jobs(host, RECENT if everything else KEEP)
    t = Table(box=box.ROUNDED, title_justify="left", caption_justify="left", header_style="bold", expand=False, padding=(0, 1))
    for name, kw in (("Device", dict(overflow="fold")), ("Pass", dict(justify="right", no_wrap=True, min_width=4)), ("Type", dict(no_wrap=True, min_width=6)),
                     ("Now", dict(no_wrap=True)), ("Since", dict(justify="right", no_wrap=True)), ("Total", dict(justify="right", no_wrap=True)),
                     ("Noise", dict(justify="right", no_wrap=True)), ("Δ noise %", dict(justify="right", no_wrap=True)),
                     ("Δ I %", dict(justify="right", no_wrap=True)), ("Tets", dict(justify="right", no_wrap=True))):
        t.add_column(name, **kw)
    # one section per device list (its newest job) and one per other job, in the order they run
    lists, plain, hfss = {}, [], []
    for j in js:
        d = device_list(j)
        if d is None and host == HOSTS[0] and "worker" in j.get("bat", ""):
            d = "main"
        if d is None:
            try:
                details = hfss_rows(j, local, load)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):  # odd metadata: a plain row instead
                details = []
            if details:
                hfss.append((j["id"], details))
            else:
                plain.append(j)
        elif d not in lists or (j["where"] == "running", j["id"]) > (lists[d]["where"] == "running", lists[d]["id"]):
            lists[d] = j
    if host == HOSTS[0]:
        lists.setdefault("main", None)
    hfss = [row for _, rows in sorted(hfss, key=lambda x: x[0]) for row in rows]
    hfss = current_rows(hfss, RECENT if everything else KEEP, datetime.now())
    order = {"running": 0, "pending": 1}
    todo = [(order.get(j["where"], 2) if j else 3, j.get("rank", 0) if j else 0, d, j) for d, j in lists.items()]
    todo += [(order.get(j["where"], 2), j.get("rank", 0), None, j) for j in plain]
    counts = {}
    for _, _, d, j in sorted(todo, key=lambda x: x[:2]):
        if d is None:
            now = job_step(j)
            name = j.get("note") if j.get("args") and j.get("note") else local(j["workdir"]).name
            t.add_row(Text(name if len(name) <= 44 else name[:43] + "…"), "", "", styled(now), "", ran(j))
            counts[now.split()[0]] = counts.get(now.split()[0], 0) + 1
            continue
        es = main_entries if d == "main" else [x for x in map(load, d.glob("*.json")) if x and "sim" in x]
        rows = [r for r in pool.map(lambda e: device(e, j), es) if r]
        if not everything:
            rows = [r for r in rows if not (r["old"] or r["since"] is None and r["now"] == "finished")]
        if not rows:
            continue
        rows.sort(key=lambda r: r["rank"])
        short, left_out = shorten([r["name"] for r in rows])
        if left_out:
            t.caption = Text("\n".join(filter(None, [str(t.caption or ""), f"device names: {left_out}"])), style="dim")
        t.add_section()
        for r, name in zip(rows, short):
            c = r["change"]
            t.add_row(Text(name), "" if r["n"] is None or r["n"] < 0 else str(r["n"]), r["type"], styled(r["now"]),
                      "" if r["now"] == "finished" else ago(r["since"]), "" if r["total"] is None else span(r["total"]), "" if r["k"] is None else f"{r['noise']:.4f} p{r['k']}",
                      *(["", ""] if c is None else [percent(v, r["limit"]) for v in c]),
                      f"{r['tets'] / 1000:.0f}k" if r["tets"] else "")
            w = r["now"].split()[0].strip(",:")
            counts[w] = counts.get(w, 0) + 1
        t.add_section()
    run = [j for j in js if j["where"] == "running"]
    for row in hfss:
        word = row["now"].split()[0]
        counts[word] = counts.get(word, 0) + 1
    title = Text(f"{host.upper()}  ", style="bold")
    title.append("idle" if not run else f"job running for {ago(run[0]['start'])}" if len(run) == 1
                 else f"{len(run)} jobs running", style="not bold " + ("bright_black" if not run else "green"))
    if counts:
        title.append("   " + ", ".join(f"{v} {k}" for k, v in counts.items()), style="not bold dim")
    t.title = title
    t.columns = [c for c in t.columns if any(str(x) for x in c.cells)]  # columns with nothing in them yet
    if hfss:
        return Group(t if t.row_count else title, Text(""), hfss_table(hfss))
    return t if t.row_count else Group(title, Text("  nothing running or queued", style="dim"))


def programs(host):
    """[{name, ours, gb, cpu}] of the programs above 0.2 GB on a sim PC."""
    cmd = "powershell -NoProfile -EncodedCommand " + base64.b64encode(FOREIGN.encode("utf-16-le")).decode()
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, cmd], capture_output=True,
                       text=True, timeout=60, stdin=subprocess.DEVNULL)
    return json.loads(r.stdout)


def warnings(host):
    """Red lines for the programs on a sim PC that use a lot of RAM and that the runner did not start."""
    try:
        total = {}
        for p in programs(host):
            if not p["ours"]:
                name = PROGRAMS.get(p["name"].lower(), p["name"])
                gb, cpu = total.get(name, (0, 0))
                total[name] = gb + p["gb"], cpu + p["cpu"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return [Text(f"{host.upper()}: could not check for foreign programs", style="yellow")]
    return [Text(f"Warning: foreign {name} on {host.upper()} is using {gb:.0f} GB of RAM and {cpu:.0f}% CPU",
                 style="bold red") for name, (gb, cpu) in sorted(total.items(), key=lambda x: -x[1][0]) if gb > FOREIGN_GB]


def view(everything):
    with ThreadPoolExecutor(16) as devices, ThreadPoolExecutor(2 * len(HOSTS)) as pcs:
        foreign = pcs.map(warnings, sorted(HOSTS))
        mains = [x for x in devices.map(load, (QUEUE / "devices").glob("*.json")) if x and "sim" in x]
        tabs = list(pcs.map(lambda h: host_table(h, mains, everything, devices), sorted(HOSTS)))
        alerts = [w for ws in foreign for w in ws]
    out = alerts + [Text(f"Simulations at {datetime.now():%a %d %b %H:%M:%S}", style="bold")]
    for t in tabs:
        out += [Text(""), t]
    return Group(*out)


def watch(con, everything, wait):
    """The tables on a screen of their own, redrawn in place; the terminal's earlier text is back after Ctrl+C."""
    tables, problem, due, top, drawn, job = None, "", datetime.now(), 0, None, None
    out = sys.stdout
    with ThreadPoolExecutor(1) as pool:
        out.write("\x1b[?1049h\x1b[?25l")  # own screen, no cursor
        try:
            while True:
                if job is None and datetime.now() >= due:  # by the clock: updates soon after the laptop wakes up
                    job = pool.submit(view, everything)
                if job and job.done():
                    try:
                        tables, problem = job.result(), ""
                    except Exception as ex:  # the share is away for a moment: keep the last tables, try again next time
                        problem = f"update at {datetime.now():%H:%M} failed ({type(ex).__name__}), tables are older.  "
                    job, due = None, datetime.now() + wait
                with con.capture() as cap:
                    if tables:
                        con.print(tables)
                lines, room = cap.get().splitlines(), max(1, con.height - 1)
                last = max(0, len(lines) - room)
                top = min(max(0, top + keys(room)), last)
                foot = Text(problem, style="red").append(
                    "reading the share...  " if job else f"next update {due:%H:%M:%S}  ", style="dim")
                foot.append("Ctrl+C to quit", style="dim")
                if last:
                    foot.append(f"  arrow keys scroll ({top + 1}-{top + room} of {len(lines)} lines)", style="dim")
                foot.truncate(con.width - 1)
                with con.capture() as cap:
                    con.print(foot, end="")
                # each old line erased and written over (erasing after a full-width line would eat its last character)
                frame = "\x1b[H" + "".join(f"\x1b[K{x}\r\n" for x in lines[top:top + room]) + "\x1b[J" + cap.get()
                if (frame, con.size) != drawn:
                    out.write(frame)
                    out.flush()
                    drawn = frame, con.size
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            out.write("\x1b[?25h\x1b[?1049l")
            out.flush()
    if tables:
        con.print(tables)


def keys(page):
    """Lines to scroll by for the keys pressed since the last call."""
    move = 0
    while msvcrt and msvcrt.kbhit():
        if msvcrt.getwch() in "\x00\xe0":
            move += {"H": -1, "P": 1, "I": -page, "Q": page, "G": -10**6, "O": 10**6}.get(msvcrt.getwch(), 0)
    return move


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--watch", nargs="?", type=float, const=10, metavar="M")
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    os.system("")  # lets cmd windows understand colour and cursor codes
    con = Console()
    if not QUEUE.is_dir():
        raise SystemExit(f"can't reach the queue folder {QUEUE}: is the share connected?")
    if a.watch is None or not con.is_terminal:
        with con.status("reading the share..."):
            v = view(a.all)
        con.print(v)
        return
    watch(con, a.all, timedelta(minutes=max(0.1, a.watch)))


if __name__ == "__main__":
    main()
