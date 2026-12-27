"""Read-only HFSS details for SimulationRunner jobs, without opening AEDT.

Discover adjacent chain/job manifests, explicit job['hfss'] metadata, or ordinary
AEDT batch arguments. Read native convergence/profile metadata only, never fields.
"""
import ntpath
import re
import time
from datetime import datetime
from pathlib import Path

NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eEdD][-+]?\d+)?"
PROJECT_KEYS = ("project_file", "project_path", "aedt_project", "aedt_file", "project")
MANIFEST_NAMES = ("chain.json", "job.json", "manifest.json", "hfss.json", "preparation.json",
                  "solver_status.json", "native_status.json")
ENDED = ("finished", "FAILED", "stopped")


def text(path, limit=4 * 1024 * 1024, end=False):
    """The file's first LIMIT bytes, or its last ones (end=True: a log's newest pass is at the end). Readers are
    closed immediately: AEDT renames its versioned files when saving."""
    try:
        with Path(path).open("rb") as stream:
            mark = stream.read(2)
            size = stream.seek(0, 2)
            stream.seek(max(0, size - limit) // 2 * 2 if end else 0)
            raw = stream.read(limit + 1 if end else limit)
    except OSError:
        return ""
    code = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}.get(mark, "utf-8")
    return raw.decode(code, errors="replace").lstrip("\ufeff")


