"""Production daemon entrypoint: loopback by default, server mode on request."""
import old_names
old_names.adopt_old_settings()

from pathlib import Path
import argparse
import asyncio
import os
import secrets
import sys

from api_tokens import ApiTokenStore
from meeting_supervisor import ProductionMeetingSupervisor
from runtime_daemon import create_app, require_loopback_bind, require_server_bind
from runtime_state import control_root, daemon_data_path, daemon_token_path, write_private_file


def write_auth_token(root, token=None, path=None):
    token = secrets.token_urlsafe(32) if token is None else token
    if not isinstance(token, str) or not token:
        raise ValueError('auth token must be a non-empty string')
    path = path or daemon_token_path(root)
    write_private_file(path, token + '\n')
    return token, path


def build_parser():
    parser = argparse.ArgumentParser(description='Smitline runtime daemon')
    # --root holds .env and .smitline/; --runtime-root holds meeting run/, recordings/, and
    # profiles/. From a checkout both default to the checkout; the image sets SMITLINE_ROOT and
    # SMITLINE_MEETING_DATA to its data volume.
    parser.add_argument('--root', default=os.environ.get('SMITLINE_ROOT')
                        or str(Path(__file__).resolve().parent.parent))
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--runtime-root', default=os.environ.get('SMITLINE_MEETING_DATA') or None)
    parser.add_argument('--server', action='store_true',
                        help='allow a non-loopback bind; requires an API token')
    return parser


def shutdown_grace(env):
    """SMITLINE_SHUTDOWN_GRACE: seconds a stop gives calls in progress to end and report what
    they used (default 5; 0 cuts them off at once)."""
    import math
    from call_service import SHUTDOWN_GRACE
    try:
        seconds = float(str(env.get('SMITLINE_SHUTDOWN_GRACE') or SHUTDOWN_GRACE).strip())
    except ValueError:
        return SHUTDOWN_GRACE
    return seconds if math.isfinite(seconds) and seconds >= 0 else SHUTDOWN_GRACE


def build_call_service(project_root, data_root, daemon, lines=None, gateway_port=None,
                       runtime_root=None, servers=None):
    from call_guard import PurposeJudge
    from call_hooks import load_hooks, read_env_file
    from call_notify import WebhookNotifier, load_or_create_secret
    from call_service import CallService
    from call_store import CallStore
    from meeting_line import MeetingLine
    from phone_gateway import GATEWAY_PORT
    from phone_line import PhoneLine
    from tunnel import PublicUrl

    # Startup settings honor .env like everything else; the environment wins.
    startup_env = {**read_env_file(project_root / '.env'), **os.environ}
    store = CallStore(data_root / 'calls')
    # Receivers on the local network (https://nas.lan) need SMITLINE_WEBHOOK_ALLOW_PRIVATE=1.
    notifier = WebhookNotifier(load_or_create_secret(data_root / 'webhook.secret'),
                               allow_private=startup_env.get('SMITLINE_WEBHOOK_ALLOW_PRIVATE') == '1')
    hooks = load_hooks(startup_env.get('SMITLINE_CALL_HOOKS'), env_file=project_root / '.env',
                       store=store, notifier=notifier)
    environ = lambda: getattr(hooks, 'environ', os.environ)
    port = gateway_port or int(startup_env.get('SMITLINE_GATEWAY_PORT') or GATEWAY_PORT)
    public = PublicUrl(environ, port)
    phone = PhoneLine(public_url=public.get, public_available=public.available, environ=environ)
    from meeting_finalizer import meeting_backend_steps, meeting_transcript, meeting_transcript_pieces
    recordings = Path(runtime_root or (Path(project_root) / 'meeting-runtime'))
    meeting = MeetingLine(daemon, transcript=lambda meeting_id: meeting_transcript(recordings, meeting_id),
                          pieces=lambda meeting_id: meeting_transcript_pieces(recordings, meeting_id),
                          steps=lambda meeting_id: meeting_backend_steps(recordings, meeting_id),
                          phone=phone)
    available = {'meeting': meeting, 'phone': phone}
    available.update(lines or {})
    service = CallService(store, hooks=hooks, lines=available, shutdown_grace=shutdown_grace(startup_env),
                          servers=servers, purpose_judge_factory=PurposeJudge)
    service.phone_line = phone
    service.public_url = public
    service.gateway_port = port
    return service


