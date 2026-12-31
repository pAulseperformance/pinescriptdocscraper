#!/usr/bin/env python3
"""Rebuild the offline packages, publish them, and keep the page's numbers true.

The page at pinescriptstrategy.com/resources/pine-script prints a byte count, a
page count and a figure count per package, and a route serves those files from R2.
Both facts are declarations in the site repo
(`src/features/pine-script-resources/lib/offline-packages.ts`), so a refresh that
only replaces the bytes leaves the page lying about them.

  python3 publish.py refresh                      # scrape, build, upload, report
  python3 publish.py refresh --deploy             # ... then patch, test, build, ship
  python3 publish.py refresh --versions v6        # one version
  python3 publish.py refresh --skip-scrape        # rebuild from the local mirror

What it will not do: add a package the site does not declare. A new artifact is
reported as undeclared and left alone, because a file nobody listed is a file the
serving route would 404 anyway (the declaration is the route's allow-list).

Where --commit writes. The declaration is rewritten in a linked worktree cut from
`origin/main` (`.worktrees/offline-refresh`), committed there on its own branch,
tested there, and landed on main through a pull request. The shared checkout at
`SITE` is never committed to: it sits on whatever branch the last session left
there, so a commit there lands on a branch main never sees.

Exit codes: 0 nothing drifted, 10 bytes changed (and, with --deploy, shipped),
1 an error. A cron job can tell "nothing to do" from "something changed".
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "dist"
KB = HERE / "knowledge_base"
SITE = Path.home() / "hermes-projects" / "pinescriptstrategy" / "app"
DECL_REL = "src/features/pine-script-resources/lib/offline-packages.ts"
DECL = SITE / DECL_REL
# A --commit run writes the declaration in this linked worktree, cut from origin/main,
# and never in SITE: the shared checkout sits on whatever branch the last session left
# there. Measured 2027-01-01: SITE was on another lane's branch with 425 dirty entries.
REFRESH_WT = ".worktrees/offline-refresh"
REFRESH_BRANCH_PREFIX = "refresh/offline-numbers"
# The required checks on the site repo's main ruleset (id 14494120). Only these two
# gate the merge; a failing `Workers Builds` check is not in the required set.
REQUIRED_CHECKS = ("test (20.x)", "build")
MERGE_WAIT_SECONDS = int(os.environ.get("PINE_DOCS_MERGE_WAIT") or 1500)
CHECK_POLL_SECONDS = int(os.environ.get("PINE_DOCS_CHECK_POLL") or 20)
# What the site serves right now; read for the numbers of a package a run did not rebuild.
MANIFEST_URL = (os.environ.get("PINE_DOCS_MANIFEST_URL")
                or "https://pinescriptstrategy.com/docs-offline/manifest.json")
BUCKET = "pinescriptstrategy-attachments"
PREFIX = "docs-offline"
WRANGLER = ["npx", "wrangler"]

sys.path.insert(0, str(HERE))
import refresh  # noqa: E402 - the scraper and builder live in this repo


def sh(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and r.returncode != 0:
        print(f"  FAILED: {' '.join(cmd)}\n{r.stdout[-800:]}\n{r.stderr[-800:]}", flush=True)
        raise SystemExit(1)
    return r


def declared(decl: Path | None = None) -> dict[str, dict]:
    """Parse the site's declaration: file -> the numbers it prints.

    `decl` is the copy to read. A --commit run passes the worktree's copy, which is
    origin/main's: what the shared checkout holds says nothing about main.
    """
    src = (decl or DECL).read_text(encoding="utf-8")
    out: dict[str, dict] = {}
    for block in re.finditer(r"\{[^{}]*?file:\s*\"([^\"]+)\"[^{}]*?\}", src, re.S):
        body = block.group(0)
        def num(field: str) -> int | None:
            m = re.search(rf"{field}:\s*(\d+)", body)
            return int(m.group(1)) if m else None
        m = re.search(r'mirroredOn:\s*"([^"]+)"', body)
        out[block.group(1)] = {
            "bytes": num("bytes"), "pages": num("pages"), "figures": num("figures"),
            "mirroredOn": m.group(1) if m else None,
        }
    return out


def patch_declaration(decl: Path, file: str, *, bytes_: int, pages: int, figures: int, day: str) -> bool:
    """Rewrite one entry's numbers in place. Returns True if anything changed."""
    src = decl.read_text(encoding="utf-8")
    m = re.search(rf'\{{[^{{}}]*?file:\s*"{re.escape(file)}"[^{{}}]*?\}}', src, re.S)
    if not m:
        raise SystemExit(f"{file} is not declared in {decl}")
    block = m.group(0)
    new = block
    for field, value in (("bytes", bytes_), ("pages", pages), ("figures", figures)):
        new = re.sub(rf"({field}:\s*)\d+", rf"\g<1>{value}", new)
    new = re.sub(r'(mirroredOn:\s*")[^"]+(")', rf"\g<1>{day}\g<2>", new)
    if new == block:
        return False
    decl.write_text(src[: m.start()] + new + src[m.end():], encoding="utf-8")
    return True


