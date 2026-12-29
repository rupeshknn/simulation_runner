# Simulation runner

Run jobs on Windows simulation PCs from a laptop, without remote desktop. Jobs, their queue and their results live on a
network share that the laptop and all PCs see; SSH is only used to start the runner.

```
laptop ──ssh (key)──▶ sim PC(s)
   │                     │
   └── Z: ───────────────┴── \\server\share
        queue folders, job inputs and results all live on the share
```

- `Run-Simulation.ps1` runs on each sim PC and works through that PC's queue.
- `sim_queue.py` runs on the laptop: submit, start, status, wait, events.
- `sim_track.py` is a live view of the running jobs and the PCs' load.
- `sim_status.py` (`status.bat`) prints one table per PC with a row per device: pass, step, noise and its last change.
  Finished and failed jobs stay for 24 hours, or until they are launched again.
- HFSS jobs have a separate table showing each design/stage, state, run time, adaptive pass, latest measured delta and full
  AEDT project path. Eigenmode frequency changes are labelled `% (f)`; driven scattering changes are dimensionless `(S)`.
  A dash means no measured delta is available, including queued or first-pass jobs; it is never filled with the target.

### HFSS status discovery

The status dashboard reads the runner job and adjacent `chain.json` / `job.json` manifests, including serial
`stage_manifests` and `jobs[].manifest` references. It also recognizes an AEDT project passed directly to a batch file,
quoted in that batch file, or the only AEDT project in the job folder if the batch file runs HFSS. It does not depend on
folder names, design names or the HFSS solution type. Adaptive eigenmode and driven results are read from native convergence/profile
metadata in `.aedtresults`; field vectors and the physical project are not opened. Readers are closed immediately.
The newest result version/variation is selected without substituting an older variation's convergence. Sweeps can show
the last adaptive delta when one exists; a discrete sweep itself need not have an adaptive convergence delta.

For custom launchers that hide their project in arbitrary code or on a host-local disk, supply explicit metadata:

```bash
python sim_queue.py --host sim3 submit --kind bat --workdir "Z:/.../run" --bat run.bat --hfss-project "Z:/.../model.aedt" --hfss-design MyDesign --hfss-setup MySetup
```

`--hfss-results` optionally identifies a nonstandard native design-results directory. The equivalent manifest field is
`"hfss": {"project_file": "...aedt", "design": "MyDesign", "setup": "MySetup"}`. This metadata is informational;
it does not change the launch, solver, queue order, settings or physical model. Host-local results unavailable to the
laptop show the path and an unknown delta. The dashboard never launches AEDT to obtain status.

A job is a `.bat` file in a folder on the share, or a TetraHenry input (`tth -i <input>`).

## Setup

1. Copy `config.example.json` to `config.json` (gitignored) and fill it in:

   | key | what |
   |---|---|
   | `share` | the share as `\\server\share`, with the server name the sim PCs hold credentials for |
   | `share_aliases` | other names of the same share (the laptop may resolve the drive to another server name) |
   | `drive` | the drive letter the share is mapped to, e.g. `Z:` |
   | `owner` | your name; appended to the title of every window the runner opens: `SIM JOB <id> (<owner>)` (optional) |
   | `queue` | the queue folder, relative to the share |
   | `hosts` | ssh aliases of the sim PCs; the first one uses the queue folder itself, the others a subfolder with their name |
   | `device_defaults` | optional, only for the `device` commands |

2. Laptop: give every sim PC an alias in `~/.ssh/config`, with key login. A PC that can't be reached directly can go through
   another one (`ProxyJump`). `sim_queue.py` needs only the standard library, `sim_track.py` needs `rich`.
3. Each sim PC (OpenSSH server on): copy the runner, its settings and the task script into one folder, then register the
   scheduled task once, as the user whose desktop session has the share:
   ```bash
   scp Run-Simulation.ps1 register_task.ps1 config.json sim2:C:/Users/USER/SimulationRunner/
   ssh sim2 "powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\USER\SimulationRunner\register_task.ps1 -Queue sim2"
   ```
   Leave out `-Queue` for the first host. Later updates are just the `scp`. Copying the script while a runner runs is
   safe: PowerShell reads it once at start, so the new version applies from the runner's next start.
