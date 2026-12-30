"""Loopback transport for the pinned Nix binary cache profile. No signing here."""

import argparse
import asyncio
import hashlib
import logging
import re
from email.utils import formatdate
from functools import partial
from threading import Lock

import aiohttp
from aiohttp import web

HOST, PORT = "127.0.0.1", 18082
INFO = b"StoreDir: /nix/store\n"
NIX32 = "[0-9abcdfghijklmnpqrsvwxyz]"
NAR = rf"nar/{NIX32}{{52}}\.nar\.xz"
PATH = re.compile(rf"/cache/(nix-cache-info|{NIX32}{{32}}\.narinfo|{NAR})")
CHUNK = 128 * 1024


def credentials(provider, identity, tenant, pod, read_only):
    if provider == "azure":
        from azure.identity import ManagedIdentityCredential, WorkloadIdentityCredential

        if pod:
            credential = WorkloadIdentityCredential(
                tenant_id=tenant, client_id=identity, token_file_path="/var/run/hydra-identity/token"
            )
        else:
            credential = ManagedIdentityCredential(client_id=identity)
        return lambda: credential.get_token("https://storage.azure.com/.default").token

    from google.auth.compute_engine import Credentials
    from google.auth.credentials import TokenState
    from google.auth.transport.requests import Request

    metadata = partial(Request(), allow_redirects=False)
    scope = "https://www.googleapis.com/auth/devstorage." + ("read_only" if read_only else "read_write")
    current = None

    def google_token():
        nonlocal current
        if current is None or current.token_state != TokenState.FRESH:
            # google-auth fetches the token from 'default'. Resolve that same
            # identity afresh on renewal, not the previous account by name.
            fresh = Credentials(scopes=[scope])
            fresh.refresh(metadata)
            if fresh.service_account_email != identity:
                raise ValueError
            current = fresh
        return current.token

    return google_token


def length(message):
    headers = message.headers
    if "Transfer-Encoding" in headers or "Content-Encoding" in headers:
        raise ValueError
    (value,) = headers.getall("Content-Length", [])
    if not re.fullmatch("[1-9][0-9]{0,9}", value):
        raise ValueError
    return int(value)


def check_metadata(data, seed):
    if seed:
        if data != INFO:
            raise ValueError
        return
    # Narinfo signatures do not cover the fetch URL. Never let a narinfo
    # direct Nix elsewhere; pass the original bytes through unmodified.
    urls = []
    for line in data.removesuffix(b"\n").split(b"\n"):
        if not re.fullmatch(rb"[A-Za-z]+: [ -~]*", line):
            raise ValueError
        if line.lower().startswith(b"url:"):
            urls.append(line)
    if len(urls) != 1 or not re.fullmatch(b"URL: " + NAR.encode(), urls[0]):
        raise ValueError


async def chunks(message, size):
    async for chunk in message.content.iter_chunked(CHUNK):
        size -= len(chunk)
        if size < 0:
            raise ValueError
        yield chunk
    if size:
        raise ValueError


async def metadata(message, size, seed):
    data = bytearray()
    async for block in chunks(message, size):
        data.extend(block)
    check_metadata(data, seed)
    return data


def reply(status=200, body=b""):
    response = web.Response(status=status, body=body)
    response.force_close()
    return response


async def upload(send, incoming, size, nar, azure):
    try:
        data = None if nar else await metadata(incoming, size, False)
    except ValueError:
        return reply(400)
    digest = hashlib.sha256()
    consumed = 0

    async def body():
        nonlocal consumed
        if consumed == size:
            return
        if data is not None:
            consumed = size
            digest.update(data)
            yield bytes(data)
        else:
            async for block in chunks(incoming, size - consumed):
                consumed += len(block)
                digest.update(block)
                yield block

    async with await send("PUT", body(), size) as obj:
        status = obj.status
    if status == (201 if azure else 200) and consumed == size:
        return reply()
    if status != 412 and not (azure and status == 409):
        return reply(502)
    # Provider may have rejected the create before reading the whole body.
    # After the outbound writer has stopped, finish hashing the input locally.
    async for _ in body():
        pass
    async with await send("GET") as prior:
        if prior.status != 200:
            return reply(502)
        if length(prior) != size:
            return reply(409)
        stored = hashlib.sha256()
        async for block in chunks(prior, size):
            stored.update(block)
    return reply(200 if stored.digest() == digest.digest() else 409)


