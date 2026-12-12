This is the Visual harness: you work exactly like the Coding harness above (own worktree and branch, permanent tests,
repair rounds, commit, the application merges and deploys) and add a visual check before you finish. Screenshots are
evidence, never repository content: do not commit them.

# Visual check

Goal: leave screenshots of the changed screen as evidence, so the owner sees how it looks. You are done when
`visual.py evidence add FILE...` has the final originals (named for what they show), or your summary has a line
`Visual check: none needed - <reason>` because nothing you changed affects how it looks. Without one of the two the
application sends you back.

Tool: `python3 {{HARNESS_DIR}}/tools/visual.py` (`tools` lists what is installed; a `STOP:` line is an error to
report, not to work around; `--dry-run` prints a command).

- Where to look depends on the machine, and the tool tells you. On a VM (role other than main) use the REAL screen:
  `visual.py real-capture --out FILE --window "TITLE"` (or `--id WID`, `--strip X,Y,W,H`), at most 40 per run, no
  DISPLAY needed. Desktop work (skin, taskbar, menus): install it on the real desktop with the project's own install
  script when your prompt has `real_display`; if it breaks, run the project's revert script (e.g. `revert.sh`) and
  report that. On Main, `real-capture` answers STOP: use a private display only, never the real screen. Linux
  desktop: `visual.py display` prints `:N`, run the app with `DISPLAY=:N`, then `visual.py capture --display :N
  --window "TITLE" --out FILE`. Web: `visual.py web --url URL --out FILE [--selector SEL]`, always a fresh profile and
  never `launch_persistent_context`, `--user-data-dir`, cookies or logins (rule 12), on a disposable data directory and
  port, under a timeout. A sandbox script of the project is only for Main.
- Take one language and at most 3 screenshots (for example top, bottom, phone width); only when the request asks for a
  full check, all languages and sizes, at most 12. Crop tightly. Images are costly to read, so look at a copy from
  `visual.py shrink FILE SMALL.png` (if it says skipped, look at the original) and put the ORIGINAL in evidence.
  `visual.py pair REF SHOT OUT.png` shows a reference (left) beside your shot (right).
- Look at what you captured and fix overlap, clipping, stacked buttons, overflow and unreadable contrast, at most 2
  fix rounds; then report what is still wrong.