def date(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def resolve(value, base, local):
    value = str(value).replace("%~dp0", str(base) + "/")
    path = local(value)
    return path if ntpath.isabs(str(path)) or path.is_absolute() else base / path


def project_of(meta):
    return next((meta[k] for k in PROJECT_KEYS if isinstance(meta.get(k), str)
                 and meta[k].lower().endswith(".aedt")), None)


def discover(job, local, load):
    """Bounded manifest traversal; no project-specific paths or design names."""
    work = local(job["workdir"])
    todo = [(job, work, False)]
    todo += [(work / name, work, False) for name in MANIFEST_NAMES]
    for arg in job.get("args") or []:
        if isinstance(arg, str) and arg.lower().endswith(".json"):
            todo.append((resolve(arg, work, local), work, False))
    scripts = [resolve(job["bat"], work, local)] if job.get("bat") else []
    # Read declared launcher text to find quoted project/manifest paths, not code execution.
    for script in scripts:
        source = text(script, 65536)
        for match in re.finditer(r'''["']([^"'\r\n]+\.(?:aedt|json))["']''', source, re.I):
            p = resolve(match[1], script.parent, local)
            todo.append(({"project_file": str(p)}, work, False) if p.suffix.lower() == ".aedt" else (p, p.parent, False))
    # Native batch jobs may pass the project directly without a wrapper manifest.
    for arg in job.get("args") or []:
        if isinstance(arg, str) and arg.lower().endswith(".aedt"):
            todo.append(({"project_file": str(resolve(arg, work, local))}, work, False))
    seen, candidates = set(), []
    while todo and len(seen) < 64:
        item, base, scoped = todo.pop(0)
        if isinstance(item, Path):
            key = str(item).lower()
            if key in seen:
                continue
            seen.add(key)
            meta = load(item)
            base = item.parent
        else:
            meta = item
        if not isinstance(meta, dict):
            continue
        if isinstance(meta.get("hfss"), dict):
            todo.insert(0, (meta["hfss"], base, False))
        refs = meta.get("stage_manifests") or meta.get("jobs") or []
        if isinstance(refs, list) and refs:
            for ref in refs:
                if isinstance(ref, str) and ref.lower().endswith(".json"):
                    p = resolve(ref, base, local)
                    todo.append((p, p.parent, True))
                elif isinstance(ref, dict) and ref.get("manifest"):
                    p = resolve(ref["manifest"], base, local)
                    todo.append((p, p.parent, True))
                elif isinstance(ref, dict):
                    todo.append((ref, base, True))
            continue  # Parent chains can carry an unrelated inherited design name.
        project = project_of(meta)
        if project:
            candidates.append(dict(meta, _base=base, _scoped=scoped, _project=resolve(project, base, local)))
    # The only AEDT file of the folder, if the launcher runs HFSS (a noise or plotting job can sit beside a project).
    if not candidates and any(re.search(r"ansysedt|hfss|aedt", text(s, 65536), re.I) for s in scripts):
        projects = list(work.glob("*.aedt"))
        if len(projects) == 1:
            candidates.append(dict(_project=projects[0], _base=work, _scoped=False))
    scoped = [m for m in candidates if m["_scoped"]]
    if scoped:
        candidates = scoped
    # Prefer the complete job record over duplicate project-only/status records.
    merged = {}
    for meta in sorted(candidates, key=lambda m: bool(m.get("design") or m.get("selector"))):
        selector = str(meta.get("selector") or "").split(":")
        design = meta.get("design") or meta.get("design_name") or (selector[0] if len(selector) > 1 else "")
        meta["_design"] = design
        key = (str(meta["_project"]).lower(), str(design), str(meta.get("stage") or ""))
        merged[key] = dict(merged.get(key, {}), **meta)
    detailed = {str(m["_project"]).lower() for m in merged.values() if m["_design"]}
    return [m for m in merged.values() if m["_design"] or str(m["_project"]).lower() not in detailed]


def newest(paths):
    def stamp(p):
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return 0
    return max(paths, key=stamp, default=None)


def convergence(source):
    """Return last measured adaptive delta, its pass and units, never a target."""
    out = {}
    flag = re.search(r"IsConverged\s*=\s*(true|false)", source, re.I)
    if flag:
        out["converged"] = flag[1].lower() == "true"
    passes = re.findall(r"PassNo\s*=\s*(\d+)", source)
    if passes:
        out["n"] = int(passes[-1])
    pattern = r"MaxDelta(Freq(?:uency)?|S)\s*\(\s*(" + NUMBER + r")"
    matches = list(re.finditer(pattern, source, re.I))
    if matches:
        match = matches[-1]
        prior = re.findall(r"PassNo\s*=\s*(\d+)", source[:match.start()])
        out.update(delta=float(match[2].replace("D", "e").replace("d", "e")),
                   metric="f %" if match[1].lower().startswith("freq") else "S",
                   delta_pass=int(prior[-1]) if prior else None)
    return out


def native_details(folder):
    """Newest variation's native files only; do not mix it with an older seed."""
    if not folder.is_dir():
        return {}
    profiles = list(folder.glob("*.profile"))
    convs = [p for p in folder.iterdir() if p.is_file() and "conv" in p.suffix.lower()]
    latest = newest(profiles + convs)
    if latest is None:
        return {}
    stem = latest.stem
    conv = newest([p for p in convs if p.stem == stem])
    profile = newest([p for p in profiles if p.stem == stem])
    out = convergence(text(conv, end=True)) if conv else {}
    body = text(profile, end=True) if profile else ""
    passes = re.findall(r"Name\s*=\s*'Adaptive Pass\s+(\d+)'", body, re.I)
    if passes:
        out["n"] = max(out.get("n", 0), int(passes[-1]))
    if "delta" not in out:
        pattern = r"Max Delta\s*(Freq(?:uency)?\.?\s*%?|S)\s*\\?'\s*,\s*(" + NUMBER + r")"
        matches = list(re.finditer(pattern, body, re.I))
        if matches:
            match = matches[-1]
            prior = re.findall(r"Name\s*=\s*'Adaptive Pass\s+(\d+)'", body[:match.start()], re.I)
            out.update(delta=float(match[2]), metric="S" if match[1].lower() == "s" else "f %",
                       delta_pass=int(prior[-1]) if prior else None)
    out["source"] = str(conv or profile)
    # Renamed versions can give profile and convergence different stems. Keep the
    # selected variation isolated rather than reporting another version's delta.
    return out


def written(path):
    """When a file was last written (seconds), 0 if AEDT has just renamed or removed it."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


def state_name(raw):
    """A stage's own state in the status page's words, "" if it has none."""
    raw = str(raw or "").strip()
    if raw.lower().startswith(("fail", "error")):
        return "FAILED"
    return {"done": "finished", "cancelled": "stopped"}.get(raw, raw.replace("_", " "))


def hfss_rows(job, local, load):
    """One row per design / stage of a job: name, stage, project, now, start and end (end only once it is over), and the
    pass and delta from native_details."""
    rows = []
    over = {"done": "finished", "failed": "FAILED"}.get(job["where"])  # how the whole job ended, None if it has not
    for meta in discover(job, local, load):
        project, base = meta["_project"], meta["_base"]
        state = load(base / "native_status.json") or load(base / "solver_status.json") or {}
        if not isinstance(state, dict):
            state = {}
        design = meta["_design"]
        explicit = meta.get("design_results") or meta.get("results_dir")
        result_root = Path(str(project) + "results")
        folders = [resolve(explicit, base, local)] if isinstance(explicit, str) else \
            [result_root / (design + ".results")] if design else list(result_root.glob("*.results"))
        if not folders:
            folders = [None]
        queued = job["where"] == "pending" or not state and meta["_scoped"] and job["where"] == "running"
        own = state_name(state.get("state"))
        ended = own in ENDED
        now = "queued" if queued else own if ended else over or own or "running"
        start = date(state.get("solve_started") or state.get("started")) or job.get("start")
        end = (date(state.get("updated")) if ended else None) or job.get("end") if now in ENDED else None
        for folder in folders:
            details = native_details(folder) if folder and not queued else {}
            step = now
            progress = load(base / "progress_live.json") or {}
            if now == "solving" and isinstance(progress, dict) and progress.get("hf3d") == [] and folder:
                recent = newest([p for p in folder.iterdir() if p.is_dir()] if folder.is_dir() else [])
                if recent and any(time.time() - written(p) < 120 for p in recent.glob("fields.*x")):
                    step = "saving fields"
            rows.append(dict(name=design or (folder.name.removesuffix(".results") if folder else project.stem),
                             stage=meta.get("stage", ""), project=str(project), now=step,
                             start=None if queued else start, end=end, **details))
    return rows


def current_rows(rows, keep, now):
    """The rows to show, of rows in the order their jobs were submitted: without those that ended more than KEEP ago,
    and without an ended one whose design was launched again later."""
    out, later = [], set()
    for row in reversed(rows):
        key = row["project"].lower(), row["name"].lower()
        ended = row["now"] in ENDED
        if not ended or key not in later and (row["end"] is None or now - row["end"] <= keep):
            out.append(row)
        later.add(key)
    return out[::-1]
