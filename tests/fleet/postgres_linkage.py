"""Summarize glibc resolution of versioned OpenSSL imports without any SQL."""
from collections import Counter
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import sys


def versions(path):
    # Version strings are supporting build evidence, not a call trace.
    with open(path, 'rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as lib:
        return sorted({v.decode().strip() for v in re.findall(rb'OpenSSL [0-9]+\.[0-9]+\.[0-9]+ ', lib)})


def bindings(name, command):
    # Scope diagnostics to a no-configuration process. Resolve lazy imports
    # as well. Don't change search paths, inject libraries or use a service file.
    env = os.environ | {'LC_ALL': 'C', 'LD_DEBUG': 'bindings', 'LD_BIND_NOW': '1'}
    result = subprocess.run(command, env=env, capture_output=True, timeout=25, check=True)
    if name not in ('psql', 'interpreter'):
        program = re.escape(Path(command[0]).name.encode())
        if not re.search(rb'^(?i:usage):\s+' + program + rb'(?=\s|$)', result.stdout, re.M):
            raise ValueError(f'{name}: expected help for {command[0]}')
    resolved = Counter()
    paths = {}
    for line in result.stderr.splitlines():
        # glibc: PID: binding file FROM [0] to PROVIDER [0]: normal symbol ... [OPENSSL_...]
        if b'[OPENSSL_' not in line or b'binding file' not in line:
            continue
        fields = line.split()
        assert fields[1:3] == [b'binding', b'file'] and fields[5] == b'to'
        source, provider = (Path(fields[i].decode()) for i in (3, 6))
        if not source.name.startswith(('libpq.so', 'libssl.so')):
            continue
        resolved[f'{source.name} -> {provider.name}'] += 1
        assert paths.setdefault(provider.name, provider) == provider
    if name == 'psql':
        assert any('libpq.so' in k for k in resolved) and any('libssl.so' in k for k in resolved)
        assert not any('lean' in k for k in resolved)
    print(f'{name}: {dict(resolved)}', file=sys.stderr)
    return {'bindings': dict(resolved), 'provider_strings': {k: versions(v) for k, v in paths.items()}}


if __name__ == '__main__':
    commands = json.loads(Path(sys.argv[1]).read_text())
    print(json.dumps({k: bindings(k, v) for k, v in commands.items()}, indent=2, sort_keys=True))
