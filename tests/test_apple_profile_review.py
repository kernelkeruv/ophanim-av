import base64
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from apple_profile_review import MAX_BYTES, ReviewError, inspect_apple_profile


class ProfileReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private-name.mobileconfig"

    def review(self, obj, fmt=plistlib.FMT_XML):
        body = plistlib.dumps(obj, fmt=fmt)
        self.path.write_bytes(body)
        report = inspect_apple_profile(self.path)
        self.assertIn(hashlib.sha256(body).hexdigest(), report)
        self.assertEqual(self.path.read_bytes(), body)
        self.assertNotIn("private-name", report)
        self.assertNotIn("secret!", report)
        return report

    def test_nested_payloads_xml_and_binary(self):
        certificate = {"PayloadType": "com.apple.security.pkcs12", "Password": "secret!"}
        obj = {"PayloadType": "Configuration", "PayloadContent": [
            {"PayloadType": "Configuration", "PayloadContent": [certificate, certificate]},
            {"PayloadType": "secret!", "PayloadContent": {"secret!": b"secret!"}},
        ]}
        for fmt in (plistlib.FMT_BINARY, plistlib.FMT_XML):
            with self.subTest(fmt=fmt):
                report = self.review(obj, fmt)
                self.assertIn("Configuration profile: 2", report)
                self.assertIn("PKCS #12 certificate (Fields present: Password): 2", report)
                self.assertIn("Unrecognized payload type: 1", report)

    def test_requests_response_and_embedded_plist(self):
        for request, field in (("ClearPasscode", "UnlockToken"),
                               ("InstallProvisioningProfile", "ProvisioningProfile")):
            report = self.review({"CommandUUID": "secret!", "Command": {
                "RequestType": request, field: b"secret!"}})
            self.assertIn(f"Fields present: {field}", report)
        embedded = plistlib.dumps({"PayloadType": "com.apple.lom"})
        self.assertIn("Lights Out Management", self.review({
            "Command": {"RequestType": "InstallProfile", "Payload": embedded}}))
        self.assertIn("Embedded data could not be reviewed", self.review({
            "Command": {"RequestType": "InstallProfile", "Payload": b"secret!"}}))
        report = self.review({"CertificateList": [{"CommonName": "secret!"}],
                              "Status": "Acknowledged", "CommandUUID": "secret!"})
        self.assertIn("array entries: 1", report)
        self.assertIn("Recorded status: Acknowledged", report)
        self.assertIn("corresponding request", self.review({"Status": "secret!", "UDID": "secret!"}))

    @unittest.skipUnless(Path("/usr/bin/openssl").exists(), "requires system OpenSSL")
    def test_local_signed_provisioning_and_nested_request(self):
        folder = self.path.parent
        cert, key = folder / "cert.pem", folder / "key.pem"
        subprocess.run(["/usr/bin/openssl", "req", "-x509", "-newkey", "ec",
                        "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
                        "-subj", "/CN=synthetic-test", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
        body = plistlib.dumps({"Entitlements": {"secret!": True}, "UUID": "secret!",
                               "DeveloperCertificates": [b"secret!"], "DER-Encoded-Profile": b"secret!"})
        sign = ["/usr/bin/openssl", "cms", "-sign", "-binary", "-signer", cert,
                "-inkey", key, "-outform", "DER"]
        der = subprocess.run(sign + ["-nodetach"], input=body, check=True, capture_output=True).stdout
        pem = b"-----BEGIN CMS-----\n" + base64.encodebytes(der) + b"-----END CMS-----\n"
        for envelope in (der, pem):
            self.path.write_bytes(envelope)
            report = inspect_apple_profile(self.path)
            self.assertIn("signature and signer trust unchecked", report)
            self.assertIn("Entitlements entries: 1", report)
            self.assertIn(hashlib.sha256(body).hexdigest(), report)
            self.assertIn(hashlib.sha256(envelope).hexdigest(), report)
            self.assertNotIn("secret!", report)
            self.assertNotIn("synthetic-test", report)
            self.assertIn("DER-Encoded-Profile", self.review({"Command": {
                "RequestType": "InstallProvisioningProfile", "ProvisioningProfile": envelope}}))
        config = plistlib.dumps({"PayloadType": "com.apple.mdm", "ServerURL": "secret!"},
                                fmt=plistlib.FMT_BINARY)
        self.path.write_bytes(subprocess.run(sign + ["-nodetach"], input=config,
                                             check=True, capture_output=True).stdout)
        report = inspect_apple_profile(self.path)
        self.assertIn("Format: binary plist", report)
        self.assertIn("Mobile device management", report)
        self.assertNotIn("secret!", report)
        detached = subprocess.run(sign, input=body, check=True, capture_output=True).stdout
        encrypted = subprocess.run(["/usr/bin/openssl", "cms", "-encrypt", "-binary",
                                    "-outform", "DER", "-aes-256-cbc", cert],
                                   input=body, check=True, capture_output=True).stdout
        mime = (b'Content-Type: application/pkcs7-mime; smime-type=enveloped-data\r\n'
                b'Content-Transfer-Encoding: base64\r\n\r\n' + base64.encodebytes(encrypted))
        for opaque in (mime, encrypted):
            self.path.write_bytes(opaque)
            report = inspect_apple_profile(self.path)
            self.assertIn("Encrypted content is opaque", report)
            self.assertIn(hashlib.sha256(opaque).hexdigest(), report)
            self.assertNotIn("secret!", report)
        for invalid in (detached, der + b"trailing"):
            self.path.write_bytes(invalid)
            with self.assertRaises(ReviewError):
                inspect_apple_profile(self.path)

    def test_ade_token_redaction(self):
        fields = dict.fromkeys(("consumer_key", "consumer_secret", "access_token", "access_secret",
                                "access_token_expiry", "secret!"), "secret!")
        body = json.dumps(fields).encode()
        for doc in (body, b"Content-Type: text/plain;charset=UTF-8\r\n"
                          b"Content-Transfer-Encoding: 7bit\r\n\r\n" + body):
            self.path.write_bytes(doc)
            report = inspect_apple_profile(self.path)
            self.assertIn("server-token field layout", report)
            self.assertIn("access_token_expiry", report)
            self.assertNotIn("secret!", report)
            self.assertIn(hashlib.sha256(doc).hexdigest(), report)
        for doc in (b'{"access_token":"secret!"}', b'{"secret!":1,"secret!":2}'):
            self.path.write_bytes(doc)
            with self.assertRaises(ReviewError) as exc:
                inspect_apple_profile(self.path)
            self.assertNotIn("secret!", str(exc.exception))

    def test_cli_file_and_safe_errors(self):
        self.review({"PayloadType": "com.apple.mdm", "ServerURL": "secret!"})
        cmd = [sys.executable, "-B", str(SRC / "apple_profile_review.py"), str(self.path)]
        run = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0)
        self.assertIn("Mobile device management", run.stdout)
        self.path.write_bytes(b"secret!")
        run = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertNotIn("secret!", run.stderr)
        self.assertNotIn("private-name", run.stderr)

    def test_untrusted_input(self):
        prefix = b"<plist><dict><key>secret!</key><string>a</string>"
        cyclic = {"PayloadType": "Configuration", "PayloadContent": []}
        cyclic["PayloadContent"].append(cyclic)
        body = plistlib.dumps({"x": 1}, fmt=plistlib.FMT_BINARY)
        for data in (prefix + b"<key>secret!</key><string>b</string></dict></plist>",
                     b"<plist><dict>" + b"<array>" * 65 + b"</array>" * 65 + b"</dict></plist>",
                     b'<!DOCTYPE plist [<!ENTITY x "secret!">]><plist><string>&x;</string></plist>',
                     b'<?xml version="1.0" encoding="secret!"?><plist><dict/></plist>',
                     b"<plist><dict>secret!</dict></plist>", b"bplist00",
                     body[:-24] + b"\xff" * 8 + body[-16:],
                     plistlib.dumps(cyclic, fmt=plistlib.FMT_BINARY),
                     b"a" * (MAX_BYTES + 1)):
            with self.subTest(size=len(data)):
                self.path.write_bytes(data)
                with self.assertRaises(ReviewError) as exc:
                    inspect_apple_profile(self.path)
                self.assertNotIn("secret!", str(exc.exception))
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaises(ReviewError):
            inspect_apple_profile(self.path)


if __name__ == "__main__":
    unittest.main()
