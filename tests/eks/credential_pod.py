"""Run the rendered bootstrap Pod command with the exact Secret bytes."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def localize(text):
    return text.replace('/run/pg-secret/', 'mount/').replace('/tmp/', 'scratch/')


def bootstrap(mode, sql_path, *, data, spec, environ):
    pod = spec['containers'][0]
    env = dict(environ)
    with tempfile.TemporaryDirectory(dir=os.getcwd()) as root:
        # Mount Pod volumes below the sandbox working directory. Execute the real
        # container command and feed SQL on stdin, as kubectl run -i does.
        for name in ['mount', 'scratch']:
            Path(root, name).mkdir()
        assert spec['volumes'][0]['secret']['secretName'] == 'bootstrap'
        for key, value in data.items():
            Path(root, 'mount', key).write_bytes(base64.b64decode(value))
        for e in pod['env']:
            if 'valueFrom' in e:
                ref = e['valueFrom']['secretKeyRef']
                assert ref['name'] == 'bootstrap'
                env[e['name']] = base64.b64decode(data[ref['key']]).decode()
            else:
                env[e['name']] = localize(e['value'])
        command = [localize(arg) for arg in pod['command']]
        if mode == 'legacy':
            env['PGPASSFILE'] = 'mount/pgpass'
            command = ['psql', '-Xqw', '-v', 'ON_ERROR_STOP=1', '-U', 'hydra_admin', '-d', 'postgres']
        with open(sql_path) as sql:
            subprocess.run(command, env=env, cwd=root, stdin=sql, check=True)


if __name__ == '__main__':
    mode, sql_path = sys.argv[1:]
    bootstrap(mode, sql_path,
              data=json.loads(Path('secret.json').read_text())['data'],
              spec=json.loads(Path('pod.json').read_text())['spec'],
              environ=os.environ)
