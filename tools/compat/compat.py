"""Run other projects' test suites against this checkout of aresponses, in Docker.

    python3 -I tools/compat/compat.py run [--dropin] [--short | --only a,b] [--jobs 3] [--rebuild]
    python3 -I tools/compat/compat.py report [--dropin]
    python3 -I tools/compat/compat.py clean     # delete the containers and images it made

Not part of `make check` or CI: it downloads and runs other people's code. See README.md.

Per project:
  1. install (network on): clone at a pinned commit, install its test deps, snapshot
     the container as an image. Cached; only --rebuild redoes it.
  2. test runs (network off), each in a fresh container from that image:
       installed  - the project as it is (its own aresponses, or the real aioresponses)
       released   - the latest aresponses release from PyPI (aresponses projects only)
       candidate  - a wheel built from this checkout; with --dropin, the aioresponses
                    package is shadowed by a shim re-exporting aresponses.aioresponses
  3. tests whose outcome differs between runs are rerun, to weed out flaky tests.

Containers: non-root, all capabilities dropped, no-new-privileges, memory/CPU/pid
limits, nothing from the host mounted. Files go in and out with `docker cp`.
"""

import argparse
import concurrent.futures
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
WORK = HERE / ".work"  # results and wheels; gitignored
SHIM = HERE / "dropin-shim"
DOCKER = HERE / "docker"
# set by configure(): aresponses users, or (--dropin) aioresponses users
DROPIN = False
RESULTS = WHEELS = PROJECTS = Path()


def configure(dropin):
    global DROPIN, RESULTS, WHEELS, PROJECTS, VARIANTS, PAIRS
    DROPIN = dropin
    suffix = "-dropin" if dropin else ""
    RESULTS, WHEELS = WORK / f"results{suffix}", WORK / f"wheels{suffix}"
    PROJECTS = HERE / f"projects{suffix}.json"
    VARIANTS = (
        ["installed", "candidate"] if dropin else ["installed", "released", "candidate"]
    )
    PAIRS = (
        [("installed", "candidate")]
        if dropin
        else [("installed", "released"), ("released", "candidate")]
    )


PYTHONS = ["3.13", "3.12", "3.11"]  # tried in order until the install succeeds
LABEL = "arcompat=1"  # on every container and image we make, so cleanup never touches others
MIN_FREE_GB = 12  # inside Docker's disk; below this, stop installing new projects
HARDENING = [
    "--label", LABEL,
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--memory", "3g", "--memory-swap", "3g",
    "--cpus", "2",
    "--pids-limit", "2048",
]  # fmt: skip
INSTALL_TIMEOUT = 2400
TEST_TIMEOUT = 1500
VARIANTS: list[str] = []
PAIRS: list[tuple[str, str]] = []


def sh(*cmd, timeout=300, check=True, **kw):
    """Every docker call gets a timeout, so a wedged daemon fails the run instead of hanging it."""
    return subprocess.run(
        cmd, text=True, capture_output=True, timeout=timeout, check=check, **kw
    )


def sweep():
    """Remove what we leave behind: stray containers and untagged images (old installs, old bases)."""
    stray = sh("docker", "ps", "-aq", "--filter", f"label={LABEL}").stdout.split()
    if stray:
        sh("docker", "rm", "-f", *stray, check=False)
    sh("docker", "image", "prune", "-f", "--filter", f"label={LABEL}", check=False)


def free_gb():
    out = sh("docker", "run", "--rm", "--label", LABEL, "--network", "none", "arcompat-base:3.13",
             "df", "-B1G", "--output=avail", "/", check=False).stdout.split()  # fmt: skip
    return int(out[-1]) if out and out[-1].isdigit() else 0


DISK_LOCK = __import__("threading").Lock()


def ensure_disk(name):
    with DISK_LOCK:
        if free_gb() >= MIN_FREE_GB:
            return True
        sweep()
        free = free_gb()
        if free >= MIN_FREE_GB:
            return True
        log(
            name,
            f"skipped: only {free} GB free in Docker (need {MIN_FREE_GB}); run `compat.py clean`",
        )
        return False


def log(name, msg):
    print(f"[{name}] {msg}", flush=True)


