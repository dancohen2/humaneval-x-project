# HumanEval-X Java Test Suite Evaluator

## Overview

This repository contains an automated evaluation tool that quantitatively measures the quality of the Java test suites in the **HumanEval-X** benchmark (`THUDM/humaneval-x`).

The tool evaluates three problems spanning different difficulty levels:

| Task ID | Method | Difficulty |
| :--- | :--- | :---: |
| `Java/122` | `addElements` | Easy |
| `Java/124` | `validDate` | Medium |
| `Java/160` | `doAlgebra` | Hard |

Each problem's canonical solution and hidden test suite are extracted directly from `data/humaneval_java.jsonl` into isolated Java subpackages (`com.example.java122`, `com.example.java124`, `com.example.java160`). The original HumanEval-X test logic and assertions are preserved unchanged and wrapped in JUnit 5 `@Test` methods so they can be executed by Maven, JaCoCo, and PIT.

## Prerequisites

- **Java:** JDK 17 or newer (tested on JDK 25)
- **Maven:** Apache Maven 3.9+ (tested on Maven 3.9.9)
- **Python:** Python 3.10+ (uses Python's standard library only)
- **Optional (for charts):** `matplotlib` (`pip install matplotlib`) — if not installed, `run.py` skips chart generation cleanly without failing.

> **Important Windows Note:** Place this repository in an **English-only path** (ASCII characters only — no Hebrew or other non-ASCII characters in any parent folder name). Otherwise, the JaCoCo agent may fail to run on Windows.

## How to Run

From the repository root, run the entire evaluation pipeline with a single command:

```bash
python run.py
```

To also generate the comparison bar chart (`results/metrics_comparison.png`), install `matplotlib` first:

```bash
pip install matplotlib
python run.py
```

Running `python run.py` automatically:
1. Clears previously generated `com/example/java*` source/test directories and regenerates `Solution.java` and `SolutionTest.java` from `data/humaneval_java.jsonl`.
2. Runs `mvn clean test` inside `evaluator/` (JUnit 5 + JaCoCo).
3. Runs `mvn pitest:mutationCoverage` inside `evaluator/` (PIT mutation testing).
4. Parses JaCoCo and PIT CSV reports, computes static metrics from the generated Java files, and loads the Input-Space Analysis from `input_space.json`.
5. Exports summary reports to `results/` and prints an aligned summary table to the terminal.

## Evaluation Metrics

The tool combines four complementary test-quality dimensions:

1. **Code Coverage (JaCoCo):** Statement/Line Coverage and Branch Coverage against each canonical solution.
2. **Mutation Testing (PIT):** Mutation Score (`killed / total`), along with counts of killed, survived, and uncovered (`NO_COVERAGE`) mutants.
3. **Static Metrics:** Solution SLOC, Test SLOC, Test-to-Solution SLOC ratio, number of `@Test` methods, number of individual test assertions, and assertion density (`assertions / solution SLOC`).
4. **Input-Space Analysis:** Category-level coverage of specification-implied input partitions (normal, boundary, empty/minimal, zero/negative, invalid formats, large inputs, etc.), transparently documented per problem in `input_space.json`.

## Outputs

After running `python run.py`, outputs are written to:

- `results/summary.csv` — Tabular per-problem metrics plus an aggregate `TOTAL/AVG` row.
- `results/summary.json` — Structured JSON containing per-problem metrics, Input-Space category details, aggregate totals, and macro averages.
- `results/metrics_comparison.png` — Grouped bar chart comparing Line Coverage, Branch Coverage, Mutation Score, and Input-Space Coverage across the three problems (generated when `matplotlib` is installed).
- `evaluator/target/site/jacoco/index.html` — Detailed JaCoCo HTML coverage report.
- `evaluator/target/pit-reports/index.html` — Detailed PIT HTML mutation report (including exact surviving mutants per line).

## Repository Structure

```text
humaneval-x-project/
├── data/
│   └── humaneval_java.jsonl      # HumanEval-X Java dataset
├── evaluator/
│   ├── pom.xml                   # Maven config (JUnit 5, JaCoCo, PIT)
│   └── src/
│       ├── main/java/com/example/
│       └── test/java/com/example/
├── results/
│   ├── summary.csv               # Aggregated metrics table (CSV)
│   ├── summary.json              # Detailed structured metrics (JSON)
│   └── metrics_comparison.png    # Comparison bar chart (when matplotlib is installed)
├── input_space.json              # Input-Space Analysis categories and notes
├── run.py                        # Single-command end-to-end automation script
├── .gitignore
└── README.md
```
