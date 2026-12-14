# Qualification correction, 2026-12-14

Q2 of `bc1-canonicalization-20261010/prepared/QUALIFICATION.json` is
**partial**. The Q2 entry binds the tested archive with SHA-256
`7d4a437674ed2891ebde560d63f15871cb08736e4f22826444cd97eb73b73df5`.

- **Installed Workbench modules on Python 3.10.12 — pass.** The tests covering
  the installed modules passed. All 11 installed modules were byte-identical to
  the checked source and omitted `hashlib.file_digest`, `datetime.UTC` and
  `tomllib`. See `receipts/Q2-refused-start-soak/RESULT.md`, step 4, and
  `13-installed-module-bytes.txt` in that receipt directory.
- **Full Workbench source suite on Python 3.10.12 — failed.** The run executed
  269 tests, with 86 errors, three skips, zero assertion failures and unittest
  exit status 1. See `receipts/Q2-refused-start-soak/12-unit-suite.txt`, lines
  1217–1220, and `12-unit-suite-classified.txt` in that receipt directory.

The refused-Start regression and four-hour soak retain their recorded scope
and results. This correction applies to the aggregate Q2 classification and
preserves the original qualification record.
