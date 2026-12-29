import asyncio
import unittest
from unittest import mock

from aiohttp import web

import tunnel
from tunnel import (PUBLISH_LIMIT, UNPUBLISHED, PublicUrl, TunnelError, TunnelPending, answers, ask_dns,
                    dns_answers, public_addresses, reachable)

REAL_SLEEP = asyncio.sleep


class PublicDnsTests(unittest.IsolatedAsyncioTestCase):
    def test_dns_answers_keeps_ipv4_records_only(self):
        data = {'Answer': [
            {'name': 'x.trycloudflare.com', 'type': 5, 'data': 'alias.example.'},
            {'name': 'x.trycloudflare.com', 'type': 1, 'data': '104.16.230.132'},
            {'type': 1, 'data': 7},
            'junk',
            {'type': 1, 'data': '104.16.231.132'},
        ]}
        self.assertEqual(dns_answers(data), ['104.16.230.132', '104.16.231.132'])
        self.assertEqual(dns_answers({'Status': 3}), [])
        self.assertEqual(dns_answers(None), [])

    async def test_public_addresses_takes_the_first_provider_that_knows_the_name(self):
        asked = []

        async def ask(endpoint, host):
            asked.append((endpoint, host))
            return ['104.16.231.132'] if 'google' in endpoint else []

        self.assertEqual(await public_addresses('x.trycloudflare.com', ask), ['104.16.231.132'])
        self.assertEqual(asked, [('https://1.1.1.1/dns-query', 'x.trycloudflare.com'),
                                 ('https://dns.google/resolve', 'x.trycloudflare.com')])

        async def nobody(endpoint, host):
            return []

        self.assertEqual(await public_addresses('x.trycloudflare.com', nobody), [])

    async def test_ask_dns_reads_json_answers_and_tolerates_failures(self):
        seen = []

        async def dns_query(request):
            seen.append((dict(request.query), request.headers.get('Accept'), request.headers.get('Connection')))
            if request.query['name'] == 'down.example':
                return web.Response(status=503)
            if request.query['name'] == 'garbled.example':
                return web.Response(text='not json')
            return web.json_response({'Answer': [{'type': 1, 'data': '104.16.230.132'}]})

        app = web.Application()
        app.router.add_get('/dns-query', dns_query)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            endpoint = f'http://127.0.0.1:{port}/dns-query'
            self.assertEqual(await ask_dns(endpoint, 'x.trycloudflare.com'), ['104.16.230.132'])
            self.assertEqual(seen[0][0], {'name': 'x.trycloudflare.com', 'type': 'A'})
            self.assertEqual(seen[0][1], 'application/dns-json')
            self.assertEqual(seen[0][2], 'close')
            self.assertEqual(await ask_dns(endpoint, 'down.example'), [])
            self.assertEqual(await ask_dns(endpoint, 'garbled.example'), [])
        finally:
            await runner.cleanup()
        self.assertEqual(await ask_dns(f'http://127.0.0.1:{port}/dns-query', 'x'), [])


class AnswersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        app = web.Application()
        app.router.add_get('/healthz', lambda request: web.Response(text=request.host))
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_pinned_addresses_reach_a_name_this_computer_cannot_resolve(self):
        url = f'http://tunnel.invalid:{self.port}/healthz'
        self.assertEqual(await answers(url), 'ClientConnectorDNSError')
        self.assertIsNone(await answers(url, ['127.0.0.1']))
        self.assertIsNone(await answers(f'http://127.0.0.1:{self.port}/healthz'))
        self.assertEqual(await answers(f'http://127.0.0.1:{self.port}/missing'), 'HTTP 404')


class ReachableTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_dns_finds_a_tunnel_this_computers_dns_does_not_know_yet(self):
        rounds = {'public': 0}

        async def fake_public(host):
            self.assertEqual(host, 'x.trycloudflare.com')
            rounds['public'] += 1
            return ['104.16.230.132'] if rounds['public'] >= 2 else []

        async def fake_answers(url, addresses=None):
            return None if addresses == ['104.16.230.132'] else 'ClientConnectorDNSError'

        with mock.patch.object(tunnel, 'public_addresses', fake_public), \
                mock.patch.object(tunnel, 'answers', fake_answers), \
                mock.patch.object(tunnel.asyncio, 'sleep', lambda seconds: REAL_SLEEP(0)):
            self.assertTrue(await reachable('https://x.trycloudflare.com/healthz', 30))
        self.assertEqual(rounds['public'], 2)

    async def test_this_computers_dns_still_counts_and_nothing_means_unreachable(self):
        async def no_public(host):
            return []

        async def direct_only(url, addresses=None):
            return None if addresses is None else 'HTTP 530'

        with mock.patch.object(tunnel, 'public_addresses', no_public), \
                mock.patch.object(tunnel, 'answers', direct_only):
            self.assertTrue(await reachable('https://x.trycloudflare.com/healthz', 30))

        async def never(url, addresses=None):
            return 'HTTP 530' if addresses else 'ClientConnectorDNSError'

        async def one_public(host):
            return ['104.16.230.132']

        problems = []
        with mock.patch.object(tunnel, 'public_addresses', no_public), \
                mock.patch.object(tunnel, 'answers', never):
            self.assertFalse(await reachable('https://x.trycloudflare.com/healthz', 0.5, problems))
        self.assertEqual(problems, [UNPUBLISHED])

        # This computer resolves the name and gets an answer: it is published, whatever public DNS says.
        async def answers_530(url, addresses=None):
            return 'HTTP 530'

        with mock.patch.object(tunnel, 'public_addresses', no_public), \
                mock.patch.object(tunnel, 'answers', answers_530):
            self.assertFalse(await reachable('https://x.trycloudflare.com/healthz', 0.5, problems))
        self.assertEqual(problems[-1], 'HTTP 530')
        with mock.patch.object(tunnel, 'public_addresses', one_public), \
                mock.patch.object(tunnel, 'answers', never):
            self.assertFalse(await reachable('https://x.trycloudflare.com/healthz', 0.5, problems))
        self.assertEqual(problems[-1], 'HTTP 530 through public DNS')

    async def test_an_address_published_as_the_check_ends_gets_time_to_answer(self):
        rounds = {'public': 0, 'pinned': 0}

        async def published_late(host):
            rounds['public'] += 1
            return ['104.16.230.132'] if rounds['public'] >= 2 else []

        async def slow_start(url, addresses=None):
            if addresses is None:
                return 'ClientConnectorDNSError'
            rounds['pinned'] += 1
            return None if rounds['pinned'] >= 3 else 'HTTP 530'

        with mock.patch.object(tunnel, 'public_addresses', published_late), \
                mock.patch.object(tunnel, 'answers', slow_start), \
                mock.patch.object(tunnel.asyncio, 'sleep', lambda seconds: REAL_SLEEP(0.1)):
            # Time for two rounds only, and the second one is the first to see the address.
            self.assertTrue(await reachable('https://x.trycloudflare.com/healthz', 1.05))
        self.assertEqual(rounds['pinned'], 3)


