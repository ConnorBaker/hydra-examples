"""Offline checks of native pull/settlement around the shared grouped handler."""
import io
import json
import logging
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import cloud_delivery
import delivery_job
import grouped
from test_delivery_handler import CATALOG, JOBSETS, WIRE, receipt, response, trigger


AZURE = dict(provider="azure", hostname="hydra.example.invalid", history=WIRE,
             endpoint="demo.servicebus.windows.net", receiver="ce9d849b-38f0-4396-876d-e3730b580012", source="triggers")
GCP = dict(AZURE, provider="gcp", endpoint="demo-project", receiver="receiver@demo-project.iam.gserviceaccount.com",
           source="projects/demo-project/subscriptions/triggers")
BODY = trigger("one", force=True).encode() + b"\n"


def run(config, **changes):
    cloud_delivery.run(json.dumps(config | changes))


def pubsub(ack_id, data=BODY):
    return SimpleNamespace(ack_id=ack_id, message=SimpleNamespace(data=data))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enterContext(patch("socket.getaddrinfo", return_value=[(None, ("10.0.0.7", 443))]))
        self.send = self.enterContext(patch.object(grouped.OPENER, "open"))
        self.deliver = self.enterContext(patch.object(grouped, "deliver", wraps=grouped.deliver))
        self.identity, self.bus, self.auth, self.transport, self.cloud = (MagicMock() for _ in range(5))
        self.enterContext(patch.dict(sys.modules, {
            "azure.identity": self.identity, "azure.servicebus": self.bus,
            "azure.servicebus.amqp": SimpleNamespace(AmqpMessageBodyType=SimpleNamespace(DATA="data")),
            "google.auth": self.auth, "google.auth.transport.requests": self.transport, "google.cloud": self.cloud,
        }))
        self.client = self.bus.ServiceBusClient.return_value.__enter__.return_value
        self.queue = self.client.get_queue_receiver.return_value.__enter__.return_value
        self.account = self.auth.compute_engine.Credentials.return_value
        self.account.service_account_email = GCP["receiver"]
        self.subscriber = self.cloud.pubsub_v1.SubscriberClient
        self.subscription = self.subscriber.return_value.__enter__.return_value

    def test_service_bus_peek_lock_settles_only_after_matching_receipt(self):
        first = SimpleNamespace(body_type="data", body=iter([BODY[:45], BODY[45:]]))
        other = SimpleNamespace(body_type="value", body=BODY)
        last = SimpleNamespace(body_type="data", body=trigger("two", lane="b").encode())
        self.queue.receive_messages.return_value = [first, other, last]
        self.send.side_effect = [receipt(7), receipt(8)]  # second receipt outside lane b
        self.assertRaises(RuntimeError, run, AZURE)
        self.identity.ManagedIdentityCredential.assert_called_once_with(client_id=AZURE["receiver"])
        credential = self.identity.ManagedIdentityCredential.return_value.__enter__.return_value
        self.bus.ServiceBusClient.assert_called_once_with(AZURE["endpoint"], credential, retry_total=0)
        self.client.get_queue_receiver.assert_called_once_with(queue_name="triggers",
                                                               receive_mode=self.bus.ServiceBusReceiveMode.PEEK_LOCK)
        self.queue.receive_messages.assert_called_once_with(max_message_count=3, max_wait_time=5)
        self.assertEqual(self.deliver.call_args_list, [call({"body": raw}, JOBSETS, WIRE) for raw in (BODY, last.body)])
        self.queue.complete_message.assert_called_once_with(first)
        self.assertEqual(self.queue.abandon_message.call_args_list, [call(other), call(last)])
        self.subscriber.assert_not_called()

    def test_pubsub_preserves_individual_failures_for_deadline_redelivery(self):
        source = GCP["source"]
        self.subscription.pull.return_value.received_messages = [
            pubsub("foreign", BODY.replace(WIRE.encode(), b"c" * 64)), pubsub("bad"), pubsub("good"),
        ]
        self.send.side_effect = [response(b'{"accepted":true,"durable":false}'), receipt(1)]
        self.assertRaises(RuntimeError, run, GCP)
        self.account.refresh.assert_called_once_with(self.transport.Request.return_value)
        self.subscriber.assert_called_once_with(credentials=self.account)
        self.subscription.pull.assert_called_once_with(subscription=source, max_messages=3, retry=None, timeout=60)
        self.subscription.acknowledge.assert_called_once_with(subscription=source, ack_ids=["good"], retry=None, timeout=5)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.deliver.call_args, call({"body": BODY}, JOBSETS, WIRE))
        self.assertEqual(self.send.call_args.args[0].full_url, JOBSETS + "/a/trigger")
        self.bus.ServiceBusClient.assert_not_called()

    @patch("runner.PROJECT", "catalog")
    @patch.dict(sys.modules)
    def test_pull_and_managed_job_use_packaged_project(self):
        # Import as a fresh process with the custom runner, not the stock module cached above.
        del sys.modules["cloud_delivery"]
        import cloud_delivery as custom

        first = SimpleNamespace(body_type="data", body=BODY)
        self.queue.receive_messages.return_value = [first]
        self.subscription.pull.return_value.received_messages = [pubsub("second", trigger("two", lane="b").encode())]
        self.send.side_effect = [receipt(1), receipt(1001)]
        with patch.dict(os.environ, DELIVERY_JSON=json.dumps(GCP), PROJECT="other", JOBSETS=JOBSETS, clear=True):
            custom.run(json.dumps(AZURE))
            with patch.object(sys, "argv", ["cloud-delivery-job"]):
                delivery_job.start()
        self.assertEqual([c.args[0].full_url for c in self.send.call_args_list],
                         [CATALOG + "/a/trigger", CATALOG + "/b/trigger"])
        self.queue.complete_message.assert_called_once_with(first)
        self.subscription.acknowledge.assert_called_once_with(subscription=GCP["source"], ack_ids=["second"],
                                                             retry=None, timeout=5)

    def test_pubsub_acknowledgement_loss_is_not_success(self):
        self.subscription.pull.return_value.received_messages = [pubsub("uncertain")]
        self.send.return_value = receipt(7)
        self.subscription.acknowledge.side_effect = TimeoutError()
        self.assertRaises(TimeoutError, run, GCP)
        self.subscription.pull.assert_called_once()
        self.subscription.acknowledge.assert_called_once()
        self.send.assert_called_once()

    def test_empty_pulls_do_not_settle(self):
        self.queue.receive_messages.return_value = []
        self.subscription.pull.return_value.received_messages = []
        for config in (AZURE, GCP):
            run(config)
        self.send.assert_not_called()
        self.queue.complete_message.assert_not_called()
        self.subscription.acknowledge.assert_not_called()

    def test_lost_completion_and_tls_error_retry_the_same_intent(self):
        message = SimpleNamespace(body_type="data", body=BODY)
        self.queue.receive_messages.return_value = [message]
        self.send.side_effect = [receipt(17, replayed=False), OSError("TLS failure"), receipt(17)]
        self.queue.complete_message.side_effect = [TimeoutError(), None]
        self.assertRaises(TimeoutError, run, AZURE)
        self.queue.abandon_message.assert_not_called()
        self.assertRaises(RuntimeError, run, AZURE)
        self.queue.abandon_message.assert_called_once_with(message)
        run(AZURE)
        self.assertEqual(self.queue.complete_message.call_count, 2)
        self.assertEqual(self.deliver.call_args_list, [call({"body": BODY}, JOBSETS, WIRE)] * 3)
        self.assertEqual(len({c.args[0].data for c in self.send.call_args_list}), 1)

    @patch.object(sys, 'argv', ['cloud-delivery-job'])
    def test_managed_job_drops_ambient_credentials_and_requires_azure_pair(self):
        self.queue.receive_messages.return_value = []
        self.subscription.pull.return_value.received_messages = []
        ambient = dict(HTTPS_PROXY='invalid', PUBSUB_EMULATOR_HOST='invalid', GOOGLE_APPLICATION_CREDENTIALS='bad')
        for provider in (AZURE, GCP):
            with patch.dict(os.environ, ambient | {'DELIVERY_JSON': json.dumps(provider)}, clear=True):
                if provider is AZURE:
                    self.assertRaises(ValueError, delivery_job.start)
                    self.dns.assert_not_called()
                    os.environ['DELIVERY_JSON'] = json.dumps(provider)
                os.environ.update(IDENTITY_ENDPOINT='injected', IDENTITY_HEADER='fixture')
                delivery_job.start()
                self.assertEqual(set(os.environ), {'SSL_CERT_FILE'} | (
                    {'IDENTITY_ENDPOINT', 'IDENTITY_HEADER'} if provider is AZURE else set()))
        self.queue.receive_messages.assert_called_once()
        self.subscription.pull.assert_called_once()
        with patch.dict(os.environ, DELIVERY_JSON=json.dumps(GCP), GATEWAY_CA_PEM='invalid'):
            self.assertRaises(delivery_job.ssl.SSLError, delivery_job.start)
        for empty in ('', '  '):
            with patch.dict(os.environ, DELIVERY_JSON=json.dumps(GCP), GATEWAY_CA_PEM=empty):
                self.assertRaises(ValueError, delivery_job.start)
        self.subscription.pull.assert_called_once()
        # Use a public test trust anchor from the environment, never a broker credential.
        import ssl
        from pathlib import Path
        bundle = Path(ssl.get_default_verify_paths().cafile or '/missing')
        if bundle.is_file():
            anchor = bundle.read_text().split('-----BEGIN CERTIFICATE-----', 1)[1].split('-----END CERTIFICATE-----', 1)[0]
            pem = f'-----BEGIN CERTIFICATE-----{anchor}-----END CERTIFICATE-----\n'
            with (patch.dict(os.environ, DELIVERY_JSON=json.dumps(GCP), GATEWAY_CA_PEM=pem),
                  patch.object(grouped, 'OPENER')):
                delivery_job.start()
                handlers = [h for h in grouped.OPENER.handlers if isinstance(h, grouped.ReceiptHandler)]
                self.assertEqual(len(handlers), 1)
                self.assertEqual(handlers[0]._context.cert_store_stats()['x509'], 1)
            self.assertEqual(self.subscription.pull.call_count, 2)

    def test_partitioned_namespace(self):
        endpoint = 'demo.z12.servicebus.azure.net'
        self.queue.receive_messages.return_value = []
        run(AZURE, endpoint=endpoint)
        self.assertEqual(self.bus.ServiceBusClient.call_args.args[0], endpoint)
        for name in (endpoint + '.wrong', 'demo.servicebus.azure.net', 'demo.zo.servicebus.azure.net'):
            self.assertRaises(ValueError, run, AZURE, endpoint=name)
        self.bus.ServiceBusClient.assert_called_once()

    def test_disabled_or_untrusted_binding_before_dns_or_credentials(self):
        invalid = [None, {}, dict(AZURE, key="secret"), dict(AZURE, provider="other"), dict(AZURE, history="A" * 64),
                   dict(AZURE, hostname="evil.invalid#gateway"), dict(AZURE, hostname="127.0.0.1"),
                   dict(AZURE, endpoint="demo.servicebus.windows.net.attacker"), dict(AZURE, receiver="default"),
                   dict(AZURE, source="queue/$DeadLetterQueue"), dict(GCP, receiver="receiver@other.iam.gserviceaccount.com"),
                   dict(GCP, endpoint="evil.example.invalid"), dict(GCP, source="projects/other/subscriptions/triggers"),
                   dict(AZURE, project="demo"), dict(GCP, workload={"project": "catalog"})]
        for raw in [*map(json.dumps, invalid), json.dumps(GCP)[:-1] + ', "provider": "gcp"}']:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                cloud_delivery.run(raw)
        self.dns.assert_not_called()
        self.identity.ManagedIdentityCredential.assert_not_called()
        self.auth.compute_engine.Credentials.assert_not_called()

    def test_all_gateway_addresses_must_be_private(self):
        for address in ("127.0.0.1", "169.254.169.254", "8.8.8.8", "::1"):
            self.dns.return_value = [(None, ("10.1.1.1", 443)), (None, (address, 443))]
            self.assertRaises(ValueError, run, GCP)
        self.account.refresh.assert_not_called()

    def test_wrong_attached_identity_and_provider_failure_do_not_submit(self):
        self.account.service_account_email = "other@demo-project.iam.gserviceaccount.com"
        self.assertRaises(ValueError, run, GCP)
        self.subscriber.assert_not_called()
        self.addCleanup(logging.disable, logging.root.manager.disable)
        self.queue.receive_messages.side_effect = PermissionError("private provider diagnostic")
        with (patch("argparse.ArgumentParser.parse_args") as parse, patch("sys.stderr", new_callable=io.StringIO) as log,
              self.assertRaises(SystemExit) as exit_status):
            parse.return_value.file.read_bytes.return_value = json.dumps(AZURE).encode()
            cloud_delivery.main()
        self.assertEqual(exit_status.exception.code, 1)
        self.assertEqual(log.getvalue(), "cloud-delivery: unconfirmed (PermissionError)\n")
        self.send.assert_not_called()
        self.queue.complete_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
