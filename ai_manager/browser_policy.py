"""Fresh browser profiles only (RULES.md rule 12).

Playwright / headless browsing that the application or a harness tool starts is only for public pages or our own apps,
always in a fresh profile: no persistent context, no user-data directory, no saved cookies, logins or storage state.
Logged-in sites, email, forms and payments go through the owner's Chrome extension instead, never through here.
The one owner-approved exception is the Browser harness (browser_driver.py): its own persistent profile, which reaches
only the sites on the owner's whitelist (also in the visible window where the owner signs in). It does not use this check
and nothing else may start a browser that way or use that profile.

`refusal()` is the one check: the manager's screenshot tool (screenshots.run_capture) calls it before launching
Chromium, and the Visual harness tool (harnesses/visual/tools/visual.py, self-contained so it carries a copy whose
behaviour tests/test_injection_safety.py keeps equal) applies the same rule to its own browser.
"""
import re

REFUSED = ("Refused: headless browsing runs only in a fresh profile (no persistent context, user-data directory, "
           "saved cookies or logins). Use the owner's Chrome extension for logged-in sites.")
# Chromium switches and Playwright options that load or keep a profile.
PROFILE_ARG = re.compile(r"^--(user-data-dir|profile-directory|load-extension|disable-extensions-except|"
                         r"remote-debugging-(port|pipe|address)|restore-last-session)\b", re.I)
PROFILE_OPTION = re.compile(r"^(user_data_dir|userDataDir|storage_state|storageState|cookies|persistent|"
                            r"launch_persistent_context|launchPersistentContext)$")


def refusal(args=(), options=None):
    """None when this launch is a fresh profile, else the plain reason it is refused.

    args: the browser command-line switches; options: launch/context keyword options (any truthy profile option)."""
    for arg in args or ():
        if PROFILE_ARG.match(str(arg)):
            return f"{REFUSED} ({str(arg).split('=', 1)[0]})"
    for key, value in (options or {}).items():
        if PROFILE_OPTION.match(str(key)) and value:
            return f"{REFUSED} ({key})"
    return None


def check(args=(), options=None):
    """Raise PermissionError with the plain reason when the launch would use a persistent or saved profile."""
    if reason := refusal(args, options):
        raise PermissionError(reason)
    return list(args or ())