class UnpublishedAddressTests(unittest.IsolatedAsyncioTestCase):
    """Cloudflare can take many minutes to publish a new tunnel's address (cloudflared issue 1835)."""

    def setUp(self):
        self.processes = []
        self.probed = []
        self.logged = []
        self.now = 1000.0
        self.replies = []  # what each probe finds: None when the tunnel answers, else why not
        self.tunnel = PublicUrl(lambda: {}, 8766, spawn=self.spawn, which=lambda name: '/usr/bin/cloudflared',
                                probe=self.probe, log=lambda line, **_: self.logged.append(line),
                                clock=lambda: self.now)

    async def spawn(self, *command, **kwargs):
        lines = [f'INF |  https://tunnel-{len(self.processes) + 1}.trycloudflare.com  |\n'.encode(),
                 b'INF Registered tunnel connection connIndex=0\n']

        class Stream:
            async def readline(self):
                return lines.pop(0) if lines else b''

        class Process:
            returncode = None
            stderr = Stream()

            def terminate(self):
                self.returncode = 0

            async def wait(self):
                return 0

        self.processes.append(Process())
        return self.processes[-1]

    async def probe(self, url, timeout, problems=None):
        self.probed.append(url.split('.')[0])
        why = self.replies.pop(0)
        if why is not None:
            problems.append(why)
        return why is None

    async def test_later_calls_use_the_same_tunnel_until_its_address_is_published(self):
        self.replies = [UNPUBLISHED, UNPUBLISHED, None, None]
        with self.assertRaises(TunnelPending) as caught:
            await self.tunnel.get()
        self.assertIn('0 min so far', str(caught.exception))
        # The provider cannot use the address yet, so it is not handed out as the current one.
        self.assertIsNone(self.tunnel.current())
        self.now += 7 * 60 + 5
        with self.assertRaises(TunnelPending) as caught:
            await self.tunnel.get()
        self.assertIn('7 min so far', str(caught.exception))
        self.now += 7 * 60
        self.assertEqual(await self.tunnel.get(), 'https://tunnel-1.trycloudflare.com')
        self.assertEqual(self.tunnel.current(), 'https://tunnel-1.trycloudflare.com')
        self.assertEqual(await self.tunnel.get(), 'https://tunnel-1.trycloudflare.com')
        self.assertEqual(len(self.processes), 1)
        self.assertEqual(self.probed, ['https://tunnel-1'] * 4)
        await self.tunnel.close()
        self.assertEqual(self.processes[0].returncode, 0)

    async def test_an_address_that_is_never_published_is_given_up_in_the_end(self):
        self.replies = [UNPUBLISHED, None]
        with self.assertRaises(TunnelPending):
            await self.tunnel.get()
        self.now += PUBLISH_LIMIT
        self.assertEqual(await self.tunnel.get(), 'https://tunnel-2.trycloudflare.com')
        self.assertEqual(self.processes[0].returncode, 0)
        await self.tunnel.close()

    async def test_a_waiting_tunnel_whose_cloudflared_ended_is_replaced(self):
        self.replies = [UNPUBLISHED, None]
        with self.assertRaises(TunnelPending):
            await self.tunnel.get()
        self.processes[0].returncode = 1
        self.assertEqual(await self.tunnel.get(), 'https://tunnel-2.trycloudflare.com')
        await self.tunnel.close()

    async def test_a_published_address_that_does_not_answer_is_still_replaced(self):
        self.replies = [UNPUBLISHED, 'HTTP 530', None]
        with self.assertRaises(TunnelPending):
            await self.tunnel.get()
        self.assertEqual(await self.tunnel.get(), 'https://tunnel-2.trycloudflare.com')
        self.assertEqual([process.returncode for process in self.processes], [0, None])
        await self.tunnel.close()
        self.replies = ['HTTP 530', 'HTTP 530']
        with self.assertRaises(TunnelError) as caught:
            await self.tunnel.get()
        self.assertNotIsInstance(caught.exception, TunnelPending)
        # Nothing is left running that no call would use.
        self.assertTrue(all(process.returncode == 0 for process in self.processes))

    async def test_closing_ends_a_waiting_tunnel(self):
        self.replies = [UNPUBLISHED]
        with self.assertRaises(TunnelPending):
            await self.tunnel.get()
        await self.tunnel.close()
        self.assertEqual(self.processes[0].returncode, 0)

    def test_a_failed_call_keeps_the_whole_message(self):
        # call_service keeps 200 characters of an error.
        self.assertLessEqual(len(str(TunnelPending(PUBLISH_LIMIT))), 200)


if __name__ == '__main__':
    unittest.main()
