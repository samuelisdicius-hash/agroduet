# SPDX-License-Identifier: Apache-2.0
"""T1 - test-suite evidence: full pytest run with coverage, network-marked tests, offline run.

Runs, from ``prototype/`` with the venv interpreter:

1. ``pytest -q --cov=agroduet --cov-report=term --cov-report=json --junitxml --durations=15``
   (all tests in ``tests/`` and ``pwa/tests``, network allowed) -> ``tech_t1_pytest_full.txt``
2. ``pytest -q -m network --junitxml`` (only the tests that need the internet) -> ``tech_t1_pytest_network.txt``
3. ``AGRODUET_OFFLINE=1 pytest -q --junitxml`` (network tests are skipped) -> ``tech_t1_pytest_offline.txt``

and writes ``validation/results/tech_t1_tests.json`` with counts parsed from the JUnit XML files and
the pytest summary lines, the coverage totals and per-module coverage from coverage.py's JSON report,
the 15 slowest tests, and a source-tree integrity check: SHA-256 of every project file before and after
the runs. The PWA browser tests re-write their screenshots in ``validation/results/screenshots/``
(files owned by the PWA role); that folder is backed up before and restored byte-identically after the
runs, so running T1 changes no file outside ``validation/results/tech_*``.

Usage::

    .venv/Scripts/python.exe validation/tech/t1_test_suite.py [--skip-offline] [--skip-network]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import PY, RESULTS_DIR, ROOT, machine_info, now_iso, pkg_versions, rel, write_json  # noqa: E402

OUT_JSON = RESULTS_DIR / "tech_t1_tests.json"
SCREENSHOT_DIR = RESULTS_DIR / "screenshots"
EXCLUDE_DIRS = {".venv", ".cache", "__pycache__", ".pytest_cache", "node_modules"}
SUMMARY_RE = re.compile(r"^=*\s*(?P<body>(?:\d+ \w+(?:, )?)+) in (?P<secs>[\d.]+)s", re.M)


SCOPE = ("agroduet/", "tests/", "pwa/", "docs/", "pytest.ini")   # what the test suite could modify


def tree_hashes() -> dict[str, str]:
    """SHA-256 of every file the test suite could modify (code, tests, PWA, docs, pytest.ini).

    ``validation/`` is outside the scope on purpose: other validation roles may write there while T1 runs.
    """
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for name in filenames:
            p = Path(dirpath) / name
            r = rel(p)
            if not r.startswith(SCOPE):
                continue
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            out[r] = h.hexdigest()
    return out


def shorten_paths(text: str, tmp: Path) -> str:
    """Replace machine-specific absolute paths (they contain the local user name) by placeholders."""
    for path, token in ((tmp, "<tmp>"), (ROOT, "<prototype>"), (Path.home(), "<home>")):
        raw = str(path)
        for variant in (raw, raw.replace("\\", "\\\\"), raw.replace("\\", "/")):
            text = text.replace(variant, token)
    return text


def run_pytest(args: list[str], out_txt: Path, tmp: Path, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
    """Run pytest, tee its output into ``out_txt``; return exit code, wall time and parsed summary."""
    env = dict(os.environ)
    env.update(env_extra or {})
    cmd = [PY, "-m", "pytest", *args]
    started = now_iso()   # taken before the run, so that the log header records its start
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    wall = time.perf_counter() - t0
    text = shorten_paths(proc.stdout.decode("utf-8", errors="replace"), tmp)
    shown = shorten_paths(" ".join(args), tmp)
    header = (f"# command: python -m pytest {shown}\n"
              f"# cwd: prototype/   env: {json.dumps(env_extra or {})}\n"
              f"# started (UTC): {started}   exit code: {proc.returncode}   wall: {wall:.1f} s\n"
              "# absolute paths shortened: <prototype> = the prototype folder, <tmp> = a temporary directory, "
              "<home> = the user's home directory\n")
    out_txt.write_text(header + text, encoding="utf-8")
    args = [shown]
    summary = None
    matches = list(SUMMARY_RE.finditer(text))
    if matches:
        m = matches[-1]
        summary = {"line": m.group(0).strip("= ").strip(), "seconds": float(m.group("secs")),
                   "counts": {k: int(v) for v, k in re.findall(r"(\d+) (\w+)", m.group("body"))}}
    skips = re.findall(r"^SKIPPED \[(\d+)\] (.+?)\r?$", text, re.M)
    return {"command": "python -m pytest " + " ".join(args), "env": env_extra or {}, "exit_code": proc.returncode,
            "wall_s": round(wall, 1), "summary": summary, "output_file": rel(out_txt),
            "skip_reasons": [{"count": int(n), "where_reason": r.strip()} for n, r in skips]}


def junit_counts(path: Path) -> dict[str, Any]:
    """Counts per outcome and per test file from a JUnit XML report."""
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    total = Counter()
    per_file: dict[str, Counter] = {}
    for suite in suites:
        for case in suite.iter("testcase"):
            # classname is the dotted module path, e.g. "tests.test_api" or "pwa.tests.test_pwa_offline"
            file_key = case.get("classname", "")
            outcome = "passed"
            if case.find("failure") is not None:
                outcome = "failed"
            elif case.find("error") is not None:
                outcome = "error"
            elif case.find("skipped") is not None:
                outcome = "skipped"
            total[outcome] += 1
            per_file.setdefault(file_key, Counter())[outcome] += 1
    return {"total": dict(total), "tests": sum(total.values()),
            "per_module": {k: dict(v) for k, v in sorted(per_file.items())}}


def coverage_summary(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    totals = data["totals"]
    files = {}
    for name, info in sorted(data["files"].items()):
        s = info["summary"]
        files[name.replace("\\", "/")] = {"statements": s["num_statements"], "missed": s["missing_lines"],
                                          "percent": round(s["percent_covered"], 1)}
    return {"coverage_py": data.get("meta", {}).get("version"), "branch": data.get("meta", {}).get("branch_coverage"),
            "statements": totals["num_statements"], "missed": totals["missing_lines"],
            "covered": totals["covered_lines"], "percent": round(totals["percent_covered"], 2),
            "per_file": files}


def slowest(text: str, n: int = 15) -> list[dict[str, Any]]:
    out = []
    for m in re.finditer(r"^(\d+\.\d+)s (call|setup|teardown)\s+(\S+)", text, re.M):
        out.append({"seconds": float(m.group(1)), "phase": m.group(2), "test": m.group(3)})
    return out[:n]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--skip-offline", action="store_true")
    ap.add_argument("--skip-network", action="store_true")
    args = ap.parse_args(argv)

    tmp = Path(tempfile.mkdtemp(prefix="agroduet-t1-"))
    before = tree_hashes()
    backup = tmp / "screenshots_backup"
    if SCREENSHOT_DIR.exists():
        shutil.copytree(SCREENSHOT_DIR, backup)
    result: dict[str, Any] = {"task": "T1 test-suite evidence", "generated_at": now_iso(), "machine": machine_info(),
                              "versions": pkg_versions(["pytest", "pytest-cov", "coverage", "playwright", "fastapi",
                                                        "pydantic", "numpy", "pandas"]),
                              "runs": {}}
    try:
        cov_json = tmp / "coverage.json"
        full = run_pytest(["-q", "--cov=agroduet", "--cov-report=term", f"--cov-report=json:{cov_json}",
                           f"--junitxml={tmp / 'junit_full.xml'}", "--durations=15"],
                          RESULTS_DIR / "tech_t1_pytest_full.txt", tmp)
        full["junit"] = junit_counts(tmp / "junit_full.xml")
        full["coverage"] = coverage_summary(cov_json)
        full["slowest"] = slowest((RESULTS_DIR / "tech_t1_pytest_full.txt").read_text(encoding="utf-8"))
        result["runs"]["full_online_with_coverage"] = full
        if not args.skip_network:
            net = run_pytest(["-q", "-m", "network", f"--junitxml={tmp / 'junit_network.xml'}"],
                             RESULTS_DIR / "tech_t1_pytest_network.txt", tmp)
            net["junit"] = junit_counts(tmp / "junit_network.xml")
            result["runs"]["network_marked_only"] = net
        if not args.skip_offline:
            off = run_pytest(["-q", f"--junitxml={tmp / 'junit_offline.xml'}"],
                             RESULTS_DIR / "tech_t1_pytest_offline.txt", tmp, {"AGRODUET_OFFLINE": "1"})
            off["junit"] = junit_counts(tmp / "junit_offline.xml")
            result["runs"]["offline"] = off
    finally:
        # restore the PWA role's screenshots (the browser tests re-write them)
        rewritten = []
        if backup.exists():
            for f in sorted(backup.rglob("*")):
                if f.is_file():
                    dst = SCREENSHOT_DIR / f.relative_to(backup)
                    if not dst.exists() or dst.read_bytes() != f.read_bytes():
                        rewritten.append(rel(dst))
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(f, dst)
            new_files = [rel(p) for p in SCREENSHOT_DIR.rglob("*")
                         if p.is_file() and not (backup / p.relative_to(SCREENSHOT_DIR)).exists()]
        else:
            new_files = []
        after = tree_hashes()
        changed = sorted(k for k in before if k in after and before[k] != after[k])
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        result["source_tree_check"] = {
            "method": "SHA-256 of every file under agroduet/, tests/, pwa/, docs/ and pytest.ini (excluding __pycache__) "
                      "before the first and after the last pytest run; "
                      "validation/results/screenshots/ restored from a backup before the second snapshot",
            "files_hashed": len(before), "changed": changed, "added": added, "removed": removed,
            "screenshots_rewritten_by_tests_then_restored": rewritten,
            "screenshots_created_by_tests_left_in_place": new_files,
        }
        shutil.rmtree(tmp, ignore_errors=True)
    write_json(OUT_JSON, result)
    print(json.dumps({k: {kk: v.get(kk) for kk in ("exit_code", "summary", "wall_s")} for k, v in result["runs"].items()},
                     indent=1))
    print("coverage:", result["runs"]["full_online_with_coverage"]["coverage"]["percent"], "%")
    print("tree check:", {k: len(v) if isinstance(v, list) else v for k, v in result["source_tree_check"].items()
                          if k != "method"})
    return 0 if all(r["exit_code"] == 0 for r in result["runs"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
