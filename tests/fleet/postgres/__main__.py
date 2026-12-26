"""Nix supplies immutable inputs and two paths in the disposable sandbox."""

import os
import sys
from functools import partial
from pathlib import Path

import fixture

from .driver import scenario


def main(filename: str, service_file: str, work: str):
    # Do not leak test modules into the packaged clients or nested history run.
    os.environ.pop('PYTHONPATH', None)
    return fixture.run(partial(scenario, service_file=service_file, work=Path(work)), filename)


if __name__ == '__main__':
    raise SystemExit(main(*sys.argv[1:]))
