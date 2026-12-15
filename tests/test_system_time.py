import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main
from app.auth import API_TOKEN
from app.job_manager import JobStatus

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/set-system-time.sh"
TARGET = 1797343200
ZONE = "Europe/Berlin"

# Behaves like timedated: refuses set-time while NTP is enabled. A file named
# "fail <arguments>" makes the call starting with these arguments fail.
FAKE_TIMEDATECTL = """#!/bin/sh
if [ "$1" = show ]; then cat "$STATE/can-ntp"; exit 0; fi
echo "$*" >> "$STATE/calls"
if [ -e "$STATE/fail $1" ] || [ -e "$STATE/fail $1 $2" ]; then exit 1; fi
case "$1" in
    set-ntp) echo "$2" > "$STATE/ntp" ;;
    set-time)
        [ "$(cat "$STATE/ntp")" = false ] || { echo "NTP is enabled" >&2; exit 1; }
        sleep 0.2
        ;;
esac
"""


@unittest.skipUnless(os.name == "posix" and shutil.which("flock"), "needs a Linux shell")
class SetTimeScriptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        fake = self.state / "bin/timedatectl"
        fake.parent.mkdir()
        fake.write_text(FAKE_TIMEDATECTL)
        fake.chmod(0o755)
        (self.state / "ntp").write_text("true\n")
        (self.state / "can-ntp").write_text("yes\n")
        self.clock = self.state / "clock"
        self.env = {
            **os.environ,
            "PATH": f"{fake.parent}:{os.environ['PATH']}",
            "STATE": str(self.state),
            "PINS_TIME_LOCK_FILE": str(self.state / "lock"),
            "PINS_TIMESYNC_CLOCK_FILE": str(self.clock),
        }

    def start(self, target=TARGET, zone=ZONE):
        return subprocess.Popen(
            ["sh", str(SCRIPT), str(target), zone], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def run_script(self, *args):
        process = self.start(*args)
        output, _ = process.communicate()
        return process.returncode, output

    def make_fail(self, call):
        (self.state / f"fail {call}").touch()

    def ntp(self):
        return (self.state / "ntp").read_text().strip()

    def calls(self):
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_ntp_is_off_only_while_the_clock_is_set(self):
        code, output = self.run_script()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.calls(), [
            f"set-timezone {ZONE}", "set-ntp false", f"set-time @{TARGET}", "set-ntp true",
        ])
        self.assertFalse(self.clock.exists())

    def test_ntp_is_enabled_again_when_a_step_fails(self):
        for call in ("set-time", "set-timezone"):
            with self.subTest(call):
                self.make_fail(call)
                (self.state / "ntp").write_text("false\n")
                self.assertNotEqual(self.run_script()[0], 0)
                self.assertEqual(self.ntp(), "true")

    def test_failure_to_enable_ntp_again_fails_the_job(self):
        self.make_fail("set-ntp true")
        code, output = self.run_script()
        self.assertEqual(code, 3, output)
        self.assertIn(f"set-time @{TARGET}", self.calls())
        self.assertIn("Could not re-enable", output.splitlines()[-1])

    def test_system_without_ntp_service_still_sets_the_time(self):
        (self.state / "can-ntp").write_text("no\n")
        (self.state / "ntp").write_text("false\n")
        code, output = self.run_script()
        self.assertEqual(code, 0, output)
        self.assertEqual(self.calls(), [f"set-timezone {ZONE}", f"set-time @{TARGET}"])

    def test_parallel_requests_run_one_after_the_other(self):
        zones = ["Europe/Berlin", "America/New_York", "Asia/Tokyo"]
        for process in [self.start(zone=zone) for zone in zones]:
            output, _ = process.communicate()
            self.assertEqual(process.returncode, 0, output)
        calls = self.calls()
        blocks = [calls[i:i + 4] for i in range(0, len(calls), 4)]
        self.assertCountEqual([block[0] for block in blocks], [f"set-timezone {z}" for z in zones])
        for block in blocks:
            self.assertEqual(
                [call.split("@")[0] for call in block[1:]],
                ["set-ntp false", "set-time ", "set-ntp true"],
            )

    def test_waiting_for_another_request_is_added_to_the_time(self):
        holder = subprocess.Popen(["flock", self.env["PINS_TIME_LOCK_FILE"], "sleep", "2.5"])
        time.sleep(0.3)
        _, output = self.run_script()
        holder.wait()
        self.assertIn(f"set-time @{TARGET + 2}", self.calls(), output)

    def test_future_timesync_clock_file_is_refreshed(self):
        self.clock.touch()
        os.utime(self.clock, (4102444800, 4102444800))
        self.run_script()
        self.assertLess(self.clock.stat().st_mtime, 4102444800)

    def test_invalid_arguments_are_rejected_without_changing_anything(self):
        for args in (("tomorrow",), ("-5",), ("",), (TARGET, "--help"), (TARGET, "Europe/Berlin;id")):
            with self.subTest(args):
                self.assertEqual(self.run_script(*args)[0], 2)
        self.assertEqual(self.calls(), [])


class SetTimeEndpointTests(unittest.TestCase):
    def post(self, date_time, timezone=ZONE, status=JobStatus.SUCCESS, logs=()):
        """Returns the response and the helper's arguments."""
        job = SimpleNamespace(
            id="time", status=status, exit_code=None, created_at=1.0,
            finished_at=None, command="set-system-time", logs=list(logs),
        )
        commands = []

        async def start_job(command, on_finished=None):
            commands.append(command)
            if status != JobStatus.RUNNING:
                on_finished(job)
            return job.id

        with (
            patch.object(main.job_manager, "start_job", start_job),
            patch.object(main.job_manager, "get_job", return_value=job),
            patch.object(main, "SET_TIME_WAIT_SECONDS", 0.05),
        ):
            response = TestClient(main.app).post(
                "/system/time",
                headers={"Authorization": f"Bearer {API_TOKEN}"},
                json={"dateTime": date_time, "timezone": timezone},
            )
        self.assertEqual(commands[0][:3], ["sudo", "-n", main.SET_TIME_SCRIPT_PATH])
        return response, commands[0][3:]

    def test_helper_gets_timestamp_and_timezone(self):
        for value in ("2026-12-15T13:00:00Z", "2026-12-15T14:00:00+01:00", "2026-12-15T14:00:00"):
            with self.subTest(value):
                response, args = self.post(value)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(args, ["1797339600", ZONE])

    def test_both_hours_at_the_end_of_daylight_saving_time_are_distinct(self):
        _, summer = self.post("2026-10-25T02:30:00+02:00")
        _, winter = self.post("2026-10-25T02:30:00+01:00")
        self.assertEqual((summer[0], winter[0]), ("1792888200", "1792891800"))

    def test_failed_job_is_reported_to_the_client(self):
        response, _ = self.post(
            "2026-12-15T13:00:00Z", status=JobStatus.FAILED, logs=["NTP is still off"]
        )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"], "NTP is still off")

    def test_slow_job_is_answered_as_running(self):
        response, _ = self.post("2026-12-15T13:00:00Z", status=JobStatus.RUNNING)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "running")


if __name__ == "__main__":
    unittest.main()