# Between looks for a quick tunnel address that Cloudflare has not published yet. Each look waits too.
INBOUND_RETRY_SECONDS = 30.0


async def configure_inbound(service, *, twilio_factory=None, log=print):
    """With inbound calls on, point the Twilio number at this gateway's current address.

    A laptop's quick-tunnel address changes on every start, so this runs at startup. An address
    Cloudflare has not published yet is waited for: nothing would set the number later.
    """
    from call_hooks import MissingCredentials
    from twilio_client import TwilioError, client_for
    from tunnel import TunnelError, TunnelPending
    try:
        creds = service.hooks.credentials('local', 'twilio')
        number = creds.get('twilioNumber') or ''
        if not number:
            log('incoming calls need TWILIO_FROM_NUMBER, a number you bought in Twilio; '
                'a verified caller ID cannot receive calls', flush=True)
            return False
        waiting = False
        while True:
            try:
                base = (await service.public_url.get()).rstrip('/')
                break
            except TunnelPending as error:
                if not waiting:
                    log(f'incoming calls are waiting for the phone tunnel: {error}', flush=True)
                waiting = True
                await asyncio.sleep(INBOUND_RETRY_SECONDS)
        client = (twilio_factory or client_for)(creds)
        await client.set_incoming_voice_url(number, f'{base}/twilio/inbound')
    except (MissingCredentials, TunnelError, TwilioError, OSError) as error:
        log(f'incoming calls are not configured: {error}', flush=True)
        return False
    log(f'incoming calls to {number} reach this computer', flush=True)
    return True


def attach_phone_gateway(app, service):
    """Serve the Twilio-facing gateway on its own loopback port alongside the daemon."""
    from aiohttp import web
    from phone_gateway import create_gateway_app

    gateway = create_gateway_app(service.phone_line, service,
                                 current_url=service.public_url.current)
    runner = web.AppRunner(gateway)

    async def start_gateway(_app):
        service.reconcile()
        await runner.setup()
        try:
            await web.TCPSite(runner, '127.0.0.1', service.gateway_port).start()
        except OSError as error:
            # Meetings must keep working even if the phone gateway's port is taken.
            service.phone_line.gateway_ready = False
            print(f'phone gateway could not listen on 127.0.0.1:{service.gateway_port} '
                  f'({error.strerror}); phone calls are disabled', flush=True)
            return
        if service.phone_line.environ().get('SMITLINE_ACCEPT_INBOUND') == '1':
            service.inbound_task = asyncio.create_task(configure_inbound(service))

    async def stop_gateway(_app):
        task = getattr(service, 'inbound_task', None)
        if task is not None:
            task.cancel()
        await service.public_url.close()
        await runner.cleanup()

    app.on_startup.append(start_gateway)
    app.on_cleanup.append(stop_gateway)


def build_supervisor(project_root, runtime_root, environ=None):
    """One meeting container at the fixed ports (SMITLINE_MAX_MEETINGS=1, the default), or a
    pool of them. A deployment that serves accounts (SMITLINE_REQUIRE_OWNER=1) always uses the
    pool, which keeps each meeting's folders and browser profiles apart. With a launcher plugin
    (SMITLINE_MEETING_LAUNCHER=module:create) each meeting runs on a machine of its own, or only
    the meetings on the platforms in SMITLINE_MEETING_LAUNCHER_PLATFORMS, the others here."""
    from call_hooks import owner_required, read_env_file
    from meeting_supervisor import (
        MeetingPool, MeetingRouter, RemoteMeetingPool, launcher_platforms, load_launcher,
        pool_settings,
    )
    env = environ if environ is not None else {**read_env_file(project_root / '.env'), **os.environ}
    settings = pool_settings(env)
    spec = str(env.get('SMITLINE_MEETING_LAUNCHER') or '').strip()
    if spec:
        platforms = launcher_platforms(env)
        provider = load_launcher(spec, environ=env, project_root=project_root,
                                 runtime_root=runtime_root)
        remote = RemoteMeetingPool(project_root, runtime_root=runtime_root, launcher=provider,
                                   max_meetings=settings['max_meetings'],
                                   per_owner=settings['per_owner'])
        if platforms is None:
            return remote
        # The other platforms' meetings (Smitline rooms, say) run here; the limits count both.
        return MeetingRouter(MeetingPool(project_root, runtime_root=runtime_root, **settings), remote,
                             remote_platforms=platforms, max_meetings=settings['max_meetings'],
                             per_owner=settings['per_owner'])
    if settings['max_meetings'] == 1 and not owner_required(env):
        return ProductionMeetingSupervisor(project_root, runtime_root=runtime_root)
    return MeetingPool(project_root, runtime_root=runtime_root, **settings)


