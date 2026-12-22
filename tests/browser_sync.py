"""Synchronisation helpers for the real-browser tests (not a test module)."""


def refreshed(page, call='refresh()'):
    """Refresh until one call renders: the app's own poll can supersede a refresh, which then returns false unrendered."""
    for _ in range(20):
        if page.evaluate(f'()=>{call}'):
            return
    raise AssertionError(f'every {call} was superseded')


def resized(page, width, height):
    """Resize and wait until the app has laid out for it: `--app-height` follows in a later resize event."""
    page.set_viewport_size({'width': width, 'height': height})
    page.wait_for_function("h=>document.documentElement.style.getPropertyValue('--app-height')===h+'px'", arg=height)
