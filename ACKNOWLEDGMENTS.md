# Acknowledgments

Thank you to [elviscjn-cjn](https://github.com/elviscjn-cjn) and the
[Antigravity Context Viewer contributors](https://github.com/elviscjn-cjn/antigravity-context-viewer/tree/fd993e7869225f2354f542f06bac1cf58b568f5c)
for the account overview, quota display and visibility-aware refresh ideas
that inspired Orbit. We read their [MIT-licensed project](https://github.com/elviscjn-cjn/antigravity-context-viewer/blob/fd993e7869225f2354f542f06bac1cf58b568f5c/LICENSE)
and implemented Orbit independently in Python and shell. Orbit includes
no upstream application files, translations or artwork.

Orbit uses Google's documented CLI and status line interfaces. Users install
the official client separately. Orbit is independent of Google and the
Antigravity Context Viewer maintainers. Their names identify their work and
do not imply endorsement.

The [CodexBar usage test examples](https://github.com/steipete/CodexBar/blob/1a9a8cba8b445d351b10a263bbe7317e8b0cd486/Tests/CodexBarTests/AntigravityCLIUsageReportTests.swift)
helped confirm the structure of the CLI's usage JSON. Orbit implements its
own parser and uses independently constructed fictional test reports.

## Optional Web UI terminal bundles

Orbit Workspace (`web/`) optionally loads local static builds of
[xterm.js](https://xtermjs.org/) (`xterm.js`, `xterm.css`) and `@xterm/addon-fit`
(`addon-fit.js`) from `web/vendor/` when supplied by the user or packager. Both
packages are distributed under the
[MIT License](https://github.com/xtermjs/xterm.js/blob/master/LICENSE). Orbit
never loads these assets from external CDNs and falls back to its built-in
plain-text terminal when they are absent.
