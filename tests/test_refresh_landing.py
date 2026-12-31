"""The --commit path lands the declaration on origin/main, never on the shared checkout.

Measured 2027-01-01: SITE (the shared checkout) sat on another lane's branch at 83d69720
with 425 dirty entries, so `git add` and `git commit` there put the monthly refresh on a
branch main never sees. These tests build that shape in a temp directory: a bare origin,
a clone parked on another lane's branch with dirty files, and origin/main ahead of the
clone. They drive publish.main() and the worktree helpers against it with a fake `gh`.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
import io

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import publish  # noqa: E402

DECL_TEMPLATE = """export const offlinePackages = [
  {
    format: "HTML",
    file: "pine-script-docs-v6-offline.zip",
    bytes: __BYTES__,
    pages: __PAGES__,
    figures: __FIGURES__,
    mirroredOn: "__DAY__",
  },
];

export const DOCS_OFFLINE_BASE = "/docs-offline";
"""

OLD = {"bytes": 1000, "pages": 70, "figures": 800, "day": "2026-10-29"}
NEW = {"bytes": 2048, "pages": 79, "figures": 834, "day": "2027-02-01"}

FAKE_GH = """#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path

STATE = Path(%(state)r)
ORIGIN = Path(%(origin)r)


def load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {"prs": [], "next": 1}


def save(s):
    STATE.write_text(json.dumps(s))


def git(*args):
    return subprocess.run(["git", "--git-dir", str(ORIGIN), *args],
                          capture_output=True, text=True)


a = sys.argv[1:]
s = load()
if a[:2] == ["pr", "list"]:
    head = a[a.index("--head") + 1]
    open_prs = [p for p in s["prs"] if p["head"] == head and p["state"] == "OPEN"]
    print(open_prs[0]["number"] if open_prs else "")
elif a[:2] == ["pr", "create"]:
    head = a[a.index("--head") + 1]
    n = s["next"]
    s["next"] += 1
    s["prs"].append({"number": n, "head": head, "state": "OPEN"})
    save(s)
    print("https://example.invalid/pull/%%d" %% n)
elif a[:2] == ["pr", "checks"]:
    print(json.dumps([
        {"name": "test (20.x)", "bucket": "pass"},
        {"name": "build", "bucket": "pass"},
        {"name": "e2e-tests", "bucket": "pass"},
        {"name": "Workers Builds", "bucket": "fail"},
    ]))
elif a[:2] == ["pr", "view"]:
    p = [p for p in s["prs"] if p["number"] == int(a[2])][0]
    print(json.dumps({"state": p["state"],
                      "mergeStateStatus": "UNSTABLE" if p["state"] == "OPEN" else "CLEAN"}))
elif a[:2] == ["pr", "merge"]:
    p = [p for p in s["prs"] if p["number"] == int(a[2])][0]
    sha = git("rev-parse", "refs/heads/" + p["head"]).stdout.strip()
    git("update-ref", "refs/heads/main", sha)
    git("update-ref", "-d", "refs/heads/" + p["head"])
    p["state"] = "MERGED"
    save(s)
    print("merged")
else:
    sys.stderr.write("fake gh: unhandled %%r\\n" %% (a,))
    sys.exit(2)
