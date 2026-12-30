import re
import unittest
from unittest import mock

from testlap import report

COMMIT = "df26a0fe831adf603596710c908d91a7571cfce3"

# From aurora-silicon/.github pr-readiness.py, without its extra reasons to ignore a line. A row that is not a pass
# must not count even so.
MAC = re.compile(r"(?<![\w/.-])([JK]\d{3}[a-z]{0,2}|T[68]\d{3}|M[1-5](?: (?:Pro|Max|Ultra|Air|mini))?|Neo|MacBook(?: \w+)?"
                 r"|Mac ?mini|iMac|Mac Studio)(?![\w/.-])", re.I)
FAILED = re.compile(r"\bfail(?:s|ed|ures?)?\b", re.I)
GOOD = re.compile(r"\b(?:booted|boots|ran|tested|pass(?:es|ed)?|ok|clean|works?|working|verified|resumed|woke|no change)\b", re.I)
SENTENCE = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<!\bno)[.!?]+\s+")


def bot_counts(body):
    return any(MAC.search(s) and GOOD.search(s) and any(COMMIT.startswith(h) for h in re.findall(r"\b[0-9a-f]{7,40}\b", s.lower()))
               for line in body.splitlines() if not FAILED.search(line) for s in SENTENCE.split(line))


def lap(*names):
    return {"checks": list(names), "release": "7.4.0-testlap-df26a0fe",
            "source": {"repo": "aurora-silicon/linux", "pr": 7648, "commit": COMMIT, "title": "It works, tested", "origin": "ci",
                       "run_url": "https://github.com/aurora-silicon/linux/actions/runs/1"},
            "machine": {"model": "Apple MacBook Pro (Test Model)", "board": "apple,j999x", "soc": "apple,t6099",
                        "os_firmware": "13.5", "system_firmware": "14.1", "loader": {"stage2_version": "1.0.0b18"},
                        "normal": {"release": "7.3.1-aurora", "cmdline":
                                   "root=UUID=0a1b2c3d-1111-2222-3333-444455556666 rw ip=10.1.2.3 systemd.hostname=wren zswap.enabled=0"}}}


def check(name, status, summary="Summary.", **facts):
    return {"name": name, "title": f"Title of {name}", "status": status, "summary": summary, "facts": facts, "seconds": 1}


def result(*checks, **changes):
    return {"commit": COMMIT, "release": "7.4.0-testlap-df26a0fe", "reached_linux": True, "identity": "ok",
            "ended_by": "checks", "checks": list(checks), **changes}


HEALTH, BLUETOOTH = check("health", "pass"), check("bluetooth_sleep", "pass", not_covered=["a connected device"])
BOTH = lap("health", "bluetooth_sleep")


