"""Offline structural review of exported Apple configuration profiles and MDM plists."""
import argparse
import base64
from collections import Counter
from email.parser import BytesHeaderParser
import hashlib
import json
import os
from pathlib import Path
import plistlib
import stat
import struct
import subprocess
from xml.parsers import expat


# Public identifiers and key spellings from apple/device-management 9e7fdbe23990.
# Only labels from these tables may appear in reports. All artifact values stay local.
PAYLOADS = {
    "com.apple.defaults.managed": ("Managed defaults", ()),
    "com.apple.ManagedClient.preferences": ("Managed client preferences", ("PayloadContent",)),
    "com.apple.lom": ("Lights Out Management", ("DeviceCertificateUUID", "ControllerCertificateUUID")),
    "com.apple.security.FDERecoveryKeyEscrow": ("FileVault recovery key escrow", ("EncryptCertPayloadUUID", "Location")),
    "com.apple.security.identitypreference": ("Identity preference", ("PayloadCertificateUUID",)),
    "com.apple.security.root": ("Root certificate", ("PayloadContent",)),
    "com.apple.security.pem": ("PEM certificate", ("PayloadContent",)),
    "com.apple.security.pkcs12": ("PKCS #12 certificate", ("PayloadContent", "Password")),
    "com.apple.mdm": ("Mobile device management", ("ServerURL", "CheckInURL", "IdentityCertificateUUID")),
    "com.apple.vpn.managed.applayer": ("Per-app VPN", ("VPNUUID",)),
    "com.apple.extensiblesso": ("Extensible single sign-on", ("PlatformSSO",)),
}
COMMANDS = {
    "CertificateList": ("Certificate List", ("ManagedOnly",)),
    "ClearPasscode": ("Clear Passcode", ("UnlockToken",)),
    "InstallProvisioningProfile": ("Install Provisioning Profile", ("ProvisioningProfile",)),
    "ProvisioningProfileList": ("Provisioning Profile List", ("ManagedOnly",)),
    "InstallProfile": ("Install Profile", ("Payload",)),
}
RESPONSE_LISTS = {
    "CertificateList": "Certificate list",
    "ProvisioningProfileList": "Provisioning profile list",
}
STATUSES = {"Acknowledged", "Error", "CommandFormatError", "Idle", "NotNow"}
MAX_BYTES = 4 * 1024 * 1024
MAX_NODES = 16384
MAX_DEPTH = 64


class ReviewError(ValueError):
    """A fixed, display-safe diagnostic."""


class _PlistDict(dict):
    def __setitem__(self, key, value):
        if not isinstance(key, str) or key in self:
            raise ReviewError("A plist dictionary contains a repeated or invalid key.")
        super().__setitem__(key, value)


def _check_xml(data):
    parser = expat.ParserCreate()
    count = 0
    stack = []
    closed_root = False
    value_tags = {"dict", "array", "string", "data", "integer", "real", "true", "false", "date"}

    def start(tag, attrs):
        nonlocal count
        count += 1
        if count > MAX_NODES or len(stack) >= MAX_DEPTH:
            raise ReviewError("The plist exceeds the structural review limits.")
        if not stack:
            valid = tag == "plist" and not closed_root
        else:
            parent, children = stack[-1]
            if parent == "plist":
                valid = tag in value_tags and children == 0
            elif parent == "dict" and children % 2 == 0:
                valid = tag == "key"
            else:
                valid = parent in ("array", "dict") and tag in value_tags
            stack[-1][1] += 1
        if not valid:
            raise ReviewError("The XML does not have a valid plist structure.")
        stack.append([tag, 0])

    def end(tag):
        nonlocal closed_root
        _, children = stack.pop()
        if tag == "plist":
            closed_root = True
        if (tag == "plist" and children != 1) or (tag == "dict" and children % 2):
            raise ReviewError("The XML plist is incomplete.")

    def doctype(name, system_id, public_id, internal_subset):
        if name != "plist" or internal_subset:
            raise ReviewError("Unsupported XML document type or internal subset.")

    def characters(value):
        if stack and stack[-1][0] in ("plist", "array", "dict", "true", "false") and value.strip():
            raise ReviewError("Unexpected text in a plist container or boolean.")

    parser.CharacterDataHandler = characters
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.StartDoctypeDeclHandler = doctype
    # No external entity resolver is installed in this parser or plistlib.
    parser.Parse(data, True)


