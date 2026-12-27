"""Small private ALB adapter for fresh demo groups. No legacy submission path."""
import http.client
import json
import os
from pathlib import Path
import re


READ = re.compile(r'/api/v1/(?:ready|jobsets/demo/[ab]/runs(?:/[0-9]+/[1-9][0-9]*)?)')
POST = re.compile(r'/api/v1/jobsets/demo/[ab]/trigger(?:/lookup)?')


def fields(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError('duplicate field')
    return result


def trigger(raw, wire):
    data = json.loads(raw.decode(), object_pairs_hook=fields)
    if not (isinstance(data, dict) and set(data) == {'triggerId', 'force'} and
            type(data['force']) is bool and isinstance(data['triggerId'], str) and
            re.fullmatch(f'v2-{wire}-[a-zA-Z0-9_-]{{1,32}}', data['triggerId'])):
        raise ValueError('wrong trigger')
    return raw


def forward(verb, path, body, port):
    # No redirects, proxy environment, client authority, cookies or arbitrary
    # headers. In particular, never repeat a POST after an uncertain reply.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=7)
    try:
        conn.request(verb, path, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        expected = 202 if path.endswith('/trigger') else 200
        if response.status == expected or 400 <= response.status < 600:
            return response.status, response.read()
    except (OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return 502, b'{}'


def guard(wire, port=8080):
    import asyncio
    from aiohttp import web
    if not re.fullmatch('[0-9a-f]{64}', wire):
        raise ValueError('invalid installation')
    slots = asyncio.Semaphore(8)

    async def handle(request):
        path, verb = request.path, request.method
        if request.raw_path != path:
            raise web.HTTPBadRequest()
        if verb == 'POST' and POST.fullmatch(path):
            if (request.content_type != 'application/json' or len(request.headers.getall('Content-Type', [])) != 1
                    or 'Transfer-Encoding' in request.headers or 'Content-Encoding' in request.headers
                    or not 1 <= (request.content_length or 0) <= 1024):
                raise web.HTTPBadRequest()
            try:
                body = trigger(await asyncio.wait_for(request.read(), 5), wire)
            except (ValueError, TimeoutError, OSError) as exc:
                raise web.HTTPBadRequest() from exc
        elif verb == 'GET' and READ.fullmatch(path):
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
    # Neither the Lambda environment nor a client chooses this value.
    policy = json.loads((Path(os.environ['CREDENTIALS_DIRECTORY']) / 'group').read_text(), object_pairs_hook=fields)
    wire = policy['wireHistory']
    if not re.fullmatch('[0-9a-f]{64}', wire):
        raise ValueError('invalid installation')
    return guard(wire)


if __name__ == '__main__':
    from aiohttp import web
    web.run_app(installed(), host='0.0.0.0', port=8082, access_log=None)
