"""What Zoom's microphone and camera buttons say, and the one dialog Smitline answers: the host asking
it to unmute (never the toolbar or chat)."""
import re

# Zoom says what is on or off in the label of the button that changes it.
MICROPHONE = ((True, r'^unmute(?: my microphone)?(?:\s*\([^)]*\))?$'),     # muted
              (False, r'^mute(?: my microphone)?(?:\s*\([^)]*\))?$'))
CAMERA = (('off', r'^(?:start video|start my video)(?:\s*\([^)]*\))?$'),
          ('on', r'^(?:stop video|stop my video)(?:\s*\([^)]*\))?$'))

# The buttons with one of these labels: [which label, visible, enabled]. Read in one go, because the
# label changes as the button is pressed: asking for a button, and then for its label, waited 30
# seconds whenever it changed in between (2026-12-19).
READ_CONTROL = r'''(labels) => {
  const patterns = labels.map(label => new RegExp(label, 'i')), found = [];
  for (const button of document.querySelectorAll('button, [role=button]')) {
    const label = (button.getAttribute('aria-label') || button.innerText || '').replace(/\s+/g, ' ').trim();
    const which = patterns.findIndex(pattern => pattern.test(label));
    if (which < 0) continue;
    const box = button.getBoundingClientRect(), style = getComputedStyle(button);
    found.push([which, box.width > 0 && box.height > 0 && style.visibility !== 'hidden',
                !button.disabled && button.getAttribute('aria-disabled') !== 'true']);
  }
  return found;
}'''

HOST_REQUEST = re.compile(r'(?:the\s+)?host\s+(?:would like you to|asks? you to|is asking you to|has asked you to)\s+unmute', re.I)


async def accept_host_unmute(page):
    dialogs = page.locator('[role="dialog"], [role="alertdialog"]')
    for dialog in await dialogs.all():
        if not await dialog.is_visible():
            continue
        if not HOST_REQUEST.search(await dialog.inner_text()):
            continue
        button = dialog.get_by_role('button', name=re.compile(r'^unmute$', re.I))
        if await button.count() == 1 and await button.is_visible() and await button.is_enabled():
            await button.click(timeout=1000)
            return True
    return False


async def control_state(page, control):
    """Which of a control's states the page shows, and whether its button can be pressed; (None, False)
    without the control. Zoom hides its toolbar while nothing moves, and the labels stay right;
    a visible button counts before a hidden one, because Zoom can leave stale hidden copies of its
    toolbar in the page when its layout changes."""
    try:
        found = await page.evaluate(READ_CONTROL, [label for _state, label in control])
    except Exception as error:
        if 'context was destroyed' in str(error) or 'navigat' in str(error).lower():
            return None, False   # Zoom is moving to another page
        raise
    if not found:
        return None, False
    which, _visible, enabled = min(found, key=lambda button: (not button[1], button[0]))
    return control[which][0], enabled


async def microphone_is_muted(page):
    """True or False; None when the page shows no microphone control."""
    return (await control_state(page, MICROPHONE))[0]
