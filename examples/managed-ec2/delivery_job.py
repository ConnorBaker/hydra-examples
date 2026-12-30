"""One managed job = one bounded batch. No invocation or credential overrides."""
import logging
import os
import ssl
import sys
import urllib.request


def start():
    if len(sys.argv) != 1:
        raise ValueError('unexpected arguments')
    # Do not carry proxy, emulator or default-credential overrides into SDK
    # imports or the HTTP opener. Only Container Apps supplies these two values.
    raw = os.environ['DELIVERY_JSON']
    pem = os.environ.get('GATEWAY_CA_PEM')
    endpoint = os.environ.get('IDENTITY_ENDPOINT')
    header = os.environ.get('IDENTITY_HEADER')
    os.environ.clear()
    os.environ['SSL_CERT_FILE'] = '/etc/ssl/certs/ca-bundle.crt'
    import cloud_delivery
    import grouped

    if grouped.decode(raw)['provider'] == 'azure':
        if not endpoint or not header:
            raise ValueError('missing Container Apps identity')
        os.environ.update(IDENTITY_ENDPOINT=endpoint, IDENTITY_HEADER=header)
    if pem is not None:
        if not pem.strip():
            raise ValueError('empty gateway CA')
        context = ssl.create_default_context(cadata=pem)
        grouped.OPENER = urllib.request.build_opener(grouped.RejectRedirects(), grouped.ReceiptHandler(context=context))
    cloud_delivery.run(raw)


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        start()
    except Exception as error:
        sys.exit(f'Unconfirmed delivery ({type(error).__name__})')