def build_app(args):
    project_root = Path(args.root).resolve()
    old_names.migrate_data(project_root)
    data_root = daemon_data_path(project_root)
    api_tokens = ApiTokenStore(data_root / 'api-tokens.json')
    if args.server:
        host = require_server_bind(args.host, api_tokens)
    else:
        host = require_loopback_bind(args.host)
    runtime_root = Path(args.runtime_root or (project_root / 'meeting-runtime')).resolve()
    # Its name first: a second daemon under it stops here, before it changed anything.
    from call_hooks import owner_settings, read_env_file
    from servers import Servers, server_name
    servers = Servers(control_root(project_root) / 'servers',
                      server_name({**read_env_file(project_root / '.env'), **os.environ}))
    servers.announce(host, args.port)
    # A named server keeps its token apart: the other one's is still in use.
    token, token_path = write_auth_token(project_root, path=servers.token_path if servers.name else None)
    def publish_auth_token(current_token):
        write_private_file(token_path, current_token + '\n')

    supervisor = build_supervisor(project_root, runtime_root)
    app = create_app(
        root=data_root,
        bind_host=host,
        auth_token=token,
        on_auth_token=publish_auth_token,
        supervisor=supervisor,
        call_service_factory=lambda daemon: build_call_service(project_root, data_root, daemon,
                                                               runtime_root=runtime_root,
                                                               servers=servers),
        servers=servers,
        api_tokens=api_tokens,
        server_mode=args.server,
    )
    supervisor.servers = servers
    supervisor.bind_daemon(app.runtime_daemon)
    # A meeting container gets only what the meeting reads, never .env or .env.meeting: a pool
    # meeting its owner's OpenAI key and meeting settings, one container at a time also the
    # passcode the console's meeting page saves.
    from meeting_line import pool_meeting_environment, single_meeting_environment
    environment = single_meeting_environment if supervisor.local_only else pool_meeting_environment
    supervisor.owner_environment = lambda owner: environment(
        app.call_service.hooks, owner, project_root / '.env.meeting')
    supervisor.owner_cap = lambda owner: owner_settings(app.call_service.hooks, owner).get(
        'SMITLINE_MAX_MEETINGS_PER_OWNER')
    attach_phone_gateway(app, app.call_service)
    app.meeting_supervisor = supervisor
    app.auth_token_path = token_path

    async def on_startup(_app):
        # The phone gateway's startup closed the calls the last daemon left open, except
        # meetings (call_service.reconcile). The supervisor adopts the meeting containers still
        # running; their calls are then followed again, billed and timed as before the restart.
        await supervisor.reconcile(app.runtime_daemon)
        await app.call_service.resume_meetings()

    async def on_cleanup(_app):
        await supervisor.shutdown()
        servers.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app, host, args.port, token_path


def main(argv=None):
    args = build_parser().parse_args(argv)
    # Log lines (ops_log.py) in the format and at the level .env or the environment asks for,
    # set up before anything else so the hooks' and the meetings' lines come out the same way.
    import ops_log
    from call_hooks import read_env_file
    ops_log.configure({**read_env_file(Path(args.root).resolve() / '.env'), **os.environ})
    app, host, port, token_path = build_app(args)
    print(f'daemon listening on {host}:{port}', flush=True)
    print(f'auth token file: {token_path}', flush=True)
    from aiohttp import web
    web.run_app(app, host=host, port=port, print=None)
    return 0


if __name__ == '__main__':
    sys.exit(main())
