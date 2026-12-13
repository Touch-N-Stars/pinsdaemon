"""Unit tests for INDI 3rdparty installs that need neither root nor dpkg.

URL validation, Debian file names and relations (pins-indi-install.py), the
broken-package report of the system upgrade (pins-upgrade-report.py), and the
dpkg states the INDI package list reports (app/main.py).
"""
import asyncio
import importlib.util
import unittest
from pathlib import Path
from unittest import mock

from app import main

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load("pins_indi_install", "pins-indi-install.py")
report = load("pins_upgrade_report_for_indi", "pins-upgrade-report.py")

TAG = "indi3rdparty-v2.2.6-34"
BASE = f"https://github.com/acocalypso/indi3rdparty/releases/download/{TAG}/"
LIBRPICAM = "librpicam-app_1.8.1-1+tns34_arm64.deb"


class UrlValidationTests(unittest.TestCase):
    def assertRefused(self, url, asset=LIBRPICAM):
        with self.assertRaises(helper.InstallError) as ctx:
            helper.validate_asset_url(url, asset)
        self.assertEqual(ctx.exception.code, helper.EXIT_INVALID_REQUEST)

    def test_github_encoded_plus_matches_the_asset_name(self):
        url = BASE + "librpicam-app_1.8.1-1%2Btns34_arm64.deb"
        self.assertEqual(helper.validate_asset_url(url, LIBRPICAM), TAG)
        self.assertEqual(helper.validate_asset_url(BASE.lower().replace(TAG.lower(), TAG)
                                                   + "librpicam-app_1.8.1-1%2btns34_arm64.deb", LIBRPICAM), TAG)

    def test_literal_plus_is_accepted_too(self):
        self.assertEqual(helper.validate_asset_url(BASE + LIBRPICAM, LIBRPICAM), TAG)

    def test_plain_names_are_accepted(self):
        self.assertEqual(helper.validate_asset_url(BASE + "indi-asi_2.6-34_arm64.deb", "indi-asi_2.6-34_arm64.deb"), TAG)

    def test_expected_tag_is_enforced(self):
        with self.assertRaises(helper.InstallError):
            helper.validate_asset_url(BASE + LIBRPICAM, LIBRPICAM, expected_tag="indi3rdparty-v2.2.6-33")

    def test_malicious_and_malformed_urls_are_refused(self):
        encoded = "librpicam-app_1.8.1-1%2Btns34_arm64.deb"
        for url in (
            "",
            "http://github.com/acocalypso/indi3rdparty/releases/download/" + TAG + "/" + encoded,
            "https://github.com.evil.example/acocalypso/indi3rdparty/releases/download/" + TAG + "/" + encoded,
            "https://github.com:443/acocalypso/indi3rdparty/releases/download/" + TAG + "/" + encoded,
            "https://user@github.com/acocalypso/indi3rdparty/releases/download/" + TAG + "/" + encoded,
            "https://github.com/acocalypso/other/releases/download/" + TAG + "/" + encoded,
            "https://github.com/acocalypso/indi3rdparty/releases/download/" + TAG + "/x/" + encoded,
            "https://github.com/acocalypso/indi3rdparty/releases/download/../" + encoded,
            "https://github.com/acocalypso/indi3rdparty/releases/download/%2E%2E/" + encoded,
            BASE + "..%2F" + encoded,
            BASE + "%2E%2E%2F" + encoded,
            BASE + encoded + "?download=1",
            BASE + encoded + "#frag",
            BASE + "librpicam-app_1.8.1-1%252Btns34_arm64.deb",  # double encoding
            BASE + "librpicam-app_1.8.1-1%2Btns34_arm64.deb%00",
            BASE + "librpicam-app_1.8.1-1%20tns34_arm64.deb",
            BASE + "librpicam-app_1.8.1-1 tns34_arm64.deb",
            BASE + "librpicam-app_1.8.1-1+tns34_arm64.deb\n",
            BASE + "indi-asi_2.6-34_arm64.deb",  # another asset
        ):
            with self.subTest(url=url):
                self.assertRefused(url)

    def test_unsafe_asset_names_are_refused(self):
        for asset in ("../librpicam-app_1.8.1_arm64.deb", "librpicam-app.deb", "x_1_arm64.tar",
                      "indi-asi-dbgsym_2.6-34_arm64.deb", "indi-asi-dbg_2.6-34_arm64.deb", "/etc/passwd"):
            with self.subTest(asset=asset):
                self.assertRefused(BASE + asset.replace("+", "%2B"), asset)


