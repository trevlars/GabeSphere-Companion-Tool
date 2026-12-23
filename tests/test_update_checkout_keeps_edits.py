"""scripts/gamesphere-update-checkout.sh: a Linux release update keeps the host's own edits.

Up to 1.5.43 the installer ran `git reset --hard` before checking out a release, so an HTPC's own
edits to tracked files (its audio scripts, a controller rule) were lost on every auto-update and the
update had to be held. The helper sets the edits aside, moves to the release and merges them back;
when they no longer apply it returns to the old version with them and exits 3.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "scripts" / "gamesphere-update-checkout.sh"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}


@unittest.skipIf(os.name == "nt" or not shutil.which("bash") or not shutil.which("git"),
                 "bash and git checkout helper (Linux installs)")
class UpdateCheckoutKeepsEditsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gs-update-checkout-"))
        self.env = {**os.environ, **GIT_ENV, "HOME": str(self.tmp)}
        self.env.pop("GAMESPHERE_KEEP_LOCAL_EDITS", None)
        src = self.tmp / "src"
        src.mkdir()
        self.git(src, "init", "-q")
        (src / ".gitignore").write_text(".env\n")
        (src / "audio.sh").write_text("echo tap\n")
        (src / "rules.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 5\n")
        (src / "version.txt").write_text("1\n")
        self.git(src, "add", "-A")
        self.git(src, "commit", "-qm", "v1")
        self.git(src, "tag", "v1")
        (src / "version.txt").write_text("2\n")
        (src / "rules.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 50\n")
        self.git(src, "commit", "-qam", "v2")
        self.git(src, "tag", "v2")
        self.dir = self.tmp / "install"
        self.git(self.tmp, "clone", "-q", str(src), str(self.dir))
        self.git(self.dir, "checkout", "-q", "--detach", "v1")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def update(self, ref="v2", **extra_env):
        return subprocess.run(["bash", str(HELPER), str(self.dir), ref], env={**self.env, **extra_env},
                              capture_output=True, text=True)

    def head_tag(self):
        return self.git(self.dir, "describe", "--tags").strip()

    def test_edit_to_a_file_the_release_did_not_touch_is_kept(self):
        (self.dir / "audio.sh").write_text("echo virtual sink\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual((self.dir / "audio.sh").read_text(), "echo virtual sink\n")
        self.assertEqual((self.dir / "version.txt").read_text(), "2\n")
        self.assertEqual(self.git(self.dir, "stash", "list"), "")

    def test_edit_to_other_lines_of_a_changed_file_is_merged(self):
        (self.dir / "rules.py").write_text("A = 10\nB = 2\nC = 3\nD = 4\nE = 5\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual((self.dir / "rules.py").read_text(), "A = 10\nB = 2\nC = 3\nD = 4\nE = 50\n")

    def test_conflicting_edit_stops_the_update_and_keeps_old_version_with_edit(self):
        (self.dir / "rules.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 7\n")
        r = self.update()
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.head_tag(), "v1")
        self.assertEqual((self.dir / "rules.py").read_text(), "A = 1\nB = 2\nC = 3\nD = 4\nE = 7\n")
        self.assertEqual((self.dir / "version.txt").read_text(), "1\n")
        self.assertEqual(self.git(self.dir, "stash", "list"), "")
        self.assertEqual(self.git(self.dir, "diff", "--name-only").split(), ["rules.py"])

    def test_clean_checkout_just_moves(self):
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual(self.git(self.dir, "status", "--porcelain"), "")

    def test_opt_out_discards_edits_as_before(self):
        (self.dir / "audio.sh").write_text("echo virtual sink\n")
        r = self.update(GAMESPHERE_KEEP_LOCAL_EDITS="0")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual((self.dir / "audio.sh").read_text(), "echo tap\n")

    def test_missing_release_tag_puts_old_version_and_edits_back(self):
        (self.dir / "audio.sh").write_text("echo virtual sink\n")
        r = self.update(ref="v9")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotEqual(r.returncode, 3)
        self.assertEqual(self.head_tag(), "v1")
        self.assertEqual((self.dir / "audio.sh").read_text(), "echo virtual sink\n")
        self.assertEqual(self.git(self.dir, "stash", "list"), "")

    def test_staged_edit_is_kept(self):
        (self.dir / "audio.sh").write_text("echo virtual sink\n")
        self.git(self.dir, "add", "audio.sh")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual((self.dir / "audio.sh").read_text(), "echo virtual sink\n")

    def test_same_edit_as_the_release_leaves_nothing_behind(self):
        (self.dir / "rules.py").write_text("A = 1\nB = 2\nC = 3\nD = 4\nE = 50\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.head_tag(), "v2")
        self.assertEqual(self.git(self.dir, "status", "--porcelain"), "")

    def test_untracked_leftovers_go_ignored_files_stay(self):
        (self.dir / "leftover.txt").write_text("x\n")
        (self.dir / ".env").write_text("STEAM=/x\n")
        (self.dir / "audio.sh").write_text("echo virtual sink\n")
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.dir / "leftover.txt").exists())
        self.assertEqual((self.dir / ".env").read_text(), "STEAM=/x\n")
        self.assertEqual((self.dir / "audio.sh").read_text(), "echo virtual sink\n")


if __name__ == "__main__":
    unittest.main()
