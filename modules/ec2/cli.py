"""Argument grammar for grouped EC2 deployments. No inventory or state access."""
import argparse
from pathlib import Path
import sys
from textwrap import shorten


CLOUD_PROFILES = ('azure/managed', 'azure/nixos-ha', 'gcp/managed', 'gcp/nixos-ha')
COMMON = ('bootstrap', 'prepare', 'resume-prepare', 'configure', 'finalize', 'preflight',
          'activate', 'reinstall', 'restore-controllers', 'restore-services')
CHECKS = ('checkpoint', 'verify', 'verify-released', 'verify-settled')
CAPACITY = ('track', 'capacity', 'audit', 'scale', 'watch', 'replica')
FLEET = (*COMMON, *CHECKS, 'first-start', 'admissions', 'canary', 'credentials', 'grants',
         *CAPACITY, 'forward', 'install', 'check-loss')


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        hint = f'{self.description}\n' if self.description else ''
        self.exit(2, f'Usage: {self.prog} --help\n{shorten(message, width=110)}\n{hint}')


def add_actions(parser, *, fixture=False, capacity=True):
    parser.add_argument('state', type=Path)
    actions = parser.add_subparsers(required=True, dest='action')
    for name in (*COMMON, *CHECKS) if fixture else FLEET:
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
        elif fixture and name in CHECKS:
            action.add_argument('--controller', action='append', help='pinned controller')


def parse(parser, argv):
    # The shell forwards these operands unchanged. Do not let a separator
    # shift the profile, file or state, or turn an empty path into Path('.').
    if '--' in argv or '' in argv:
        parser.error('expected nonempty arguments without an option separator')
    args = parser.parse_args(argv)
    if isinstance(getattr(args, 'controller', None), list):
        if len(args.controller) != 1 or not args.controller[0] or args.controller[0].startswith('--'):
            parser.error('expected one controller')
        args.controller = args.controller[0]
    return args


def parse_operator(argv=None):
    # The package fixes the transport before any caller-supplied arguments.
    argv = sys.argv[1:] if argv is None else argv
    parser = Parser(prog='hydra-fleet-operator')
    parser.add_argument('transport', choices=('ec2', 'fixture'), help=argparse.SUPPRESS)
    add_actions(parser, fixture=argv[:1] == ['fixture'])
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
    fleet.add_argument('file')
    add_actions(fleet, capacity=profile in ('managed-ec2', 'azure/managed', 'gcp/managed'))
    args = parse(parser, argv)
    if getattr(args, 'action', None) == 'check-loss' and args.profile not in CLOUD_PROFILES:
        parser.error('check-loss requires Azure or GCE; use check-ec2-termination for EC2')
    return args


if __name__ == '__main__':
    parse_deploy(sys.argv[1:])