class Report(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(report, "private_names", lambda: ["wren.lan", "wren", "robin"])
        patch.start()
        self.addCleanup(patch.stop)

    def test_pass_is_counted_and_says_what_was_not_tested(self):
        done = result(HEALTH, BLUETOOTH)
        row = report.row(done, BOTH)
        self.assertTrue(bot_counts(row), row)
        self.assertTrue(row.startswith("**Hardware row:** J999x (T6099, MacBook Pro (Test Model)) at `df26a0fe831a`: **passed**"))
        self.assertIn("- Title of bluetooth_sleep: a connected device.", row)
        self.assertTrue(report.text(done, BOTH).startswith("PASSED: #7648"))
        self.assertIn("a connected device", report.text(done, BOTH))

    def test_row_names_the_measured_baseline_not_the_onboarding_kernel(self):
        row = report.row(result(HEALTH, BLUETOOTH), BOTH, '7.3-fallback')
        self.assertIn('7.3-fallback', row)
        self.assertNotIn(BOTH['machine']['normal']['release'], row)

    def test_anything_but_a_clear_pass_is_never_counted(self):
        bad = {
            "a failed check": (result(HEALTH, check("bluetooth_sleep", "fail", "It works, tested at " + COMMIT)), "FAILED"),
            "failed health": (result(check("health", "fail"), BLUETOOTH), "FAILED"),
            "a failure before the limit": (result(HEALTH, check("bluetooth_sleep", "fail"), ended_by="limit"), "FAILED"),
            "an unclear check": (result(HEALTH, check("bluetooth_sleep", "inconclusive")), "NO CLEAR RESULT"),
            "a status from the future": (result(HEALTH, check("bluetooth_sleep", "great")), "NO CLEAR RESULT"),
            "a missing check": (result(HEALTH), "NO CLEAR RESULT"),
            "health not run": (result(check("health", "skip"), BLUETOOTH), "NO CLEAR RESULT"),
            "the change's check not run": (result(HEALTH, check("bluetooth_sleep", "skip")), "NO CLEAR RESULT"),
            "the time limit": (result(HEALTH, BLUETOOTH, ended_by="limit"), "NO CLEAR RESULT"),
            "another kernel": (result(HEALTH, BLUETOOTH, identity="wrong release"), "NO CLEAR RESULT"),
            "another commit": (result(HEALTH, BLUETOOTH, commit="0" * 40), "NO CLEAR RESULT"),
            "no start": ({"reached_linux": False, "checks": []}, "NO CLEAR RESULT"),
        }
        for name, (done, first) in bad.items():
            with self.subTest(name):
                row = report.row(done, BOTH)
                self.assertFalse(bot_counts(row), row)
                self.assertNotIn("**passed**", row)
                self.assertTrue(report.text(done, BOTH).startswith(first))

    def test_early_end_gives_its_own_reason(self):
        for ending, words in (("limit", "time limit"), ("reset", "restarted by itself"), ("error", "Testlap itself stopped")):
            with self.subTest(ending):
                done = result(ended_by=ending, finished=None)
                self.assertIn(words, report.text(done, BOTH).splitlines()[0])
                self.assertIn(words, report.row(done, BOTH))
                self.assertFalse(bot_counts(report.row(done, BOTH)))

    def test_skipped_part_is_listed_when_another_check_of_the_change_passed(self):
        done = result(HEALTH, BLUETOOTH, check("ssd_idle", "skip", "This kernel does not offer deep sleep."))
        row = report.row(done, lap("health", "bluetooth_sleep", "ssd_idle"))
        self.assertTrue(bot_counts(row))
        self.assertIn("- Title of ssd_idle: This kernel does not offer deep sleep.", row)

    def test_general_check_alone_says_that_the_change_was_not_tested(self):
        row = report.row(result(HEALTH), lap("health"))
        self.assertIn("**passed, general check only**", row.splitlines()[0])
        self.assertIn("- What the change itself does.", row)

    def test_only_fast_laps_disclose_distribution_configuration(self):
        data = lap("health")
        data["source"].update(origin="local", run_url=None)
        for render in (report.text, report.row):
            self.assertNotIn("distribution configuration", render(result(HEALTH), data))
        data["source"]["fast"] = True
        for render in (report.text, report.row):
            self.assertIn("Aurora's distribution configuration", render(result(HEALTH), data))

    def test_interactive_revision_does_not_claim_manual_verification(self):
        data = lap("health")
        data["source"].update(pr=None, repo=None, origin="local", run_url=None)
        data["stay"] = True
        row = report.row(result(HEALTH), data)
        self.assertIn("general check only", row)
        self.assertIn("Manual observations", row)
        self.assertNotIn("with nobody at the Mac", row)
        self.assertIn("commit at " + COMMIT[:12], report.text(result(HEALTH), data))

    def test_explicit_dock_cannot_be_skipped_or_claim_hotplug(self):
        trial = lap("health", "dock", "bluetooth_sleep")
        skipped = result(HEALTH, check("dock", "skip"), BLUETOOTH)
        self.assertFalse(bot_counts(report.row(skipped, trial)))
        passed = result(HEALTH, check("dock", "pass"), BLUETOOTH)
        self.assertIn("not a physical reconnect", report.row(passed, trial))

    def test_private_things_stay_out_of_the_row(self):
        private = ["wren", "robin", "3c:22:fb:01:02:03", "fe80::1c2d:3e4f", "192.168.1.20", "C02XK0ABJGH5", "/home/robin",
                   "0a1b2c3d-1111-2222-3333-444455556666"]
        row = report.row(result(HEALTH, check("bluetooth_sleep", "pass", "Seen: " + ", ".join(private) + " | end")), BOTH)
        for word in private + ["10.1.2.3", "UUID"]:
            self.assertNotIn(word, row)
        self.assertIn("\\| end", row)
        self.assertIn("`zswap.enabled=0`", row)


if __name__ == "__main__":
    unittest.main()
