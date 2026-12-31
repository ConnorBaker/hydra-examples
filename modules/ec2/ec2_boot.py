"""Fresh VM host preparation, separate from grouped database provisioning."""
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import re
import secrets
import subprocess
import tarfile
import tempfile

from static_operator import (EC2_TARGET, check_packaged_workload, decode, matches, occupied, private, public_key,
                             publish, read, require)


DB_FILES = ('admin', 'replication', 'server.crt', 'server.key')


def credentials(inventory, state):
    check_packaged_workload(inventory)
    # Do not repair a missing subset by minting a new key on an old system.
    reserved = {'identity', 'known_hosts', 'expected-account', 'database'}
    require(not any(p.name not in reserved for p in state.iterdir()), 'use a new, empty operator state')
    inputs = state / 'inputs'
    inputs.mkdir(mode=0o700)
    for role in ('control', 'worker', 'eval-a', 'eval-b'):
        (inputs / ('password-' + role)).write_text(secrets.token_hex(32))

    def signing(file, name):
        raw = subprocess.check_output(['nix', '--extra-experimental-features', 'nix-command', 'key',
                                       'generate-secret', '--key-name', name], text=True)
        (inputs / file).write_text(raw)
        return public_key(raw)

    suffix = secrets.token_hex(8)
    staging = {n: signing('staging-' + n, 'inputs-' + n + '-' + suffix)
               for n, h in inventory['hosts'].items() if h['role'] == 'control'}
    publish(state / 'public.json', dict(staging=staging, artifact=signing('artifacts', 'artifacts-' + suffix)))
    if inventory['databases']:
        writer = inventory['writer']
        require(writer == 'writer.hydra.internal', 'wrong Patroni writer')
        directory = state / 'pki'
        directory.mkdir(mode=0o700)
        for role in ('admin', 'replication'):
            (directory / role).write_text(secrets.token_hex(32))
        (state / 'admin-password').write_text(secrets.token_hex(32))

        def openssl(*args):
            subprocess.run(['openssl', *args], check=True, cwd=directory, capture_output=True)

        openssl('req', '-new', '-x509', '-newkey', 'rsa:3072', '-noenc', '-sha256', '-days', '365',
                '-subj', '/CN=Hydra group CA', '-addext', 'basicConstraints=critical,CA:TRUE',
                '-addext', 'keyUsage=critical,keyCertSign,cRLSign', '-keyout', 'ca.key', '-out', '../inputs/ca.pem')
        openssl('req', '-new', '-newkey', 'rsa:3072', '-noenc', '-subj', '/CN=' + writer,
                '-keyout', 'server.key', '-out', 'server.csr')
        (directory / 'extensions').write_text('subjectAltName=DNS:' + writer + '\nextendedKeyUsage=serverAuth\n')
        openssl('x509', '-req', '-in', 'server.csr', '-CA', '../inputs/ca.pem', '-CAkey', 'ca.key',
                '-CAcreateserial', '-days', '365', '-sha256', '-extfile', 'extensions', '-out', 'server.crt')
        openssl('verify', '-verify_hostname', writer, '-CAfile', '../inputs/ca.pem', 'server.crt')


