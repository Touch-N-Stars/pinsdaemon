"""Integration tests for INDI 3rdparty installs with real apt-get/dpkg on a private root.

install-indi-package.sh and pins-indi-install.py run unchanged. APT_CONFIG and
DPKG_ADMINDIR point them at a throw-away root (see apt_sandbox.py), and
PINS_INDI_RELEASE_MIRROR replaces the GitHub release API and downloads with a
local directory. The host's package database is never touched.

The field report: on a rig whose APT sources do not carry librpicam-app (the
unstable channel publishes no INDI 3rdparty packages), installing
indi-libcamera left it unpacked but not configured, and every later system
upgrade stopped with UPGRADE_DEPENDENCY_PROBLEM (exit code 21).
"""
import fcntl
import hashlib
import json
import os
import sys
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apt_sandbox import SCRIPTS, AptSandbox, sandbox_unavailable_reason

TAG = "indi3rdparty-v2.2.6-34"
INSTALLER = SCRIPTS / "install-indi-package.sh"
SKIP_REASON = sandbox_unavailable_reason()
FOREIGN_ARCH = "s390x"
KERNEL_OLD = "1:6.18.50-1+rpt1"
KERNEL_NEW = "1:6.18.60-1+rpt1"


def asset_url(asset_name, tag=TAG):
    # GitHub's browser_download_url escapes '+' as %2B.
    return (f"https://github.com/acocalypso/indi3rdparty/releases/download/{tag}/"
            f"{urllib.parse.quote(asset_name, safe='')}")


@unittest.skipIf(SKIP_REASON, SKIP_REASON)
class IndiInstallTestCase(unittest.TestCase):
    def setUp(self):
        self.apt = AptSandbox()
        self.addCleanup(self.apt.cleanup)
        self.mirror = self.apt.base / "release"
        (self.mirror / "assets").mkdir(parents=True)
        self.log_dir = self.apt.base / "indi-log"
        self.registry = self.apt.base / "3rdparty.json"
        self.registry.write_text(json.dumps({"camera": [{"Name": "indi_existing_ccd", "Label": "Existing",
                                                         "Type": "camera"}]}, indent=2) + "\n")
        self.release_debs = {}

    # ------------------------------------------------------------------ fixtures

    def release(self, *keys, digests=True, missing_files=(), corrupt=()):
        """Publish these (name, version) packages as the GitHub release."""
        assets = []
        for key in keys:
            deb = self.apt.packages[key]
            data = deb.read_bytes()
            self.release_debs[deb.name] = deb
            asset = {"name": deb.name, "browser_download_url": asset_url(deb.name), "size": len(data),
                     "content_type": "application/x-debian-package"}
            if digests:
                asset["digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
            assets.append(asset)
            if deb.name not in missing_files:
                (self.mirror / "assets" / deb.name).write_bytes(data + (b"x" if deb.name in corrupt else b""))
        (self.mirror / "release.json").write_text(json.dumps({"tag_name": TAG, "assets": assets}, indent=2))

    def deb_name(self, name, version, arch="all"):
        return f"{name}_{version.split(':', 1)[-1]}_{arch}.deb"

    @property
    def env(self):
        env = self.apt.env
        env.update(PINS_INDI_RELEASE_MIRROR=str(self.mirror), PINS_INDI_INSTALL_LOG_DIR=str(self.log_dir),
                   INDI_3RDPARTY_JSON_PATH=str(self.registry))
        return env

    def install(self, asset_name, *extra, url=None):
        import subprocess
        return subprocess.run(["bash", str(INSTALLER), url or asset_url(asset_name), asset_name, *extra],
                              env=self.env, capture_output=True, text=True, timeout=300)

    def report(self):
        return json.loads((self.log_dir / "report.json").read_text())

    def state(self, name):
        result = self.apt.run("dpkg-query", "-W", "-f=${Version} ${db:Status-Abbrev}", name, check=False)
        value = result.stdout.strip()
        # dpkg also lists packages it merely knows about as "un" (not installed).
        if result.returncode != 0 or value.split(" ")[-1][1:2] == "n":
            return None
        return value

    def dpkg_status(self):
        return (self.apt.root / "var/lib/dpkg/status").read_text()

    def assertInstalled(self, name, version):
        self.assertEqual(self.state(name), f"{version} ii", name)

    def assertResult(self, result, code, outcome):
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, code, output)
        self.assertIn(f"PINS_INDI_INSTALL_RESULT outcome={outcome}", output)
        return output

    def assertNothingChanged(self, status_before):
        self.assertEqual(self.dpkg_status(), status_before)
        self.assertEqual(self.apt.run("dpkg", "--audit", check=False).stdout.strip(), "")