def _check_binary(data):
    if len(data) < 40:
        raise ReviewError("The binary plist is incomplete.")
    offset_width, ref_width, count, root, table = struct.unpack(">6xBBQQQ", data[-32:])
    if not (1 <= offset_width <= 8 and 1 <= ref_width <= 8 and
            0 < count <= MAX_NODES and root < count and table >= 8 and
            table + count * offset_width == len(data) - 32):
        raise ReviewError("Invalid or oversized binary plist object table.")
    offsets = sorted(int.from_bytes(data[i:i + offset_width], "big")
                     for i in range(table, len(data) - 32, offset_width))
    # A tiny object table can point to overlapping data or very many references.
    # Bound all expanded containers before passing the bytes to plistlib.
    refs = 0
    for start, end in zip(offsets, [*offsets[1:], table]):
        if not 8 <= start < end <= table:
            raise ReviewError("Invalid or overlapping binary plist objects.")
        kind, length = divmod(data[start], 16)
        if kind == 1 and (length > 4 or 1 + (1 << length) > end - start):
            raise ReviewError("Invalid binary plist integer.")
        if kind not in (4, 5, 6, 10, 13):
            continue
        pos = start + 1
        if length == 15:
            if pos >= end or data[pos] not in range(0x10, 0x14):
                raise ReviewError("Invalid binary plist length.")
            width = 1 << (data[pos] & 15)
            pos += 1
            if pos + width > end:
                raise ReviewError("Truncated binary plist length.")
            length = int.from_bytes(data[pos:pos + width], "big")
            pos += width
        units = length * (2 if kind in (6, 13) else 1)
        if kind in (10, 13):
            refs += units
            units *= ref_width
        if pos + units > end or refs > MAX_NODES * 2:
            raise ReviewError("Invalid or oversized binary plist object.")