"""


def git(*args: str, cwd: Path | None = None) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd) if cwd else None,
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def decl_text(values: dict) -> str:
    return (DECL_TEMPLATE
            .replace("__BYTES__", str(values["bytes"]))
            .replace("__PAGES__", str(values["pages"]))
            .replace("__FIGURES__", str(values["figures"]))
            .replace("__DAY__", values["day"]))


class RefreshFixture(unittest.TestCase):
    """origin (bare) + seed + site: site is on another lane's branch and dirty."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.origin = self.root / "origin.git"
        git("init", "--bare", "-b", "main", str(self.origin))

        seed = self.root / "seed"
        git("clone", str(self.origin), str(seed))
        git("config", "user.email", "test@example.invalid", cwd=seed)
        git("config", "user.name", "test", cwd=seed)
        (seed / publish.DECL_REL).parent.mkdir(parents=True, exist_ok=True)
        (seed / publish.DECL_REL).write_text(decl_text(OLD), encoding="utf-8")
        (seed / "ROADMAP.md").write_text("roadmap v1\n", encoding="utf-8")
        (seed / ".gitignore").write_text("/node_modules\n.worktrees/\n", encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-m", "seed", cwd=seed)
        git("push", "-u", "origin", "main", cwd=seed)

        self.site = self.root / "site"
        git("clone", str(self.origin), str(self.site))

        # The shared checkout: another lane's branch, tracked and untracked dirt.
        git("checkout", "-b", "another-lane", cwd=self.site)
        (self.site / "ROADMAP.md").write_text("another lane's edit\n", encoding="utf-8")
        (self.site / "untracked-notes.txt").write_text("dirty\n", encoding="utf-8")
        self.lane_head = git("rev-parse", "HEAD", cwd=self.site)

        # origin/main moves ahead of the clone (and of its local main).
        (seed / "ROADMAP.md").write_text("roadmap v2 from another PR\n", encoding="utf-8")
        git("add", "ROADMAP.md", cwd=seed)
        git("commit", "-m", "main moves on", cwd=seed)
        git("push", "origin", "main", cwd=seed)
        self.origin_main = git("rev-parse", "refs/heads/main", cwd=self.origin)

        # The fake gh the landing path calls.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.gh_state = self.root / "gh-state.json"
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH % {"state": str(self.gh_state), "origin": str(self.origin)},
                      encoding="utf-8")
        gh.chmod(0o755)
        self._path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.bin}{os.pathsep}{self._path}"

        # Point publish at the fixture.
        self._saved = {name: getattr(publish, name) for name in
                       ("SITE", "DECL", "DIST", "KB")}
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.kb = self.root / "kb"
        (self.kb / "v6").mkdir(parents=True)
        (self.kb / "v6" / "manifest.json").write_text(json.dumps(
            {"pages_ok": NEW["pages"], "content_hash": "hash-2027-02-01"}), encoding="utf-8")
        pkg = self.dist / "pine-script-docs-v6-offline.zip"
        pkg.write_bytes(b"x" * NEW["bytes"])
        publish.SITE = self.site
        publish.DECL = self.site / publish.DECL_REL
        publish.DIST = self.dist
        publish.KB = self.kb
        publish.CHECK_POLL_SECONDS = 0
        publish.MERGE_WAIT_SECONDS = 30

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(publish, name, value)
        os.environ["PATH"] = self._path
        self._tmp.cleanup()

    # -- helpers -------------------------------------------------------------

    def _stub_network(self, built_numbers: dict, served: dict | None = None,
                      rebuild: bool = True):
        """Replace scraping, upload and R2 reads with the numbers given.

        rebuild=True: the scrape leaves a manifest whose content_hash differs from the one
        on disk, so the build step runs. rebuild=False: the hash is unchanged and the run
        skips the build, as it does when TradingView's docs did not move.
        """
        saved = {}
        for mod, names in ((publish.refresh,
                            ("scrape", "build_offline", "build_pdf", "count_figures",
                             "fetched_day")),
                           (publish, ("upload", "served_size", "publish_manifest", "run_gate",
                                      "served_manifest"))):
            for name in names:
                saved[(mod, name)] = getattr(mod, name)

        def restore():
            for (mod, name), value in saved.items():
                setattr(mod, name, value)

        self.addCleanup(restore)
        pkg = self.dist / "pine-script-docs-v6-offline.zip"
        pkg.write_bytes(b"x" * built_numbers["bytes"])
        manifest = {"pages_ok": built_numbers["pages"], "content_hash": "hash-after"}
        on_disk = dict(manifest, content_hash="hash-before" if rebuild else "hash-after")
        (self.kb / "v6" / "manifest.json").write_text(json.dumps(on_disk), encoding="utf-8")

        def scrape(v, force=False):
            # A scrape rewrites the manifest it fetched; the build then sees a new hash.
            (self.kb / v / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        publish.refresh.scrape = scrape
        publish.refresh.build_offline = lambda v, m: pkg
        publish.refresh.build_pdf = lambda v, m: None
        publish.refresh.count_figures = lambda v, m: built_numbers["figures"]
        publish.refresh.fetched_day = lambda m: built_numbers["day"]
        publish.upload = lambda path: None
        publish.served_size = lambda name: (self.dist / name).stat().st_size
        self.manifest_entries = {}
        publish.publish_manifest = lambda entries: self.manifest_entries.update(entries)
        publish.served_manifest = lambda url=None: {k: dict(v) for k, v in (served or {}).items()}
        self.gate_trees = []
        publish.run_gate = lambda tree: self.gate_trees.append(Path(tree))

    def _run_main(self, *extra: str) -> tuple[int, str]:
        argv = ["publish.py", "refresh", "--versions", "v6", *extra]
        old_argv = sys.argv
        buf = io.StringIO()
        sys.argv = argv
        try:
            with redirect_stdout(buf):
                rc = publish.main()
        finally:
            sys.argv = old_argv
        return rc, buf.getvalue()

    def _origin_decl(self) -> str:
        return git("show", f"main:{publish.DECL_REL}", cwd=self.origin)

    # -- the tests -----------------------------------------------------------

    def test_commit_lands_on_origin_main_and_leaves_the_shared_checkout_alone(self):
        self._stub_network(NEW)
        rc, out = self._run_main("--commit", "--quiet")
        self.assertEqual(rc, 0, out)
        self.assertIn("merged to main in PR #1", out)

        # origin/main carries the new numbers.
        landed = self._origin_decl()
        self.assertIn(f"bytes: {NEW['bytes']}", landed)
        self.assertIn(f'mirroredOn: "{NEW["day"]}"', landed)

        # The gate ran in the worktree, not in the shared checkout.
        self.assertEqual(len(self.gate_trees), 1)
        self.assertNotEqual(self.gate_trees[0].resolve(), self.site.resolve())
        self.assertTrue(str(self.gate_trees[0]).startswith(str(self.site / ".worktrees")))

        # The shared checkout never moved: same branch, same HEAD, same dirt.
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.site), "another-lane")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.site), self.lane_head)
        self.assertEqual((self.site / "ROADMAP.md").read_text(encoding="utf-8"),
                         "another lane's edit\n")
        self.assertTrue((self.site / "untracked-notes.txt").exists())
        # Its copy of the declaration is untouched too.
        self.assertIn(f"bytes: {OLD['bytes']}",
                      (self.site / publish.DECL_REL).read_text(encoding="utf-8"))

        # The landing commit is numbers-only and touches this one file.
        self.assertEqual(git("log", "-1", "--format=%s", "main", cwd=self.origin),
                         "resources: the offline page's numbers after a refresh (1 packages)")
        files = git("show", "--name-only", "--format=", "main", cwd=self.origin).split()
        self.assertEqual(files, [publish.DECL_REL])

    def test_stale_main_declaration_is_fixed_from_what_the_site_serves(self):
        # The shape of 2027-01-01: origin/main declares 2026-10-29 numbers, R2 and the
        # served manifest carry the 2027-01-01 ones, and this run rebuilds nothing.
        self._stub_network(NEW, served={"pine-script-docs-v6-offline.zip": {
            "file": "pine-script-docs-v6-offline.zip", "bytes": NEW["bytes"],
            "pages": NEW["pages"], "figures": NEW["figures"], "mirroredOn": NEW["day"]}},
            rebuild=False)

        rc, out = self._run_main("--commit", "--quiet")
        self.assertEqual(rc, 0, out)
        # Nothing was rebuilt, so nothing was uploaded...
        self.assertEqual(self.manifest_entries["pine-script-docs-v6-offline.zip"]["bytes"],
                         NEW["bytes"])
        # ...yet the declaration on main still moved to the served numbers, by PR.
        landed = self._origin_decl()
        self.assertIn(f"bytes: {NEW['bytes']}", landed)
        self.assertIn(f'mirroredOn: "{NEW["day"]}"', landed)
        self.assertIn("merged to main in PR #1", out)

    def test_nothing_drifted_skips_the_commit_and_the_pull_request(self):
        self._stub_network(OLD, rebuild=False)
        rc, out = self._run_main("--commit")
        self.assertEqual(rc, 0, out)
        self.assertIn("nothing drifted", out)
        self.assertEqual(self._origin_decl(), decl_text(OLD).strip())
        self.assertEqual(git("rev-parse", "refs/heads/main", cwd=self.origin), self.origin_main)
        self.assertFalse(self.gh_state.exists(), "no pull request should have been opened")
        self.assertEqual(self.gate_trees, [])
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.site), self.lane_head)

    def test_refresh_worktree_is_cut_from_origin_main_every_time(self):
        wt = publish.refresh_worktree()
        self.assertEqual(wt.resolve(), (self.site / ".worktrees" / "offline-refresh").resolve())
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.origin_main)
        self.assertTrue((wt / "node_modules").is_symlink())

        # A second call after a dirty attempt still comes back to origin/main.
        (wt / publish.DECL_REL).write_text("broken\n", encoding="utf-8")
        (wt / "leftover.txt").write_text("x", encoding="utf-8")
        publish.refresh_worktree()
        self.assertEqual(git("rev-parse", "HEAD", cwd=wt), self.origin_main)
        self.assertEqual((wt / publish.DECL_REL).read_text(encoding="utf-8"), decl_text(OLD))
        self.assertFalse((wt / "leftover.txt").exists())
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.site), self.lane_head)


if __name__ == "__main__":
    unittest.main()