# ---------------------------------------------------------------- wheels


def build_wheels(worktree, wheel=None):
    cand = WHEELS / "candidate"
    if cand.exists():
        shutil.rmtree(cand)
    cand.mkdir(parents=True)
    if wheel:
        shutil.copy(wheel, cand)
    else:
        sh("uv", "build", "--wheel", "-q", "-o", str(cand), cwd=worktree)
    rel = WHEELS / "released"
    if not DROPIN and not list(rel.glob("*.whl")):
        rel.mkdir(parents=True, exist_ok=True)
        info = json.load(
            urllib.request.urlopen("https://pypi.org/pypi/aresponses/json")
        )
        wheel = next(f for f in info["urls"] if f["packagetype"] == "bdist_wheel")
        urllib.request.urlretrieve(wheel["url"], rel / wheel["filename"])
    print(
        "candidate:",
        *[w.name for w in cand.glob("*.whl")],
        " released:",
        *[w.name for w in rel.glob("*.whl")],
    )


def base_image(py):
    tag = f"arcompat-base:{py}"
    if sh("docker", "image", "inspect", tag, check=False).returncode:
        sh("docker", "build", "-q", "--label", LABEL, "--build-arg", f"PY={py}", "-t", tag,
           str(DOCKER), timeout=1200)  # fmt: skip
    return tag


# ---------------------------------------------------------------- per project


def slug(repo):
    return repo.replace("/", "__")


def image_for(p):
    return f"arcompat-{slug(p['repo']).lower()}:{p['commit'][:12]}"


def install(p, rebuild):
    name, image, out = slug(p["repo"]), image_for(p), RESULTS / slug(p["repo"])
    if (
        not rebuild
        and not sh("docker", "image", "inspect", image, check=False).returncode
    ):
        return image
    if not ensure_disk(name):
        return None
    out.mkdir(parents=True, exist_ok=True)
    script = (
        f"git clone -q --filter=blob:none --no-checkout https://github.com/{p['repo']}.git src"
        f" && cd src && git checkout -q {p['commit']}"
        " && (git submodule update -q --init --depth 1 || true) && cd ~ && ~/harness/install.sh"
    )
    pythons = p.get("python") or PYTHONS
    for py in [pythons] if isinstance(pythons, str) else pythons:
        container = f"arcompat-install-{name.lower()}"
        sh("docker", "rm", "-f", container, check=False)
        log(name, f"installing on python {py}")
        env = ["-e", f"ARCOMPAT_INSTALL={p['install']}"] if p.get("install") else []
        try:
            rc = sh("docker", "run", "--name", container, *HARDENING, *env, base_image(py),
                    "bash", "-c", script, timeout=INSTALL_TIMEOUT, check=False).returncode  # fmt: skip
        except subprocess.TimeoutExpired:
            rc = "timeout"
        logs = sh("docker", "logs", container, check=False)
        (out / f"install-{py}.log").write_text(logs.stdout + logs.stderr)
        if rc == 0:
            sh("docker", "commit", container, image, timeout=900)
            sh("docker", "rm", "-f", container, check=False)
            repo = image.split(":")[0]  # drop installs of older commits of this project
            old = [
                i
                for i in sh(
                    "docker", "images", repo, "--format", "{{.Repository}}:{{.Tag}}"
                ).stdout.split()
                if i != image
            ]
            if old:
                sh("docker", "rmi", *old, check=False)
            return image
        sh("docker", "rm", "-f", container, check=False)
        log(name, f"install failed on python {py} ({rc})")
    return None


