"""固定审核版本、Git 现场与显式范围的集成测试。"""

import codecs
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from review_snapshot import ReviewSnapshot, SnapshotConflict, SnapshotError, freeze_snapshot


class ReviewSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-snapshot-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.state = self.root / "review-state"

    def git(self, *args, check=True):
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, check=check)
        return result.stdout.decode().strip()

    def init(self):
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Snapshot Test")
        self.git("config", "user.email", "snapshot@example.invalid")
        self.write("src/main.py", "original\n")
        self.write(".gitignore", "ignored/\n")
        self.git("add", ".")
        self.git("commit", "-m", "baseline")

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target

    def test_working_preserves_index_head_and_fixed_view(self):
        self.init()
        self.write("src/main.py", "staged\n")
        self.git("add", "src/main.py")
        self.write("src/main.py", "working\n")
        self.write("new.py", "new source\n")
        self.write("ignored/hidden.py", "hidden source\n")
        index = (self.repo / ".git/index").read_bytes()
        head = self.git("rev-parse", "HEAD")
        entries = self.git("ls-files", "--stage")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.assertEqual(snapshot.read("src/main.py")["text"], "working\n")
        self.assertEqual(snapshot.read("new.py")["text"], "new source\n")
        self.assertEqual(snapshot.files["new.py"]["change"], "added")
        self.assertEqual(snapshot.files["src/main.py"]["change"], "modified")
        self.assertEqual(snapshot.files[".gitignore"]["change"], "unchanged")
        self.assertNotIn("ignored/hidden.py", snapshot.files)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("ls-files", "--stage"), entries)
        self.write("src/main.py", "edited after review started\n")
        loaded = ReviewSnapshot.load(snapshot.root)
        self.assertEqual(loaded.read("src/main.py")["text"], "working\n")
        self.assertEqual(loaded.read("src/main.py", "baseline")["text"], "original\n")

    def test_index_uses_copy_including_alternate_index(self):
        self.init()
        self.write("src/main.py", "staged\n")
        self.git("add", "src/main.py")
        self.write("src/main.py", "unstaged\n")
        alternate = self.root / "alternate.index"
        alternate.write_bytes((self.repo / ".git/index").read_bytes())
        before = alternate.read_bytes()
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(alternate)}):
            snapshot = freeze_snapshot(self.repo, self.state, target="index")
        self.assertEqual(snapshot.read("src/main.py")["text"], "staged\n")
        self.assertEqual(alternate.read_bytes(), before)

    def test_explicit_ignored_does_not_leak_into_later_scope(self):
        self.init()
        self.write("ignored/one.py", "one\n")
        self.write("ignored/two.py", "two\n")
        snapshot = freeze_snapshot(self.repo, self.state, includes=["ignored/one.py"])
        self.assertEqual(snapshot.target_paths, ["ignored/one.py"])
        self.assertEqual(snapshot.read("ignored/one.py")["text"], "one\n")
        self.assertNotIn("ignored/two.py", snapshot.files)
        ordinary = freeze_snapshot(self.repo, self.state)
        self.assertNotIn("ignored/one.py", ordinary.files)

    def test_native_pathspec_excludes_and_line_ranges(self):
        self.init()
        self.write("src/a.py", "a\nb\nc\n")
        self.write("src/b.js", "js\n")
        snapshot = freeze_snapshot(self.repo, self.state, includes=[":(glob)src/*.py"],
                                   excludes=["src/main.py"], line_ranges=["src/a.py:1:2", "src/a.py:2:3"])
        self.assertEqual(snapshot.target_paths, ["src/a.py"])
        self.assertEqual(snapshot.line_ranges, {"src/a.py": [[1, 3]]})
        self.assertIn("src/b.js", snapshot.files)
        with self.assertRaises(SnapshotError):
            freeze_snapshot(self.repo, self.state, includes=["absent.py"])

    def test_changes_delete_and_cross_directory_rename(self):
        self.init()
        self.write("src/delete.py", "delete\n")
        self.git("add", ".")
        self.git("commit", "-m", "more baseline")
        (self.repo / "src/delete.py").unlink()
        self.git("mv", "src/main.py", "renamed.py")
        snapshot = freeze_snapshot(self.repo, self.state, scope="changes")
        self.assertEqual(snapshot.target_paths, ["renamed.py", "src/delete.py", "src/main.py"])
        self.assertEqual(snapshot.read("src/delete.py", "baseline")["text"], "delete\n")
        self.assertEqual(snapshot.baseline_files["src/delete.py"]["change"], "deleted")
        only_src = freeze_snapshot(self.repo, self.state, scope="changes", includes=["src"])
        self.assertEqual(only_src.target_paths, ["src/delete.py", "src/main.py"])

    def test_binary_symlink_wide_text_and_submodule_are_metadata(self):
        self.init()
        (self.repo / "binary.bin").write_bytes(b"\0\xff\0")
        (self.repo / "wide.py").write_bytes(codecs.BOM_UTF16_LE + "wide\n".encode("utf-16-le"))
        (self.repo / "outside").symlink_to(self.root / "private")
        self.git("update-index", "--add", "--cacheinfo", "160000," + self.git("rev-parse", "HEAD") + ",module")
        index_snapshot = freeze_snapshot(self.repo, self.state / "index", target="index")
        self.assertEqual(index_snapshot.files["module"]["reason"], "submodule_or_special")
        self.assertIsNone(index_snapshot.read("module")["text"])
        self.assertFalse((index_snapshot.root / "current/module").exists())
        snapshot = freeze_snapshot(self.repo, self.state / "working")
        self.assertIsNone(snapshot.read("binary.bin")["text"])
        self.assertEqual(snapshot.read("wide.py")["text"], "wide\n")
        self.assertEqual(snapshot.files["outside"]["reason"], "symlink")
        self.assertFalse((snapshot.root / "current/outside").exists())
        with self.assertRaises(SnapshotError):
            snapshot.read("../private")

    def test_directory_mode_has_no_business_git_and_honors_explicit_files(self):
        self.write(".gitignore", "ignored/\n")
        self.write("src.py", "source\n")
        self.write("ignored/secret.py", "selected\n")
        self.write(".clarity/current/private.md", "sidecar\n")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.assertEqual(snapshot.source_kind, "directory")
        self.assertIn("src.py", snapshot.files)
        self.assertNotIn("ignored/secret.py", snapshot.files)
        self.assertNotIn(".clarity/current/private.md", snapshot.files)
        explicit = freeze_snapshot(self.repo, self.state, includes=["ignored/secret.py"])
        self.assertEqual(explicit.target_paths, ["ignored/secret.py"])
        self.assertFalse((self.repo / ".git").exists())

    def test_directory_without_git_streams_large_source_and_keeps_explicit_ignored_scope(self):
        self.write(".gitignore", "ignored/\n")
        self.write("big.py", "source = 1\n" * 180000)
        self.write("ignored/chosen.py", "chosen\n")
        self.write("ignored/other.py", "not selected\n")
        (self.repo / "binary").write_bytes(b"\0binary")
        with patch("review_snapshot.shutil.which", return_value=None):
            snapshot = freeze_snapshot(self.repo, self.state, includes=["big.py", "ignored/chosen.py"])
        self.assertEqual(snapshot.target_paths, ["big.py", "ignored/chosen.py"])
        self.assertEqual(snapshot.read("ignored/chosen.py")["text"], "chosen\n")
        self.assertGreater(snapshot.files["big.py"]["size"], 1500000)
        self.assertIsNone(snapshot.read("binary")["text"])
        self.assertFalse((self.repo / ".git").exists())
        self.write("ignored/chosen.py", "live changed\n")
        self.assertEqual(ReviewSnapshot.load(snapshot.root).read("ignored/chosen.py")["text"], "chosen\n")

    def test_clean_merge_candidate_and_conflict_preserve_working_branch(self):
        self.init()
        self.git("branch", "target")
        self.git("switch", "target")
        self.write("target.py", "target\n")
        self.git("add", ".")
        self.git("commit", "-m", "target change")
        self.git("switch", "main")
        self.write("candidate.py", "candidate\n")
        index = (self.repo / ".git/index").read_bytes()
        head = self.git("rev-parse", "HEAD")
        snapshot = freeze_snapshot(self.repo, self.state, merge_target="target", scope="changes")
        self.assertEqual(snapshot.target_paths, ["candidate.py"])
        self.assertIn("target.py", snapshot.files)
        self.assertNotEqual(snapshot.source_tree, snapshot.tree)
        self.assertNotEqual(snapshot.source_commit, snapshot.commit)
        proposal = self.git("show", snapshot.source_commit + ":candidate.py")
        self.assertEqual(proposal, "candidate")
        restored = ReviewSnapshot.load(snapshot.root)
        self.assertEqual(restored.source_commit, snapshot.source_commit)
        self.assertEqual(restored.source_tree, snapshot.source_tree)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.git("switch", "target")
        self.write("src/main.py", "target conflict\n")
        self.git("add", "src/main.py")
        self.git("commit", "-m", "target conflict")
        self.git("switch", "main")
        self.write("src/main.py", "working conflict\n")
        with self.assertRaises(SnapshotConflict) as caught:
            freeze_snapshot(self.repo, self.state, merge_target="target")
        self.assertEqual(caught.exception.details["code"], "merge_conflict")
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.assertEqual((self.repo / "src/main.py").read_text(), "working conflict\n")

    def test_unborn_empty_and_unusual_filenames(self):
        self.git("init", "-b", "main")
        empty = freeze_snapshot(self.repo, self.state)
        self.assertEqual(empty.target_paths, [])
        unusual = "space and ü\nname.py"
        self.write(unusual, "hello\n")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.assertEqual(snapshot.read(unusual)["text"], "hello\n")
        self.assertIsNone(snapshot.baseline_tree)

    def test_merge_preserves_proposal_identity_after_its_branch_moves(self):
        self.init()
        self.git("branch", "target")
        self.git("switch", "target")
        self.write("target.py", "target\n")
        self.git("add", ".")
        self.git("commit", "-m", "target contribution")
        self.git("switch", "main")
        self.write("proposal.py", "proposal\n")
        self.git("add", ".")
        self.git("commit", "-m", "proposal contribution")
        proposal = self.git("rev-parse", "HEAD")
        snapshot = freeze_snapshot(self.repo, self.state, target="main", merge_target="target")
        self.git("reset", "--hard", "target")
        self.git("reflog", "expire", "--expire=now", "--all")
        self.git("gc", "--prune=now")
        restored = ReviewSnapshot.load(snapshot.root)
        self.assertEqual(restored.source_commit, proposal)
        self.assertEqual(self.git("show", restored.source_commit + ":proposal.py"), "proposal")
        self.assertNotEqual(restored.source_commit, self.git("rev-parse", "main"))
        self.assertNotEqual(restored.source_tree, restored.tree)

    def test_repeated_snapshot_reuses_tree_and_readonly_materialization(self):
        self.init()
        self.write("src/main.py", "changed\n")
        first = freeze_snapshot(self.repo, self.state)
        second = freeze_snapshot(self.repo, self.state)
        self.assertEqual(first.tree, second.tree)
        self.assertEqual(first.root, second.root)
        self.assertEqual((first.root / "current/src/main.py").stat().st_mode & 0o777, 0o444)
        records = json.loads((first.root / "snapshot.json").read_text())
        self.assertNotIn("text", records["files"]["src/main.py"])
        target = first.root / "current/src/main.py"
        target.chmod(0o644)
        target.write_text("tampered\n")
        with self.assertRaises(SnapshotError):
            first.read("src/main.py")

    def test_repeat_capture_uses_git_cache_without_rehashing_dirty_file(self):
        self.init()
        counter = self.root / "filter-count"
        script = self.root / "count-filter.py"
        script.write_text("import sys\nfrom pathlib import Path\np=Path(" + repr(str(counter)) + ")\n"
                          "p.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
                          "sys.stdout.buffer.write(sys.stdin.buffer.read())\n")
        self.git("config", "filter.count.clean", sys.executable + " " + str(script))
        self.write(".gitattributes", "*.py filter=count\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-m", "filter setup")
        self.write("src/main.py", "changed\n")
        os.utime(self.repo / "src/main.py", (1000000000, 1000000000))
        counter.write_text("")
        first = freeze_snapshot(self.repo, self.state)
        self.assertEqual(counter.read_text(), "x")
        counter.write_text("")
        second = freeze_snapshot(self.repo, self.state)
        self.assertEqual(counter.read_text(), "")
        self.assertEqual(first.root, second.root)

    def test_read_rejects_replaced_parent_directory(self):
        self.init()
        snapshot = freeze_snapshot(self.repo, self.state)
        source = snapshot.root / "current/src"
        source.rename(snapshot.root / "current/original-src")
        source.symlink_to(self.repo / "src", target_is_directory=True)
        with self.assertRaises(SnapshotError):
            snapshot.read("src/main.py")

    def test_working_captures_assumed_unchanged_and_present_sparse_edits(self):
        self.init()
        self.write("sparse.py", "original sparse\n")
        self.git("add", "sparse.py")
        self.git("commit", "-m", "sparse baseline")
        self.git("update-index", "--assume-unchanged", "src/main.py")
        self.git("update-index", "--skip-worktree", "sparse.py")
        self.write("src/main.py", "actual working edit\n")
        self.write("sparse.py", "actual sparse edit\n")
        before = (self.repo / ".git/index").read_bytes()
        flags = self.git("ls-files", "-v")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.assertEqual(snapshot.read("src/main.py")["text"], "actual working edit\n")
        self.assertEqual(snapshot.read("sparse.py")["text"], "actual sparse edit\n")
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        self.assertEqual(self.git("ls-files", "-v"), flags)

    def test_committed_refs_and_previous_review_commit_are_exact_baselines(self):
        self.init()
        base = self.git("rev-parse", "HEAD")
        self.write("src/main.py", "committed change\n")
        self.git("add", "src/main.py")
        self.git("commit", "-m", "new version")
        new = self.git("rev-parse", "HEAD")
        self.write("src/main.py", "live change outside explicit commit\n")
        historical = freeze_snapshot(self.repo, self.state, target=new, baseline=base, scope="changes")
        self.assertEqual(historical.commit, new)
        self.assertEqual(historical.baseline_commit, base)
        self.assertEqual(historical.target_paths, ["src/main.py"])
        self.assertEqual(historical.read("src/main.py")["text"], "committed change\n")
        self.assertEqual(historical.read("src/main.py", "baseline")["text"], "original\n")
        first = freeze_snapshot(self.repo, self.state)
        self.write("src/main.py", "next live change\n")
        second = freeze_snapshot(self.repo, self.state, baseline=first.commit, scope="changes")
        self.assertEqual(second.baseline_tree, first.tree)
        self.assertEqual(second.read("src/main.py", "baseline")["text"], "live change outside explicit commit\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), new)

    def test_gitignore_bom_and_tracked_ignored_content_follow_git_semantics(self):
        self.init()
        (self.repo / ".gitignore").write_bytes(codecs.BOM_UTF8 + b"node_modules/\ndist/\nignored/\n")
        self.write("node_modules/pkg/index.js", "dependency\n")
        self.write("dist/generated.js", "generated\n")
        self.write("ignored/tracked.py", "tracked despite ignore\n")
        self.git("add", "-f", "ignored/tracked.py")
        snapshot = freeze_snapshot(self.repo, self.state)
        self.assertNotIn("node_modules/pkg/index.js", snapshot.files)
        self.assertNotIn("dist/generated.js", snapshot.files)
        self.assertIn("ignored/tracked.py", snapshot.files)


if __name__ == "__main__":
    unittest.main()
