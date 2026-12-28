"""Run the rendered bootstrap Pod command with the exact Secret bytes."""

import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile


def localize(text):
    return text.replace('/run/pg-secret/', 'mount/').replace('/tmp/', 'scratch/')


def bootstrap():
    secret = json.loads(Path('secret.json').read_text())
    assert secret['immutable'] is True
    data = secret['data']
    spec = json.loads(Path('pod.json').read_text())['spec']
    pod = spec['containers'][0]
    env = os.environ.copy()
    with tempfile.TemporaryDirectory(dir=os.getcwd()) as root:
        # Mount the same bytes as the one-shot Pod. No operator-side SQL path
        # or stdin is available in the image.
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
        command = [localize(arg) for arg in pod['command'] + pod.get('args', [])]
        subprocess.run(command, env=env, cwd=root, stdin=subprocess.DEVNULL, check=True)
        again = subprocess.run(command, env=env, cwd=root, stdin=subprocess.DEVNULL, capture_output=True)
        assert again.returncode and not again.stdout and b'Database or role already present' in again.stderr


if __name__ == '__main__':
    bootstrap()
