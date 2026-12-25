"""Verify one response from the credential-free demo image before bootstrap."""
import json
import re
import sys


def unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate source field')
    return value


def validate(raw, args):
    reply = json.loads(raw, object_pairs_hook=unique)
    source = reply['sources']['a']['source']
    match = re.fullmatch(r'(/nix/store/[0-9abcdfghijklmnpqrsvwxyz]{32}-hydra-fleet-jobs)/a\.nix', source)
    if not match:
        raise ValueError('unexpected demo source path')
    expected = {lane: {'source': f'{match[1]}/{lane}.nix', 'evaluationArgs': args} for lane in 'ab'}
    if reply != {'registration': 'registration-v2', 'sources': expected}:
        raise ValueError('different image, demo source or evaluation policy')
    return expected


if __name__ == '__main__':
    try:
        print(json.dumps(validate(sys.stdin.read(), json.loads(sys.argv[1]))))
    except (KeyError, TypeError, ValueError):
        raise SystemExit('Invalid registration-v2 source manifest') from None
