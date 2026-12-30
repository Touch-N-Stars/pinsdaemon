import asyncio
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-indi-package.sh"


def extract_registry_python() -> str:
    content = INSTALL_SCRIPT.read_text(encoding="utf-8")
    match = re.search(r"if ! python3 - .*?<<'PY'\n(.*?)\nPY\nthen", content, flags=re.S)
    if not match:
        raise AssertionError("Unable to locate embedded registry Python in install script")
    return match.group(1)


class IndiRegistryInstallerTests(unittest.TestCase):
    def test_xml_driver_alias_resolves_to_installed_binary_name_and_prunes_stale_alias(self):
        embedded_python = extract_registry_python()

        with tempfile.TemporaryDirectory() as temp_dir_raw:
            temp_dir = Path(temp_dir_raw)
            package_root = temp_dir / "pkg"
            xml_path = package_root / "usr" / "share" / "indi" / "myfocuserpro2.xml"
            bin_path = package_root / "usr" / "bin" / "indi_myfocuserpro2_focus"
            registry_path = temp_dir / "3rdparty.json"
            helper_dir = temp_dir / "bin"

            xml_path.parent.mkdir(parents=True)
            bin_path.parent.mkdir(parents=True)
            helper_dir.mkdir()

            xml_path.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<driversList>
  <devGroup group="Focusers">
    <device label="MyFocuserPro2 / Gemini EAF" driver="indi_myfocuserpro2" />
  </devGroup>
</driversList>
""",
                encoding="utf-8",
            )
            bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
            bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR)

            registry_path.write_text(
                json.dumps(
                    {
                        "camera": [],
                        "filterwheel": [],
                        "flatpanel": [],
                        "focuser": [
                            {
                                "Name": "indi_myfocuserpro2",
                                "Label": "Gemini EAF",
                                "Type": "focuser",
                            }
                        ],
                        "rotator": [],
                        "switches": [],
                        "telescope": [],
                        "weather": [],
                    }
                ),
                encoding="utf-8",
            )

            fake_dpkg_query = helper_dir / ("dpkg-query.cmd" if os.name == "nt" else "dpkg-query")
            xml_out = xml_path.as_posix()
            bin_out = bin_path.as_posix()
            if os.name == "nt":
                fake_dpkg_query.write_text(
                    f"@echo off\r\n"
                    f"if \"%1\"==\"-L\" if \"%2\"==\"indi-myfocuserpro2\" (\r\n"
                    f"  echo {xml_out}\r\n"
                    f"  echo {bin_out}\r\n"
                    f"  exit /b 0\r\n"
                    f")\r\n"
                    f"exit /b 1\r\n",
                    encoding="utf-8",
                )
            else:
                fake_dpkg_query.write_text(
                    "#!/bin/sh\n"
                    "if [ \"$1\" = \"-L\" ] && [ \"$2\" = \"indi-myfocuserpro2\" ]; then\n"
                    f"  printf '%s\\n' '{xml_out}' '{bin_out}'\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 1\n",
                    encoding="utf-8",
                )
                fake_dpkg_query.chmod(fake_dpkg_query.stat().st_mode | stat.S_IXUSR)

            python_file = temp_dir / "registry_update.py"
            embedded_python = embedded_python.replace(
                '["dpkg-query", "-L", pkg]',
                f'[{str(fake_dpkg_query)!r}, "-L", pkg]',
            )
            python_file.write_text(embedded_python, encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{helper_dir}{os.pathsep}{env.get('PATH', '')}"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(python_file),
                    str(registry_path),
                    "indi-myfocuserpro2",
                    "focuser",
                    "Gemini EAF",
                ],
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
            updated = json.loads(registry_path.read_text(encoding="utf-8"))
            self.assertEqual(
                updated["focuser"],
                [
                    {
                        "Name": "indi_myfocuserpro2_focus",
                        "Label": "Gemini EAF",
                        "Type": "focuser",
                    }
                ],
            )
            self.assertIn(
                "Resolved XML driver aliases: indi_myfocuserpro2 -> indi_myfocuserpro2_focus",
                completed.stdout,
            )


class IndiRegistryDiscoveryTests(unittest.TestCase):
    """Runs the embedded registry code against a package that exists only in a temp folder."""

    def update_registry(self, package, xml, programs, registry=None, dtype="", label=""):
        with tempfile.TemporaryDirectory() as temp_dir_raw:
            temp_dir = Path(temp_dir_raw)
            xml_path = temp_dir / "usr" / "share" / "indi" / "driver.xml"
            bin_dir = temp_dir / "usr" / "bin"
            xml_path.parent.mkdir(parents=True)
            bin_dir.mkdir(parents=True)
            xml_path.write_text(xml, encoding="utf-8")
            files = [xml_path.as_posix()]
            for program in programs:
                path = bin_dir / program
                path.write_text("#!/bin/sh\n", encoding="utf-8")
                path.chmod(0o755)
                files.append(path.as_posix())

            registry_path = temp_dir / "3rdparty.json"
            if registry is not None:
                registry_path.write_text(json.dumps(registry), encoding="utf-8")

            code = extract_registry_python().replace(
                '["dpkg-query", "-L", pkg]',
                repr([sys.executable, "-c", f"print({chr(10).join(files)!r})"]),
            )
            python_file = temp_dir / "registry_update.py"
            python_file.write_text(code, encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, str(python_file), str(registry_path), package, dtype, label],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(registry_path.read_text(encoding="utf-8"))

    def test_driver_element_names_the_program_and_several_roots_are_read(self):
        data = self.update_registry(
            "indi-thing",
            """<?xml version="1.0"?>