class DependencyResolutionTests(IndiInstallTestCase):
    def test_driver_without_dependencies(self):
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.publish()
        self.release(("indi-aok", "2.0-34"))

        result = self.install(self.deb_name("indi-aok", "2.0-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("indi-aok", "2.0-34")
        self.assertEqual(self.report()["releasePackages"], [])
        self.assertIn("Installation completed", result.stdout)

    def test_indi_libcamera_installs_librpicam_app_from_the_release(self):
        # The field failure: librpicam-app is in no configured repository.
        self.apt.add_package("libcamera0.4", "0.4.0-7")
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34", depends="libcamera0.4 (>= 0.4.0)")
        self.apt.add_package("indi-libcamera", "1.2-34", depends="libcamera0.4 (>= 0.4.0), librpicam-app")
        self.apt.publish(("libcamera0.4", "0.4.0-7"))
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))
        self.assertIn("%2Btns34", asset_url(self.deb_name("librpicam-app", "1.8.1-1+tns34")))

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))

        output = self.assertResult(result, 0, "installed")
        self.assertIn("using release asset librpicam-app_1.8.1-1+tns34_all.deb", output)
        self.assertInstalled("indi-libcamera", "1.2-34")
        self.assertInstalled("librpicam-app", "1.8.1-1+tns34")
        self.assertInstalled("libcamera0.4", "0.4.0-7")  # from APT
        report = self.report()
        self.assertEqual([p["name"] for p in report["releasePackages"]], ["librpicam-app"])
        self.assertEqual(report["aptDependencies"][0]["relation"], "libcamera0.4 (>= 0.4.0)")
        # Release dependencies are automatic, the driver is manual.
        auto = self.apt.run("apt-mark", "showauto").stdout.split()
        self.assertIn("librpicam-app", auto)
        self.assertNotIn("indi-libcamera", auto)

    def test_driver_with_encoded_name_itself(self):
        self.apt.add_package("indi-celestron-origin", "2.1.7.1-1+tns34")
        self.apt.publish()
        self.release(("indi-celestron-origin", "2.1.7.1-1+tns34"))

        result = self.install(self.deb_name("indi-celestron-origin", "2.1.7.1-1+tns34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("indi-celestron-origin", "2.1.7.1-1+tns34")

    def test_transitive_release_dependencies(self):
        self.apt.add_package("libbase", "1.0")
        self.apt.add_package("libahp-core", "1.4.7-34", depends="libbase")
        self.apt.add_package("libahp-xc", "1.4.7-34", depends="libahp-core (= 1.4.7-34)")
        self.apt.add_package("indi-ahp-xc", "0.3-34", pre_depends="libahp-xc (>= 1.4)")
        self.apt.publish(("libbase", "1.0"))
        self.release(("indi-ahp-xc", "0.3-34"), ("libahp-xc", "1.4.7-34"), ("libahp-core", "1.4.7-34"))

        result = self.install(self.deb_name("indi-ahp-xc", "0.3-34"))

        self.assertResult(result, 0, "installed")
        for name, version in (("indi-ahp-xc", "0.3-34"), ("libahp-xc", "1.4.7-34"),
                              ("libahp-core", "1.4.7-34"), ("libbase", "1.0")):
            self.assertInstalled(name, version)

    def test_versioned_constraint_picks_the_release_version_that_satisfies_it(self):
        self.apt.add_package("libqhy", "25.0-1")
        self.apt.add_package("libqhy", "26.7.21-34")
        self.apt.add_package("libqhy", "24.0-34")
        self.apt.add_package("indi-qhy", "2.7-34", depends="libqhy (>= 26)")
        self.apt.publish(("libqhy", "25.0-1"))  # APT has a version that is too old
        self.release(("indi-qhy", "2.7-34"), ("libqhy", "24.0-34"), ("libqhy", "26.7.21-34"))

        result = self.install(self.deb_name("indi-qhy", "2.7-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("libqhy", "26.7.21-34")

    def test_dependency_already_installed_is_not_downloaded(self):
        self.apt.add_package("libasi", "1.410-34")
        self.apt.add_package("indi-asi", "2.6-34", depends="libasi (>= 1.4)")
        self.apt.publish(("libasi", "1.410-34"))
        self.apt.install("libasi")
        # Only the driver may be fetched: a download of libasi would fail.
        self.release(("indi-asi", "2.6-34"), ("libasi", "1.410-34"), missing_files=(self.deb_name("libasi", "1.410-34"),))

        result = self.install(self.deb_name("indi-asi", "2.6-34"))

        self.assertResult(result, 0, "installed")
        self.assertEqual(self.report()["releasePackages"], [])
        self.assertNotIn("libasi", self.apt.run("apt-mark", "showauto").stdout.split())

    def test_dependency_from_the_apt_repository_is_left_to_apt(self):
        self.apt.add_package("libsvbony", "1.13.4-34")
        self.apt.add_package("indi-svbony", "1.4.2-34", depends="libsvbony")
        self.apt.publish(("libsvbony", "1.13.4-34"))
        self.release(("indi-svbony", "1.4.2-34"), ("libsvbony", "1.13.4-34"),
                     missing_files=(self.deb_name("libsvbony", "1.13.4-34"),))

        result = self.install(self.deb_name("indi-svbony", "1.4.2-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("libsvbony", "1.13.4-34")
        self.assertEqual(self.report()["releasePackages"], [])

    def test_alternative_dependencies(self):
        # First alternative from APT, second from the release: APT's wins, nothing is downloaded.
        self.apt.add_package("libjpeg-a", "1.0")
        self.apt.add_package("libjpeg-b", "1.0")
        self.apt.add_package("libgps-b", "2.0")
        self.apt.add_package("indi-gpsd", "0.6-34", depends="libjpeg-b | libjpeg-a, libgps-missing | libgps-b (>= 2)")
        self.apt.publish(("libjpeg-a", "1.0"))
        self.release(("indi-gpsd", "0.6-34"), ("libjpeg-b", "1.0"), ("libgps-b", "2.0"))

        result = self.install(self.deb_name("indi-gpsd", "0.6-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("libjpeg-a", "1.0")
        self.assertIsNone(self.state("libjpeg-b"))
        self.assertInstalled("libgps-b", "2.0")  # only the release can satisfy this group

    def test_virtual_dependency_provided_by_a_release_package(self):
        self.apt.add_package("libtoupcam", "60.33015-34", provides="libtoupcam-sdk (= 60)")
        self.apt.add_package("indi-toupbase", "1.0-34", depends="libtoupcam-sdk (>= 60)")
        self.apt.publish()
        self.release(("indi-toupbase", "1.0-34"), ("libtoupcam", "60.33015-34"))

        result = self.install(self.deb_name("indi-toupbase", "1.0-34"))

        # Release assets are matched by package name, so a purely virtual relation
        # stays unresolved for the pre-check and APT decides (it cannot, here).
        self.assertResult(result, 32, "failed")
        self.assertIn("libtoupcam-sdk", self.report()["message"])


class RefusalTests(IndiInstallTestCase):
    def test_missing_dependency_changes_nothing(self):
        self.apt.add_package("indi-fli", "1.5-34", depends="libfli2 (>= 2.1)")
        self.apt.publish()
        self.release(("indi-fli", "1.5-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-fli", "1.5-34"))

        output = self.assertResult(result, 32, "failed")
        self.assertIn("indi-fli depends on libfli2 (>= 2.1)", output)
        self.assertNothingChanged(before)
        self.assertEqual(self.report()["errorCode"], "INDI_INSTALL_DEPENDENCY_PROBLEM")
        self.assertNotIn("Updating INDI 3rdparty registry", output)

    def test_conflict_with_an_installed_package_is_never_resolved_by_removing_it(self):
        self.apt.add_package("rpicam-apps-core", "1.15.0-1")
        self.apt.add_package("indi-libcamera", "1.2-34", conflicts="rpicam-apps-core")
        self.apt.publish(("rpicam-apps-core", "1.15.0-1"))
        self.apt.install("rpicam-apps-core")
        self.release(("indi-libcamera", "1.2-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))

        output = self.assertResult(result, 33, "failed")
        self.assertIn("would remove packages (rpicam-apps-core)", output)
        self.assertNothingChanged(before)
        self.assertInstalled("rpicam-apps-core", "1.15.0-1")

    def test_conflicting_release_dependencies_fail_the_simulation(self):
        self.apt.add_package("libone", "1.0", conflicts="libtwo")
        self.apt.add_package("libtwo", "1.0")
        self.apt.add_package("indi-both", "1.0-34", depends="libone, libtwo")
        self.apt.publish()
        self.release(("indi-both", "1.0-34"), ("libone", "1.0"), ("libtwo", "1.0"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-both", "1.0-34"))

        self.assertResult(result, 32, "failed")
        self.assertNothingChanged(before)

    def test_protected_kernel_package_is_never_changed(self):
        self.apt.add_package("linux-image-rpi-v8", KERNEL_OLD)
        self.apt.add_package("linux-image-rpi-v8", KERNEL_NEW)
        self.apt.add_package("indi-rpi-gpio", "0.4-34", depends="linux-image-rpi-v8 (>= 1:6.18.60)")
        self.apt.publish(("linux-image-rpi-v8", KERNEL_OLD))
        self.apt.install("linux-image-rpi-v8")
        self.apt.publish(("linux-image-rpi-v8", KERNEL_NEW))
        self.release(("indi-rpi-gpio", "0.4-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-rpi-gpio", "0.4-34"))

        output = self.assertResult(result, 33, "failed")
        self.assertIn("protected packages (linux-image-rpi-v8)", output)
        self.assertNothingChanged(before)

    def test_downgrade_is_refused(self):
        self.apt.add_package("indi-sx", "1.16-40")
        self.apt.add_package("indi-sx", "1.16-34")
        self.apt.publish(("indi-sx", "1.16-40"))
        self.apt.install("indi-sx")
        self.release(("indi-sx", "1.16-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-sx", "1.16-34"))

        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(self.report()["errorCode"], ("INDI_INSTALL_UNSAFE_PLAN", "INDI_INSTALL_DEPENDENCY_PROBLEM"))
        self.assertNothingChanged(before)
        self.assertInstalled("indi-sx", "1.16-40")

    def test_wrong_architecture_is_refused_before_apt(self):
        self.apt.add_package("indi-arch", "1.0-34", arch=FOREIGN_ARCH)
        self.apt.publish()
        self.release(("indi-arch", "1.0-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-arch", "1.0-34", FOREIGN_ARCH))

        output = self.assertResult(result, 31, "failed")
        self.assertIn("does not run on this system", output)
        self.assertNothingChanged(before)

    def test_package_whose_metadata_differs_from_its_file_name_is_refused(self):
        self.apt.add_package("libfake", "1.0", control_name="libc6")
        self.apt.add_package("indi-fake", "1.0-34", depends="libfake")
        self.apt.publish()
        self.release(("indi-fake", "1.0-34"), ("libfake", "1.0"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-fake", "1.0-34"))

        output = self.assertResult(result, 31, "failed")
        self.assertIn("differs from the file name", output)
        self.assertNothingChanged(before)

    def test_download_failure_changes_nothing(self):
        self.apt.add_package("libatik", "2.2.9-34")
        self.apt.add_package("indi-atik", "3.0-34", depends="libatik")
        self.apt.publish()
        self.release(("indi-atik", "3.0-34"), ("libatik", "2.2.9-34"),
                     missing_files=(self.deb_name("libatik", "2.2.9-34"),))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-atik", "3.0-34"))

        output = self.assertResult(result, 30, "failed")
        self.assertIn("Download of libatik_2.2.9-34_all.deb failed", output)
        self.assertNothingChanged(before)

    def test_digest_mismatch_is_refused(self):
        self.apt.add_package("indi-dsi", "0.4-34")
        self.apt.publish()
        self.release(("indi-dsi", "0.4-34"), corrupt=(self.deb_name("indi-dsi", "0.4-34"),))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-dsi", "0.4-34"))

        self.assertResult(result, 30, "failed")
        self.assertNothingChanged(before)

    def test_invalid_and_malicious_urls_are_refused_before_downloading(self):
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.publish()
        self.release(("indi-aok", "2.0-34"))
        name = self.deb_name("indi-aok", "2.0-34")
        base = f"https://github.com/acocalypso/indi3rdparty/releases/download/{TAG}/"
        for url in (
            f"https://evil.example/acocalypso/indi3rdparty/releases/download/{TAG}/{name}",
            f"http://github.com/acocalypso/indi3rdparty/releases/download/{TAG}/{name}",
            f"https://github.com/other/indi3rdparty/releases/download/{TAG}/{name}",
            f"https://github.com/acocalypso/indi3rdparty/releases/download/{TAG}/..%2F{name}",
            f"https://github.com/acocalypso/indi3rdparty/releases/download/../../{name}",
            f"{base}{name}?x=1",
            f"https://github.com@evil.example/acocalypso/indi3rdparty/releases/download/{TAG}/{name}",
            f"{base}{name.replace('_', '%5F')}",
            f"{base}other_1.0_all.deb",
        ):
            with self.subTest(url=url):
                result = self.install(name, url=url)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Refusing download URL", result.stdout)
        self.assertIsNone(self.state("indi-aok"))

    def test_lock_held_by_another_package_operation(self):
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.publish()
        self.release(("indi-aok", "2.0-34"))
        with open(self.apt.lock_file, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.install(self.deb_name("indi-aok", "2.0-34"))
        self.assertResult(result, 36, "blocked")
        self.assertIsNone(self.state("indi-aok"))

    def test_dry_run_changes_nothing(self):
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34")
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish()
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))
        before = self.dpkg_status()
        registry_before = self.registry.read_text()

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"), "--dry-run")

        output = self.assertResult(result, 0, "planned")
        self.assertIn("will install librpicam-app 1.8.1-1+tns34", output)
        self.assertNothingChanged(before)
        self.assertEqual(self.registry.read_text(), registry_before)


POSTPROC = "opt/rpicam-apps-postproc/core-postproc.so"
SONAME = "opt/lib/librpicam_app.so.1"


class FileConflictTests(IndiInstallTestCase):
    """Raspberry Pi OS ships rpicam-apps-core and librpicam-app1; the release's
    librpicam-app 1.8.1 ships the same plugin and SONAME link without Replaces.
    Found on a Pi 5: dpkg stopped at unpack and left the driver unconfigured."""

    def raspberry_pi_os_camera_stack(self):
        self.apt.add_package("rpicam-apps-core", "1.15.0-1", files={POSTPROC: "rpi"})
        self.apt.add_package("librpicam-app1", "1.15.0-1", files={SONAME: "rpi"})
        return [("rpicam-apps-core", "1.15.0-1"), ("librpicam-app1", "1.15.0-1")]

    def test_release_dependency_that_overwrites_installed_files_is_refused(self):
        stack = self.raspberry_pi_os_camera_stack()
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34", files={POSTPROC: "tns", SONAME: "tns"})
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish(*stack)
        self.apt.install("rpicam-apps-core", "librpicam-app1")
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))

        output = self.assertResult(result, 37, "failed")
        self.assertIn(f"librpicam-app would overwrite /{SONAME} from librpicam-app1", output)
        self.assertIn(f"librpicam-app would overwrite /{POSTPROC} from rpicam-apps-core", output)
        self.assertNothingChanged(before)
        self.assertEqual(len(self.report()["fileConflicts"]), 2)

    def test_repository_dependency_that_overwrites_installed_files_is_refused(self):
        # The trixie channel: APT itself would install the conflicting library.
        stack = self.raspberry_pi_os_camera_stack()
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34", files={POSTPROC: "tns"})
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish(*stack, ("librpicam-app", "1.8.1-1+tns34"))
        self.apt.install("rpicam-apps-core", "librpicam-app1")
        self.release(("indi-libcamera", "1.2-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"), "--dry-run")

        self.assertResult(result, 37, "failed")
        self.assertNothingChanged(before)
        self.assertEqual(self.report()["fileConflicts"][0]["owner"], "rpicam-apps-core")

    def test_declared_replaces_allows_taking_over_files(self):
        stack = self.raspberry_pi_os_camera_stack()
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34", files={POSTPROC: "tns"},
                             replaces="rpicam-apps-core (<< 1.16)")
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish(*stack)
        self.apt.install("rpicam-apps-core")
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("librpicam-app", "1.8.1-1+tns34")

    def test_two_new_packages_shipping_the_same_file_are_refused(self):
        self.apt.add_package("libone", "1.0", files={"opt/shared/plugin.so": "1"})
        self.apt.add_package("libtwo", "1.0", files={"opt/shared/plugin.so": "2"})
        self.apt.add_package("indi-both", "1.0-34", depends="libone, libtwo")
        self.apt.publish()
        self.release(("indi-both", "1.0-34"), ("libone", "1.0"), ("libtwo", "1.0"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-both", "1.0-34"))

        self.assertResult(result, 37, "failed")
        self.assertNothingChanged(before)

    def test_upgrade_does_not_complete_a_dependency_that_overwrites_files(self):
        # A rig left broken by the old installer while librpicam-app conflicts:
        # the upgrade must not unpack more packages half-way.
        stack = self.raspberry_pi_os_camera_stack()
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34", files={POSTPROC: "tns"})
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish(*stack)
        self.apt.install("rpicam-apps-core", "librpicam-app1")
        PackageStateTests.legacy_install(self, self.apt.packages[("indi-libcamera", "1.2-34")])
        self.apt.publish(*stack, ("librpicam-app", "1.8.1-1+tns34"))

        result = self.apt.run_upgrade()

        self.assertEqual(result.returncode, 21, result.stdout + result.stderr)
        self.assertIn("would overwrite", result.stdout)
        self.assertIsNone(self.state("librpicam-app"))
        self.assertInstalled("rpicam-apps-core", "1.15.0-1")
        self.assertEqual(self.state("indi-libcamera"), "1.2-34 iU")
        report = self.apt.report()
        self.assertEqual(report["brokenPackages"][0]["name"], "indi-libcamera")
        self.assertIn("Completing them automatically was refused: librpicam-app would overwrite", report["message"])


class PackageStateTests(IndiInstallTestCase):
    def legacy_install(self, deb):
        """What install-indi-package.sh did up to this fix."""
        dpkg = ["dpkg", f"--root={self.apt.root}", f"--admindir={self.apt.root}/var/lib/dpkg",
                "--force-script-chrootless"]
        if self.apt.run(*dpkg, "-i", str(deb), check=False).returncode != 0:
            self.apt.run("apt-get", "install", "-f", "-y", check=False)
            return self.apt.run(*dpkg, "-i", str(deb), check=False)
        return None

    def broken_libcamera_rig(self):
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34")
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish()
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))
        result = self.legacy_install(self.apt.packages[("indi-libcamera", "1.2-34")])
        self.assertNotEqual(result.returncode, 0)

    def test_legacy_installer_leaves_the_driver_unpacked(self):
        # Reproduces the field state in the sandbox.
        self.broken_libcamera_rig()
        self.assertEqual(self.state("indi-libcamera"), "1.2-34 iU")
        self.assertIn("indi-libcamera", self.apt.run("dpkg", "--audit", check=False).stdout)

    def test_reinstalling_an_unpacked_driver_installs_its_dependency_and_configures_it(self):
        self.broken_libcamera_rig()

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("indi-libcamera", "1.2-34")
        self.assertInstalled("librpicam-app", "1.8.1-1+tns34")
        self.assertEqual(self.apt.run("dpkg", "--audit", check=False).stdout.strip(), "")

    def test_unrelated_broken_package_is_never_removed_to_install_a_driver(self):
        # --fix-broken is used because dpkg reports breakage, but APT's only fix
        # here would remove indi-other; the plan is refused instead.
        self.apt.add_package("indi-other", "1.0-34", depends="libnowhere")
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.publish()
        self.release(("indi-aok", "2.0-34"))
        self.legacy_install(self.apt.packages[("indi-other", "1.0-34")])
        self.assertEqual(self.state("indi-other"), "1.0-34 iU")
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-aok", "2.0-34"))

        output = self.assertResult(result, 33, "failed")
        self.assertIn("would remove packages (indi-other)", output)
        self.assertNothingChangedExceptAudit(before)
        self.assertEqual(self.state("indi-other"), "1.0-34 iU")

    def assertNothingChangedExceptAudit(self, status_before):
        self.assertEqual(self.dpkg_status(), status_before)

    def test_half_configured_driver_is_completed(self):
        self.apt.add_package("libasi", "1.410-34")
        self.apt.add_package("indi-asi", "2.6-34", depends="libasi")
        self.apt.publish(("libasi", "1.410-34"), ("indi-asi", "2.6-34"))
        self.apt.install("indi-asi")
        self.apt.set_status("indi-asi", "install ok half-configured")
        self.release(("indi-asi", "2.6-34"), ("libasi", "1.410-34"))

        result = self.install(self.deb_name("indi-asi", "2.6-34"))

        self.assertResult(result, 0, "installed")
        self.assertInstalled("indi-asi", "2.6-34")

    def test_fully_installed_driver_is_a_successful_no_op(self):
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.publish(("indi-aok", "2.0-34"))
        self.apt.install("indi-aok")
        self.release(("indi-aok", "2.0-34"))
        before = self.dpkg_status()

        result = self.install(self.deb_name("indi-aok", "2.0-34"))

        self.assertResult(result, 0, "installed")
        self.assertEqual(self.dpkg_status(), before)

    def test_registry_survives_install_and_failure(self):
        self.apt.add_package("indi-aok", "2.0-34")
        self.apt.add_package("indi-broken", "1.0-34", depends="libmissing")
        self.apt.publish()
        self.release(("indi-aok", "2.0-34"), ("indi-broken", "1.0-34"))
        before = self.registry.read_text()

        self.assertEqual(self.install(self.deb_name("indi-broken", "1.0-34")).returncode, 32)
        self.assertEqual(self.registry.read_text(), before)
        result = self.install(self.deb_name("indi-aok", "2.0-34"), "--type", "camera")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        registry = json.loads(self.registry.read_text())
        self.assertEqual(registry["camera"][0]["Name"], "indi_existing_ccd")


class UpgradeRecoveryTests(IndiInstallTestCase):
    def setUp(self):
        super().setUp()
        self.apt.add_package("pinsdaemon", "1.0.6-502")
        self.apt.add_package("librpicam-app", "1.8.1-1+tns34")
        self.apt.add_package("indi-libcamera", "1.2-34", depends="librpicam-app")
        self.apt.publish(("pinsdaemon", "1.0.6-502"))
        self.apt.install("pinsdaemon")
        self.release(("indi-libcamera", "1.2-34"), ("librpicam-app", "1.8.1-1+tns34"))
        PackageStateTests.legacy_install(self, self.apt.packages[("indi-libcamera", "1.2-34")])
        self.assertEqual(self.state("indi-libcamera"), "1.2-34 iU")

    def test_upgrade_names_the_broken_driver_and_its_missing_dependency(self):
        result = self.apt.run_upgrade()

        self.assertEqual(result.returncode, 21, result.stdout + result.stderr)
        report = self.apt.report()
        self.assertEqual(report["errorCode"], "UPGRADE_DEPENDENCY_PROBLEM")
        self.assertEqual(report["brokenPackages"][0]["name"], "indi-libcamera")
        self.assertIn("indi-libcamera depends on librpicam-app; however: Package librpicam-app is not installed.",
                      report["brokenPackages"][0]["problems"])
        self.assertIn("Reinstall the affected INDI driver", report["message"])
        # Never repaired by removing the driver.
        self.assertEqual(self.state("indi-libcamera"), "1.2-34 iU")
        self.assertInstalled("pinsdaemon", "1.0.6-502")

    def test_upgrade_installs_a_missing_dependency_that_apt_can_now_provide(self):
        self.apt.publish(("pinsdaemon", "1.0.6-502"), ("librpicam-app", "1.8.1-1+tns34"))

        result = self.apt.run_upgrade()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertInstalled("indi-libcamera", "1.2-34")
        self.assertInstalled("librpicam-app", "1.8.1-1+tns34")
        self.assertIn(self.apt.report()["outcome"], ("up_to_date", "upgraded"))

    def test_reinstall_from_the_driver_list_then_upgrade(self):
        self.assertEqual(self.apt.run_upgrade().returncode, 21)

        result = self.install(self.deb_name("indi-libcamera", "1.2-34"))
        self.assertResult(result, 0, "installed")

        upgrade = self.apt.run_upgrade()
        self.assertEqual(upgrade.returncode, 0, upgrade.stdout + upgrade.stderr)
        self.assertInstalled("indi-libcamera", "1.2-34")


if __name__ == "__main__":
    unittest.main()
