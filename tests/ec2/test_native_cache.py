"""Exercise the loopback cache and its provider HTTP contract without cloud access."""

import asyncio
import unittest
from unittest.mock import Mock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

import native_cache

SEED = "/cache/nix-cache-info"
INFO = f"/cache/{'0' * 32}.narinfo"
NAR = f"/cache/nar/{'1' * 52}.nar.xz"
META = f"URL: {NAR.removeprefix('/cache/')}\nSig: example:abc\n".encode()


class NativeCache(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.objects = {SEED: b"StoreDir: /nix/store\n"}
        self.calls = []
        self.denied = self.partial = False
        app = web.Application()
        app.router.add_route("*", "/{key:.*}", self.object)
        self.store = await self.enterAsyncContext(TestServer(app))
        session = aiohttp.ClientSession(auto_decompress=False, trust_env=False)
        self.session = await self.enterAsyncContext(session)

    async def object(self, req):
        key = req.raw_path.removeprefix("/artifacts")
        if self.denied:
            return web.Response(status=403, body=b"private details")
        if req.method == "PUT":
            self.sent = req.headers
            if getattr(self, 'early', False):
                return web.Response(status=412)
            try:
                data = await req.read()
            except ConnectionError:
                return web.Response(status=400)
            azure = req.headers.get("x-ms-blob-type") == "BlockBlob"
            if key in self.objects:
                return web.Response(status=409 if azure else 412)
            self.objects[key] = data
            if getattr(self, 'lost', False):
                req.transport.abort()
            return web.Response(status=201 if azure else 200)
        if key not in self.objects:
            return web.Response(status=404)
        if key == NAR and hasattr(self, 'hold'):
            await self.hold.wait()
        data = self.objects[key]
        if self.partial:
            res = web.StreamResponse(headers={"Content-Length": str(len(data) + 1)})
            res.force_close()
            await res.prepare(req)
            await res.write(data)
            return res
        return web.Response(body=data)

    async def gateway(self, provider="azure", read_only=False):
        def request(method, url, **kwargs):
            self.calls.append((method, str(url), kwargs))
            local = self.store.make_url(URL(url).raw_path)
            return self.session.request(method, local, **kwargs)

        config = (provider, "account", "artifacts", "identity")
        app = native_cache.create_app(
            *config, tenant="tenant" if provider == "azure" else None, read_only=read_only, token=lambda: "test-token", request=request
        )
        headers = {"Host": "127.0.0.1:18082"}
        timeout = aiohttp.ClientTimeout(total=4)
        client = TestClient(TestServer(app), headers=headers, timeout=timeout)
        return await self.enterAsyncContext(client)

    async def test_addressing_and_read_only(self):
        reader = await self.gateway(read_only=True)
        self.objects[NAR] = b"abc"
        self.assertEqual(await (await reader.get(NAR)).read(), b"abc")
        self.assertEqual((await reader.head(NAR)).content_length, 3)
        self.calls.clear()
        raw = URL("/cache/%6Eix-cache-info", encoded=True)
        bad = ("/nix-cache-info", SEED + "?x", raw, NAR.replace("1", "e"), INFO[:-1])
        for path in bad:
            self.assertEqual((await reader.get(path)).status // 100, 4, path)
        wrong_host = await reader.get(NAR, headers={"Host": "other"})
        self.assertEqual(wrong_host.status // 100, 4)
        self.assertEqual((await reader.put(NAR, data=b"abc")).status // 100, 4)
        writer = await self.gateway()
        self.assertEqual((await writer.put(SEED, data=b"bad")).status // 100, 4)
        self.assertEqual((await writer.delete(INFO)).status // 100, 4)
        self.assertEqual(self.calls, [])

    async def test_conditional_publication(self):
        for provider, host, condition, value in (
            ("azure", "account.blob.core.windows.net", "If-None-Match", "*"),
            ("gcp", "storage.googleapis.com", "x-goog-if-generation-match", "0"),
        ):
            client = await self.gateway(provider)
            self.objects.pop(NAR, None)
            headers = {"X-Local": "do-not-forward"}
            for data in (b"one", b"one", b"two"):
                calls = ["PUT", "GET"] if NAR in self.objects else ["PUT"]
                self.calls.clear()
                res = await client.put(NAR, data=data, headers=headers)
                self.assertEqual(res.status // 100 == 2, data == b"one")
                self.assertEqual([call[0] for call in self.calls], calls)
                _, url, options = self.calls[0]
                self.assertEqual(url, f"https://{host}/artifacts{NAR}")
                self.assertFalse(options["allow_redirects"])
                self.assertNotIn("X-Local", self.sent)
                self.assertEqual(self.sent["Authorization"], "Bearer test-token")
                self.assertEqual(self.sent["Content-Length"], "3")
                self.assertEqual(self.sent[condition], value)
                self.assertIn('x-ms-date' if provider == 'azure' else 'Date', self.sent)
                self.assertEqual(self.objects[NAR], b"one")

    async def test_miss_denial_and_seed(self):
        client = await self.gateway()
        self.assertEqual(await (await client.get(SEED)).read(), self.objects[SEED])
        del self.objects[SEED]
        self.assertEqual((await client.get(SEED)).status // 100, 5)
        self.objects[SEED] = b"StoreDir: /other\n"
        self.assertEqual((await client.get(SEED)).status // 100, 5)
        for method in (client.get, client.head):
            self.assertEqual((await method(INFO)).status, 502)
        self.objects[SEED] = native_cache.INFO
        for method in (client.get, client.head):
            self.assertEqual((await method(INFO)).status, 404)
        self.denied = True
        self.objects[NAR] = b"abc"
        self.assertEqual((await client.put(NAR, data=b"abc")).status // 100, 5)
        self.assertEqual(self.calls[-1][0], "PUT")
        for method in (client.get, client.head):
            res = await method(INFO)
            self.assertEqual(res.status // 100, 5)
            self.assertNotIn(b"private details", await res.read())

    async def test_narinfo_url_confinement(self):
        client = await self.gateway()
        self.assertEqual((await client.put(INFO, data=META)).status // 100, 2)
        self.assertEqual(await (await client.get(INFO)).read(), META)
        for bad in (b"URL: https://elsewhere/nar\n", b"URL: ../nar/x\n", META + META):
            self.objects[INFO] = bad
            res = await client.get(INFO, allow_redirects=False)
            self.assertEqual(res.status // 100, 5)

    async def test_conflicts_and_lost_ack(self):
        client = await self.gateway('gcp')
        self.lost = True
        self.assertEqual((await client.put(NAR, data=b'abc')).status, 502)
        self.lost = False
        self.early = True
        for data, status in ((b'abc', 200), (b'ab', 409), (b'bad', 409)):
            self.assertEqual((await client.put(NAR, data=data)).status, status)
        self.early = False
        del self.objects[NAR]
        replies = await asyncio.gather(*(client.put(NAR, data=v) for v in (b'x', b'y', b'x')))
        for data, result in zip((b'x', b'y', b'x'), replies):
            self.assertEqual(result.status, 200 if data == self.objects[NAR] else 409)
        self.assertEqual((await client.put(NAR, data=b'z', headers={'Content-Encoding': 'gzip'})).status, 400)

    async def test_short_upload(self):
        client = await self.gateway()
        reader, writer = await asyncio.open_connection(client.host, client.port)
        try:
            writer.write(f'PUT {NAR} HTTP/1.1\r\nHost: 127.0.0.1:18082\r\nContent-Length: 9\r\n'
                         'Connection: close\r\n\r\nabc'.encode())
            await writer.drain()
            writer.write_eof()
            self.assertFalse((await asyncio.wait_for(reader.read(), 4)).startswith(b'HTTP/1.1 2'))
            self.assertNotIn(NAR, self.objects)
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_seed_during_transfers(self):
        client = await self.gateway()
        self.hold = asyncio.Event()
        self.objects[NAR] = b'abc'
        requests = asyncio.gather(*(client.get(NAR) for _ in range(25)))
        try:
            async with asyncio.timeout(3):
                while len(self.calls) < 25:
                    await asyncio.sleep(0.01)
            self.assertEqual(await (await client.get(SEED)).read(), native_cache.INFO)
        finally:
            self.hold.set()
            self.assertEqual([r.status for r in await requests], [200] * 25)

    def test_credential_renewal(self):
        from google.auth.credentials import TokenState
        with patch('google.auth.compute_engine.Credentials') as credentials:
            first = Mock(service_account_email='reader', token_state=TokenState.FRESH, token='fixture')
            credentials.side_effect = [first, Mock(service_account_email='writer')]
            token = native_cache.credentials('gcp', 'reader', None, True, True)
            self.assertEqual((token(), token()), ('fixture', 'fixture'))
            first.token_state = TokenState.STALE
            self.assertRaises(ValueError, token)
        with patch('azure.identity.WorkloadIdentityCredential') as workload:
            native_cache.credentials('azure', 'writer', 'tenant', True, False)()
            workload.assert_called_once_with(tenant_id='tenant', client_id='writer', token_file_path='/var/run/hydra-identity/token')

    async def test_short_provider_response(self):
        client = await self.gateway()
        self.objects[NAR] = b"abc"
        self.partial = True
        self.assertGreaterEqual((await client.put(NAR, data=b"abc")).status, 400)
        try:
            res = await client.get(NAR)
            await res.read()
        except (aiohttp.ClientPayloadError, aiohttp.ServerDisconnectedError):
            return  # Connection aborted after committing headers.
        self.assertEqual(res.status // 100, 5)


if __name__ == "__main__":
    unittest.main()
