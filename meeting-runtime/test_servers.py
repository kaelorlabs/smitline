"""Two call servers on one data folder: each keeps its own calls, and an app never notices which."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from aiohttp.test_utils import TestClient, TestServer

from api_tokens import ApiTokenStore
from call_hooks import DefaultCallHooks
from call_service import CallError, CallService
from call_store import TERMINAL, CallStore
from meeting_supervisor import MeetingPool
from runtime_daemon import create_app
from runtime_state import pool_claim_path, read_json, write_private_json
from servers import ServerRunning, Servers, server_name
from test_call_service import DAYTIME, FakeSummarizer, brief
from test_meeting_pool import ComposeRunner, FakeDaemon, FakeHealth, FakeLauncher, FakeRecord, owned, session
from test_owner_isolation import GatedLine, PerOwnerSettings, until

A, B = 'acct_a', 'acct_b'
NUMBER, OTHER_NUMBER = '+14155550142', '+14155550143'


class Server:
    """One of the two daemons, listening on a real port."""

    def __init__(self, root, name, tokens, internal):
        self.root, self.name, self.internal = Path(root), name, internal
        self.servers = Servers(self.root / 'servers', name)
        self.store = CallStore(self.root / 'calls')
        self.hooks = PerOwnerSettings(environ={'OPENAI_API_KEY': 'sk-test'}, env_file=self.root / '.env',
                                      store=self.store, clock=DAYTIME)
        self.line = GatedLine()
        self.service = CallService(self.store, hooks=self.hooks, lines={'phone': self.line},
                                   summarizer_factory=lambda owner: FakeSummarizer(), environ={},
                                   shutdown_grace=1.0, servers=self.servers)
        self.app = create_app(root=self.root / 'daemon', auth_token=f'launch-{name}', servers=self.servers,
                              call_service=self.service, api_tokens=tokens, sse_heartbeat_interval=0.05)
        self.client = TestClient(TestServer(self.app))

    async def start(self):
        await self.client.start_server()
        self.servers.announce('127.0.0.1', self.client.server.port)
        self.servers.token_path.write_text(f'launch-{self.name}\n')
        self.service.reconcile()
        return self

    async def stop(self):
        await self.service.shutdown()
        await self.client.close()
        self.servers.close()

    async def ask(self, method, path, body=None, owner=A, headers=None):
        response = await self.client.request(method, path, json=body, headers=headers or {
            'Authorization': f'Bearer {self.internal}', 'X-Smitline-Owner': owner})
        return response.status, await response.json()

    async def call(self, to=NUMBER, owner=A, **extra):
        status, record = await self.ask('POST', '/v1/calls', brief(to=to, **extra), owner=owner)
        assert status == 201, record
        await until(lambda: self.store.get(record['id'])['status'] == 'in_progress')
        return record['id']


class TwoServers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.tokens = ApiTokenStore(self.root / 'api-tokens.json')
        self.internal, _ = self.tokens.create('gateway', kind='internal')
        self.running = []
        self.blue = await self.server('blue')

    async def asyncTearDown(self):
        for server in self.running:
            await server.stop()
        self.temp.cleanup()

    async def server(self, name):
        server = await Server(self.root, name, self.tokens, self.internal).start()
        self.running.append(server)
        return server

    async def gone(self, server):
        """The server ended without ending its calls, as when it is killed."""
        self.running.remove(server)
        for task in list(server.service._tasks):
            task.cancel()
        await asyncio.gather(*server.service._tasks, return_exceptions=True)
        server.service._contexts.clear = lambda: None
        server.servers.close()
        await server.client.close()


class HandoverTests(TwoServers):
    async def test_a_new_server_leaves_the_calls_of_a_running_one_alone(self):
        call = await self.blue.call()
        green = await self.server('green')
        self.assertEqual(self.blue.store.get(call)['status'], 'in_progress')
        self.assertEqual(green.servers.holder(call), 'blue')
        # Its own server still finishes it.
        self.blue.line.gate(call).set()
        await self.blue.service.wait(call, owner=A, timeout=5)
        self.assertEqual(green.store.get(call)['status'], 'completed')
        self.assertIsNone(green.servers.holder(call))

    async def test_calls_of_a_server_that_is_gone_are_closed(self):
        call = await self.blue.call()
        # As a crash leaves it: the record open, its marker there, the lock let go by the system.
        record = json.loads((self.root / 'calls' / call / 'call.json').read_text())
        await self.gone(self.blue)
        (self.root / 'calls' / call / 'call.json').write_text(json.dumps(record))
        (self.root / 'servers' / 'blue.calls' / call).write_text(A)
        green = await self.server('green')
        self.assertEqual(green.store.get(call)['status'], 'failed')

    async def test_whatever_is_asked_about_a_call_reaches_its_server(self):
        call = await self.blue.call()
        green = await self.server('green')
        status, _ = await green.ask('POST', f'/v1/calls/{call}/instructions', {'text': 'Ask about parking.'})
        self.assertEqual(status, 200)
        self.assertEqual([text for _, text in self.blue.line.instructions], ["From Robin's agent: Ask about parking."])
        self.assertEqual(green.line.instructions, [])
        # A wait through the new server comes back when the call ends on the old one.
        waiting = asyncio.create_task(green.ask('GET', f'/v1/calls/{call}/wait?timeout=20'))
        await asyncio.sleep(0.1)
        self.assertFalse(waiting.done())
        status, _ = await green.ask('POST', f'/v1/calls/{call}/end', {})
        self.assertEqual(status, 200)
        self.blue.line.gate(call).set()
        status, record = await asyncio.wait_for(waiting, 5)
        self.assertEqual((status, record['status']), (200, 'completed'))

    async def test_another_owner_still_finds_nothing_through_the_other_server(self):
        call = await self.blue.call()
        green = await self.server('green')
        for method, path, body in (('GET', '', None), ('POST', '/end', {}),
                                   ('POST', '/instructions', {'text': 'x'})):
            status, answer = await green.ask(method, f'/v1/calls/{call}{path}', body, owner=B)
            self.assertEqual((status, answer['error']['code']), (404, 'not_found'))
        status, _ = await green.ask('GET', f'/v1/calls/{call}', headers={'Authorization': 'Bearer nonsense'})
        self.assertEqual(status, 401)
        self.assertEqual(self.blue.store.get(call)['status'], 'in_progress')

    async def test_the_local_token_of_one_server_works_for_the_other_ones_calls(self):
        status, record = await self.blue.ask('POST', '/v1/calls', brief(to=NUMBER),
                                             headers={'Authorization': 'Bearer launch-blue'})
        self.assertEqual(status, 201)
        green = await self.server('green')
        status, seen = await green.ask('GET', f'/v1/calls/{record["id"]}',
                                       headers={'Authorization': 'Bearer launch-green'})
        self.assertEqual((status, seen['id']), (200, record['id']))

    async def test_a_server_that_does_not_answer_is_said_to_not_answer(self):
        call = await self.blue.call()
        green = await self.server('green')
        (self.root / 'servers' / 'blue.json').write_text(json.dumps({'url': 'http://127.0.0.1:9'}))
        status, answer = await green.ask('GET', f'/v1/calls/{call}')
        self.assertEqual((status, answer['error']['code']), (503, 'server_unavailable'))

    async def test_a_server_that_ends_its_last_call_as_it_is_asked_is_no_error(self):
        call = await self.blue.call()
        green = await self.server('green')
        address = green.servers.address

        def gone(name):
            # Between finding the server and reaching it, the call ends and the server stops.
            found = address(name)
            self.blue.servers.release(call)
            return 'http://127.0.0.1:9', found[1]
        green.servers.address = gone
        status, record = await green.ask('GET', f'/v1/calls/{call}')
        self.assertEqual((status, record['id']), (200, call))

    async def test_the_list_and_the_events_are_whole_on_both(self):
        call = await self.blue.call()
        green = await self.server('green')
        status, listed = await green.ask('GET', '/v1/calls')
        self.assertEqual([item['id'] for item in listed['calls']], [call])
        before = green.store.get(call)['version']
        self.blue.service._event(call, 'call.note', text='more')
        # The new server counted the events before: it notices those added since.
        self.assertEqual(green.store.get(call)['version'], before + 1)
        self.assertEqual(green.store.sequence(call), self.blue.store.sequence(call))


class OnceTests(TwoServers):
    async def test_a_start_sent_again_to_the_new_server_dials_nobody_twice(self):
        call = await self.blue.call()
        green = await self.server('green')
        status, again = await green.ask('POST', '/v1/calls', brief(to=NUMBER))
        self.assertEqual((status, again['id'], again['alreadyStarted']), (200, call, True))
        status, other = await green.ask('POST', '/v1/calls', brief(to=NUMBER, objective='Something else'))
        self.assertEqual((status, other['error']['code'], other['error']['callId']), (409, 'call_in_progress', call))
        # Another number, or another account, is nobody's repeat.
        await green.call(to=OTHER_NUMBER)
        await green.call(owner=B)

    async def test_the_same_start_at_both_servers_at_once_dials_once(self):
        green = await self.server('green')
        for round_ in range(5):
            number = f'+1415555015{round_}'
            answers = await asyncio.gather(*(server.ask('POST', '/v1/calls', brief(to=number))
                                             for server in (self.blue, green, self.blue, green)))
            self.assertEqual(sorted(status for status, _ in answers), [200, 200, 200, 201])
            self.assertEqual(len({record['id'] for _, record in answers}), 1)
            call = answers[0][1]['id']
            for server in (self.blue, green):
                if call in server.service._contexts:
                    server.line.gate(call).set()
            await until(lambda: self.blue.store.get(call)['status'] in TERMINAL)

    async def test_a_call_that_serves_a_request_starts_where_the_request_is(self):
        call = await self.blue.call(canDo='make calls')
        self.blue.service.note_request(call, {'id': 'r1', 'type': 'ask', 'kind': 'task',
                                              'text': 'Call the florist'})
        green = await self.server('green')
        status, record = await green.ask('POST', '/v1/calls', brief(
            to=OTHER_NUMBER, forRequest={'callId': call, 'requestId': 'r1'}))
        self.assertEqual(status, 201, record)
        self.assertIn(record['id'], self.blue.service._contexts)
        self.assertNotIn(record['id'], green.service._contexts)

    async def test_a_wait_on_one_server_hears_of_requests_on_the_other(self):
        old = await self.blue.call(canDo='answer questions')
        green = await self.server('green')
        new = await green.call(to=OTHER_NUMBER)
        _, seen = await green.ask('GET', f'/v1/calls/{new}/wait?timeout=0&since=')
        waiting = asyncio.create_task(green.ask(
            'GET', f'/v1/calls/{new}/wait?timeout=20&others=1&since={seen["live"]["cursor"]}'))
        await asyncio.sleep(0.1)
        self.blue.service.note_request(old, {'id': 'r1', 'type': 'ask', 'kind': 'question',
                                             'text': 'Is parking free?'})
        _, record = await asyncio.wait_for(waiting, 10)
        self.assertEqual([(item['callId'], item['id']) for item in record['live']['otherRequests']],
                         [(old, 'r1')])


class RetireTests(TwoServers):
    async def retire(self, server):
        return await server.ask('POST', '/v1/daemon/retire', {},
                                headers={'Authorization': f'Bearer launch-{server.name}'})

    async def test_a_server_retires_only_once_its_calls_are_over(self):
        call = await self.blue.call()
        status, state = await self.retire(self.blue)
        self.assertEqual((status, state['calls'], state['retiring']), (409, 1, False))
        self.blue.line.gate(call).set()
        await until(lambda: not self.blue.service.busy())
        status, state = await self.retire(self.blue)
        self.assertEqual((status, state['calls'], state['retiring']), (200, 0, True))
        status, answer = await self.blue.ask('POST', '/v1/calls', brief(to=NUMBER))
        self.assertEqual((status, answer['error']['code']), (503, 'server_unavailable'))

    async def test_only_the_token_of_this_computer_asks(self):
        for method, path in (('GET', '/v1/daemon'), ('POST', '/v1/daemon/retire')):
            status, answer = await self.blue.ask(method, path, None if method == 'GET' else {})
            self.assertEqual((status, answer['error']['code']), (403, 'forbidden'))
        status, state = await self.blue.ask('GET', '/v1/daemon', headers={'Authorization': 'Bearer launch-blue'})
        self.assertEqual((status, state), (200, {'server': 'blue', 'calls': 0, 'retiring': False, 'others': []}))


class NameTests(unittest.TestCase):
    def test_names(self):
        self.assertIsNone(server_name({}))
        self.assertEqual(server_name({'SMITLINE_SERVER_NAME': ' blue '}), 'blue')
        for bad in ('Blue', '../x', 'a b', '-a', 'x' * 40):
            with self.assertRaises(ValueError):
                server_name({'SMITLINE_SERVER_NAME': bad})

    def test_a_name_is_one_servers_until_it_ends(self):
        with tempfile.TemporaryDirectory() as temp:
            first = Servers(temp, 'blue')
            with self.assertRaises(ServerRunning):
                Servers(temp, 'blue')
            first.close()
            Servers(temp, 'blue').close()

    def test_a_killed_server_lets_go_of_its_name(self):
        with tempfile.TemporaryDirectory() as temp:
            child = subprocess.Popen(
                [sys.executable, '-c', 'import sys, time; from servers import Servers; '
                 's = Servers(sys.argv[1], "blue"); print("up", flush=True); time.sleep(60)', temp],
                stdout=subprocess.PIPE, cwd=Path(__file__).parent)
            try:
                self.assertEqual(child.stdout.readline().strip(), b'up')
                green = Servers(temp, 'green')
                self.assertEqual(green.others(), ['blue'])
                child.kill()
                child.wait(10)
                self.assertEqual(green.others(), [])
                green.close()
            finally:
                child.kill()
                child.stdout.close()

    def test_an_installation_with_one_server_keeps_no_files_for_it(self):
        with tempfile.TemporaryDirectory() as temp:
            alone = Servers(Path(temp) / 'servers')
            alone.hold('call-0123456789abcdef', A)
            alone.release('call-0123456789abcdef')
            self.assertEqual((alone.others(), alone.elsewhere(), alone.holder('call-0123456789abcdef')), ([], [], None))
            self.assertEqual(list(Path(temp).iterdir()), [])


class MeetingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'meeting-runtime').mkdir()
        self.runner, self.daemon = ComposeRunner(), FakeDaemon()
        self.blue = Servers(self.root / 'servers', 'blue')
        self.green = Servers(self.root / 'servers', 'green')
        self.pools = []

    async def asyncTearDown(self):
        for pool in self.pools:
            await pool.shutdown()
        self.blue.close()
        self.green.close()
        self.temp.cleanup()

    def pool(self, servers, **options):
        pool = MeetingPool(self.root, **dict(dict(
            runtime_root=self.root / 'meeting-runtime', runner=self.runner, environ={}, max_meetings=2,
            per_owner=1, ports=(18100, 18119), poll_interval=0.02, start_timeout=0.4, stop_timeout=0.4,
            launcher_factory=lambda project, env: FakeLauncher(), health_factory=lambda port: FakeHealth(),
            port_free=lambda port: True), **options)).bind_daemon(self.daemon)
        pool.servers = servers
        self.pools.append(pool)
        return pool

    def meeting(self, meeting_id, owner=A):
        meeting = owned(meeting_id, owner)
        self.daemon.meetings.records[meeting.id] = FakeRecord(meeting)
        return meeting

    async def test_a_new_server_leaves_the_other_ones_meetings_running(self):
        live = self.meeting('mtg-blue00000001')
        starting = self.meeting('mtg-blue00000002', B)    # no claim yet
        await self.pool(self.blue).start(live)
        self.assertEqual(read_json(pool_claim_path(self.root, live.id))['server'], 'blue')
        self.runner.projects = [{'Name': 'smitline-meeting-' + item.id, 'Status': 'running(1)'}
                                for item in (live, starting)]
        green = self.pool(self.green)
        await green.reconcile(self.daemon)
        self.assertEqual(green.active_ids(), ())
        self.assertEqual([call for call in self.runner.calls if 'down' in call], [])
        self.assertTrue(pool_claim_path(self.root, live.id).exists())
        self.assertEqual(self.daemon.handoffs, [])

    async def test_limits_count_both_servers_meetings(self):
        await self.pool(self.blue).start(self.meeting('mtg-blue00000001'))
        green = self.pool(self.green)
        self.assertEqual(green.capacity_problem(A)[1], 'owner_capacity_exceeded')
        self.assertIsNone(green.capacity_problem(B))
        await green.start(self.meeting('mtg-green0000001', B))
        self.assertEqual(green.capacity_problem('acct_c')[1], 'capacity_exceeded')

    async def test_meetings_of_a_server_that_is_gone_are_picked_up(self):
        live, ended = self.meeting('mtg-blue00000001'), self.meeting('mtg-blue00000002', B)
        for number, meeting in enumerate((live, ended)):
            write_private_json(pool_claim_path(self.root, meeting.id), {
                'meetingId': meeting.id, 'owner': meeting.owner, 'server': 'blue',
                'ports': {'vnc': 18110 + 2 * number, 'health': 18111 + 2 * number}})
        self.runner.projects = [{'Name': 'smitline-meeting-' + live.id, 'Status': 'running(1)'}]
        self.blue.close()
        green = self.pool(self.green)
        await green.reconcile(self.daemon)
        self.assertEqual(green.active_ids(), (live.id,))
        self.assertEqual([handoff.meeting_id for handoff in self.daemon.handoffs], [ended.id])


if __name__ == '__main__':
    unittest.main()
