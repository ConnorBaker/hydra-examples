"""Publish selected Nix outputs before returning Hydra's original build report."""

import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from urllib.parse import quote


STORE_PATH = re.compile(r"/nix/store/[0123456789abcdfghijklmnpqrsvwxyz]{32}-[A-Za-z0-9+._?=-]+")
MAX_REQUEST = 64 * 1024
NIX_FEATURE = ("--extra-experimental-features", "nix-command")
# A cached .narinfo can outlive the object or its signature in the destination.
FRESH_CACHE = ("--option", "narinfo-cache-positive-ttl", "0", "--option", "narinfo-cache-negative-ttl", "0")


def build_store(arguments):
    """Recognize the global options used by Hydra's direct and managed clients."""
    store = None
    args = list(arguments)
    widths = {"--store": 2, "--extra-experimental-features": 2, "--option": 3}
    while args and (width := widths.get(args[0])):
        if len(args) < width:
            raise ValueError("Incomplete Nix global option")
        if args[0] == "--store":
            store = args[1]
        args = args[width:]
    if not args or args[0] != "build":
        if args and args[0].startswith("-") and "build" in args:
            raise ValueError("Unexpected Hydra Nix build invocation")
        return None
    if not store or "--json" not in args:
        raise ValueError("Expected a JSON build with an explicit source store")
    return store


def validate_paths(paths):
    if not isinstance(paths, list) or not paths or not all(
        isinstance(path, str) and STORE_PATH.fullmatch(path) for path in paths
    ):
        raise ValueError("Expected selected Nix store output paths")
    return list(dict.fromkeys(paths))


def build_outputs(report):
    entries = json.loads(report)
    if not isinstance(entries, list) or not entries:
        raise ValueError("Expected a nonempty Nix build report")
    paths = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("outputs"), dict) or not entry["outputs"]:
            raise ValueError("Nix build report did not name its outputs")
        paths.extend(entry["outputs"].values())
    return validate_paths(paths)


def copy_outputs(nix, source, cache, key, paths):
    with key.open("rb") as secret:
        public = subprocess.run(
            [nix, *NIX_FEATURE, "key", "convert-secret-to-public"],
            stdin=secret, stdout=subprocess.PIPE, text=True, check=True,
        ).stdout.strip()
    delimiter = "&" if "?" in cache else "?"
    signed_cache = f"{cache}{delimiter}secret-key={quote(str(key), safe='/')}"
    subprocess.run(
        [nix, *NIX_FEATURE, *FRESH_CACHE, "copy", "--from", source, "--to", signed_cache, "--", *paths],
        stdout=sys.stderr, check=True,
    )
    # A pre-existing cache entry can cause `nix copy` to skip the path. Check
    # that the selected outputs are signed by this cache's key before success.
    subprocess.run(
        [nix, *NIX_FEATURE, *FRESH_CACHE, "store", "verify", "--store", cache, "--option", "trusted-public-keys", public,
         "--no-contents", "--sigs-needed", "1", "--", *paths],
        stdout=sys.stderr, check=True,
    )


def request_publication(address, paths):
    request = json.dumps(paths).encode() + b"\n"
    if len(request) > MAX_REQUEST:
        raise ValueError("Publication request exceeds the socket limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(address)
        connection.sendall(request)
        with connection.makefile("rb") as reply:
            if reply.readline(16) != b"ok\n":
                raise RuntimeError("Local cache publisher did not acknowledge the upload")


def run_build(args):
    command = args.command[1:]  # argparse retains the wrapper's `--` separator.
    store = build_store(command)
    if store is None:
        os.execv(args.nix, [args.nix, *command])
    result = subprocess.run([args.nix, *command], stdout=subprocess.PIPE)
    if result.returncode:
        return result.returncode if result.returncode > 0 else 128 - result.returncode
    outputs = build_outputs(result.stdout)
    if args.socket:
        request_publication(args.socket, outputs)
    else:
        copy_outputs(args.nix, store, os.environ["HYDRA_BINARY_CACHE"], args.signing_key, outputs)
    sys.stdout.buffer.write(result.stdout)
    return 0


def serve_connection(nix, cache):
    request = sys.stdin.buffer.readline(MAX_REQUEST + 1)
    if len(request) > MAX_REQUEST or not request.endswith(b"\n"):
        raise ValueError("Incomplete or oversized local publication request")
    key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "signing-key"
    copy_outputs(nix, "daemon", cache, key, validate_paths(json.loads(request)))
    sys.stdout.buffer.write(b"ok\n")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nix", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("build")
    publication = build.add_mutually_exclusive_group(required=True)
    publication.add_argument("--socket")
    publication.add_argument("--signing-key", type=Path)
    build.add_argument("command", nargs=argparse.REMAINDER)
    serve = commands.add_parser("serve")
    serve.add_argument("--cache", required=True)
    args = parser.parse_args()
    try:
        if args.action == "serve":
            return serve_connection(args.nix, args.cache)
        if not args.command or args.command[0] != "--":
            parser.error("Supply the Nix arguments after --")
        return run_build(args)
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Hydra cache publication: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
