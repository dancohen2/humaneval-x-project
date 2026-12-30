#!/usr/bin/env python3
"""
End-to-end evaluation pipeline for HumanEval-X Java test suites.

Runs the full evaluation workflow with a single command (`python run.py`):
  1. Extracts selected problems from data/humaneval_java.jsonl into isolated
     Java subpackages under evaluator/src/{main,test}/java/com/example/.
  2. Executes Maven (JUnit 5 + JaCoCo code coverage + PIT mutation testing).
  3. Parses JaCoCo (line & branch coverage) and PIT (mutation testing) reports.
  4. Computes static test/solution metrics directly from the generated Java files.
  5. Loads Input-Space Analysis coverage from input_space.json.
  6. Exports results/summary.csv, results/summary.json, an optional matplotlib
     chart (results/metrics_comparison.png), and prints a summary table.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent
DATASET_PATH = REPO_ROOT / "data" / "humaneval_java.jsonl"
INPUT_SPACE_PATH = REPO_ROOT / "input_space.json"
EVALUATOR_DIR = REPO_ROOT / "evaluator"
MAIN_BASE_DIR = EVALUATOR_DIR / "src" / "main" / "java" / "com" / "example"
TEST_BASE_DIR = EVALUATOR_DIR / "src" / "test" / "java" / "com" / "example"
JACOCO_CSV_PATH = EVALUATOR_DIR / "target" / "site" / "jacoco" / "jacoco.csv"
PIT_CSV_PATH = EVALUATOR_DIR / "target" / "pit-reports" / "mutations.csv"
RESULTS_DIR = REPO_ROOT / "results"

PROBLEMS = [
    {
        "task_id": "Java/122",
        "subpackage": "java122",
        "method": "addElements",
        "difficulty": "Easy",
    },
    {
        "task_id": "Java/124",
        "subpackage": "java124",
        "method": "validDate",
        "difficulty": "Medium",
    },
    {
        "task_id": "Java/160",
        "subpackage": "java160",
        "method": "doAlgebra",
        "difficulty": "Hard",
    },
]

CSV_FIELDS = [
    "task_id",
    "method",
    "difficulty",
    "line_covered",
    "line_total",
    "line_coverage_pct",
    "branch_covered",
    "branch_total",
    "branch_coverage_pct",
    "mutants_total",
    "mutants_killed",
    "mutants_survived",
    "mutants_no_coverage",
    "mutation_score_pct",
    "sol_sloc",
    "test_sloc",
    "test_to_sol_ratio",
    "test_methods",
    "assertions",
    "assertion_density",
    "input_space_covered",
    "input_space_total",
    "input_space_pct",
]


def load_dataset(path: Path, target_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Load only the requested task_id entries from a HumanEval-X JSONL file."""
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    entries: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            task_id = record.get("task_id")
            if task_id in target_ids:
                entries[task_id] = record

    missing = sorted(target_ids - set(entries.keys()))
    if missing:
        raise ValueError(f"Missing task_id(s) in dataset: {', '.join(missing)}")
    return entries


def extract_main_method_body(test_source: str) -> str:
    """Extract the exact body inside `public static void main(String[] args) { ... }`."""
    match = re.search(
        r"public\s+static\s+void\s+main\s*\(\s*String(?:\[\]|\s*\[\s*\]|\.\.\.)\s+\w+\s*\)\s*\{",
        test_source,
    )
    if not match:
        raise ValueError("Could not locate `public static void main` in test source.")

    body_start = match.end()
    depth = 1
    in_string = False
    in_char = False
    escape = False
    idx = body_start

    while idx < len(test_source) and depth > 0:
        ch = test_source[idx]
        if escape:
            escape = False
        elif ch == "\\" and (in_string or in_char):
            escape = True
        elif ch == '"' and not in_char:
            in_string = not in_string
        elif ch == "'" and not in_string:
            in_char = not in_char
        elif not in_string and not in_char:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
        idx += 1

    if depth != 0:
        raise ValueError("Unbalanced braces while parsing main() body in test source.")

    body = test_source[body_start:idx]
    # Trim leading newline and trailing whitespace before closing brace, preserving line indentation
    body = body.lstrip("\r\n").rstrip()
    return body