4. Check an install with `selftest.bat`: copy it to a folder on the share and submit it as a bat job. It reports what the
   desktop session can see and that a `pause` doesn't hang.

**Why a scheduled task:** an SSH session has no credentials for the share. The task runs the runner in the user's desktop
session, which has them. So that user must stay logged in: disconnecting a remote desktop window is fine, signing out is
not. No passwords are stored anywhere.

## Commands (laptop)

```bash
python sim_queue.py --host sim2 busy                       # what's running on the PC
python sim_queue.py --host sim2 submit --kind bat --workdir "Z:/.../folder" --bat run.bat
python sim_queue.py --host sim2 submit --kind bat --workdir "Z:/.../folder" --bat run.bat --args A B --parallel
python sim_queue.py --host sim2 submit --kind bat --workdir "Z:/.../folder" --bat run.bat --rank 2.5
python sim_queue.py --host sim2 rank ID 1.5                # re-rank a pending job
python sim_queue.py --host sim2 start                      # start the runner (does nothing if it is running)
python sim_queue.py --host sim2 status [ID]                # queue counts and pending jobs in run order, or one job
python sim_queue.py --host sim2 wait ID
python sim_queue.py events --follow                        # one line per job start / finish / failure, on all PCs
```
Without `--host`, the first host of `config.json`. Use forward slashes in drive paths. `submit` only writes the job file;
nothing runs until a runner is started or one is already running. The `device` commands maintain a list for a separate
scheduler that isn't part of this repo.

**Tracker:** double-click `track.bat` (it expects a conda env named `gds` with `rich`; edit the path there) or run
`python sim_track.py`. It shows each PC's CPU, RAM and biggest programs, and for each running job the elapsed time, its
latest output line and a progress bar when the job prints `[k/N]`. A job whose output hasn't changed for an hour is
flagged.

## How a job runs

1. `submit` writes a manifest to `pending\`, as `.tmp` and then renamed, so a half-written one is never picked up.
2. The runner checks `pending\` every 10 s.
   - **Queued** jobs (the default) run one at a time in order of their **rank**, lowest first. A rank is any real number,
     so a job can always go between two others. Without `--rank` a job goes last.
   - **Parallel** jobs start as soon as they are seen, beside whatever is running.

   It exits when nothing is pending or running.
3. Each job gets its own visible console window titled `SIM JOB <id> (<owner>)`, so anyone at the PC sees that a
   simulation is running and whose it is. If the job sets a title of its own, `(<owner>)` is appended to it. Its stdin is an empty file, so a `pause` can't hang it. Args arrive quoted: read them as `%~1`, `%~2`. End a
   bat with `exit /b`, not `exit`.
4. Output goes to the console, to `logs\<id>.stdout.txt` on the share and to a local copy next to the runner. Lines the
   share refuses are kept and written when it is back.
5. The manifest moves `pending\` → `running\` → `done\` (exit code 0) or `failed\`. `status\<id>.json` holds the state,
   start and end times, exit code and any runner error. The runner's own log is `runner.log`, next to the script.

A bat can post its own progress; `events` shows it:
```bat
if defined SIM_EVENTS >>"%SIM_EVENTS%" echo %date% %time:~0,8% %SIM_JOB_ID% solve done
```

## When the share misbehaves

A network share can refuse a rename now and then ("Access to the path is denied", gone within half a second). In Windows
PowerShell 5.1, `Move-Item -Force` onto an existing file is a rename, a delete and a second rename, so one refusal can lose
the old file. Therefore:

- Status files are written in place, without a temporary file or a rename.
- Moving a manifest is tried 3 times, 5 s apart. If that fails, the runner notes it in `runner.log` and `events.log` and
  goes on with the other jobs. A job it could not claim stays in `pending\` until the next runner start. The manifest of a
  job that has ended stays in `running\`, with a correct status file; move it by hand.
- If the queue can't be read, the runner tries again at every poll.

## Files

| file | where it runs | what |
|---|---|---|
| `Run-Simulation.ps1` | sim PC | the runner |
| `register_task.ps1` | sim PC | (re)creates the `SimulationRunner` task |
| `config.json` | both | site settings (gitignored; see `config.example.json`) |
| `sim_queue.py` | laptop | submit / start / status / wait / events |
| `sim_track.py`, `track.bat` | laptop | live tracker |
| `selftest.bat` | sim PC, as a job | install check |
