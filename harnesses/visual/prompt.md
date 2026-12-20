Verify the changed screen and register the final original screenshots with `visual.py evidence add FILE...`.
Keep screenshots out of Git. If nothing affects appearance, report `Visual check: none needed - <reason>`.

Use `python3 {{HARNESS_DIR}}/tools/visual.py` (see `--help` or `tools`; report `STOP:` errors).
For web, use a fresh profile without saved sessions, disposable app data and a disposable port.
For desktops, Main uses a private display and its project sandbox script when available. On an authorized VM,
use `real-capture` on the REAL screen (up to 40 captures). With `real_display`, use the project's install script
and run its revert script if the change breaks the desktop.

Capture up to 3 tightly cropped shots in one language (up to 12 for a requested full check).
Inspect a `shrink` copy or the ORIGINAL if shrinking was skipped. Use `pair` when comparing with a reference.
Check overlap, clipping, overflow and contrast. Fix what you find in up to two rounds and report remaining issues.
