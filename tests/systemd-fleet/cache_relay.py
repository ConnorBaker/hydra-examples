"""HTTP/1.1 response fault in the disposable Garage VM; no credential access.

One upstream request per connection. Forward AWS headers and payload bytes
unchanged, including chunk framing, and relay interim 100 responses. No request
body, auth header or query string goes to the log. A separate path (the Garage
loopback port) stays available for the driver's read-only observations.
"""
import asyncio
from contextlib import suppress
from pathlib import Path
import re
import sys


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def relay(reader, client, backend, faults):
    ip = client.get_extra_info('peername')[0]
    head = await reader.readuntil(b'\r\n\r\n')
    request, *headers = head[:-4].split(b'\r\n')
    method, url, _ = request.decode('ascii').split()
    path = url.split('?', 1)[0]
    match = re.fullmatch('/[^/]+/([a-z0-9]{32}[.]narinfo)', path)
    # Arm only exact output advertisements. On a retry don't let a HEAD,
    # GET or redundant PUT hide the unacknowledged first successful PUT.
    arm = faults / match[1] if match else None
    if arm and arm.is_file() and arm.with_suffix('.dropped').exists():
        print('withheld retry', ip, method, path, flush=True)
        return
    response, server = await asyncio.open_connection('127.0.0.1', backend)
    headers = [h for h in headers if not h.lower().startswith(b'connection:')]
    server.write(b'\r\n'.join([request, *headers, b'Connection: close', b'', b'']))
    pump = asyncio.create_task(copy(reader, server))
    try:
        while True:
            header = await response.readuntil(b'\r\n\r\n')
            status = int(header.split(b' ', 2)[1])
            if status >= 200:
                break
            client.write(header)
        if arm and arm.is_file() and method == 'PUT' and 200 <= status < 300:
            # Do not forward even the status line. Releasing the gate never
            # delivers this response; the client has to resolve the outcome.
            arm.with_suffix('.dropped').write_text(ip + '\n', encoding='ascii')
            print('discarded', status, ip, method, path, flush=True)
            return
        client.write(header)
        await copy(response, client)
        await client.drain()
        print('forwarded', status, ip, method, path, flush=True)
    finally:
        pump.cancel()
        server.close()
        with suppress(asyncio.CancelledError, ConnectionError):
            await pump


async def serve(port, backend, faults):
    async def connection(reader, client):
        try:
            async with asyncio.timeout(30):
                await relay(reader, client, backend, faults)
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError):
            pass
        finally:
            client.close()
    async with await asyncio.start_server(connection, '0.0.0.0', port) as server:
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(serve(int(sys.argv[1]), int(sys.argv[2]), Path('/run/cache-faults')))