def _parse(data):
    binary = data.startswith(b"bplist00")
    if not binary and not data.lstrip(b" \t\r\n").startswith(
        (b"<", b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff", b"\x00<")
    ):
        raise ReviewError("Expected an XML or binary plist or an attached CMS SignedData envelope.")
    try:
        if binary:
            _check_binary(data)
        else:
            _check_xml(data)
        obj = plistlib.loads(data, fmt=plistlib.FMT_BINARY if binary else plistlib.FMT_XML,
                             dict_type=_PlistDict)
    except ReviewError:
        raise
    except (plistlib.InvalidFileException, expat.ExpatError, ValueError, OverflowError,
            LookupError, TypeError, AttributeError, RecursionError, struct.error):
        raise ReviewError("Malformed or unsupported plist content.") from None
    if not isinstance(obj, dict):
        raise ReviewError("Expected a profile or MDM dictionary at the plist root.")
    return obj, "binary" if binary else "XML"


def _cms_oid(der):
    if len(der) < 2 or der[0] != 0x30:
        raise ReviewError("Invalid CMS container.")
    length = der[1]
    start = 2
    if length == 128:  # Streaming BER, also used in Apple's S/MIME example.
        if not der.endswith(b"\x00\x00"):
            raise ReviewError("Truncated indefinite-length CMS container.")
    else:
        if length > 128:
            width = length & 127
            if width not in range(1, 5) or len(der) < 2 + width:
                raise ReviewError("Unsupported CMS length encoding.")
            start += width
            length = int.from_bytes(der[2:start], "big")
        if start + length != len(der):
            raise ReviewError("Truncated or concatenated CMS container.")
    return der[start:start + 11]


def _parse_artifact(data):
    stripped = data.strip()
    if stripped.startswith((b"-----BEGIN CMS-----", b"-----BEGIN PKCS7-----")):
        lines = stripped.splitlines()
        if len(lines) < 3 or lines[-1] != lines[0].replace(b"BEGIN", b"END"):
            raise ReviewError("Invalid PEM envelope.")
        try:
            der = base64.b64decode(b"".join(lines[1:-1]), validate=True)
        except ValueError:
            raise ReviewError("Invalid PEM envelope.") from None
    elif data.startswith(b"\x30"):  # ASN.1 SEQUENCE
        der = data
    else:
        obj, fmt = _parse(data)
        return obj, fmt, []

    if _cms_oid(der) != bytes.fromhex("06092a864886f70d010702"):
        raise ReviewError("Expected a CMS SignedData envelope. Encrypted and other ASN.1 content is opaque.")
    try:
        decoded = subprocess.run(
            ["/usr/bin/openssl", "cms", "-verify", "-binary", "-inform", "DER",
             "-nosigs", "-noverify", "-no-CAfile", "-no-CApath", "-no-CAstore"],
            input=der, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
        )
    except FileNotFoundError:
        raise ReviewError("CMS inspection requires the system OpenSSL 3 command.") from None
    except (OSError, subprocess.TimeoutExpired):
        raise ReviewError("The local CMS decoder could not complete.") from None
    # The content of SignedData is uncompressed and bounded by its source DER.
    if decoded.returncode or not 0 < len(decoded.stdout) <= len(der):
        raise ReviewError("The CMS signed content is detached, malformed, or unsupported.")
    obj, fmt = _parse(decoded.stdout)
    return obj, fmt, ["Envelope: CMS SignedData (signature and signer trust unchecked)",
                      "Embedded plist SHA-256: " + hashlib.sha256(decoded.stdout).hexdigest()]


def _known_fields(obj, names):
    present = [name for name in names if name in obj]
    return "Fields present: " + ", ".join(present) if present else ""


def _profile_lines(obj):
    findings = Counter()
    seen = 0

    def visit(node, ancestors):
        nonlocal seen
        seen += 1
        if seen > MAX_NODES or len(ancestors) >= MAX_DEPTH:
            raise ReviewError("The profile exceeds the structural review limits.")
        if not isinstance(node, dict):
            findings["Invalid payload entry"] += 1
            return
        if id(node) in ancestors:
            raise ReviewError("The profile contains a cyclic payload reference.")
        kind = node.get("PayloadType")
        if kind == "Configuration":
            findings["Configuration profile"] += 1
            children = node.get("PayloadContent")
            if isinstance(children, list):
                for child in children:
                    visit(child, ancestors | {id(node)})
            elif isinstance(node.get("EncryptedPayloadContent"), bytes):
                findings["Encrypted content present (opaque)"] += 1
            else:
                findings["Missing or invalid payload array"] += 1
        elif isinstance(kind, str) and kind in PAYLOADS:
            title, keys = PAYLOADS[kind]
            details = _known_fields(node, keys)
            findings[f"{title} ({details})" if details else title] += 1
        else:
            findings["Unrecognized payload type" if isinstance(kind, str) else "Missing or invalid payload type"] += 1

    visit(obj, set())
    return [f"{title}: {count}" for title, count in findings.items()]


def _provisioning_lines(obj):
    if not (isinstance(obj.get("Entitlements"), dict) and "UUID" in obj and
            ("DeveloperCertificates" in obj or "DER-Encoded-Profile" in obj)):
        return []
    lines = ["Provisioning profile plist view"]
    for key in ("DeveloperCertificates", "ProvisionedDevices", "Entitlements"):
        kind = dict if key == "Entitlements" else list
        if isinstance(obj.get(key), kind):
            lines.append(f"{key} entries: {len(obj[key])}")
    if "DER-Encoded-Profile" in obj:
        lines.append("The modern DER-Encoded-Profile is present. Its contents require separate inspection.")
    return lines


def _describe(obj):
    if "PayloadType" in obj:
        return _profile_lines(obj)
    if "Command" in obj or "RequestType" in obj:
        command = obj.get("Command", obj)
        if not isinstance(command, dict):
            raise ReviewError("The MDM command field is not a dictionary.")
        kind = command.get("RequestType")
        if not isinstance(kind, str) or kind not in COMMANDS:
            return ["MDM command with unrecognized or missing request type."]
        label, keys = COMMANDS[kind]
        lines = [f"MDM request: {label}"]
        fields = _known_fields(command, keys)
        if fields:
            lines.append(fields)
        embedded_key = {"InstallProfile": "Payload",
                        "InstallProvisioningProfile": "ProvisioningProfile"}.get(kind)
        if embedded_key and isinstance(command.get(embedded_key), bytes):
            try:
                embedded, _, envelope = _parse_artifact(command[embedded_key])
                if kind == "InstallProfile" and "PayloadType" in embedded:
                    summary = _profile_lines(embedded)
                else:
                    summary = _provisioning_lines(embedded)
                lines.extend(["Embedded profile", *envelope,
                              *(summary or ["No recognized profile structure."])])
            except ReviewError as exc:
                lines.append(f"Embedded data could not be reviewed. {exc}")
        return lines
    if "Status" in obj and ("CommandUUID" in obj or "UDID" in obj or
                            any(key in obj for key in RESPONSE_LISTS)):
        status = obj.get("Status")
        lines = ["MDM response record", "Recorded status: " + (
            status if isinstance(status, str) and status in STATUSES else "unrecognized")]
        for key, label in RESPONSE_LISTS.items():
            if key in obj:
                items = obj[key]
                if isinstance(items, list):
                    lines.append(f"{label} array entries: {len(items)}")
                else:
                    lines.append(f"{label} field has an unexpected type.")
        if not any(key in obj for key in RESPONSE_LISTS):
            lines.append("The response requires its corresponding request to identify the command.")
        return lines
    return _provisioning_lines(obj) or ["No recognized profile or MDM envelope in this plist."]


# Apple Device Management, "Examining server tokens". Keys are displayed verbatim
# from the public schema; no string from an imported token is interpolated.
_ADE_FIELDS = ("consumer_key", "consumer_secret", "access_token", "access_secret", "access_token_expiry")
_ENVELOPED_DATA = bytes.fromhex("06092a864886f70d010703")


def _token_review(data):
    body = data.lstrip()
    if body[:64].lower().startswith((b"mime-version:", b"content-type:", b"content-transfer-encoding:",
                                     b"content-disposition:", b"content-description:")):
        normalized = body.replace(b"\r\n", b"\n")
        boundary = normalized.find(b"\n\n", 0, 8192)
        if boundary < 0:
            raise ReviewError("Missing or oversized MIME header.")
        headers = BytesHeaderParser().parsebytes(normalized[:boundary])
        if (headers.defects or len(headers.get_all("Content-Type", [])) != 1 or
                len(headers.get_all("Content-Transfer-Encoding", [])) > 1):
            raise ReviewError("Ambiguous or malformed MIME headers.")
        encoding = str(headers.get("Content-Transfer-Encoding", "7bit")).lower().strip()
        body = normalized[boundary + 2:]
        if encoding == "base64":
            try:
                body = base64.b64decode(b"".join(body.split()), validate=True)
            except ValueError:
                raise ReviewError("Invalid base64 MIME body.") from None
        elif encoding not in ("7bit", "8bit"):
            raise ReviewError("Unsupported MIME transfer encoding.")
        content_type = headers.get_content_type()
        if content_type in ("application/pkcs7-mime", "application/x-pkcs7-mime"):
            if _cms_oid(body) != _ENVELOPED_DATA:
                raise ReviewError("The S/MIME body does not declare CMS EnvelopedData.")
            return _encrypted_envelope(body, "S/MIME")
        if content_type != "text/plain":
            raise ReviewError("Unsupported MIME content type.")
        body = body.lstrip()
    elif body.startswith(b"\x30") and _cms_oid(body) == _ENVELOPED_DATA:
        return _encrypted_envelope(body, "CMS")
    if not body.startswith(b"{"):
        return None
    if len(body) > 65536:
        raise ReviewError("Token JSON exceeds the 64 KiB limit.")

    def unique_keys(pairs):
        result = _PlistDict()
        for key, value in pairs:
            result[key] = value
        return result

    try:
        obj = json.loads(body, object_pairs_hook=unique_keys)
    except (ValueError, UnicodeError, RecursionError):
        raise ReviewError("Malformed token JSON or duplicate field.") from None
    if not isinstance(obj, dict) or not all(isinstance(obj.get(key), str) for key in _ADE_FIELDS[:4]):
        raise ReviewError("The JSON lacks the expected ADE server-token credential fields.")
    return "JSON", ["Automated Device Enrollment server-token field layout",
                    _known_fields(obj, _ADE_FIELDS), "Token validity and expiry were not checked."]


def _encrypted_envelope(body, fmt):
    try:
        check = subprocess.run(["/usr/bin/openssl", "cms", "-cmsout", "-noout", "-inform", "DER"],
                               input=body, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        raise ReviewError("Encrypted envelope inspection requires system OpenSSL 3.") from None
    if check.returncode:
        raise ReviewError("Malformed encrypted CMS envelope.")
    return fmt, ["CMS EnvelopedData structure present",
                 "Encrypted content is opaque. Its purpose and token fields are unknown."]


def inspect_apple_profile(path: Path) -> str:
    """Return a redacted, read-only inventory or raise ValueError with a safe message."""
    try:
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | os.O_NONBLOCK)) as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ReviewError("Choose a regular file.")
            if before.st_size > MAX_BYTES:
                raise ReviewError("The file exceeds the 4 MiB review limit.")
            data = source.read(MAX_BYTES + 1)
            after = os.fstat(source.fileno())
    except OSError:
        raise ReviewError("Unable to open or read the selected file.") from None
    if (len(data) != before.st_size or before.st_size != after.st_size or
            before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
        raise ReviewError("The file changed during inspection. Reopen a stable copy.")
    token = _token_review(data)
    if token is None:
        obj, fmt, envelope = _parse_artifact(data)
        format_name = fmt + " plist"
        details = [*envelope, *_describe(obj)]
    else:
        format_name, details = token
    return "\n".join([
        "Apple profile and MDM artifact review",
        f"Format: {format_name}", f"Source size: {len(data)} bytes",
        f"Source SHA-256: {hashlib.sha256(data).hexdigest()}", "", *details, "",
        "Only recognized labels, field presence, and counts are displayed.",
        "Device state, command execution, signature validity, identity, and trust require independent verification.",
    ])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="exported plist, .mobileconfig or .mobileprovision")
    args = parser.parse_args()
    try:
        print(inspect_apple_profile(args.path))
    except ReviewError as exc:
        parser.exit(1, f"Review unavailable. {exc}\n")


if __name__ == "__main__":
    main()
