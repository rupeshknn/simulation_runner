from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest

from sim_hfss_status import convergence, current_rows, hfss_rows, native_details


def load(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


class HfssStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.project = self.root / "arbitrary model.aedt"
        self.project.touch()
        self.job = dict(id="test", workdir=str(self.root), where="running", args=[], start=None)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) if isinstance(data, dict) else data, encoding="utf-8")

    def rows(self):
        return hfss_rows(self.job, Path, load)

    def test_serial_stages_ignore_wrong_parent_design_and_keep_pending_empty(self):
        self.write(self.root / "chain.json", dict(project_file=str(self.project), design="wrong inherited design",
                   stage_manifests=["a/job.json", "b/job.json"]))
        for stage in ["a", "b"]:
            self.write(self.root / stage / "job.json", dict(project_file=str(self.project), design=stage, stage=stage))
        self.write(self.root / "a/native_status.json", dict(state="done"))
        rows = self.rows()
        self.assertEqual([r["name"] for r in rows], ["a", "b"])
        self.assertEqual([r["now"] for r in rows], ["finished", "queued"])
        self.assertTrue(all("delta" not in r for r in rows))

    def test_explicit_metadata_does_not_require_a_special_wrapper(self):
        self.job["hfss"] = dict(project_file=str(self.project), design="Driven_Generic")
        row = self.rows()[0]
        self.assertEqual(row["name"], "Driven_Generic")
        self.assertEqual(row["now"], "running")
        self.assertEqual(row["project"], str(self.project))

    def test_pending_job_does_not_show_existing_seed_result(self):
        self.job.update(where="pending", hfss=dict(project_file=str(self.project), design="Q"))
        folder = Path(str(self.project) + "results") / "Q.results"
        self.write(folder / "DV1_S1_V0.EMConvData", "PassNo=8\nMaxDeltaFreq(0.002, 0)")
        row = self.rows()[0]
        self.assertEqual(row["now"], "queued")
        self.assertNotIn("delta", row)

    def test_new_first_pass_does_not_borrow_old_variation_delta(self):
        folder = self.root / "Q.results"
        old, new = folder / "DV1_S1_V0.EMConvData", folder / "DV2_S1_V0.EMConvData"
        self.write(old, "PassNo=8\nMaxDeltaFreq(0.002, 0)")
        self.write(new, "PassNo=1\nConvTarget='0.1'")
        os.utime(old, (10, 10)); os.utime(new, (20, 20))
        row = native_details(folder)
        self.assertEqual(row["n"], 1)
        self.assertNotIn("delta", row)

    def test_frequency_and_s_delta_keep_different_units(self):
        f = convergence("PassNo=4\nMaxDeltaFreq(3.884521e-1, 0)")
        s = convergence("PassNo=3\nMaxDeltaS(0.008, 0)")
        self.assertAlmostEqual(f["delta"], .3884521)
        self.assertEqual(f["metric"], "f %")
        self.assertEqual(s["metric"], "S")
        self.assertEqual(s["delta_pass"], 3)

    def test_driven_profile_fallback_and_next_pass(self):
        folder = self.root / "D.results"
        self.write(folder / "DV1_S1_V0.profile", "Name='Adaptive Pass 3'\nProfileItem('Max Delta S', 0.008, 0)\nName='Adaptive Pass 4'")
        out = native_details(folder)
        self.assertEqual((out["n"], out["delta_pass"], out["metric"]), (4, 3, "S"))
        self.assertAlmostEqual(out["delta"], .008)

    def test_escaped_native_profile_reports_previous_completed_pass_delta(self):
        folder = self.root / "E.results"
        self.write(folder / "DV1_S1_V8741.profile", "Name='Adaptive Pass 7'\nProfileItem('', 0, 'I(1, 3, \\'Max Delta Freq. %\\', 0.388452, \\'%.5f\\')')\nName='Adaptive Pass 8'")
        self.write(folder / "DV1_S1_V8742.EMConvData", "PassNo=7\nMaxDeltaFreq(0.388452, 0)")
        os.utime(folder / "DV1_S1_V8742.EMConvData", (10, 10))
        os.utime(folder / "DV1_S1_V8741.profile", (20, 20))
        out = native_details(folder)
        self.assertEqual((out["n"], out["delta_pass"], out["metric"]), (8, 7, "f %"))
        self.assertAlmostEqual(out["delta"], .388452)

    def test_ordinary_batch_project_and_selector(self):
        other = self.root / "inputs" / "model with spaces.aedt"
        self.write(other, "")
        self.write(self.root / "solve.bat", f'ansysedt.exe -BatchSolve "{other}"')
        self.job["bat"] = "solve.bat"
        self.assertEqual(self.rows()[0]["project"], str(other))
        self.write(self.root / "job.json", dict(project_file=str(other), selector="Network:Nominal:Setup1"))
        self.assertEqual(self.rows()[0]["name"], "Network")

    def test_only_project_in_the_folder_needs_a_launcher_that_runs_hfss(self):
        self.job["bat"] = "run.bat"
        self.write(self.root / "run.bat", "python noise.py")
        self.assertEqual(self.rows(), [])
        self.write(self.root / "run.bat", "ansysedt.exe -ng -BatchSolve %1")
        self.assertEqual(self.rows()[0]["project"], str(self.project))

    def test_blank_state_shows_running(self):
        self.job["hfss"] = dict(project_file=str(self.project), design="Q")
        self.write(self.root / "native_status.json", dict(state=" "))
        self.assertEqual(self.rows()[0]["now"], "running")

    def test_last_pass_is_read_from_the_end_of_a_long_profile(self):
        folder = self.root / "Q.results"
        body = "Name='Adaptive Pass 1'\n" + "x" * (5 * 1024 * 1024) + "\nName='Adaptive Pass 9'\n"
        for encoding in ("utf-8", "utf-16"):
            folder.mkdir(exist_ok=True)
            (folder / "a.profile").write_text(body, encoding=encoding)
            self.assertEqual(native_details(folder)["n"], 9)

    def test_ended_job_keeps_each_stage_result_and_times(self):
        start, end = datetime(2026, 1, 1, 8), datetime(2026, 1, 1, 12)
        self.job.update(where="failed", start=start, end=end)
        self.write(self.root / "chain.json", dict(stage_manifests=["a/job.json", "b/job.json"]))
        for stage in ["a", "b"]:
            self.write(self.root / stage / "job.json", dict(project_file=str(self.project), design=stage, stage=stage))
        self.write(self.root / "a/native_status.json", dict(state="done", updated="2026-01-01T10:00:00"))
        self.write(self.root / "b/native_status.json", dict(state="solving", solve_started="2026-01-01T10:05:00"))
        a, b = self.rows()
        self.assertEqual((a["now"], a["start"], a["end"]), ("finished", start, datetime(2026, 1, 1, 10)))
        self.assertEqual((b["now"], b["start"], b["end"]), ("FAILED", datetime(2026, 1, 1, 10, 5), end))

    def test_ended_rows_leave_after_a_day_or_when_launched_again(self):
        now = datetime(2026, 1, 3)
        def row(name, state, hours=None):
            return dict(project="P", name=name, now=state, end=None if hours is None else now - timedelta(hours=hours))
        rows = [row("old", "finished", 25), row("recent", "FAILED", 23), row("again", "finished", 2),
                row("again", "queued"), row("long", "solving")]
        kept = current_rows(rows, timedelta(hours=24), now)
        self.assertEqual([(r["name"], r["now"]) for r in kept],
                         [("recent", "FAILED"), ("again", "queued"), ("long", "solving")])

    def test_non_hfss_job_is_left_to_existing_dashboard(self):
        self.project.unlink()
        self.write(self.root / "job.json", dict(kind="bat", input="settings_ix.json"))
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
