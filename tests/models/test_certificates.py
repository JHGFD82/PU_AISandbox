import ssl
import urllib.error

from src.models.certificates import certificate_advice


def test_missing_certificate_list_points_to_install_certificates():
    error = urllib.error.URLError(ssl.SSLCertVerificationError("unable to get local issuer certificate"))
    assert "Install Certificates.command" in certificate_advice(error)


def test_other_failures_are_left_alone():
    assert certificate_advice(urllib.error.URLError("connection refused")) is None
    assert certificate_advice(ValueError("bad json")) is None
