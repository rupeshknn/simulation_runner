r"""
Live view of the jobs the SimulationRunner is running on the sim PCs, read from the queue folders on the share (no
SSH): one row per running job with its elapsed time and a progress bar, plus pending counts and the last few finished
jobs. "Running" means the job's manifest is in running\ (the runner moves it there when it starts the job and on to
done\ or failed\ when it ends), so only runner-launched jobs appear; a job whose output hasn't changed for over an
hour while the tracker watched is flagged (a reboot mid-job would leave its manifest behind). A job shows progress when its output prints "[k/N]" (e.g. "[3/38] design..."); other jobs show elapsed time and
their last output line. Refreshes in place every few seconds; Ctrl+C to quit.
Usage (needs rich): python sim_track.py   (or double-click track.bat)
"""
import base64
import json
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from rich.console import Group
from rich.live import Live
from rich.text import Text

from sim_queue import HOSTS, QUEUE

QUEUES = {h: QUEUE if h == HOSTS[0] else QUEUE / h for h in HOSTS}
REFRESH_S = 5
FRACTION = re.compile(r"\[(\d+)/(\d+)\]")
SEEN = {}  # job id -> (log signature, time it last changed), for the silence flag

# machine load over ssh (aliases in ~/.ssh/config), every STATS_S in a background thread
STATS_S = 15
SIM_PROGRAMS = {"python", "tth", "inductex", "gmsh", "powershell", "cmd"}
HOG_MB = 2048  # a non-simulation program above this is highlighted
PS = r"""
$os = Get-CimInstance Win32_OperatingSystem
$cpu = (Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
$top = Get-Process | Group-Object ProcessName | ForEach-Object {
    [pscustomobject]@{ name = $_.Name; mb = [int](($_.Group | Measure-Object WorkingSet64 -Sum).Sum / 1MB) } } |
    Sort-Object mb -Descending | Select-Object -First 5
$sims = @(Get-Process tth, inductex, gmsh, python -ErrorAction SilentlyContinue | ForEach-Object {
    [pscustomobject]@{ name = $_.Name; mb = [int]($_.WorkingSet64 / 1MB)
                       start = $(if ($_.StartTime) { $_.StartTime.ToString('MM-dd HH:mm') } else { '' }) } })
[pscustomobject]@{ cpu = $cpu; total_mb = [int]($os.TotalVisibleMemorySize / 1024)
                   free_mb = [int]($os.FreePhysicalMemory / 1024); top = $top; sims = $sims } |
    ConvertTo-Json -Compress -Depth 3
"""
STATS = {}  # host -> dict, or {"error": ...}


def poll_stats():
    cmd = "powershell -NoProfile -EncodedCommand " + base64.b64encode(PS.encode("utf-16-le")).decode()
    while True:
        for host in HOSTS:
            try:
                r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, cmd],
                                   capture_output=True, text=True, timeout=60)
                STATS[host] = dict(json.loads(r.stdout), t=time.time())
            except Exception as e:
                STATS[host] = {"error": f"{type(e).__name__}", "t": time.time()}
        time.sleep(STATS_S)


def bar(done, total, width=18):
    """Fixed-width bar as text, so rows stay one line in a narrow terminal."""
    n = int(round(width * min(max(done / total, 0), 1))) if total else 0
    return Text("━" * n, style="green") + Text("━" * (width - n), style="grey30")


def machines():
    rows = []
    for host in HOSTS:
        s = STATS.get(host)
        if not s or "error" in s:
            msg = "connecting..." if not s else f"ssh failed ({s['error']})"
            rows.append(Text(f"{host}  {msg}", style="dim" if not s else "red"))
            continue
        used, total, cpu = s["total_mb"] - s["free_mb"], s["total_mb"], s["cpu"] or 0
        line = Text(f"{host}  cpu ", style="bold") + bar(cpu, 100, 12) + Text(f" {cpu:3.0f}%   ram ")
        line += bar(used, total, 12) + Text(f" {used / 1024:.0f}/{total / 1024:.0f} GB")
        top = s["top"] if isinstance(s["top"], list) else [s["top"]]
        parts = [Text(f"{p['name']} {p['mb'] / 1024:.1f}G",
                      style="bold yellow" if p["name"].lower() not in SIM_PROGRAMS and p["mb"] > HOG_MB else "dim")
                 for p in top]
        rows += [line, Text("      top ram  ", style="dim") + Text("  ").join(parts)]
        # every simulation program running on the PC, runner-launched or started by hand
        sims = s.get("sims") or []
        sims = sims if isinstance(sims, list) else [sims]
        progs = [Text(f"{p['name']} {p['mb'] / 1024:.1f}G since {p['start']}", style="cyan") for p in
                 sorted(sims, key=lambda p: -p["mb"])]
        rows.append(Text("      running  ", style="dim") + (Text("  ").join(progs) if progs else Text("no sim programs", style="dim")))
    return Group(*rows)


