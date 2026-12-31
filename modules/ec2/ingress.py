"""Small private ingress adapter for a single installed project. No legacy submission path."""
import http.client
import os
from pathlib import Path
import re

from runner import check_trigger, check_wire, decode, gateway_status


def trigger(raw, wire):
    check_trigger(decode(raw), wire)
    return raw


def forward(verb, path, body, port):
    # No redirects, proxy environment, client authority, cookies or arbitrary
    # headers. In particular, never repeat a POST after an uncertain reply.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=7)
    try:
        conn.request(verb, path, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status == gateway_status(path) or 400 <= response.status < 600:
            return response.status, response.read()
    except (OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return 502, b'{}'


def guard(wire, port=8080, *, project='demo'):
    import asyncio
    from aiohttp import web
    check_wire(wire)
    jobset = '/api/v1/jobsets/' + re.escape(project) + '/[ab]'
    read = re.compile(jobset + r'/runs(?:/[0-9]+/[1-9][0-9]*)?')
    post = re.compile(jobset + r'/trigger(?:/lookup)?')
    slots = asyncio.Semaphore(8)

    async def handle(request):
        path, verb = request.path, request.method
        if request.raw_path != path:
            raise web.HTTPBadRequest()
        if verb == 'POST' and post.fullmatch(path):
            if (request.content_type != 'application/json' or len(request.headers.getall('Content-Type', [])) != 1
                    or 'Transfer-Encoding' in request.headers or 'Content-Encoding' in request.headers
                    or not 1 <= (request.content_length or 0) <= 1024):
                raise web.HTTPBadRequest()
            try:
                body = trigger(await asyncio.wait_for(request.read(), 5), wire)
            except (ValueError, RecursionError, OSError) as exc:
                raise web.HTTPBadRequest() from exc
        elif verb == 'GET' and (path == '/api/v1/ready' or read.fullmatch(path)):
            body = None
        else:
            raise web.HTTPNotFound()
        if slots.locked():
            raise web.HTTPServiceUnavailable()
        async with slots:
            status, content = await asyncio.to_thread(forward, verb, path, body, port)
        return web.Response(status=status, body=content, content_type='application/json',
                            headers={'Cache-Control': 'no-store'})

    app = web.Application(client_max_size=1025, handler_args={'auto_decompress': False})
    app.router.add_route('*', '/{tail:.*}', handle)
    return app


def installed():
    # LoadCredential copies the role's verified installed file at service start.
    # The role also fixes the project in the unit, never in a client request.
    project = os.environ['PROJECT']
    if not re.fullmatch(r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?', project):
        raise ValueError('invalid installed project')
    policy = decode((Path(os.environ['CREDENTIALS_DIRECTORY']) / 'group').read_bytes())
    return guard(policy['wireHistory'], project=project)


if __name__ == '__main__':
    from aiohttp import web
    web.run_app(installed(), host='0.0.0.0', port=8082, access_log=None)