def build_solution_source(subpackage: str, declaration: str, canonical_solution: str) -> str:
    """Combine declaration + canonical_solution into a public class in com.example.<subpackage>."""
    combined = declaration + canonical_solution
    combined = re.sub(
        r"(?<!public\s)\bclass\s+Solution\b",
        "public class Solution",
        combined,
        count=1,
    )
    return f"package com.example.{subpackage};\n\n{combined.rstrip()}\n"


def build_test_source(subpackage: str, method_name: str, declaration: str, raw_test: str) -> str:
    """Wrap HumanEval-X main() test code in a JUnit 5 @Test method without altering test logic."""
    body = extract_main_method_body(raw_test)
    junit_method = "test" + method_name[0].upper() + method_name[1:]

    # Collect any extra imports from declaration (e.g., java.math.*) beyond java.util.* / java.lang.*
    extra_imports: list[str] = []
    for line in declaration.splitlines():
        stripped = line.strip()
        if stripped.startswith("import ") and stripped not in {
            "import java.util.*;",
            "import java.lang.*;",
        }:
            extra_imports.append(stripped)

    import_lines = ["import java.util.*;", *extra_imports, "import org.junit.jupiter.api.Test;"]
    imports_block = "\n".join(import_lines)

    return (
        f"package com.example.{subpackage};\n\n"
        f"{imports_block}\n\n"
        f"public class SolutionTest {{\n"
        f"    @Test\n"
        f"    public void {junit_method}() {{\n"
        f"{body}\n"
        f"    }}\n"
        f"}}\n"
    )


def generate_java_files(entries: dict[str, dict[str, Any]]) -> None:
    """Clear previously generated com/example/java* folders and regenerate all Java files."""
    MAIN_BASE_DIR.mkdir(parents=True, exist_ok=True)
    TEST_BASE_DIR.mkdir(parents=True, exist_ok=True)

    for base_dir in (MAIN_BASE_DIR, TEST_BASE_DIR):
        for stale_dir in base_dir.glob("java*"):
            if stale_dir.is_dir():
                shutil.rmtree(stale_dir)

    for problem in PROBLEMS:
        task_id = problem["task_id"]
        subpkg = problem["subpackage"]
        method = problem["method"]
        record = entries[task_id]

        main_dir = MAIN_BASE_DIR / subpkg
        test_dir = TEST_BASE_DIR / subpkg
        main_dir.mkdir(parents=True, exist_ok=True)
        test_dir.mkdir(parents=True, exist_ok=True)

        solution_code = build_solution_source(
            subpackage=subpkg,
            declaration=record["declaration"],
            canonical_solution=record["canonical_solution"],
        )
        test_code = build_test_source(
            subpackage=subpkg,
            method_name=method,
            declaration=record["declaration"],
            raw_test=record["test"],
        )

        (main_dir / "Solution.java").write_text(solution_code, encoding="utf-8", newline="\n")
        (test_dir / "SolutionTest.java").write_text(test_code, encoding="utf-8", newline="\n")


def find_maven_executable() -> str:
    """Locate the Maven executable in a cross-platform way (Windows mvn.cmd + POSIX mvn)."""
    candidates = ["mvn.cmd", "mvn.bat", "mvn"] if os.name == "nt" else ["mvn"]
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
    raise FileNotFoundError(
        "Maven ('mvn') was not found on PATH. Please install Maven and verify `mvn -v` works."
    )