def run_tests(p, image, variant, only=None, tag=""):
    name = slug(p["repo"])
    dest = RESULTS / name / f"{variant}{tag}"
    if dest.exists():
        shutil.rmtree(dest)
    container = f"arcompat-run-{name.lower()}-{variant}{tag}"
    sh("docker", "rm", "-f", container, check=False)
    env = ["-e", f"ARCOMPAT_TIMEOUT={TEST_TIMEOUT}"]
    if p.get("test_args"):
        env += ["-e", f"ARCOMPAT_TEST_ARGS={p['test_args']}"]
    if only is not None:
        env += ["-e", "ARCOMPAT_ONLY=/home/runner/only.txt"]
    swap = DROPIN and variant == "candidate"
    if (
        swap
    ):  # run.sh appends its own harness dir; the shim still precedes site-packages
        env += ["-e", "PYTHONPATH=/home/runner/shim"]
    sh("docker", "create", "--name", container, "--network", "none", *HARDENING, *env,
       image, "bash", "-c", "~/harness/run.sh")  # fmt: skip
    try:
        if variant != "installed":
            sh(
                "docker",
                "cp",
                str(WHEELS / variant),
                f"{container}:/home/runner/wheels",
            )
        if swap:
            sh("docker", "cp", str(SHIM), f"{container}:/home/runner/shim")
        if only is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
                f.write("\n".join(only))
            Path(f.name).chmod(
                0o644
            )  # docker cp keeps the mode; the runner user must read it
            sh("docker", "cp", f.name, f"{container}:/home/runner/only.txt")
        try:
            sh(
                "docker",
                "start",
                "-a",
                container,
                timeout=TEST_TIMEOUT + 300,
                check=False,
            )
        except subprocess.TimeoutExpired:
            sh("docker", "kill", container, check=False)
        dest.parent.mkdir(parents=True, exist_ok=True)
        sh("docker", "cp", f"{container}:/home/runner/out", str(dest), check=False)
    finally:
        sh("docker", "rm", "-f", container, check=False)
    return load(dest)


def load(dest) -> dict[str, Any]:
    try:
        data = json.loads((dest / "results.json").read_text())
    except (OSError, ValueError):
        data = {"outcomes": {}, "messages": {}}
    data["version"] = (
        (dest / "version.txt").read_text().strip()
        if (dest / "version.txt").exists()
        else "?"
    )
    data["exit"] = (
        (dest / "exit.txt").read_text().strip() if (dest / "exit.txt").exists() else "?"
    )
    return data


def differing(a, b):
    """Node ids in both runs whose pass/fail differs (skips ignored). Ids in only
    one run are ignored: some projects put timestamps or addresses in test ids."""
    ids = set(a["outcomes"]) & set(b["outcomes"])
    ok = lambda r, i: r["outcomes"].get(i) == "passed"
    bad = lambda r, i: r["outcomes"].get(i) in ("failed", "error")
    return sorted(
        i for i in ids if (ok(a, i) and bad(b, i)) or (bad(a, i) and ok(b, i))
    )


def project(p, rebuild):
    name = slug(p["repo"])
    d = RESULTS / name
    for stale in [
        d / "confirmed.json",
        d / "error.txt",
        *d.glob("installed*"),
        *d.glob("released*"),
        *d.glob("candidate*"),
    ]:
        shutil.rmtree(stale) if stale.is_dir() else stale.unlink(missing_ok=True)
    try:
        image = install(p, rebuild)
        if image is None:
            return
        runs = {v: run_tests(p, image, v) for v in VARIANTS}
        counts = {
            v: sum(o == "passed" for o in r["outcomes"].values())
            for v, r in runs.items()
        }
        log(name, f"passed {counts}")
        confirm = {}
        for a, b in PAIRS:
            ids = [
                i for i in differing(runs[a], runs[b]) if not i.startswith("COLLECT ")
            ]
            if ids:
                again = {
                    v: run_tests(p, image, v, only=ids, tag=f"-rerun-{a}-{b}")
                    for v in (a, b)
                }
                if all(again[v]["outcomes"] for v in (a, b)):
                    confirm[f"{a}->{b}"] = [
                        i for i in differing(again[a], again[b]) if i in ids
                    ]
                else:  # the rerun itself broke: report the differences unconfirmed
                    log(
                        name,
                        f"rerun {a}->{b} produced no results; reporting unconfirmed",
                    )
                    confirm[f"{a}->{b}"] = ids
        (RESULTS / name / "confirmed.json").write_text(json.dumps(confirm, indent=1))
    except Exception as e:  # noqa: BLE001 - one broken project mustn't stop the rest
        log(name, f"harness error: {e!r}")
        d.mkdir(parents=True, exist_ok=True)
        (d / "error.txt").write_text(repr(e))


