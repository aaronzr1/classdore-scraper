import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.load(
    (ROOT / ".github/workflows/scrape.yml").read_text(), Loader=yaml.BaseLoader
)
STEPS = {step["name"]: step for step in WORKFLOW["jobs"]["scrape-data"]["steps"]}


def run_step(name, directory, env=None, substitutions=None):
    script = STEPS[name]["run"]
    for expression, value in (substitutions or {}).items():
        script = script.replace(expression, value)
    return subprocess.run(
        ["bash", "-e", "-c", script], cwd=directory,
        env={**os.environ, **(env or {})}, text=True, capture_output=True,
    )


class ScheduleTests(unittest.TestCase):
    def test_central_schedule_handles_standard_and_daylight_time(self):
        daily, hourly = WORKFLOW["on"]["schedule"]
        self.assertEqual(daily, {"cron": "30 3 * * *", "timezone": "America/Chicago"})
        self.assertEqual(hourly["cron"], "17 * * * *")
        for month, utc_hour in [(1, 9), (7, 8)]:
            local = datetime(2026, month, 15, 3, 30, tzinfo=ZoneInfo(daily["timezone"]))
            self.assertEqual(local.astimezone(ZoneInfo("UTC")).hour, utc_hour)

    def test_runs_are_serialized_without_dropping_waiting_full_scrape(self):
        self.assertEqual(WORKFLOW["concurrency"], {
            "group": "data-pipeline", "cancel-in-progress": "false", "queue": "max",
        })

    def test_no_conditions_reference_deleted_steps(self):
        ids = {step["id"] for step in STEPS.values() if "id" in step}
        references = set(re.findall(r"steps\.([a-zA-Z_][\w-]*)\.", json.dumps(WORKFLOW)))
        self.assertFalse(references - ids, f"Unknown step references: {references - ids}")
        self.assertEqual(STEPS["Run scraper"]["if"], "${{ !inputs.skip_scrape }}")

    def test_schedule_and_manual_modes_execute_correct_cli(self):
        cases = [
            ("schedule", "30 3 * * *", "", False),
            ("schedule", "17 * * * *", "", True),
            ("workflow_dispatch", "", "false", False),
            ("workflow_dispatch", "", "true", True),
        ]
        for event, cron, details_only, delta in cases:
            with self.subTest(event=event, cron=cron, details_only=details_only):
                with tempfile.TemporaryDirectory() as directory:
                    directory = Path(directory)
                    output = directory / "output"
                    calls = directory / "calls"
                    fake_bin = directory / ".venv/bin"
                    fake_bin.mkdir(parents=True)
                    python = fake_bin / "python"
                    python.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n')
                    python.chmod(0o755)
                    # Any wall-clock dependency fails: delayed starts must retain mode.
                    date = fake_bin / "date"
                    date.write_text("#!/bin/sh\nexit 99\n")
                    date.chmod(0o755)
                    env = {
                        "EVENT_NAME": event, "EVENT_SCHEDULE": cron,
                        "DETAILS_ONLY": details_only, "GITHUB_OUTPUT": str(output),
                        "CALLS": str(calls), "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    }
                    result = run_step("Determine scrape type", directory, env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    mode = str(delta).lower()
                    self.assertEqual(output.read_text().strip(), f"is_delta={mode}")
                    result = run_step("Run scraper", directory, env, {
                        "${{ steps.scrape_type.outputs.is_delta }}": mode,
                    })
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls.read_text().strip(), "scraper.py -d" if delta else "scraper.py")


class DataPublicationTests(unittest.TestCase):
    def test_detects_new_and_modified_details_but_not_listing_only_changes(self):
        for kind in ["new", "modified", "unchanged", "listings_only"]:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                def git(*args):
                    return subprocess.run(
                        ["git", *args], cwd=directory, check=True, capture_output=True,
                    )
                git("init", "-q")
                git("config", "user.name", "Pipeline Test")
                git("config", "user.email", "test@example.invalid")
                git("config", "commit.gpgsign", "false")
                (directory / "data").mkdir()
                listings = directory / "data/course_listings.json"
                details = directory / "data/data.json"
                listings.write_text("[]\n")
                if kind != "new":
                    details.write_text("[]\n")
                git("add", "data")
                git("commit", "-qm", "Initial data")
                if kind in {"new", "modified"}:
                    details.write_text('[{"enrolled": 1}]\n')
                if kind == "listings_only":
                    listings.write_text('[{"classNumber": "1"}]\n')
                output = directory / "output"
                result = run_step("Check if data.json has changes", directory, {
                    "GITHUB_OUTPUT": str(output),
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = "true" if kind in {"new", "modified"} else "false"
                self.assertEqual(output.read_text().strip(), f"has_changes={expected}")

    def test_commit_errors_fail_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            git = directory / "git"
            git.write_text(
                '#!/bin/sh\ncase "$1" in\n'
                'diff) exit 1;;\ncommit) exit 42;;\npush) exit 0;;\nesac\n'
            )
            git.chmod(0o755)
            result = run_step("Commit and push (data-pipeline branch)", directory, {
                "PATH": f"{directory}:{os.environ['PATH']}",
            })
            self.assertEqual(result.returncode, 42)


class ScraperSequenceTests(unittest.TestCase):
    def test_full_discovers_before_details_and_delta_only_refreshes_details(self):
        for args, expected in [([], ["listings", "details"]), (["-d"], ["details"])]:
            calls = []
            async def listings(**kwargs):
                calls.append("listings")
            async def details(**kwargs):
                calls.append("details")
            modules = {
                "listings": types.SimpleNamespace(iterate_keywords=listings),
                "details": types.SimpleNamespace(iterate_listings=details),
            }
            with self.subTest(args=args), patch.dict(sys.modules, modules), patch.object(sys, "argv", ["scraper.py", *args]):
                runpy.run_path(str(ROOT / "scraper.py"), run_name="__main__")
            self.assertEqual(calls, expected)


if __name__ == "__main__":
    unittest.main()