def run_maven_goal(mvn_executable: str, args: list[str]) -> None:
    """Run a Maven command inside evaluator/ and fail cleanly with diagnostics on error."""
    cmd = [mvn_executable, *args]
    result = subprocess.run(
        cmd,
        cwd=str(EVALUATOR_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        print(f"ERROR: Maven command failed: {' '.join(args)} (exit code {result.returncode})", file=sys.stderr)
        if result.stdout:
            print("--- Maven stdout (last 40 lines) ---", file=sys.stderr)
            print("\n".join(result.stdout.splitlines()[-40:]), file=sys.stderr)
        if result.stderr:
            print("--- Maven stderr (last 40 lines) ---", file=sys.stderr)
            print("\n".join(result.stderr.splitlines()[-40:]), file=sys.stderr)
        sys.exit(result.returncode)


def parse_jacoco_csv(path: Path) -> dict[str, dict[str, Any]]:
    """Parse JaCoCo line and branch coverage per subpackage."""
    if not path.is_file():
        raise FileNotFoundError(f"JaCoCo report not found: {path}")

    metrics_by_pkg: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if row.get("CLASS") != "Solution":
                continue
            pkg = row.get("PACKAGE", "")
            line_cov = int(row["LINE_COVERED"])
            line_miss = int(row["LINE_MISSED"])
            line_total = line_cov + line_miss

            branch_cov = int(row["BRANCH_COVERED"])
            branch_miss = int(row["BRANCH_MISSED"])
            branch_total = branch_cov + branch_miss

            metrics_by_pkg[pkg] = {
                "line_covered": line_cov,
                "line_total": line_total,
                "line_coverage_pct": round(100.0 * line_cov / line_total, 2) if line_total else 0.0,
                "branch_covered": branch_cov,
                "branch_total": branch_total,
                "branch_coverage_pct": round(100.0 * branch_cov / branch_total, 2) if branch_total else 0.0,
            }
    return metrics_by_pkg


def parse_pit_csv(path: Path) -> dict[str, dict[str, Any]]:
    """Parse PIT mutations.csv (headerless) and aggregate counts per package."""
    if not path.is_file():
        raise FileNotFoundError(f"PIT report not found: {path}")

    counts_by_pkg: dict[str, dict[str, int]] = {}
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if len(row) < 6:
                continue
            full_class = row[1].strip()
            status = row[5].strip()
            pkg = full_class.rsplit(".", 1)[0] if "." in full_class else ""

            bucket = counts_by_pkg.setdefault(
                pkg,
                {"total": 0, "killed": 0, "survived": 0, "no_coverage": 0},
            )
            bucket["total"] += 1
            if status in {"KILLED", "TIMED_OUT", "MEMORY_ERROR"}:
                bucket["killed"] += 1
            elif status == "SURVIVED":
                bucket["survived"] += 1
            elif status == "NO_COVERAGE":
                bucket["no_coverage"] += 1

    metrics_by_pkg: dict[str, dict[str, Any]] = {}
    for pkg, bucket in counts_by_pkg.items():
        total = bucket["total"]
        killed = bucket["killed"]
        metrics_by_pkg[pkg] = {
            "mutants_total": total,
            "mutants_killed": killed,
            "mutants_survived": bucket["survived"],
            "mutants_no_coverage": bucket["no_coverage"],
            "mutation_score_pct": round(100.0 * killed / total, 2) if total else 0.0,
        }
    return metrics_by_pkg


def count_non_empty_lines(text: str) -> int:
    """Count non-empty source lines (SLOC)."""
    return sum(1 for line in text.splitlines() if line.strip())


def count_top_level_list_items(expr_body: str) -> int:
    """Count top-level comma-separated expressions inside an Arrays.asList(...) call."""
    if not expr_body.strip():
        return 0
    count = 1
    depth = 0
    in_string = False
    in_char = False
    escape = False

    for ch in expr_body:
        if escape:
            escape = False
            continue
        if ch == "\\" and (in_string or in_char):
            escape = True
            continue
        if ch == '"' and not in_char:
            in_string = not in_string
            continue
        if ch == "'" and not in_string:
            in_char = not in_char
            continue
        if in_string or in_char:
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            count += 1
    return count


def count_assertions(test_text: str) -> int:
    """
    Count individual test assertions in SolutionTest.java.

    HumanEval-X Java tests store boolean checks inside `List<Boolean> correct = Arrays.asList(...)`
    and throw `AssertionError` if any check evaluates to false. This counts each individual
    boolean check in that list (plus any standard JUnit `assert*(` calls), falling back to
    `AssertionError` throw count if no list or JUnit assertions are present.
    """
    total = 0

    # 1. HumanEval-X `correct = Arrays.asList(...)` boolean checks
    for match in re.finditer(r"\bcorrect\s*=\s*Arrays\.asList\s*\(", test_text):
        start = match.end()
        depth = 1
        in_string = False
        in_char = False
        escape = False
        idx = start
        while idx < len(test_text) and depth > 0:
            ch = test_text[idx]
            if escape:
                escape = False
            elif ch == "\\" and (in_string or in_char):
                escape = True
            elif ch == '"' and not in_char:
                in_string = not in_string
            elif ch == "'" and not in_string:
                in_char = not in_char
            elif not in_string and not in_char:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
            idx += 1
        total += count_top_level_list_items(test_text[start:idx])

    # 2. Any explicit JUnit assert*(...) calls
    total += len(re.findall(r"\bassert[A-Z]\w*\s*\(", test_text))

    # 3. Fallback: direct `throw new AssertionError` statements
    if total == 0:
        total = len(re.findall(r"\bthrow\s+new\s+AssertionError\b", test_text))

    return total


def compute_static_metrics(subpackage: str) -> dict[str, Any]:
    """Compute static metrics directly from the generated Solution.java and SolutionTest.java."""
    sol_path = MAIN_BASE_DIR / subpackage / "Solution.java"
    test_path = TEST_BASE_DIR / subpackage / "SolutionTest.java"

    sol_text = sol_path.read_text(encoding="utf-8")
    test_text = test_path.read_text(encoding="utf-8")

    sol_sloc = count_non_empty_lines(sol_text)
    test_sloc = count_non_empty_lines(test_text)
    test_methods = len(re.findall(r"(?m)^\s*@Test\b", test_text))
    assertions = count_assertions(test_text)

    return {
        "sol_sloc": sol_sloc,
        "test_sloc": test_sloc,
        "test_to_sol_ratio": round(test_sloc / sol_sloc, 2) if sol_sloc else 0.0,
        "test_methods": test_methods,
        "assertions": assertions,
        "assertion_density": round(assertions / sol_sloc, 2) if sol_sloc else 0.0,
    }


def load_input_space(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Load Input-Space Analysis definitions from input_space.json."""
    if not path.is_file():
        raise FileNotFoundError(f"Input-space file not found: {path}")
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def compute_summary_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute overall totals and aggregate percentages across all problems."""
    line_cov = sum(r["line_covered"] for r in rows)
    line_tot = sum(r["line_total"] for r in rows)
    branch_cov = sum(r["branch_covered"] for r in rows)
    branch_tot = sum(r["branch_total"] for r in rows)
    mut_tot = sum(r["mutants_total"] for r in rows)
    mut_kill = sum(r["mutants_killed"] for r in rows)
    mut_surv = sum(r["mutants_survived"] for r in rows)
    mut_nocov = sum(r["mutants_no_coverage"] for r in rows)
    sol_sloc = sum(r["sol_sloc"] for r in rows)
    test_sloc = sum(r["test_sloc"] for r in rows)
    test_methods = sum(r["test_methods"] for r in rows)
    assertions = sum(r["assertions"] for r in rows)
    is_cov = sum(r["input_space_covered"] for r in rows)
    is_tot = sum(r["input_space_total"] for r in rows)

    return {
        "task_id": "TOTAL/AVG",
        "method": "-",
        "difficulty": "-",
        "line_covered": line_cov,
        "line_total": line_tot,
        "line_coverage_pct": round(100.0 * line_cov / line_tot, 2) if line_tot else 0.0,
        "branch_covered": branch_cov,
        "branch_total": branch_tot,
        "branch_coverage_pct": round(100.0 * branch_cov / branch_tot, 2) if branch_tot else 0.0,
        "mutants_total": mut_tot,
        "mutants_killed": mut_kill,
        "mutants_survived": mut_surv,
        "mutants_no_coverage": mut_nocov,
        "mutation_score_pct": round(100.0 * mut_kill / mut_tot, 2) if mut_tot else 0.0,
        "sol_sloc": sol_sloc,
        "test_sloc": test_sloc,
        "test_to_sol_ratio": round(test_sloc / sol_sloc, 2) if sol_sloc else 0.0,
        "test_methods": test_methods,
        "assertions": assertions,
        "assertion_density": round(assertions / sol_sloc, 2) if sol_sloc else 0.0,
        "input_space_covered": is_cov,
        "input_space_total": is_tot,
        "input_space_pct": round(100.0 * is_cov / is_tot, 2) if is_tot else 0.0,
    }


def compute_macro_averages(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Compute unweighted (macro) averages across problems for JSON summary."""
    n = len(rows)
    if n == 0:
        return {}
    keys = [
        "line_coverage_pct",
        "branch_coverage_pct",
        "mutation_score_pct",
        "test_to_sol_ratio",
        "assertion_density",
        "input_space_pct",
    ]
    return {k: round(sum(r[k] for r in rows) / n, 2) for k in keys}


def write_summary_csv(path: Path, rows: list[dict[str, Any]], total_row: dict[str, Any]) -> None:
    """Export per-problem metrics and TOTAL/AVG row to CSV."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row[k] for k in CSV_FIELDS})
        writer.writerow({k: total_row[k] for k in CSV_FIELDS})


def write_summary_json(
    path: Path,
    rows: list[dict[str, Any]],
    total_row: dict[str, Any],
    input_space_data: dict[str, list[dict[str, Any]]],
) -> None:
    """Export structured evaluation summary (including Input-Space details) to JSON."""
    detailed_problems = []
    for row in rows:
        item = dict(row)
        item["input_space_categories"] = input_space_data.get(row["task_id"], [])
        detailed_problems.append(item)

    payload = {
        "metadata": {
            "dataset": "data/humaneval_java.jsonl",
            "problem_count": len(rows),
            "tools": {
                "test_runner": "JUnit 5 (Maven Surefire)",
                "code_coverage": "JaCoCo",
                "mutation_testing": "PIT",
                "additional_metrics": ["Static Metrics", "Input-Space Analysis"],
            },
        },
        "problems": detailed_problems,
        "summary": {
            "totals": total_row,
            "macro_averages": compute_macro_averages(rows),
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")


def generate_chart(rows: list[dict[str, Any]], output_path: Path) -> bool:
    """Optionally generate a grouped bar chart if matplotlib is installed."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print(
            "Note: matplotlib is not installed; skipping chart generation "
            "(results/metrics_comparison.png)."
        )
        return False

    labels = [f"{r['task_id']}\n({r['difficulty']})" for r in rows]
    metrics = [
        ("Line Coverage (%)", [r["line_coverage_pct"] for r in rows], "#2E86AB"),
        ("Branch Coverage (%)", [r["branch_coverage_pct"] for r in rows], "#56B4E9"),
        ("Mutation Score (%)", [r["mutation_score_pct"] for r in rows], "#E69F00"),
        ("Input-Space Coverage (%)", [r["input_space_pct"] for r in rows], "#D55E00"),
    ]

    x_positions = list(range(len(labels)))
    width = 0.18
    offsets = [-1.5 * width, -0.5 * width, 0.5 * width, 1.5 * width]

    fig, ax = plt.subplots(figsize=(9.5, 5.4))
    for (title, values, color), offset in zip(metrics, offsets):
        bar_positions = [x + offset for x in x_positions]
        bars = ax.bar(bar_positions, values, width, label=title, color=color)
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2.0,
                bar.get_height() + 1.5,
                f"{val:.1f}%",
                ha="center",
                va="bottom",
                fontsize=8,
            )

    ax.set_ylabel("Percentage (%)")
    ax.set_title("HumanEval-X Java Test Suite Quality Metrics", pad=32, fontsize=12, fontweight="bold")
    ax.set_xticks(x_positions)
    ax.set_xticklabels(labels)
    ax.set_ylim(0, 112)
    ax.set_axisbelow(True)
    ax.grid(axis="y", linestyle="--", alpha=0.4)
    ax.legend(
        loc="lower center",
        bbox_to_anchor=(0.5, 1.01),
        ncol=4,
        frameon=False,
        fontsize=8.5,
    )
    fig.tight_layout()
    fig.savefig(output_path, dpi=150)
    plt.close(fig)
    return True


def print_summary_table(rows: list[dict[str, Any]], total_row: dict[str, Any]) -> None:
    """Print an aligned ASCII summary table to stdout."""
    headers = [
        "Problem",
        "Diff",
        "Line Cov",
        "Branch Cov",
        "Mutants (K/S/NC/T)",
        "Mut Score",
        "SLOC (T/S)",
        "T/S Ratio",
        "Asserts",
        "ADens",
        "Input-Space",
    ]

    def format_row(r: dict[str, Any]) -> list[str]:
        return [
            r["task_id"],
            r["difficulty"],
            f"{r['line_coverage_pct']:.1f}% ({r['line_covered']}/{r['line_total']})",
            f"{r['branch_coverage_pct']:.1f}% ({r['branch_covered']}/{r['branch_total']})",
            f"{r['mutants_killed']}/{r['mutants_survived']}/{r['mutants_no_coverage']}/{r['mutants_total']}",
            f"{r['mutation_score_pct']:.1f}%",
            f"{r['test_sloc']}/{r['sol_sloc']}",
            f"{r['test_to_sol_ratio']:.2f}",
            str(r["assertions"]),
            f"{r['assertion_density']:.2f}",
            f"{r['input_space_pct']:.1f}% ({r['input_space_covered']}/{r['input_space_total']})",
        ]

    formatted_rows = [format_row(r) for r in rows]
    formatted_total = format_row(total_row)
    all_rows = [headers, *formatted_rows, formatted_total]
    col_widths = [max(len(row[i]) for row in all_rows) for i in range(len(headers))]

    def render_sep(char: str = "-") -> str:
        return "+" + "+".join(char * (w + 2) for w in col_widths) + "+"

    def render_line(vals: list[str]) -> str:
        cells = []
        for i, val in enumerate(vals):
            align = "<" if i < 2 else ">"
            cells.append(f" {val:{align}{col_widths[i]}} ")
        return "|" + "|".join(cells) + "|"

    print()
    print(render_sep("="))
    print(render_line(headers))
    print(render_sep("="))
    for r in formatted_rows:
        print(render_line(r))
    print(render_sep("-"))
    print(render_line(formatted_total))
    print(render_sep("="))
    print("Legend: Mutants = Killed/Survived/NoCoverage/Total | SLOC = Test/Solution | ADens = Assertions/SolSLOC")
    print()


def main() -> int:
    print("[1/6] Loading dataset and regenerating Java source/test files...")
    target_ids = {p["task_id"] for p in PROBLEMS}
    entries = load_dataset(DATASET_PATH, target_ids)
    generate_java_files(entries)

    mvn_executable = find_maven_executable()
    print("[2/6] Running `mvn clean test` (JUnit 5 + JaCoCo)...")
    run_maven_goal(mvn_executable, ["clean", "test"])

    print("[3/6] Running `mvn pitest:mutationCoverage` (PIT)...")
    run_maven_goal(mvn_executable, ["pitest:mutationCoverage"])

    print("[4/6] Parsing JaCoCo and PIT reports...")
    jacoco_metrics = parse_jacoco_csv(JACOCO_CSV_PATH)
    pit_metrics = parse_pit_csv(PIT_CSV_PATH)

    print("[5/6] Computing static metrics and loading Input-Space Analysis...")
    input_space_data = load_input_space(INPUT_SPACE_PATH)

    rows: list[dict[str, Any]] = []
    for problem in PROBLEMS:
        task_id = problem["task_id"]
        subpkg = problem["subpackage"]
        full_pkg = f"com.example.{subpkg}"

        if full_pkg not in jacoco_metrics:
            raise KeyError(f"Package '{full_pkg}' missing from JaCoCo CSV.")
        if full_pkg not in pit_metrics:
            raise KeyError(f"Package '{full_pkg}' missing from PIT mutations CSV.")
        if task_id not in input_space_data:
            raise KeyError(f"Task '{task_id}' missing from {INPUT_SPACE_PATH.name}.")

        static = compute_static_metrics(subpkg)
        categories = input_space_data[task_id]
        is_total = len(categories)
        is_covered = sum(1 for item in categories if item.get("covered") is True)
        is_pct = round(100.0 * is_covered / is_total, 2) if is_total else 0.0

        row = {
            "task_id": task_id,
            "method": problem["method"],
            "difficulty": problem["difficulty"],
            **jacoco_metrics[full_pkg],
            **pit_metrics[full_pkg],
            **static,
            "input_space_covered": is_covered,
            "input_space_total": is_total,
            "input_space_pct": is_pct,
        }
        rows.append(row)

    total_row = compute_summary_row(rows)

    print("[6/6] Exporting reports to results/...")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = RESULTS_DIR / "summary.csv"
    json_path = RESULTS_DIR / "summary.json"
    chart_path = RESULTS_DIR / "metrics_comparison.png"

    write_summary_csv(csv_path, rows, total_row)
    write_summary_json(json_path, rows, total_row, input_space_data)
    chart_created = generate_chart(rows, chart_path)

    print_summary_table(rows, total_row)
    print(f"Saved: {csv_path.relative_to(REPO_ROOT)}")
    print(f"Saved: {json_path.relative_to(REPO_ROOT)}")
    if chart_created:
        print(f"Saved: {chart_path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
