# Contributing

Keep integrations on documented Google interfaces. Use fictional data in
tests and screenshots. Document new stored fields, network behavior and
user-visible effects. Include license notices for any third-party material.
Contributions are distributed under the project's MIT license.

## Tests

From the repository root run the standard library suite.

```sh
python3 -B -m unittest discover -s tests -v
```

For a complete Linux run, install python3-tk, xvfb and xauth and run

```sh
xvfb-run -a python3 -B -m unittest discover -s tests -v
```

Without DISPLAY the GUI tests skip. The suite uses simulated clients and
temporary directories. No Google account or installed agy is needed.
Include the test result and any skips when proposing changes.

## Before release

Check the license and acknowledgments, review the terms note and verify
the staged files contain only project material. Run the full suite from
a clean checkout. Verify the README image and setup examples. Use
`git archive` to package tracked files and generate a SHA-256 checksum.
Never package a working home directory or live account data.
