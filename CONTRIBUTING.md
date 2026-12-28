# Contributing

Keep integrations on documented CLI interfaces. Use fictional data in
tests and screenshots. Document new stored fields, network behavior and
user-visible effects. Include license notices for any third-party material.
Contributions are distributed under the project's MIT license.

See the [v1 roadmap](docs/roadmap.md) for proposed Git and file features.
For examples involving repositories, use a disposable checkout and a
fictional identity. Keep server addresses, access tokens and personal
paths out of the repository.

## Tests

From the repository root run the standard library suite.

```sh
python3 -B -m unittest discover -s tests -v
```

For a complete Linux run, install python3-tk, xvfb, xauth, Git and Node.js.
Node runs the browser module tests directly. No npm install is needed.

```sh
xvfb-run -a python3 -B -m unittest discover -s tests -v
```

Without DISPLAY the GUI tests skip. The suite uses simulated clients,
temporary directories, PTYs and disposable loopback servers. No live
accounts, installed agent CLIs or running Orbit daemon are needed.
Include the test result and any skips when proposing changes.

## Before release

Check the license and acknowledgments, review the terms note and verify
the staged files contain only project material. Run the full suite from
a clean checkout. Check the links, screenshots and setup examples in
the README and guide. Capture Workspace with a temporary home, database,
browser profile and project. Inspect each terminal prompt for hostnames
and paths. Use a simulated login for desktop screenshots. Use
`git archive` to package tracked files and generate a SHA-256 checksum.
Never package a working home directory or live account data.
