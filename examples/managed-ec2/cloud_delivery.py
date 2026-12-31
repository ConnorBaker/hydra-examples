"""Pull one batch for a reviewed, enabled grouped installation."""
import argparse
import logging
import re
import socket
from ipaddress import ip_address, ip_network
from pathlib import Path
from uuid import UUID

import grouped
from runner import PROJECT


FIELDS = {"provider", "hostname", "history", "endpoint", "receiver", "source"}
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
GCP_PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
PRIVATE = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def process(config, messages, body, acknowledge, abandon=None):
    base = f"https://{config['hostname']}/api/v1/jobsets/{PROJECT}"
    failed = False
    for message in messages:
        try:
            grouped.deliver({"body": body(message)}, base, config["history"])
        except Exception:
            failed = True
            if abandon:
                abandon(message)
        else:
            # Never abandon after an uncertain acknowledgement. Let the broker retry.
            acknowledge(message)
    if failed:
        raise RuntimeError("unconfirmed delivery")


def azure(config, limit):
    from azure.identity import ManagedIdentityCredential
    from azure.servicebus import ServiceBusClient, ServiceBusReceiveMode
    from azure.servicebus.amqp import AmqpMessageBodyType

    def body(message):
        if message.body_type != AmqpMessageBodyType.DATA:
            raise ValueError("expected AMQP data")
        data = message.body
        return data if isinstance(data, bytes) else b"".join(data)

    with (
        ManagedIdentityCredential(client_id=config["receiver"]) as credential,
        ServiceBusClient(config["endpoint"], credential, retry_total=0) as bus,
        bus.get_queue_receiver(queue_name=config["source"], receive_mode=ServiceBusReceiveMode.PEEK_LOCK) as queue,
    ):
        messages = queue.receive_messages(max_message_count=limit, max_wait_time=5)
        process(config, messages, body, queue.complete_message, queue.abandon_message)


def gcp(config, limit):
    from google.auth import compute_engine
    from google.auth.transport.requests import Request
    from google.cloud import pubsub_v1

    # Compute Engine issues tokens for the VM's default attached account.
    credential = compute_engine.Credentials(scopes=["https://www.googleapis.com/auth/pubsub"])
    credential.refresh(Request())
    if credential.service_account_email != config["receiver"]:
        raise ValueError("wrong attached identity")
    source = config["source"]
    with pubsub_v1.SubscriberClient(credentials=credential) as client:
        def acknowledge(message):
            client.acknowledge(subscription=source, ack_ids=[message.ack_id], retry=None, timeout=5)

        result = client.pull(subscription=source, max_messages=limit, retry=None, timeout=60)
        process(config, result.received_messages, lambda m: m.message.data, acknowledge)


def run(raw):
    config = grouped.decode(raw)
    if not isinstance(config, dict) or set(config) != FIELDS or not all(isinstance(v, str) for v in config.values()):
        raise ValueError("disabled or invalid delivery file")
    host = config["hostname"]
    if (not re.fullmatch("[0-9a-f]{64}", config["history"]) or len(host) > 253
            or not re.fullmatch(rf"(?:{LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?", host)):
        raise ValueError("invalid gateway or history")
    endpoint, receiver, source = config["endpoint"], config["receiver"], config["source"]
    if config["provider"] == "azure":
        if (not re.fullmatch(rf"{LABEL}\.(?:servicebus\.windows|z[0-9]+\.servicebus\.azure)\.net", endpoint)
                or str(UUID(receiver)) != receiver or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,259}", source)):
            raise ValueError("invalid Service Bus binding")
        pull = azure
    elif config["provider"] == "gcp":
        if (not re.fullmatch(GCP_PROJECT, endpoint)
                or not re.fullmatch(rf"{GCP_PROJECT}@{endpoint}\.iam\.gserviceaccount\.com", receiver)
                or not re.fullmatch(rf"projects/{endpoint}/subscriptions/[a-zA-Z][a-zA-Z0-9._~+-]{{2,254}}", source)):
            raise ValueError("invalid Pub/Sub binding")
        pull = gcp
    else:
        raise ValueError("unknown provider")

    # Preflight only: enforce private routing with the host's egress policy too.
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or not all(any(ip_address(addr[0]) in net for net in PRIVATE) for *_, addr in addresses):
        raise ValueError("expected private gateway addresses")
    policy = grouped.decode(Path(__file__).with_name("queue-policy.json").read_bytes())
    pull(config, policy["batchSize"])


def main():
    parser = argparse.ArgumentParser(prog="cloud-delivery", description=__doc__)
    parser.add_argument("file", type=Path, metavar="FILE", help="reviewed JSON delivery output")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)  # Never forward SDK diagnostics or message contents.
    try:
        run(args.file.read_bytes())
    except Exception as error:
        parser.exit(1, f"cloud-delivery: unconfirmed ({type(error).__name__})\n")


if __name__ == "__main__":
    main()