class NameAndRelationTests(unittest.TestCase):
    def test_deb_filename(self):
        self.assertEqual(helper.parse_deb_filename(LIBRPICAM), ("librpicam-app", "1.8.1-1+tns34", "arm64"))
        self.assertEqual(helper.parse_deb_filename("libstdc++6_14.2.0-19_arm64.deb"),
                         ("libstdc++6", "14.2.0-19", "arm64"))
        self.assertIsNone(helper.parse_deb_filename("README.md"))
        self.assertIsNone(helper.parse_deb_filename("a/b_1_arm64.deb"))

    def test_relations_with_versions_alternatives_and_qualifiers(self):
        groups = helper.parse_relations(
            "libc6 (>= 2.34), libcamera0.4 (>= 0.4.0) | libcamera0.5, python3:any,\n libfoo (<< 2) [arm64] <!nocheck>,"
            " libold (> 1)")
        self.assertEqual([helper.format_group(g) for g in groups], [
            "libc6 (>= 2.34)", "libcamera0.4 (>= 0.4.0) | libcamera0.5", "python3", "libfoo (<< 2)", "libold (>= 1)"])

    def test_unparseable_relation_is_an_invalid_package(self):
        with self.assertRaises(helper.InstallError) as ctx:
            helper.parse_relations("libfoo (>= )")
        self.assertEqual(ctx.exception.code, helper.EXIT_INVALID_PACKAGE)

    def test_provides(self):
        self.assertEqual(helper.parse_provides("libtoupcam-sdk (= 60), toupcam"),
                         [("libtoupcam-sdk", "60"), ("toupcam", None)])

    def test_protected_packages(self):
        for name in ("linux-image-rpi-v8", "linux-headers-rpi-v8-16k", "raspberrypi-bootloader", "raspi-firmware",
                     "pins", "pinsdaemon", "pins-plugin-touch-n-stars"):
            self.assertTrue(helper.is_protected(name), name)
        for name in ("librpicam-app", "indi-libcamera", "libindi1", "pinsx"):
            self.assertFalse(helper.is_protected(name), name)

    def test_epoch_is_not_part_of_the_file_name(self):
        self.assertEqual(helper.strip_epoch("1:6.18.50-1+rpt1"), "6.18.50-1+rpt1")
        self.assertEqual(helper.strip_epoch("1.2-34"), "1.2-34")


class UpgradeReportBrokenPackageTests(unittest.TestCase):
    AUDIT = (
        "The following packages are only half configured, probably due to problems\n"
        "configuring them the first time.  The configuration should be retried using\n"
        "dpkg --configure <package> or the configure option in the dselect menu:\n"
        " indi-libcamera       INDI driver for libcamera\n"
    )
    CONFIGURE = (
        "dpkg: dependency problems prevent configuration of indi-libcamera:\n"
        " indi-libcamera depends on librpicam-app; however:\n"
        "  Package librpicam-app is not installed.\n"
        "\n"
        "dpkg: error processing package indi-libcamera (--configure):\n"
        " dependency problems - leaving unconfigured\n"
        "Errors were encountered while processing:\n"
        " indi-libcamera\n"
    )
    SIMULATION = (
        "You might want to run 'apt --fix-broken install' to correct these.\n"
        "The following packages have unmet dependencies:\n"
        " indi-libcamera : Depends: librpicam-app but it is not installable\n"
        "E: Unmet dependencies. Try 'apt --fix-broken install' with no packages (or specify a solution).\n"
    )

    def test_broken_packages_name_the_missing_dependency(self):
        broken = report.broken_packages(self.AUDIT, self.CONFIGURE)
        self.assertEqual(broken, [{"name": "indi-libcamera", "problems": [
            "indi-libcamera depends on librpicam-app; however: Package librpicam-app is not installed."]}])

    def test_check_plan_explains_the_blocked_upgrade(self):
        broken = report.broken_packages(self.AUDIT, self.CONFIGURE)
        code, message = report.check_plan(self.SIMULATION, 100, set(), broken)
        self.assertEqual(code, report.EXIT_DEPENDENCY_PROBLEM)
        self.assertIn("indi-libcamera (indi-libcamera depends on librpicam-app", message)
        self.assertIn("Reinstall the affected INDI driver", message)

    def test_check_plan_without_broken_packages_is_unchanged(self):
        code, message = report.check_plan(self.SIMULATION, 100, set())
        self.assertEqual(code, report.EXIT_DEPENDENCY_PROBLEM)
        self.assertTrue(message.startswith("APT cannot resolve the upgrade:"))

    def test_audit_without_configure_log(self):
        self.assertEqual(report.broken_packages(self.AUDIT, None), [{"name": "indi-libcamera", "problems": []}])
        self.assertEqual(report.broken_packages("", self.CONFIGURE), [])