def create_app(
    provider, account, bucket, identity, *, tenant=None, pod=False, read_only=False, token=None, request=None
):
    azure = provider == "azure"
    if provider not in ("azure", "gcp") or (not tenant if azure else tenant is not None):
        raise ValueError
    # Deployment validates the full profile; never interpolate URL syntax here.
    if not all(re.fullmatch("[a-z0-9-]+", name) for name in (account, bucket)):
        raise ValueError
    host = f"{account}.blob.core.windows.net" if azure else "storage.googleapis.com"
    root = f"https://{host}/{bucket}"
    token = token or credentials(provider, identity, tenant, pod, read_only)
    # Nix defaults to 25 HTTP transfers. Do not starve the independent seed probe.
    lock, transfers, probes = Lock(), asyncio.Semaphore(25), asyncio.Semaphore(2)

    def bearer():
        with lock:
            return "Bearer " + token()

    async def session(app):
        nonlocal request
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            auto_decompress=False,
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=1800, connect=15, sock_read=90),
        ) as client:
            request = request or client.request
            yield

    async def handle(req):
        path, method = req.raw_path, req.method
        if req.headers.getall("Host", []) != [f"{HOST}:{PORT}"] or not PATH.fullmatch(path):
            return reply(400)
        seed, nar = path.endswith("nix-cache-info"), path.endswith(".xz")
        if method not in ("GET", "HEAD") and (method != "PUT" or seed or read_only):
            return reply(405)
        limit = (5000 if nar else 1) * 1024**2
        if method == "PUT":
            try:
                size = length(req)
            except ValueError:
                return reply(400)
            if size > limit:
                return reply(413)
        elif req.content_length or "Content-Encoding" in req.headers or "Transfer-Encoding" in req.headers:
            return reply(400)

        async def send(verb, data=None, size=None, target=path):
            headers = {"Authorization": await asyncio.to_thread(bearer), "Accept-Encoding": "identity"}
            if azure:
                headers["x-ms-date"] = formatdate(usegmt=True)
                headers["x-ms-version"] = "2023-11-03"
            else:
                headers["Date"] = formatdate(usegmt=True)
            if verb == "PUT":
                headers["Content-Length"] = str(size)
                if azure:
                    headers["x-ms-blob-type"] = "BlockBlob"
                    headers["If-None-Match"] = "*"
                else:
                    headers["x-goog-if-generation-match"] = "0"
            return request(verb, root + target, headers=headers, data=data, allow_redirects=False)

        slots = probes if seed else transfers
        if slots.locked():
            return reply(503)
        stream = None
        try:
            async with slots, asyncio.timeout(1800):
                if method == "PUT":
                    return await upload(send, req, size, nar, azure)
                async with await send("GET" if seed else method) as obj:
                    if obj.status == 404 and not seed:
                        # A missing container is not a negative cache entry. HEAD
                        # has no body distinguishing NoSuchBucket from NoSuchKey.
                        if azure and obj.headers.get("x-ms-error-code", "BlobNotFound") != "BlobNotFound":
                            return reply(502)
                        async with await send("GET", target="/cache/nix-cache-info") as check:
                            if check.status != 200 or length(check) != len(INFO):
                                return reply(502)
                            await metadata(check, len(INFO), True)
                        return reply(404)
                    # Nix treats 403 as missing. Only propagate a real miss.
                    if obj.status != 200 or (size := length(obj)) > limit:
                        return reply(502)
                    if not nar and (seed or method == "GET"):
                        return reply(body=await metadata(obj, size, seed))
                    stream = web.StreamResponse()
                    stream.force_close()
                    stream.content_length = size
                    await stream.prepare(req)
                    if method == "GET":
                        async for block in chunks(obj, size):
                            await stream.write(block)
                    return stream
        except Exception:  # noqa: BLE001 (do not disclose transport or credential errors)
            if stream is not None and stream.prepared:
                # A second status line would become part of the NAR.
                if req.transport is not None:
                    req.transport.abort()
                return stream
            return reply(502)

    app = web.Application(handler_args={"auto_decompress": False, "lingering_time": 0})
    app.cleanup_ctx.append(session)
    app.router.add_route("*", "/{path:.*}", handle)
    return app


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    cli = argparse.ArgumentParser(prog="native-cache", allow_abbrev=False)
    cli.add_argument("provider", choices=("azure", "gcp"))
    for field in ("account", "bucket", "identity"):
        cli.add_argument(field)
    cli.add_argument("--tenant")
    cli.add_argument("--pod", action="store_true")
    cli.add_argument("--read-only", action="store_true")
    try:
        web.run_app(
            create_app(**vars(cli.parse_args())),
            host=HOST,
            port=PORT,
            print=None,
            access_log=None,
            handler_cancellation=True,
        )
    except Exception:  # noqa: BLE001 (do not disclose transport or credential errors)
        raise SystemExit("native-cache unavailable") from None