def run(args):
    projects = json.loads(PROJECTS.read_text())
    if args.short:
        projects = [p for p in projects if p.get("short")]
    if args.only:
        wanted = set(args.only.split(","))
        projects = [
            p for p in projects if p["repo"] in wanted or slug(p["repo"]) in wanted
        ]
    build_wheels(REPO, args.wheel)
    sweep()
    for py in PYTHONS:
        base_image(py)
    try:
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            list(pool.map(lambda p: project(p, args.rebuild), projects))
    finally:
        sweep()
        print(f"docker disk free: {free_gb()} GB")
    report(args)


# ---------------------------------------------------------------- report


def report(args):
    projects = json.loads(PROJECTS.read_text())
    rows, details = [], []
    for p in projects:
        d = RESULTS / slug(p["repo"])
        if not d.exists():
            continue
        runs = {v: load(d / v) for v in VARIANTS}
        runs.setdefault(
            "released", runs["installed"]
        )  # dropin mode has no released run
        confirmed = (
            json.loads((d / "confirmed.json").read_text())
            if (d / "confirmed.json").exists()
            else None
        )
        passed = {
            v: sum(o == "passed" for o in r["outcomes"].values())
            for v, r in runs.items()
        }
        total = len(runs["installed"]["outcomes"])
        if (d / "error.txt").exists():
            status = "harness error"
        elif confirmed is None:
            status = (
                "install failed" if not (d / "installed").exists() else "incomplete"
            )
        else:
            reg = [
                i
                for i in confirmed.get(
                    "installed->candidate" if DROPIN else "released->candidate", []
                )
                if runs["released"]["outcomes"].get(i) == "passed"
            ]
            old = [
                i
                for i in confirmed.get("installed->released", [])
                if runs["installed"]["outcomes"].get(i) == "passed"
            ]
            status = "ok" if passed["installed"] else "nothing passes"
            missing = [
                v
                for v in ("released", "candidate")
                if passed["installed"] and not runs[v]["outcomes"]
            ]
            if missing:
                status = (
                    f"{'/'.join(missing)} didn't run (exit {runs[missing[0]]['exit']})"
                )
            if old:
                status = f"{len(old)} broken by released"
            if reg:
                status = f"**{len(reg)} broken by candidate**"
            for label, ids, run_ in (
                ("candidate", reg, runs["candidate"]),
                ("released", old, runs["released"]),
            ):
                if ids:
                    details.append(
                        f"\n### {p['repo']}: {len(ids)} tests broken by {label}\n"
                    )
                    details += [
                        f"- `{i}`: {run_['messages'].get(i, '')[:300]!r}"
                        for i in ids[:25]
                    ]
        rows.append(
            f"| {p['repo']} | {runs['installed']['version']} | {total} "
            f"| {passed['installed']} | {passed['released']} | {passed['candidate']} | {status} |"
        )
    text = (
        "| project | version installed | tests | pass (installed) | pass (released) | pass (candidate) | status |\n"
        "|---|---|---|---|---|---|---|\n"
        + "\n".join(rows)
        + "\n"
        + "\n".join(details)
        + "\n"
    )
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "summary.md").write_text(text)
    print(text)


def clean(args):
    sweep()
    images = sh("docker", "images", "-q", "--filter", f"label={LABEL}").stdout.split()
    if images:
        sh("docker", "rmi", "-f", *sorted(set(images)), check=False, timeout=1800)
    print(f"removed {len(set(images))} images")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    pick = r.add_mutually_exclusive_group()
    pick.add_argument(
        "--short", action="store_true", help='only projects marked "short"'
    )
    pick.add_argument("--only", help="comma-separated owner/name list")
    r.add_argument("--jobs", type=int, default=3)
    r.add_argument("--rebuild", action="store_true")
    r.add_argument(
        "--wheel", help="test this wheel as the candidate instead of building one"
    )
    rep_ = sub.add_parser("report")
    for p in (r, rep_):
        p.add_argument(
            "--dropin",
            action="store_true",
            help="aioresponses users, with the drop-in swapped in",
        )
    sub.add_parser("clean")
    args = ap.parse_args()
    configure(getattr(args, "dropin", False))
    {"run": run, "report": report, "clean": clean}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
