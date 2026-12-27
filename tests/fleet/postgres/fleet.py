"""The installed identities, rendered configuration and running services of one lab."""

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from runner import gateway_status, unique_fields

from .runtime import Lab, run, wait_for


def gateway_request(port, path, payload):
    data = None if payload is None else json.dumps(payload).encode()
    # Submitting a trigger is 202; looking it up is a read, also via POST.
    expected = gateway_status(path)
    req = Request(f'http://127.0.0.1:{port}{path}', data=data,
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=10) as resp:
        assert resp.status == expected, (path, resp.status)
        return json.load(resp, object_pairs_hook=unique_fields)


@dataclass(frozen=True, kw_only=True)
class Installation:
    lab: Lab
    sources: dict
    eval_ports: list[int]
    eval_cfg_paths: list[Path]
    authorities: list[str]
    receipt_a: dict
    receipt_b: dict
    desired: dict
    initial_state: dict
    record: dict

    @property
    def qa(self):
        return self.receipt_a['managedWarmQueue']

    @property
    def boot(self):
        return dict(receipt_a=self.receipt_a, receipt_b=self.receipt_b, authorities=self.authorities)

    @property
    def legacy(self):
        return self.boot | dict(sources=self.sources, safety_fingerprint=self.record['safety_fingerprint'])

    def refuse(self, expected, **overrides):
        try:
            self.lab.nix_cfg('installation', dict(self.desired, saved=self.record, live=self.initial_state) | overrides)
        except RuntimeError as e:
            assert expected in str(e), e
        else:
            raise AssertionError(f'accepted invalid installation: expected {expected}')


@dataclass(frozen=True, kw_only=True)
class Fleet:
    install: Installation
    configs: dict
    cfg_files: dict[str, Path]
    highs_port: int
    gw_port: int
    restricted: Path | None
    reconciler: str
    scheduler: str

    @property
    def lab(self):
        return self.install.lab

    def start_evaluator(self, i):
        return self.lab.spawn([self.lab.paths['evaluator'], '--serve-postgres', str(self.install.eval_cfg_paths[i]),
                               f'127.0.0.1:{self.install.eval_ports[i]}'], env=self.lab.evaluator_env)

    def gw_ready(self):
        try:
            with urlopen(f'http://127.0.0.1:{self.gw_port}/api/v1/ready', timeout=2) as reply:
                return reply.status == 200 and json.load(reply).get('ready') is True
        except Exception:
            return False

    def gateway(self, path, payload):
        return gateway_request(self.gw_port, path, payload)

    def wait_transferred(self, lane, tid):
        def step():
            run([self.reconciler, '--visit-roster', str(self.cfg_files[f'reconcile-{lane}.json'])])
            return run([self.reconciler, str(self.lab.work / f'receipt-{lane}.json'), tid]).strip() == 'transferred'
        wait_for(step, f'reconciler did not transfer {tid}')


@dataclass(frozen=True, kw_only=True)
class Services:
    eval_a: subprocess.Popen
    eval_b: subprocess.Popen
    gateway: subprocess.Popen

    @classmethod
    def start(cls, fleet: Fleet):
        lab = fleet.lab

        a, b = fleet.start_evaluator(0), fleet.start_evaluator(1)
        lab.spawn([lab.paths['highs'], f'127.0.0.1:{fleet.highs_port}'])
        gateway = lab.spawn([lab.paths['gateway'], str(fleet.cfg_files['gateway.json']), str(fleet.gw_port)])
        wait_for(fleet.gw_ready, 'portfolio web-gateway /api/v1/ready did not return 200')
        return cls(eval_a=a, eval_b=b, gateway=gateway)