def served_manifest(url: str | None = None) -> dict[str, dict]:
    """What the site serves now, file -> the numbers the page is printing. {} if unreadable.

    WHY it is read. A --commit run reads its declaration baseline from origin/main, and
    that lags R2 while an earlier refresh's pull request is still open: measured
    2027-01-01, PR #181 carried the 2027-01-01 numbers while main still declared the
    2026-10-29 ones. For a package this run did not rebuild, the manifest the site
    already serves is what the objects are; the declaration is not.
    """
    import urllib.request
    try:
        with urllib.request.urlopen(url or MANIFEST_URL, timeout=20) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except Exception:
        return {}
    rows = payload.get("packages") if isinstance(payload, dict) else None
    return {p["file"]: p for p in (rows or []) if isinstance(p, dict) and p.get("file")}


def upload(path: Path) -> None:
    ctype = "application/zip" if path.suffix == ".zip" else "application/pdf"
    sh([*WRANGLER, "r2", "object", "put", f"{BUCKET}/{PREFIX}/{path.name}",
        "--file", str(path), "--content-type", ctype, "--remote"], cwd=SITE)


def publish_manifest(entries: dict[str, dict]) -> None:
    """Write the sizes the site serves, beside the files, so the page can read them.

    WHY. Until 2026-10-29 the page printed byte counts baked into its bundle, so a
    refresh had to be followed by a deploy or the page advertised a size the file
    no longer had. This manifest is the file's own answer: the page fetches it at
    load, and a refresh needs no deploy at all.

    It is written AFTER every upload and after every readback, so a number in it
    has been measured from the object that is actually stored.
    """
    import json
    payload = {
        "generatedOn": dt.date.today().isoformat(),
        "packages": [
            {"file": name, **{k: v for k, v in info.items() if v is not None}}
            for name, info in sorted(entries.items())
        ],
    }
    path = DIST / "manifest.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"manifest: {len(payload['packages'])} packages -> {path.name}", flush=True)
    sh([*WRANGLER, "r2", "object", "put", f"{BUCKET}/{PREFIX}/manifest.json",
        "--file", str(path), "--content-type", "application/json", "--remote"], cwd=SITE)


def served_size(name: str) -> int:
    """Read the object back and count the bytes. A put that 'succeeded' is not a
    measurement; this is."""
    r = subprocess.run(
        [*WRANGLER, "r2", "object", "get", f"{BUCKET}/{PREFIX}/{name}", "--remote", "--pipe"],
        cwd=str(SITE), capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"readback failed for {name}: {r.stderr[-300:]!r}")
    return len(r.stdout)


def refresh_branch(now: dt.datetime | None = None) -> str:
    """A branch name no earlier run used, so every push is a fast-forward create.

    A reused name would make a second run of the same month a push onto the first run's
    pull request, which the remote refuses and which is never forced.
    """
    now = now or dt.datetime.now(dt.timezone(dt.timedelta(hours=7)))
    return f"{REFRESH_BRANCH_PREFIX}-{now:%Y-%m-%d}-{now:%H%M%S}"


def refresh_worktree(site: Path | None = None) -> Path:
    """Create or refresh the linked worktree a --commit run writes in: origin/main, detached.

    WHY. The shared checkout is parked on whatever branch the last session left there.
    Measured 2027-01-01: it sat on another lane's branch at 83d69720 with 425 dirty
    entries, so `git add` and `git commit` there put the refresh on a branch main never
    sees. This tree is cut from `origin/main`, holds no other lane's edits, and is the
    only tree the refresh writes to.
    """
    site = site or SITE
    wt = site / REFRESH_WT
    sh(["git", "fetch", "origin", "main"], cwd=site)
    if (wt / ".git").exists():
        # Whatever an earlier run left behind: back to origin/main, no untracked leftovers.
        sh(["git", "reset", "--hard"], cwd=wt)
        sh(["git", "clean", "-fd"], cwd=wt)
        sh(["git", "checkout", "--detach", "origin/main"], cwd=wt)
    else:
        if wt.exists():
            sh(["git", "worktree", "prune"], cwd=site, check=False)
        sh(["git", "worktree", "add", "--detach", str(wt), "origin/main"], cwd=site)
    # The page test needs the site's dependencies and a second install is 584 MB.
    # node_modules is ignored by the site repo, so the link leaves the worktree clean.
    link = wt / "node_modules"
    if not link.is_symlink() and not link.exists():
        link.symlink_to(site / "node_modules")
    return wt


