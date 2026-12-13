"""What the user is told when the API cannot be reached, so they know what to fix."""
import ssl

import httpx
import pytest

from byterun import ByteRun
from byterun.errors import ConnectionFailedError

from conftest import KEY

RESOLVE = "POST /api/agent/projects/resolve"


def certificate_not_trusted():
    """The chain httpx raises for a certificate the machine does not trust (a company proxy that inspects TLS)."""
    error = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")
    error.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate in chain")
    return error


def test_an_untrusted_certificate_is_named_with_how_to_trust_it(harness):
    harness.api.routes[RESOLVE] = certificate_not_trusted()
    with ByteRun(api_key=KEY, runtime=harness.runtime) as client:
        with pytest.raises(ConnectionFailedError, match="certificate is not trusted.*SSL_CERT_FILE"):
            client.project()


def test_a_plain_network_failure_says_only_that_it_cannot_reach(harness):
    harness.api.routes[RESOLVE] = httpx.ConnectError("refused")
    with ByteRun(api_key=KEY, runtime=harness.runtime) as client:
        with pytest.raises(ConnectionFailedError) as failure:
            client.project()
    assert "certificate" not in str(failure.value)
