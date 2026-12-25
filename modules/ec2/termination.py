"""Read-only preflight for a lost, charged EC2 worker. Never replan here."""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session

from host_identity import check_admission, check_binding, require, unique_object


def confirmed_instance(ec2, binding):
    require(ec2.meta.region_name == binding["region"], "wrong EC2 region")
    response = ec2.describe_instances(InstanceIds=[binding["instanceId"]])
    meta = response["ResponseMetadata"]
    require(meta["HTTPStatusCode"] == 200 and meta["RequestId"] and not response.get("NextToken"),
            "incomplete EC2 response")
    reservations = response["Reservations"]
    require(len(reservations) == 1 and reservations[0]["OwnerId"] == binding["account"],
            "missing, ambiguous or wrong EC2 reservation owner")
    instances = reservations[0]["Instances"]
    require(len(instances) == 1 and instances[0]["InstanceId"] == binding["instanceId"],
            "missing, ambiguous or wrong EC2 instance")
    state = instances[0]["State"]
    # EC2 reserves the high byte of the state code for internal use.
    code = state["Code"]
    require(state["Name"] == "terminated" and type(code) is int and 0 <= code <= 65535 and code & 0xff == 48,
            "EC2 termination not confirmed")
    return {"state": "terminated", "requestId": meta["RequestId"],
            **{k: binding[k] for k in ("account", "region", "instanceId")}}


def observe(ec2, binding):
    return confirmed_instance(ec2, binding) | {k: binding[k] for k in ("claimant", "invocation")}


def main():
    parser = argparse.ArgumentParser(prog="check-ec2-termination", description=__doc__ + " Pipe a fresh inspect-managed-host-group report to stdin.")
    parser.add_argument("binding", type=Path, help="trusted admission record")
    args = parser.parse_args()
    try:
        with args.binding.open() as f:
            binding = json.load(f, object_pairs_hook=unique_object)
        check_binding(binding, json.load(sys.stdin, object_pairs_hook=unique_object))
        config = Config(ignore_configured_endpoint_urls=True, connect_timeout=5, read_timeout=10,
                        retries={"total_max_attempts": 2})
        with closing(get_session().create_client("ec2", region_name=binding["region"], config=config)) as ec2:
            observation = observe(ec2, binding)
        print(json.dumps(observation))
    except (ValueError, KeyError, TypeError, BotoCoreError, ClientError, OSError) as error:
        # Do not print responses or the admission record on failure.
        reason = str(error) if type(error) is ValueError else type(error).__name__
        parser.exit(1, f"Termination unconfirmed: {reason}\n")


if __name__ == "__main__":
    main()