def tail(path, nbytes=65536):
    """Last lines of a job log (UTF-16 from the runner, or plain text)."""
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - nbytes) & ~1)
            raw = f.read()
    except OSError:
        return []
    utf16 = raw.count(b"\x00") > len(raw) // 4
    text = raw.decode("utf-16-le" if utf16 else "utf-8", errors="ignore").lstrip("\ufeff")
    return [l.strip() for l in text.splitlines() if l.strip()]


def started(status, manifest):
    try:
        s = json.loads(status.read_text(encoding="utf-8-sig"))["start"]
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s)).timestamp()
    except Exception:
        return manifest.stat().st_mtime


def hms(seconds):
    h, rem = divmod(int(seconds), 3600)
    return f"{h:d}:{rem // 60:02d}:{rem % 60:02d}"


def job_name(manifest):
    """Short, readable name: the bat (or tth input) and the workdir's last folder."""
    try:
        j = json.loads(manifest.read_text(encoding="utf-8-sig"))
        what = j.get("bat") or f"tth {j.get('input', '')}"
        par = "  (parallel)" if j.get("mode") == "parallel" else ""
        return f"{what} in {j['workdir'].rstrip(chr(92)).split(chr(92))[-1]}{par}"
    except Exception:
        return manifest.stem


def view():
    rows, pending, finished = [], [], []
    for host, q in QUEUES.items():
        if not q.exists():
            continue
        for m in sorted((q / "running").glob("*.json")):
            lines = tail(q / "logs" / f"{m.stem}.stdout.txt")
            frac = next((FRACTION.search(l) for l in reversed(lines) if FRACTION.search(l)), None)
            line = Text(f"{host:9s} ", style="bold") + Text(hms(time.time() - started(q / "status" / m.name, m)) + "  ")
            if frac:
                k, n = int(frac.group(1)), int(frac.group(2))
                line += bar(k - 1, n) + Text(f" {k}/{n}  ")
            line += Text(job_name(m), style="cyan")
            # the share doesn't update a log's mtime while the runner holds it open, so watch its content instead
            sig = (len(lines), lines[-1] if lines else "")
            if SEEN.get(m.stem, (None,))[0] != sig:
                SEEN[m.stem] = (sig, time.time())
            quiet = time.time() - SEEN[m.stem][1]
            out = Text("          ") + Text(lines[-1] if lines else "", style="dim")
            if quiet > 3600:  # a job killed by a reboot leaves its manifest in running\: flag silence
                out = Text(f"          no output for {hms(quiet)}", style="yellow")
            out.no_wrap, out.overflow = True, "ellipsis"
            rows += [line, out]
        n_pending = len(list((q / "pending").glob("*.json")))
        if n_pending:
            pending.append(f"{host}: {n_pending}")
        for state in ("done", "failed"):
            finished += [(p.stat().st_mtime, host, p, state) for p in (q / state).glob("*.json")]
    if not rows:
        rows = [Text("nothing running", style="dim")]
    recent = [Text(f"{datetime.fromtimestamp(t):%m-%d %H:%M}  {host:9s} ", style="dim") +
              Text(state, style="green" if state == "done" else "red") + Text(f"  {job_name(p)}", style="dim")
              for t, host, p, state in sorted(finished, key=lambda r: r[0])[-4:]]
    head = Text(f"jobs  {datetime.now():%H:%M:%S}   pending: {', '.join(pending) or 'none'}", style="bold")
    lines = [machines(), Text(""), head, *rows, Text(""), Text("recently finished", style="bold"), *recent]
    for t in [*lines[0].renderables, *lines[1:]]:  # one screen line each: truncate, never wrap
        t.no_wrap, t.overflow = True, "ellipsis"
    return Group(*lines)


def main():
    threading.Thread(target=poll_stats, daemon=True).start()
    with Live(view(), refresh_per_second=1, screen=False) as live:
        while True:
            time.sleep(REFRESH_S)
            live.update(view())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
