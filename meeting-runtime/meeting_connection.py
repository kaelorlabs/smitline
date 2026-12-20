"""Guest-first browser ownership with a single, explicit account retry."""
import asyncio
import contextlib
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from adapters import create_adapter
from adapters_base import AuthenticationRequired, leave_meeting
from join_diagnostics import describe_page, page_says, watch_join
from joinly.providers.browser.browser_session import BrowserSession


async def join_noting(adapter, page, url, name, passcode, state, note=None):
    """adapter.join, noting what the page shows while it waits (join_diagnostics.watch_join) and
    once more when it fails (state['joinPage'], kept for the stage event that follows)."""
    watcher = asyncio.create_task(watch_join(page, state, note), name='join_watch')
    try:
        await adapter.join(url, name, passcode)
    except Exception:
        state['joinPage'] = await describe_page(page)
        if note is not None:
            with contextlib.suppress(Exception):
                note('join_failed', stage=state.get('stage'), says=await page_says(page))
        raise
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    state.pop('joinPage', None)

@asynccontextmanager
async def joined_meeting(url, name, passcode, env, stop, stage, state,
                         profile_root=Path('/meeting-runtime/profiles'),
                         browser_factory=BrowserSession, adapter_factory=create_adapter,
                         camera_feed=None, note=None):
    async with AsyncExitStack() as stack:
        guest_env = {k: v for k, v in env.items() if k != 'JOINLY_BROWSER_PROFILE_DIR'}
        browser = await stack.enter_async_context(browser_factory(env=guest_env))
        page = await browser.get_page()
        if camera_feed is not None:
            try:
                await camera_feed.install(page)
            except Exception:
                state['cameraState'] = 'degraded'
                state['degradedReason'] = 'unconfirmed'
        adapter = adapter_factory(url, page, stop, stage)
        state['capabilities'] = adapter.capabilities.public()
        state['authenticationState'] = 'guest'
        try:
            await join_noting(adapter, page, url, name, passcode, state, note)
        except AuthenticationRequired:
            profile = adapter.signed_in_profile
            marker, directory = profile if profile else (None, None)
            if not marker or not (profile_root / marker).is_file():
                state['authenticationState'] = 'required'
                raise
            # Close the guest completely before using the account profile.
            await stack.aclose()
            browser = await stack.enter_async_context(browser_factory(env={**guest_env, 'JOINLY_BROWSER_PROFILE_DIR': str(profile_root / directory)}))
            page = await browser.get_page()
            if camera_feed is not None:
                try:
                    await camera_feed.install(page)
                except Exception:
                    state['cameraState'] = 'degraded'
                    state['degradedReason'] = 'unconfirmed'
            adapter = adapter_factory(url, page, stop, stage)
            state['authenticationState'] = 'signed_in'
            try:
                await join_noting(adapter, page, url, name, passcode, state, note)
            except AuthenticationRequired:
                state['authenticationState'] = 'required'
                raise
        try:
            yield page, adapter
        finally:
            # bridge.run_voice has left the meeting by now; this covers a way out before the voice
            # started. Killing the browser is no way to leave: Zoom kept a frozen tile for minutes.
            # A leave that failed unloads the page (about:blank) before the browser closes.
            await leave_meeting(adapter, state, page=page)
