import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import main
from app.auth import API_TOKEN

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/set-system-time.sh"

# Behaves like timedated: refuses set-time while NTP is enabled.
FAKE_TIMEDATECTL = """#!/bin/sh
echo "$*" >> "$STATE/calls"
case "$1" in
    set-ntp) echo "$2" > "$STATE/ntp" ;;
    set-time)
        [ "$(cat "$STATE/ntp")" = false ] || { echo "NTP is enabled" >&2; exit 1; }
        [ ! -e "$STATE/fail" ] || exit 1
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
        self.clock = self.state / "clock"
        self.env = {
            **os.environ,
            "PATH": f"{fake.parent}:{os.environ['PATH']}",
            "STATE": str(self.state),
            "PINS_TIME_LOCK_FILE": str(self.state / "lock"),
            "PINS_TIMESYNC_CLOCK_FILE": str(self.clock),
        }

    def start(self, value="2026-12-15 14:00:00"):
        return subprocess.Popen(
            ["sh", str(SCRIPT), value], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    def ntp(self):
        return (self.state / "ntp").read_text().strip()

    def calls(self):
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_ntp_is_off_only_while_the_clock_is_set(self):
        process = self.start()
        output, _ = process.communicate()
        self.assertEqual(process.returncode, 0, output)
        self.assertEqual(
            self.calls(),
            ["set-ntp false", "set-time 2026-12-15 14:00:00", "set-ntp true"],
        )
        self.assertFalse(self.clock.exists())

    def test_ntp_is_enabled_again_when_setting_the_time_fails(self):
        (self.state / "fail").touch()
        process = self.start()
        process.communicate()
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(self.ntp(), "true")

    def test_parallel_requests_do_not_disturb_each_other(self):
        processes = [self.start() for _ in range(3)]
        for process in processes:
            output, _ = process.communicate()
            self.assertEqual(process.returncode, 0, output)
        self.assertEqual(len(self.calls()), 9)
        self.assertEqual(self.ntp(), "true")

    def test_waiting_for_another_request_is_added_to_the_time(self):
        holder = subprocess.Popen(["flock", self.env["PINS_TIME_LOCK_FILE"], "sleep", "2.5"])
        time.sleep(0.3)
        output, _ = self.start().communicate()
        holder.wait()
        self.assertIn("set-time 2026-12-15 14:00:02", self.calls(), output)

    def test_future_timesync_clock_file_is_refreshed(self):
        self.clock.touch()
        os.utime(self.clock, (4102444800, 4102444800))
        self.start().communicate()
        self.assertLess(self.clock.stat().st_mtime, 4102444800)

    def test_invalid_time_is_rejected_without_touching_ntp(self):
        process = self.start("tomorrow")
        process.communicate()
        self.assertEqual(process.returncode, 2)
        self.assertEqual(self.calls(), [])


class SetTimeEndpointTests(unittest.TestCase):
    def test_endpoint_converts_to_local_time_and_uses_the_helper(self):
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        fake_job = SimpleNamespace(
            id="time", status="running", exit_code=None, created_at=1.0,
            finished_at=None, command="set-system-time",
        )
        with (
            patch.object(main.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)) as run,
            patch.object(main.job_manager, "start_job", AsyncMock(return_value="time")) as start,
            patch.object(main.job_manager, "get_job", return_value=fake_job),
        ):
            response = TestClient(main.app).post(
                "/system/time",
                headers={"Authorization": f"Bearer {API_TOKEN}"},
                json={"dateTime": "2026-12-15T13:00:00Z", "timezone": "Europe/Berlin"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        run.assert_awaited_once()
        self.assertEqual(run.await_args.args[3:], ("set-timezone", "Europe/Berlin"))
        start.assert_awaited_once_with(
            ["sudo", "-n", main.SET_TIME_SCRIPT_PATH, "2026-12-15 14:00:00"]
        )


if __name__ == "__main__":
    unittest.main()