def database_bundle(state):
    private(state / 'pki', directory=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as tar:
        for name in DB_FILES:
            data = read(state / 'pki' / name).encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o600
            tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


# Re-evaluate the exact same pinned deployment for the NixOS system. The
# inventory has all role endpoints but intentionally lacks the SSH public key.
# The NixOS role roots each preflighted source. The package, not the
# provider output, supplies the public workload paths.
SYSTEM = '''
  let
    deployment = builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_SETTINGS"));
    f = builtins.getFlake (builtins.getEnv "HYDRA_FLAKE");
    supplied = builtins.getEnv "HYDRA_VM_WORKLOAD";
    workload = if supplied == "" then null else builtins.fromJSON supplied;
    g = f.lib.mkVmFleet { inherit deployment workload; };
    node = (g.applicationSystems // g.databaseSystems).${builtins.getEnv "HYDRA_HOST"};
  in assert g.summary == builtins.fromJSON (builtins.readFile (builtins.getEnv "HYDRA_EXPECTED"));
     node.config.system.build.toplevel
'''


def fresh_disk(root='/var/lib'):
    # Also reject a dangling link: a missing mount or broken pointer must
    # not be interpreted as an unused execution store or a new cluster.
    paths = ('hydra-fleet-install', 'hydra-secrets', 'patroni', 'postgresql', 'etcd', 'hydra-cloud', 'execution', 'staging')
    return ('for path in ' + ' '.join(f'{root}/{name}' for name in paths) +
            '; do test ! -e "$path" && test ! -L "$path" || exit 1; done')


def check_fresh(io, tx, name):
    target = tx.targets[name]
    if 'provider' in io.inventory:
        require(target == tx.inventory['hosts'][name]['ip'], 'wrong installation address')
    else:
        require(EC2_TARGET.fullmatch(target), 'invalid installation target')
    require(io.instance(name) == 'running', f"wrong {io.inventory.get('provider', 'EC2')} state: {name}")
    tx.run(name, fresh_disk())  # Also authenticates this host against its pinned key.


def stage(io, name):
    tx = io.db if name in io.inventory['databases'] else io
    deployment = read(Path(os.environ['HYDRA_SETTINGS']))
    public = decode(deployment)['ssh_public_key'].split()
    key = subprocess.check_output(['ssh-keygen', '-y', '-P', '', '-f', str(tx.state / 'identity')], text=True)
    require(matches(key.split()[:2], public[:2]), 'identity would not be authorized after switch')
    with tempfile.TemporaryDirectory(dir=io.state) as tmp:
        settings = Path(tmp) / 'deployment'
        settings.write_text(deployment)
        expected = Path(tmp) / 'summary'
        publish(expected, io.inventory)
        closure = subprocess.check_output(
            ['nix', '--extra-experimental-features', 'nix-command flakes', 'build', '--no-link', '--print-out-paths',
             '--no-write-lock-file', '--impure', '--expr', SYSTEM], text=True,
            env=dict(os.environ, HYDRA_SETTINGS=str(settings), HYDRA_HOST=name, HYDRA_EXPECTED=str(expected))).strip()
    require(re.fullmatch('/nix/store/[a-z0-9]{32}-nixos-system-[a-zA-Z0-9._+-]+', closure), 'unexpected closure')
    kind = io.inventory.get('provider', 'EC2')
    check_fresh(io, tx, name)
    paths = subprocess.check_output(['nix-store', '--query', '--requisites', closure], text=True).splitlines()
    require(closure in paths, 'incomplete closure')
    args = tx.ssh.command(tx.targets[name], 'nix-store --import >/dev/null', transfer=True)
    with subprocess.Popen(['nix-store', '--export', *paths], stdout=subprocess.PIPE) as source:
        subprocess.run(args, cwd=tx.state, stdin=source.stdout, check=True, timeout=3600)
    require(source.returncode == 0, 'export failed')
    tx.run(name, f'nix-store --check-validity {closure}')
    require(io.instance(name) == 'running', f'{kind} host changed during transfer')
    tx.run(name, fresh_disk())
    return closure


def switch(tx, name, closure):
    tx.run(name, f'nix-env -p /nix/var/nix/profiles/system --set {closure} && '
                 f'{closure}/bin/switch-to-configuration switch')
    require(tx.run(name, 'readlink -f /run/current-system') == closure, 'wrong active system')
    print(name, closure)


def install(io, name):
    io.operator.require_new()
    # No VM or database intent until the provisioner has the site's exact
    # source tree. Inventory/read-only recovery need only public identities.
    if 'workload' in io.inventory:
        workload = io.inventory['workload']
        sources = Path(workload['directory'])
        paths = [str(sources), *(workload['inputs'][lane] for lane in 'ab')]
        require(all((sources / f'{lane}.nix').resolve(strict=True) == Path(path)
                    for lane, path in zip('ab', paths[1:], strict=True)),
                'unexpected workload sources; restore the original workload-sources closure')
        subprocess.run(['nix-store', '--check-validity', *paths], check=True, timeout=30)
    if name != 'databases':
        require(name in io.inventory['hosts'], 'expected application host or databases (all three together)')
        switch(io, name, stage(io, name))
        io.describe(name)
        return

    members = sorted(io.inventory['databases'])
    require(members == ['db1', 'db2', 'db3'], 'expected a three-member database fleet')
    started = io.state / 'databases-started.json'
    require(not occupied(started), 'database installation already started; reconcile before continuing')
    for member in members:
        check_fresh(io, io.db, member)
    # Even an interrupted import can leave effects before any secrets exist.
    publish(started, io.inventory['databases'])
    closures = {member: stage(io, member) for member in members}
    # Earlier voters could have changed while later closures were in flight.
    for member in members:
        check_fresh(io, io.db, member)
    bundle = database_bundle(io.state)
    command = ('umask 077; mkdir /var/lib/hydra-secrets && '
               'tar --no-same-owner -xf - -C /var/lib/hydra-secrets')
    for member in members:
        args = io.db.ssh.command(io.db.targets[member], command, transfer=True)
        subprocess.run(args, cwd=io.db.state, input=bundle, check=True, timeout=90)
    for member in members:
        require(io.instance(member) == 'running', 'database changed before activation')
    # A synchronous first switch can wait forever for the other etcd voters.
    with ThreadPoolExecutor(max_workers=3) as pool:
        switches = [pool.submit(switch, io.db, member, closure) for member, closure in closures.items()]
        for job in switches:
            job.result()