def run_gate(tree: Path) -> None:
    """The site's own page test, run in the tree the declaration was written in."""
    sh(["npx", "vitest", "run", "src/test/pages/offlinePackages.test.ts"], cwd=tree)


def commit_message(changed: list[str]) -> str:
    return f"resources: the offline page's numbers after a refresh ({len(changed)} packages)"


def commit_refresh(wt: Path, changed: list[str]) -> None:
    """Commit the declaration alone, on the branch the refresh worktree is on. Numbers only."""
    sh(["git", "add", DECL_REL], cwd=wt)
    sh(["git", "-c", "user.name=Hermes", "-c", "user.email=hermes@localhost",
        "commit", "-m", commit_message(changed), "--", DECL_REL], cwd=wt)


def _gh_json(wt: Path, args: list[str], empty):
    r = sh(["gh", *args], cwd=wt, check=False)
    try:
        return json.loads(r.stdout or "")
    except ValueError:
        return empty


def _open_pr(wt: Path, branch: str) -> int | None:
    r = sh(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number",
            "-q", ".[0].number"], cwd=wt, check=False)
    out = r.stdout.strip()
    return int(out) if out.isdigit() else None


def land_refresh(wt: Path, branch: str, changed: list[str], *,
                 wait_seconds: int | None = None) -> int:
    """Push the refresh branch, open its pull request, and merge it once main's checks pass.

    main is gated (ruleset 14494120): a direct push is refused and two checks are required.
    The fleet's pr_land.sh polls for 20 s and merges only a CLEAN pull request, which this
    repo does not report: the two required checks finish about 8 minutes after a push
    (measured on PR #181: 21:41:26Z to 21:49:04Z), and a Workers Builds check outside the
    required set fails on every PR, which reads as UNSTABLE. So this waits for the
    required set itself, then squash-merges, then reads the declaration out of origin/main.
    """
    title = commit_message(changed)
    body = ("The offline packages' declared numbers, rewritten by `publish.py refresh` after "
            "it uploaded the rebuilt packages to R2 and read every object back.\n\n"
            f"Packages that moved: {', '.join(changed)}.\n\n"
            "Numbers and dates only: no route, page copy or test is touched. The page reads "
            "`/docs-offline/manifest.json` at load, so no deploy rides on this pull request.")
    sh(["git", "push", "-u", "origin", branch], cwd=wt)
    n = _open_pr(wt, branch)
    if n is None:
        sh(["gh", "pr", "create", "--base", "main", "--head", branch,
            "--title", title, "--body", body], cwd=wt)
        n = _open_pr(wt, branch)
        if n is None:
            raise SystemExit(f"pushed {branch} but no open pull request answered for it")
    print(f"  pull request #{n} for {branch}", flush=True)

    deadline = time.monotonic() + (MERGE_WAIT_SECONDS if wait_seconds is None else wait_seconds)
    retries = 0
    while True:
        while True:
            rows = _gh_json(wt, ["pr", "checks", str(n), "--json", "name,bucket"], [])
            failed = [r.get("name") for r in rows
                      if r.get("bucket") == "fail" and r.get("name") in REQUIRED_CHECKS]
            if failed:
                raise SystemExit(f"PR #{n}: required check failed: {', '.join(failed)}")
            pending = [r.get("name") for r in rows
                       if r.get("bucket") in ("pending", "queued", "in_progress")]
            passed = {r.get("name") for r in rows if r.get("bucket") == "pass"}
            if not pending and set(REQUIRED_CHECKS) <= passed:
                break
            if time.monotonic() > deadline:
                raise SystemExit(f"PR #{n}: {', '.join(REQUIRED_CHECKS)} not green before the "
                                 f"wait ran out; no merge attempted. Inspect: gh pr view {n}")
            time.sleep(CHECK_POLL_SECONDS)
        m = sh(["gh", "pr", "merge", str(n), "--squash", "--delete-branch"], cwd=wt, check=False)
        state = _gh_json(wt, ["pr", "view", str(n), "--json", "state,mergeStateStatus"], {})
        if m.returncode == 0 or state.get("state") == "MERGED":
            break
        if state.get("mergeStateStatus") == "BEHIND" and retries < 3:
            # main moved while the checks ran: put its tip into the branch and wait again.
            retries += 1
            sh(["git", "fetch", "origin", "main"], cwd=wt)
            sh(["git", "merge", "--no-edit", "origin/main"], cwd=wt)
            sh(["git", "push", "origin", branch], cwd=wt)
            continue
        raise SystemExit(f"PR #{n} would not merge ({state.get('mergeStateStatus')}): "
                         f"{(m.stderr or m.stdout).strip()[-400:]}")

    # A merged pull request is not the proof: read the declaration out of origin/main.
    for _ in range(10):
        sh(["git", "fetch", "origin", "main"], cwd=wt)
        landed = sh(["git", "show", f"origin/main:{DECL_REL}"], cwd=wt, check=False).stdout
        if landed == (wt / DECL_REL).read_text(encoding="utf-8"):
            return n
        time.sleep(3)
    raise SystemExit(f"PR #{n} merged but origin/main's {DECL_REL} is not the committed one")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["refresh"])
    ap.add_argument("--versions", default="v6,v5,v4")
    ap.add_argument("--skip-scrape", action="store_true")
    ap.add_argument("--force-build", action="store_true",
                    help="rebuild even when the mirrored pages are byte-identical to the last run")
    ap.add_argument("--force-fetch", action="store_true",
                    help="re-download every page instead of reading the on-disk cache. A scheduled "
                         "run MUST pass this: the cache makes a refresh a no-op that looks clean")
    ap.add_argument("--deploy", action="store_true")
    ap.add_argument("--commit", action="store_true",
                    help="commit the declaration change (numbers only) in a linked worktree cut "
                         "from origin/main and land it on main through a pull request; the deploy "
                         "stays a person's step")
    ap.add_argument("--quiet", action="store_true",
                    help="for a scheduled run: say nothing when nothing changed, one line when it did, "
                         "and exit 0 either way so a finding never reads as a broken job")
    a = ap.parse_args()

    def say(*line: str) -> None:
        if not a.quiet:
            print(*line, flush=True)

    # refresh.py prints its own per-page and per-figure progress, so silencing
    # this file's prints is not enough: under --quiet its stdout goes to a sink
    # as well, or a scheduled run delivers fourteen kilobytes of crawler chatter.
    sink = contextlib.redirect_stdout(io.StringIO()) if a.quiet else contextlib.nullcontext()

    versions = [v.strip() for v in a.versions.split(",") if v.strip()]
    # A --commit run reads and writes the declaration in a worktree cut from origin/main,
    # never in the shared checkout: that tree sits on another lane's branch, so a commit
    # there lands on a branch main never sees, and its copy of the file is not main's.
    wt = refresh_worktree() if a.commit else None
    decl = (wt / DECL_REL) if wt else DECL
    known = declared(decl)
    say(f"declared packages: {len(known)}")

    before: dict[str, str | None] = {}
    for v in versions:
        mp = KB / v / "manifest.json"
        before[v] = json.loads(mp.read_text())["content_hash"] if mp.exists() else None

    produced: dict[str, dict] = {}
    for v in versions:
        if not a.skip_scrape:
            say(f"--- scraping {v} ---")
            with sink:
                # force=… is what makes this a refresh. Without it every page comes
                # from .cache/ and a monthly job would read its own last download,
                # report "nothing moved" every month, and never see a TradingView edit.
                refresh.scrape(v, force=a.force_fetch)
        mpath = KB / v / "manifest.json"
        if not mpath.exists():
            say(f"  {v}: no mirror, skipped")
            continue
        manifest = json.loads(mpath.read_text())
        if (not a.force_build and before.get(v) == manifest.get("content_hash")
                and all((KB / v / "pages").rglob("*.html"))):
            say(f"  {v}: unchanged since the last mirror ({manifest['content_hash']}), "
                f"nothing rebuilt")
            continue
        say(f"--- building {v} ({manifest['pages_ok']} pages) ---")
        with sink:
            refresh.build_offline(v, manifest)
            refresh.build_pdf(v, manifest)
        figures = refresh.count_figures(v, manifest)
        for name in (f"pine-script-docs-{v}-offline.zip", f"pine-script-docs-{v}-manual.pdf"):
            path = DIST / name
            if path.exists():
                        produced[name] = {"pages": manifest["pages_ok"], "figures": figures,
                                  "bytes": path.stat().st_size,
                                  "day": refresh.fetched_day(manifest)}

    undeclared = [n for n in produced if n not in known]
    if undeclared:
        say(f"  UNDECLARED artifacts (not on the page, not uploaded): {undeclared}")

    changed: list[str] = []
    served_sizes: dict[str, int] = dict()
    for name, info in produced.items():
        if name not in known:
            continue
        say(f"--- publishing {name} ({info['bytes']:,} B) ---")
        upload(DIST / name)
        served = served_size(name)
        served_sizes[name] = served
        if served != info["bytes"]:
            print(f"  SERVED SIZE MISMATCH: built {info['bytes']:,}, served {served:,}", flush=True)
            return 1

    # The manifest goes up whatever else happened: it carries the served sizes,
    # and it is what lets the page stop depending on a deploy to be accurate.
    # What the objects are, not what the declaration claims: the size measured for a
    # package this run rebuilt, and the manifest the site already serves for one it did
    # not. A --commit baseline is origin/main, which lags R2 while an earlier refresh's
    # pull request is open (measured 2027-01-01: PR #181 carried the 2027-01-01 numbers
    # while main still declared 2026-10-29), so the declaration can be the stale side.
    served_now = served_manifest()
    manifest_entries = {}
    for name, info in known.items():
        if name in produced:
            truth = {"bytes": served_sizes.get(name) or produced[name]["bytes"],
                     "pages": produced[name]["pages"], "figures": produced[name]["figures"],
                     "mirroredOn": produced[name]["day"]}
        else:
            served = served_now.get(name) or {}
            truth = {k: served.get(k) if served.get(k) is not None else info.get(k)
                     for k in ("bytes", "pages", "figures", "mirroredOn")}
        manifest_entries[name] = truth
        if truth["bytes"] is None:
            continue
        if any(info.get(k) != truth[k] for k in ("bytes", "pages", "figures", "mirroredOn")):
            if patch_declaration(decl, name, bytes_=truth["bytes"], pages=truth["pages"],
                                 figures=truth["figures"], day=truth["mirroredOn"]):
                changed.append(name)
    publish_manifest(manifest_entries)

    if not changed:
        # Either the source had not moved (nothing was rebuilt, so the served
        # bytes and the printed numbers are the same ones), or a rebuild landed on
        # the same sizes. Both are silence.
        say("nothing drifted: the page's numbers still match the bytes")
        return 0

    say(f"declaration updated for: {changed}")
    # The gate before anything unattended ships: the declaration is what the
    # route's allow-list is built from, so a broken number is a broken route.
    run_gate(wt or SITE)

    pr = 0
    if a.commit:
        # Numbers only, and only this file: the page's own copy, routes and tests are a
        # person's change, not a refresh. The commit is made on its own branch in the
        # refresh worktree (cut from origin/main) and lands through a pull request; the
        # shared checkout keeps its branch and its uncommitted work untouched.
        branch = refresh_branch()
        sh(["git", "checkout", "-B", branch], cwd=wt)
        commit_refresh(wt, changed)
        pr = land_refresh(wt, branch, changed)
        say(f"merged PR #{pr} into main; the deploy is still a person's step")

    if a.quiet:
        # A finding, not a failure: the scheduler delivers the line and the job
        # is healthy. Exit 1 is reserved for "this run broke".
        target = f"merged to main in PR #{pr}" if pr else "committed"
        print(f"Pine Script mirror refreshed: {len(changed)} package(s) changed "
              f"({', '.join(changed)}). The page's numbers are {target}; a deploy is owed.",
              flush=True)
        return 0

    if not a.deploy:
        print("not deployed (pass --deploy, or run the site's own deploy)", flush=True)
        return 10

    sh(["npm", "run", "build"], cwd=SITE)
    nobuild = SITE / "wrangler.nobuild.jsonc"
    src = (SITE / "wrangler.jsonc").read_text(encoding="utf-8")
    i = src.find('"build"')
    nobuild.write_text((src[:i].rstrip().rstrip(",") + "\n}\n") if i > 0 else src, encoding="utf-8")
    try:
        for env in ("staging", "production"):
            sh([*WRANGLER, "deploy", "--env", env, "--config", "wrangler.nobuild.jsonc"], cwd=SITE)
    finally:
        nobuild.unlink(missing_ok=True)
    print("shipped to staging and production", flush=True)
    return 0 if a.quiet else 10


if __name__ == "__main__":
    sys.exit(main())