<devGroup group="CCDs">
  <device label="Model 1"><driver name="Thing">indi_thing_ccd</driver></device>
  <device label="Model 2"><driver name="Thing">indi_thing_ccd</driver></device>
</devGroup>
<devGroup group="Domes">
  <device label="Roof"><driver name="Roof">indi_other_roof</driver></device>
</devGroup>
""",
            ["indi_thing_ccd", "indi_other_roof"],
        )

        self.assertEqual(
            data["camera"],
            [{"Name": "indi_thing_ccd", "Label": "Model 1 / Model 2", "Type": "camera", "Auto": True}],
        )
        # Its name has nothing in common with the package, which used to hide it
        self.assertEqual(data["dome"], [{"Name": "indi_other_roof", "Label": "Roof", "Type": "dome", "Auto": True}])

    def test_package_update_leaves_a_type_the_user_chose(self):
        xml = """<driversList><devGroup group="Focusers">
          <device label="Thing"><driver name="Thing">indi_thing_focus</driver></device>
        </devGroup></driversList>"""
        chosen = {"Name": "indi_thing_focus", "Label": "Mine", "Type": "rotator", "TypeByUser": True}

        data = self.update_registry("indi-thing", xml, ["indi_thing_focus"], {"rotator": [chosen]})

        self.assertEqual(data["rotator"], [chosen])
        self.assertEqual(data["focuser"], [])

    def test_existing_dome_and_safety_monitor_entries_survive(self):
        dome = {"Name": "indi_my_dome", "Label": "My dome", "Type": "dome"}
        safety = {"Name": "indi_my_safety", "Label": "My monitor", "Type": "safetymonitor"}

        data = self.update_registry(
            "indi-thing", "<driversList/>", ["indi_thing_focus"], {"dome": [dome], "safetymonitor": [safety]}
        )

        self.assertEqual(data["dome"], [dome])
        self.assertEqual(data["safetymonitor"], [safety])
        self.assertEqual([entry["Name"] for entry in data["focuser"]], ["indi_thing_focus"])

    def test_given_type_and_label_are_a_choice_and_not_marked(self):
        data = self.update_registry(
            "indi-thing", "<driversList/>", ["indi_thing"], dtype="safetymonitor", label="My monitor"
        )

        self.assertEqual(
            data["safetymonitor"], [{"Name": "indi_thing", "Label": "My monitor", "Type": "safetymonitor"}]
        )


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "needs the daemon's requirements")
class IndiRegistryApiTests(unittest.TestCase):
    def test_edit_keeps_every_type_and_drops_the_mark(self):
        from app import main

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "3rdparty.json"
            path.write_text(
                json.dumps(
                    {
                        "switches": [
                            {"Name": "indi_a", "Label": "A", "Type": "switches", "Auto": True},
                            {"Name": "indi_b", "Label": "B", "Type": "switches", "Auto": True},
                        ],
                        "safetymonitor": [{"Name": "indi_c", "Label": "C", "Type": "safetymonitor"}],
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(main, "INDI_3RDPARTY_JSON_PATH", str(path)):
                response = asyncio.run(
                    main.update_indi3rdparty_registry_entry(
                        "indi_a", main.Indi3rdpartyRegistryEntryUpdateRequest(Type="dome")
                    )
                )
            data = json.loads(path.read_text(encoding="utf-8"))

        self.assertEqual(response.totalEntries, 3)
        self.assertEqual(data["dome"], [{"Name": "indi_a", "Label": "A", "Type": "dome", "TypeByUser": True}])
        self.assertTrue(data["switches"][0]["Auto"])
        self.assertEqual(data["safetymonitor"][0]["Name"], "indi_c")

    def test_only_a_given_type_is_marked_as_the_users(self):
        from app import main

        def edit(**changes):
            asyncio.run(
                main.update_indi3rdparty_registry_entry("indi_a", main.Indi3rdpartyRegistryEntryUpdateRequest(**changes))
            )
            return json.loads(path.read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "3rdparty.json"
            path.write_text(json.dumps({"switches": [{"Name": "indi_a", "Label": "A"}]}), encoding="utf-8")

            with mock.patch.object(main, "INDI_3RDPARTY_JSON_PATH", str(path)):
                self.assertNotIn("TypeByUser", edit(Label="B")["switches"][0])
                # The same type again confirms it
                self.assertTrue(edit(Type="switches")["switches"][0]["TypeByUser"])
                self.assertTrue(edit(Label="C")["switches"][0]["TypeByUser"])


if __name__ == "__main__":
    unittest.main()