class PackageStateTests(unittest.TestCase):
    OUTPUT = (
        "indi-libcamera\t1.2-34\tiU \n"
        "librpicam-app\t1.8.1-1+tns34\tiF \n"
        "indi-asi\t2.6-34\tii \n"
        "indi-sx\t1.16-34\thi \n"
        "indi-qhy\t2.7-34\trc \n"
        "indi-gone\t\tpn \n"
        "indi-reinst\t1.0\tiiR\n"
        "indi-trig\t1.0\tit \n"
        "libmulti\t1.0\tiU \n"
        "libmulti\t1.0\tii \n"
    )

    def test_only_configured_packages_are_installed(self):
        states = main._parse_package_states(self.OUTPUT)
        self.assertEqual(states["indi-libcamera"], ("1.2-34", "unpacked"))
        self.assertEqual(states["librpicam-app"], ("1.8.1-1+tns34", "half-configured"))
        self.assertEqual(states["indi-asi"], ("2.6-34", "installed"))
        self.assertEqual(states["indi-sx"], ("1.16-34", "installed"))
        self.assertEqual(states["indi-qhy"], ("2.7-34", "config-files"))
        self.assertNotIn("indi-gone", states)
        self.assertEqual(states["indi-reinst"][1], "reinst-required")
        self.assertEqual(states["indi-trig"][1], "triggers-pending")
        self.assertEqual(states["libmulti"][1], "installed")

    def test_installed_versions_exclude_broken_and_removed_packages(self):
        with mock.patch.object(main, "_get_package_states",
                               mock.AsyncMock(return_value=main._parse_package_states(self.OUTPUT))):
            versions = asyncio.run(main._get_installed_package_versions())
        self.assertEqual(sorted(versions), ["indi-asi", "indi-sx", "libmulti"])

    def test_indi_list_reports_unconfigured_drivers_as_needing_repair(self):
        assets = [
            {"name": "indi-libcamera_1.2-34_arm64.deb", "downloadUrl": BASE + "indi-libcamera_1.2-34_arm64.deb"},
            {"name": "indi-asi_2.6-34_arm64.deb", "downloadUrl": BASE + "indi-asi_2.6-34_arm64.deb"},
            {"name": "indi-qhy_2.7-34_arm64.deb", "downloadUrl": BASE + "indi-qhy_2.7-34_arm64.deb"},
            {"name": LIBRPICAM, "downloadUrl": BASE + "librpicam-app_1.8.1-1%2Btns34_arm64.deb"},
        ]
        with mock.patch.object(main, "_fetch_indi_release_assets", return_value=assets), \
                mock.patch.object(main, "_get_package_states",
                                  mock.AsyncMock(return_value=main._parse_package_states(self.OUTPUT))):
            every = {p.name: p for p in asyncio.run(main._build_indi_packages(False, None))}
            not_installed = {p.name for p in asyncio.run(main._build_indi_packages(True, None))}

        self.assertFalse(every["indi-libcamera"].installed)
        self.assertIsNone(every["indi-libcamera"].installedVersion)
        self.assertTrue(every["indi-libcamera"].needsRepair)
        self.assertEqual(every["indi-libcamera"].installState, "unpacked")
        self.assertTrue(every["indi-asi"].installed)
        self.assertEqual(every["indi-asi"].installedVersion, "2.6-34")
        self.assertFalse(every["indi-asi"].needsRepair)
        self.assertFalse(every["indi-qhy"].installed)
        self.assertFalse(every["indi-qhy"].needsRepair)  # removed, config files only
        self.assertEqual(every["librpicam-app"].installState, "half-configured")
        # Broken drivers stay installable from the list.
        self.assertEqual(not_installed, {"indi-libcamera", "indi-qhy", "librpicam-app"})


if __name__ == "__main__":
    unittest.main()
