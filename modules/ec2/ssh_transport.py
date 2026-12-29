"""Pinned OpenSSH policy for the operator, forwards and closure transport."""
from pathlib import Path
import re


def _filename(path):
    # OpenSSH applies ssh_config parsing to -o options, including
    # token and environment expansion. Quote spaces, refuse reinterpretation.
    value = str(path)
    if any(c in value for c in '"\\%$\r\n\0'):
        raise ValueError('unsafe SSH configuration path')
    return f'"{value}"'


class SSH:
    def __init__(self, state, *, region, fixture=False, direct=False):
        self.state = state
        self.proxy = None
        if not (fixture or direct):
            if not isinstance(region, str) or not re.fullmatch(r'[a-z]+-[a-z-]+-[0-9]+', region):
                raise SystemExit('invalid region')
            self.proxy = (f'ProxyCommand=aws --region {region} ssm start-session --target %h '
                          '--document-name AWS-StartSSHSession --parameters portNumber=%p')

    def _argv(self, *, extended, absolute=False):
        # Ordinary invocations run in the private state directory. A per-pass
        # forward has its own cwd, so it needs absolute paths.
        directory = self.state.absolute() if absolute else Path()
        args = ['ssh', '-F', '/dev/null', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
                '-o', 'IdentityAgent=none', '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no',
                '-o', 'GlobalKnownHostsFile=/dev/null',
                '-o', 'UserKnownHostsFile=' + _filename(directory / 'known_hosts'),
                '-o', 'IdentityFile=' + _filename(directory / 'identity'),
                '-o', 'ControlMaster=no', '-o', 'ControlPath=none', '-o', 'ControlPersist=no']
        args += ['-o', 'ConnectTimeout=20', '-o', 'ServerAliveInterval=30'] if extended else ['-o', 'ConnectTimeout=15']
        if self.proxy:
            args.extend(['-o', self.proxy])
        return args

    def command(self, target, command, *, transfer=False):
        return [*self._argv(extended=transfer), '-T', 'root@' + target, command]

    def postgres_forward(self, target, route, port, *, signal_ready=False):
        args = self._argv(extended=True, absolute=signal_ready)
        args.extend(['-N', '-o', 'ExitOnForwardFailure=yes'])
        if signal_ready:
            # OpenSSH runs LocalCommand after authentication and forwarding
            # setup. A listener on the selected port alone is not evidence.
            args.extend(['-o', 'PermitLocalCommand=yes', '-o', 'LocalCommand=touch ./ready'])
        return [*args, '-L', f'127.0.0.1:{port}:{route}:5432', 'root@' + target]
