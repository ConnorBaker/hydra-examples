"""Argument grammar for grouped EC2 deployments. No inventory or state access."""
import argparse
from pathlib import Path
import re
import sys
from textwrap import shorten


CLOUD_PROFILES = ('azure/managed', 'azure/nixos-ha', 'gcp/managed', 'gcp/nixos-ha')
COMMON = ('bootstrap', 'prepare', 'resume-prepare', 'configure', 'finalize', 'preflight',
          'activate', 'reinstall', 'restore-controllers', 'restore-services')
CHECKS = ('checkpoint', 'verify', 'verify-released', 'verify-settled')
CAPACITY = ('track', 'capacity', 'audit', 'scale', 'watch', 'replica')
FLEET = (*COMMON, *CHECKS, 'first-start', 'admissions', 'canary', 'credentials', 'grants',
         *CAPACITY, 'forward', 'install', 'check-loss')
STATIC = (*COMMON, *CHECKS, 'admission', 'register-initial')


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        hint = f'{self.description}\n' if self.description else ''
        self.exit(2, f'Usage: {self.prog} --help\n{shorten(message, width=110)}\n{hint}')


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f'expected at most one {option_string}')
        if not values or values.startswith('--'):
            parser.error(f'expected a value for {option_string}')
        setattr(namespace, self.dest, values)


def add_actions(parser, kind, *, fixture=False, capacity=True):
    parser.add_argument('state', type=Path)
    actions = parser.add_subparsers(required=True, dest='action')
    if kind == 'fleet':
        for name in FLEET:
            if not capacity and name in CAPACITY:
                continue
            action = actions.add_parser(name)
            if name == 'forward':
                action.add_argument('controller')
            elif name == 'install':
                action.add_argument('host')
            elif name == 'check-loss':
                action.add_argument('binding', type=Path, help='saved worker admission (Azure or GCE)')
                action.add_argument('evidence', type=Path, help='independently authenticated deletion evidence')
            elif name == 'replica':
                action.add_argument('destination', type=Path)
    else:
        parser.set_defaults(controller=None, worker=None, invocation=None)
        for name in STATIC:
            worker_action = name in ('admission', 'register-initial')
            if fixture and worker_action:
                continue
            action = actions.add_parser(name)
            if name not in COMMON:
                action.add_argument('--controller', action=Once, help='pinned controller')
            if worker_action:
                action.add_argument('--worker', action=Once, required=True)
            if name == 'register-initial':
                action.add_argument('--invocation', action=Once, required=True,
                                    help='independently verified systemd InvocationID')


def parse(parser, argv):
    # The shell forwards these operands unchanged. Do not let a separator
    # shift the profile, file or state, or turn an empty path into Path('.').
    if '--' in argv or '' in argv:
        parser.error('expected nonempty arguments without an option separator')
    args = parser.parse_args(argv)
    if getattr(args, 'invocation', None) and not re.fullmatch('[a-f0-9]{32}', args.invocation):
        parser.error('supply the exact systemd invocation for first registration')
    return args


def parse_operator(kind, argv=None):
    parser = Parser(prog=f'hydra-{kind}-operator')
    # The package supplies the transport, not the caller.
    argv = sys.argv[1:] if argv is None else argv
    transports = ('ec2', 'fixture') if kind == 'static' else ('ec2',)
    parser.add_argument('transport', choices=transports, help=argparse.SUPPRESS)
    add_actions(parser, kind, fixture=bool(argv) and argv[0] == 'fixture')
    return parse(parser, argv)


def parse_deploy(argv):
    parser = Parser(prog='nix run .#deploy-ec2 --',
                    description='Use fleet FILE STATE ACTION for grouped deployments. See docs/ec2.md.')
    profiles = ('nixos-ha', 'managed-ec2', *CLOUD_PROFILES)
    parser.add_argument('profile', choices=profiles)
    profile = argv[0] if argv and argv[0] in profiles else None
    commands = parser.add_subparsers(required=True, dest='command')
    commands.add_parser('inventory', help='validate a grouped deployment JSON file').add_argument('file')
    fleet = commands.add_parser('fleet', prog=f'{parser.prog} {profile} fleet', help='distributed grouped operator')
    static = commands.add_parser('static', prog=f'{parser.prog} nixos-ha static',
                                 help='experimental: already booted nixos-ha roles with two evaluators')
    for kind, command in [('fleet', fleet), ('static', static)]:
        command.add_argument('file')
        add_actions(command, kind, capacity=profile in ('managed-ec2', 'azure/managed', 'gcp/managed'))
    args = parse(parser, argv)
    if getattr(args, 'action', None) == 'check-loss' and args.profile not in CLOUD_PROFILES:
        parser.error('check-loss requires Azure or GCE; use check-ec2-termination for EC2')
    if args.command == 'static' and args.profile != 'nixos-ha':
        parser.error('static requires nixos-ha; use fleet for managed-ec2')
    return args


if __name__ == '__main__':
    parse_deploy(sys.argv[1:])
