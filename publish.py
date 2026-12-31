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
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIST = HERE / "dist"
KB = HERE / "knowledge_base"
SITE = Path.home() / "hermes-projects" / "pinescriptstrategy" / "app"
DECL = SITE / "src/features/pine-script-resources/lib/offline-packages.ts"
BUCKET = "pinescriptstrategy-attachments"
PREFIX = "docs-offline"
WRANGLER = ["npx", "wrangler"]
# The account credential is not in the cron environment: wrangler's stored OAuth session
# expires (2027-01-01: expiration_time 2026-12-01T00:24:09Z, refresh answered 400) and a
# bare `npx wrangler r2 object put` then fails with "Failed to fetch auth token". The
# fleet's cf_run.sh renders the key from the vault and execs the command.
CF_RUN = Path(os.environ.get("PINE_DOCS_CF_RUN") or Path.home() / ".hermes" / "scripts" / "cf_run.sh")

sys.path.insert(0, str(HERE))
import refresh  # noqa: E402 - the scraper and builder live in this repo


def sh(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if check and r.returncode != 0:
        print(f"  FAILED: {' '.join(cmd)}\n{r.stdout[-800:]}\n{r.stderr[-800:]}", flush=True)
        raise SystemExit(1)
    return r


class VaultQuiet(Exception):
    """cf_run.sh took its vault quiet arm: the vault read failed before wrangler ran."""


def cf(cmd: list[str], cwd: Path | None = None, binary: bool = False) -> subprocess.CompletedProcess:
    """Run a wrangler command through cf_run.sh, which carries the account credential.

    cf_run.sh prints `cf_run: key=<n> ...` on stderr immediately before it execs the
    command, so that line is the proof the wrapped command really started: the vault's
    quiet arm (exit 0, nothing on stdout) never reaches the exec and says so on stderr.
    """
    r = subprocess.run(["bash", str(CF_RUN), *cmd], cwd=str(cwd) if cwd else None,
                       capture_output=True, text=not binary)
    err = (r.stderr or b"").decode("utf-8", "replace") if binary else (r.stderr or "")
    if r.returncode == 0 and "cf_run: key=" not in err:
        raise VaultQuiet(err.strip()[-300:])
    if r.returncode != 0:
        out = "" if binary else (r.stdout or "")
        print(f"  FAILED: {' '.join(cmd)}\n{out[-800:]}\n{err[-800:]}", flush=True)
        raise SystemExit(1)
    return r


def declared() -> dict[str, dict]:
    """Parse the site's declaration: file -> the numbers it prints."""
    src = DECL.read_text(encoding="utf-8")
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


def patch_declaration(file: str, *, bytes_: int, pages: int, figures: int, day: str) -> bool:
    """Rewrite one entry's numbers in place. Returns True if anything changed."""
    src = DECL.read_text(encoding="utf-8")
    m = re.search(rf'\{{[^{{}}]*?file:\s*"{re.escape(file)}"[^{{}}]*?\}}', src, re.S)
    if not m:
        raise SystemExit(f"{file} is not declared in {DECL}")
    block = m.group(0)
    new = block
    for field, value in (("bytes", bytes_), ("pages", pages), ("figures", figures)):
        new = re.sub(rf"({field}:\s*)\d+", rf"\g<1>{value}", new)
    new = re.sub(r'(mirroredOn:\s*")[^"]+(")', rf"\g<1>{day}\g<2>", new)
    if new == block:
        return False
    DECL.write_text(src[: m.start()] + new + src[m.end():], encoding="utf-8")
    return True


def upload(path: Path) -> None:
    ctype = "application/zip" if path.suffix == ".zip" else "application/pdf"
    cf([*WRANGLER, "r2", "object", "put", f"{BUCKET}/{PREFIX}/{path.name}",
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
        # The owner's calendar, the same day convention as mirroredOn below.
        "generatedOn": dt.datetime.now(dt.timezone(dt.timedelta(hours=7))).date().isoformat(),
        "packages": [
            {"file": name, **{k: v for k, v in info.items() if v is not None}}
            for name, info in sorted(entries.items())
        ],
    }
    path = DIST / "manifest.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"manifest: {len(payload['packages'])} packages -> {path.name}", flush=True)
    cf([*WRANGLER, "r2", "object", "put", f"{BUCKET}/{PREFIX}/manifest.json",
        "--file", str(path), "--content-type", "application/json", "--remote"], cwd=SITE)


def served_size(name: str) -> int:
    """Read the object back and count the bytes. A put that 'succeeded' is not a
    measurement; this is."""
    r = cf([*WRANGLER, "r2", "object", "get", f"{BUCKET}/{PREFIX}/{name}", "--remote", "--pipe"],
           cwd=SITE, binary=True)
    return len(r.stdout)


PUBLISHED = DIST / "published.json"


def published_hashes() -> dict[str, str]:
    """Content hashes of the mirror that is actually in R2 (the last complete publish).

    WHY. The build skip used to compare the freshly scraped manifest with the manifest the
    previous run left on disk. A run that scraped and rebuilt and then died at its upload
    left the NEW hash on disk, so the next run read "unchanged", rebuilt nothing, uploaded
    nothing and reported "nothing drifted": the failed arm had advanced the state the
    successful arm reports. Measured 2027-01-01: the failed tick had rebuilt the v6 and v5
    packages and only the upload failed.
    """
    try:
        return dict(json.loads(PUBLISHED.read_text(encoding="utf-8")).get("versions", {}))
    except (OSError, ValueError):
        return {}


def record_published(hashes: dict[str, str]) -> None:
    """Snapshot what R2 now holds. Called only after every upload and readback landed."""
    DIST.mkdir(parents=True, exist_ok=True)
    PUBLISHED.write_text(json.dumps({"versions": hashes}, indent=2, sort_keys=True), encoding="utf-8")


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
                    help="commit the declaration change (numbers only) and leave the deploy to a person")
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
    known = declared()
    say(f"declared packages: {len(known)}")

    # Published state, not the manifest on disk: a run that died at its upload must not make
    # the next run believe the new mirror is already out.
    before: dict[str, str] = published_hashes()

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
            say(f"  {v}: unchanged since the published mirror ({manifest['content_hash']}), "
                f"nothing rebuilt")
            continue
        say(f"--- building {v} ({manifest['pages_ok']} pages) ---")
        with sink:
            built = [p for p in (refresh.build_offline(v, manifest),
                                 refresh.build_pdf(v, manifest)) if p is not None]
        if not built:
            continue
        figures = refresh.count_figures(v, manifest)
        # Only what this run rebuilt counts: an old file that happens to sit in dist/ was
        # not refreshed, so its served date and size must not be rewritten as if it were.
        for path in built:
            produced[path.name] = {"pages": manifest["pages_ok"], "figures": figures,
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
        if (known[name]["bytes"] != info["bytes"] or known[name]["pages"] != info["pages"]
                or known[name]["figures"] != info["figures"]
                or known[name]["mirroredOn"] != info["day"]):
            if patch_declaration(name, bytes_=info["bytes"], pages=info["pages"],
                                 figures=info["figures"], day=info["day"]):
                changed.append(name)

    # The manifest goes up whatever else happened: it carries the served sizes,
    # and it is what lets the page stop depending on a deploy to be accurate.
    fresh = declared()
    manifest_entries = {}
    for name, info in fresh.items():
        manifest_entries[name] = {
            "bytes": served_sizes.get(name) or info["bytes"],
            "pages": info["pages"],
            "figures": info["figures"],
            "mirroredOn": info["mirroredOn"],
        }
    publish_manifest(manifest_entries)

    # What the served objects now are: read from the manifests this run scraped.
    published = {v: json.loads((KB / v / "manifest.json").read_text())["content_hash"]
                 for v in versions if (KB / v / "manifest.json").exists()}

    if not changed:
        # Either the source had not moved (nothing was rebuilt, so the served
        # bytes and the printed numbers are the same ones), or a rebuild landed on
        # the same sizes. Both are silence.
        say("nothing drifted: the page's numbers still match the bytes")
        record_published(published)
        return 0

    say(f"declaration updated for: {changed}")
    # The gate before anything unattended ships: the declaration is what the
    # route's allow-list is built from, so a broken number is a broken route.
    sh(["npx", "vitest", "run", "src/test/pages/offlinePackages.test.ts"], cwd=SITE)

    if a.commit:
        # Numbers only, and only this file: the page's own copy, routes and tests
        # are a person's change, not a refresh. A commit here is what makes the
        # next deploy (anyone's) carry the true sizes.
        sh(["git", "add", str(DECL)], cwd=SITE)
        sh(["git", "-c", "user.name=Hermes", "-c", "user.email=hermes@localhost",
            "commit", "-m", f"resources: the offline page's numbers after a refresh ({len(changed)} packages)",
            "--", str(DECL)], cwd=SITE)
        say("committed the declaration; the deploy is still a person's step")

    record_published(published)

    if a.quiet:
        # A finding, not a failure: the scheduler delivers the line and the job
        # is healthy. Exit 1 is reserved for "this run broke".
        print(f"Pine Script mirror refreshed: {len(changed)} package(s) changed "
              f"({', '.join(changed)}). The page's numbers are committed; a deploy is owed.",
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
            cf([*WRANGLER, "deploy", "--env", env, "--config", "wrangler.nobuild.jsonc"], cwd=SITE)
    finally:
        nobuild.unlink(missing_ok=True)
    print("shipped to staging and production", flush=True)
    return 0 if a.quiet else 10


if __name__ == "__main__":
    try:
        sys.exit(main())
    except VaultQuiet as exc:
        # An upload that never ran is not a quiet pass. The next tick is a month away, so this
        # is a red run carrying its own reason rather than a green one that did nothing.
        print("CLOUDFLARE CREDENTIAL UNAVAILABLE: cf_run.sh took the vault's quiet arm and no "
              "wrangler command ran, so nothing was uploaded. Rerun this job in a few minutes. "
              f"({exc})", flush=True)
        sys.exit(1)
