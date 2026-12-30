#!/usr/bin/env python3
"""Unit tests for go_mod_overrides_monitor.py's pure decision logic.

These tests avoid network access by exercising pure decision functions
(`normalize_cves`, `find_update`, `find_version_bump`, `find_redundant_modules`)
directly with in-memory fixtures, and by mocking the one network call inside
`make_bump_action` (`fetch_minimum_go`), since those are the functions with
real conditional logic worth protecting against regressions.
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parent.parent / "go_mod_overrides_monitor.py"
_spec = importlib.util.spec_from_file_location("go_mod_overrides_monitor", MODULE_PATH)
gmom = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gmom
_spec.loader.exec_module(gmom)  # type: ignore[union-attr]


class NormalizeCvesTests(unittest.TestCase):
    def test_dedups_case_insensitively(self):
        self.assertEqual(
            gmom.normalize_cves("CVE-2026-56851, cve-2026-56851, CVE-2026-12345"),
            ["CVE-2026-12345", "CVE-2026-56851"],
        )

    def test_ignores_blank_entries(self):
        self.assertEqual(gmom.normalize_cves("CVE-2026-1, , CVE-2026-2,"), ["CVE-2026-1", "CVE-2026-2"])


class FindUpdateTests(unittest.TestCase):
    def _affected(self, module_name, fixed):
        return [
            {
                "package": {"ecosystem": "Go", "name": module_name},
                "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}, {"fixed": fixed}]}],
            }
        ]

    def test_bumps_target_and_appends_new_cves(self):
        entry = {"targetVersion": "v0.58.0", "cves": "CVE-2026-11111"}
        vulns = [
            {
                "id": "CVE-2026-22222",
                "aliases": [],
                "affected": self._affected("golang.org/x/net", "0.60.0"),
            },
            {
                "id": "GHSA-xxxx-yyyy-zzzz",
                "aliases": ["CVE-2026-33333"],
                "affected": self._affected("golang.org/x/net", "0.62.0"),
            },
        ]
        result = gmom.find_update("golang.org/x/net", entry, vulns)
        self.assertEqual(result["target_version"], "v0.62.0")
        self.assertEqual(result["new_cves"], ["CVE-2026-22222", "CVE-2026-33333"])

    def test_skips_already_known_cve(self):
        entry = {"targetVersion": "v0.58.0", "cves": "CVE-2026-22222"}
        vulns = [{"id": "CVE-2026-22222", "aliases": [], "affected": self._affected("golang.org/x/net", "0.60.0")}]
        self.assertIsNone(gmom.find_update("golang.org/x/net", entry, vulns))

    def test_ignores_withdrawn_vuln(self):
        entry = {"targetVersion": "v0.58.0", "cves": "CVE-2026-11111"}
        vulns = [
            {
                "id": "CVE-2026-22222",
                "withdrawn": "2026-01-01T00:00:00Z",
                "affected": self._affected("golang.org/x/net", "0.60.0"),
            }
        ]
        self.assertIsNone(gmom.find_update("golang.org/x/net", entry, vulns))

    def test_ignores_fix_at_or_below_current_target(self):
        entry = {"targetVersion": "v0.60.0", "cves": "CVE-2026-11111"}
        vulns = [{"id": "CVE-2026-22222", "affected": self._affected("golang.org/x/net", "0.59.0")}]
        self.assertIsNone(gmom.find_update("golang.org/x/net", entry, vulns))

    def test_ignores_unfixed_vuln(self):
        entry = {"targetVersion": "v0.58.0", "cves": "CVE-2026-11111"}
        vulns = [
            {
                "id": "CVE-2026-22222",
                "affected": [
                    {
                        "package": {"ecosystem": "Go", "name": "golang.org/x/net"},
                        "ranges": [{"type": "SEMVER", "events": [{"introduced": "0"}]}],
                    }
                ],
            }
        ]
        self.assertIsNone(gmom.find_update("golang.org/x/net", entry, vulns))


class FindVersionBumpTests(unittest.TestCase):
    def test_bumps_when_newer_version_is_available(self):
        entry = {"targetVersion": "v0.60.0", "cves": "CVE-2026-11111"}
        self.assertEqual(gmom.find_version_bump(entry, "v0.65.0"), "v0.65.0")

    def test_no_bump_when_latest_equals_target(self):
        entry = {"targetVersion": "v0.65.0", "cves": "CVE-2026-11111"}
        self.assertIsNone(gmom.find_version_bump(entry, "v0.65.0"))

    def test_no_bump_when_latest_is_older(self):
        entry = {"targetVersion": "v0.65.0", "cves": "CVE-2026-11111"}
        self.assertIsNone(gmom.find_version_bump(entry, "v0.64.0"))


class MakeBumpActionTests(unittest.TestCase):
    def test_fast_track_modules_constant_matches_watchlist_intent(self):
        self.assertEqual(
            gmom.FAST_TRACK_MODULES,
            {"golang.org/x/net", "golang.org/x/text", "golang.org/x/crypto"},
        )

    def test_key_is_version_scoped_not_cve_scoped(self):
        entry = {"targetVersion": "v0.60.0", "cves": "CVE-2026-11111"}
        with mock.patch.object(gmom, "fetch_minimum_go", return_value="1.26.0"):
            action = gmom.make_bump_action("golang.org/x/net", entry, "v0.65.0")
        self.assertEqual(action["key"], "golang.org/x/net:bump:v0.65.0")
        self.assertEqual(action["type"], "bump")
        self.assertIn('Set `"targetVersion"` to `"v0.65.0"`', action["prompt"])



    def setUp(self):
        self.policy = {
            "golang.org/x/net": {"targetVersion": "v0.62.0", "cves": "CVE-2026-X"},
            "golang.org/x/text": {"targetVersion": "v0.20.0", "cves": "CVE-2026-Y"},
        }

    def test_redundant_when_all_importers_already_satisfy_target(self):
        per_consumer = {
            "rancher/image-build-a": {"golang.org/x/net": "v0.63.0", "golang.org/x/text": None},
            "rancher/image-build-b": {"golang.org/x/net": "v0.65.0", "golang.org/x/text": "v0.18.0"},
        }
        self.assertEqual(gmom.find_redundant_modules(self.policy, per_consumer), ["golang.org/x/net"])

    def test_not_redundant_when_one_importer_is_behind(self):
        per_consumer = {
            "rancher/image-build-a": {"golang.org/x/net": "v0.61.0", "golang.org/x/text": None},
        }
        self.assertEqual(gmom.find_redundant_modules(self.policy, per_consumer), [])

    def test_not_redundant_with_zero_importers(self):
        per_consumer = {
            "rancher/image-build-a": {"golang.org/x/net": None, "golang.org/x/text": None},
        }
        self.assertEqual(gmom.find_redundant_modules(self.policy, per_consumer), [])

    def test_unresolved_consumer_blocks_every_module(self):
        per_consumer = {
            "rancher/image-build-a": {"golang.org/x/net": "v0.63.0", "golang.org/x/text": "v0.25.0"},
            "rancher/image-build-b": gmom.UNRESOLVED,
        }
        self.assertEqual(gmom.find_redundant_modules(self.policy, per_consumer), [])


class RemovalActionTests(unittest.TestCase):
    def test_removes_whole_entry_when_last_cve_pruned(self):
        entry = {"targetVersion": "v0.1.0", "cves": "CVE-2026-99999"}
        action = gmom.make_remove_rejected_action("example.com/mod", entry, "CVE-2026-99999")
        self.assertIn('Remove the entire `"example.com/mod"` entry', action["prompt"])

    def test_keeps_remaining_cves_when_not_the_last(self):
        entry = {"targetVersion": "v0.1.0", "cves": "CVE-2026-99999, CVE-2026-11111"}
        action = gmom.make_remove_rejected_action("example.com/mod", entry, "CVE-2026-99999")
        self.assertIn("keeping: CVE-2026-11111", action["prompt"])


class ExtractUpstreamSourceTests(unittest.TestCase):
    def test_single_clone_with_literal_branch(self):
        dockerfile = "RUN git clone -b v1.2.3 --depth=1 -- https://github.com/kubernetes/kubernetes.git /src\n"
        self.assertEqual(gmom.extract_upstream_source(dockerfile), ("kubernetes", "kubernetes", "v1.2.3"))

    def test_shell_expanded_branch_falls_back_to_none(self):
        dockerfile = (
            "RUN git clone -b $(/semver-parse.sh ${TAG} all) --depth=1 -- "
            "https://github.com/kubernetes/kubernetes.git /src\n"
        )
        self.assertEqual(gmom.extract_upstream_source(dockerfile), ("kubernetes", "kubernetes", None))

    def test_ambiguous_multiple_clones_is_unresolved(self):
        dockerfile = (
            "RUN git clone https://github.com/org-a/repo-a.git /a\n"
            "RUN git clone https://github.com/org-b/repo-b.git /b\n"
        )
        self.assertIsNone(gmom.extract_upstream_source(dockerfile))

    def test_no_clone_is_unresolved(self):
        self.assertIsNone(gmom.extract_upstream_source("FROM golang:1.26\n"))


class ParseRequiredVersionTests(unittest.TestCase):
    def test_finds_module_in_require_block(self):
        gomod = (
            "module k8s.io/kubernetes\n\ngo 1.26\n\nrequire (\n"
            "\tgolang.org/x/net v0.57.0\n\tgolang.org/x/text v0.21.0 // indirect\n)\n"
        )
        self.assertEqual(gmom.parse_required_version(gomod, "golang.org/x/net"), "v0.57.0")
        self.assertEqual(gmom.parse_required_version(gomod, "golang.org/x/text"), "v0.21.0")

    def test_finds_single_line_require(self):
        gomod = "module example.com/foo\n\ngo 1.26\n\nrequire golang.org/x/net v0.57.0\n"
        self.assertEqual(gmom.parse_required_version(gomod, "golang.org/x/net"), "v0.57.0")

    def test_returns_none_when_not_required(self):
        gomod = "module example.com/foo\n\ngo 1.26\n\nrequire (\n\tgolang.org/x/text v0.21.0\n)\n"
        self.assertIsNone(gmom.parse_required_version(gomod, "golang.org/x/net"))


if __name__ == "__main__":
    unittest.main()
