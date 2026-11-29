# Extraction benchmarks

This repository includes benchmark tools and the annotated expected-offer list.
Captured provider HTML/PDFs, saved runs and generated reports remain local and are
excluded from Git. If present, keep these captures when cleaning a working project.

With local captures in `after/`, run snapshot replay from the project root:

```powershell
.\.venv\Scripts\python.exe -m benchmarks.replay
.\.venv\Scripts\python.exe -m benchmarks.score_pilot
```

`run_pilot` fetches public provider pages; `validate_live_batch` reads a saved scan.
These are manual tools, separate from the fixture-based automated tests. Use a new
capture folder rather than overwriting earlier evidence. A pilot report describes
only its sampled sources, not directory-wide accuracy or a current final-bill guarantee.
