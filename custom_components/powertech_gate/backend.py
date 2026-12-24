"""Powertech backend provisioning client.

This module is used only during the Home Assistant config flow.

The Powertech password is never written to the Home Assistant config entry.
After setup, the integration talks directly to AWS IoT with the generated
client certificate/private key.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import json
import re
import os
from pathlib import Path
import tempfile
import urllib.error
import urllib.request

from .const import BACKEND_BASE_URL, BACKEND_REST_TOKEN, KNOWN_PEDESTRIAN_MODELS

_LOGGER = logging.getLogger(__name__)

# The official EyeOpen Android WBT01 client hard-codes this endpoint for the
# Powertech WBT fleet before user-certificate/policy setup. 0.9.9 does not
# force this endpoint; it only compares the backend certificate endpoint to it.
OFFICIAL_WBT_AWS_ENDPOINT = (
    "a1acnzxd6t4jcn-ats.iot.eu-central-1.amazonaws.com"
)



class PowertechBackendError(Exception):
    """Base Powertech backend exception."""


class InvalidAuth(PowertechBackendError):
    """Invalid Powertech username/password."""


class CannotConnect(PowertechBackendError):
    """Powertech backend cannot be reached."""


class UnsupportedOuranosTransport(PowertechBackendError):
    """Discovery found OURANOS P2P but no eligible AWS candidate."""


class CertificateProvisionError(PowertechBackendError):
    """Powertech returned an incomplete certificate response."""


class PolicyAttachError(PowertechBackendError):
    """AWS IoT policy attach failed."""


@dataclass(slots=True)
class PowertechDevice:
    """Powertech backend device entry."""

    uuid: str
    endpoint: str
    label: str
    device_type: str | None = None
    product_type: str | None = None
    uuid_type: str | None = None
    pedestrian_supported: bool = False
    experimental_model: bool = False


def _request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    authorization: str | None = None,
) -> dict:
    """Perform a small JSON request using only the Python standard library."""
    url = BACKEND_BASE_URL.rstrip("/") + path
    data = None
    headers = {
        "Accept": "application/json",
        "User-Agent": "HomeAssistant-Powertech-PW200/0.5.0",
    }

    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    if authorization:
        headers["Authorization"] = authorization

    request = urllib.request.Request(
        url,
        data=data,
        headers=headers,
        method=method,
    )

    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8", errors="replace")

            if not raw.strip():
                return {}

            try:
                result = json.loads(raw)
            except json.JSONDecodeError:
                raise CannotConnect(
                    "Invalid JSON returned by Powertech backend"
                ) from None

            if not isinstance(result, dict):
                raise CannotConnect(
                    "Unexpected JSON type returned by Powertech backend"
                )

            return result

    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")

        try:
            json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            pass

        if err.code in (401, 403):
            raise InvalidAuth("Powertech authentication failed") from None

        raise CannotConnect(
            f"Powertech backend HTTP error {err.code}"
        ) from None

    except (urllib.error.URLError, TimeoutError, OSError):
        # The original exception can contain a URL, credentials or local paths.
        raise CannotConnect("Powertech backend request failed") from None


def login(username: str, password: str) -> str:
    """Log in with the password grant used by the Android app."""
    response = _request(
        "POST",
        "/v4.0/user/outh2/token/",
        body={
            "username": username,
            "password": password,
            "grant_type": "password",
            "scope": "user",
            "app_type_index": 2,
        },
        authorization=BACKEND_REST_TOKEN,
    )

    access_token = response.get("access_token")
    if not access_token:
        raise InvalidAuth("No access_token in login response")

    return str(access_token)


def _endpoint_region(endpoint: object) -> str | None:
    """Expose only the known fleet region, never arbitrary endpoint text."""
    if isinstance(endpoint, str) and endpoint.endswith(".iot.eu-central-1.amazonaws.com"):
        return "eu-central-1"
    return None


def _fingerprint(value: object) -> str | None:
    """Return a non-reversible short fingerprint for debug logs."""
    if value in (None, ""):
        return None
    return hashlib.sha256(
        str(value).encode("utf-8")
    ).hexdigest()[:10]


def _identifier_candidates_for_debug(item: dict) -> list[dict[str, object]]:
    """Return privacy-safe fingerprints for possible AWS Thing identifiers.

    The vendor API schema varies across accounts/models. We only inspect a
    conservative allow-list of identifier-like field names and never log the
    raw values.
    """
    if not isinstance(item, dict):
        return []

    key_aliases = (
        "thing",
        "thing_name",
        "thingName",
        "thing_id",
        "thingId",
        "aws_thing",
        "awsThing",
        "aws_thing_name",
        "awsThingName",
        "iot_thing",
        "iotThing",
        "iot_thing_name",
        "iotThingName",
        "client_id",
        "clientId",
        "device_id",
        "deviceId",
    )
    uuid_value = (
        item.get("uuid")
        or item.get("UID")
        or item.get("uid")
        or item.get("device_uuid")
    )
    uuid_fp = _fingerprint(uuid_value)

    result: list[dict[str, object]] = []
    for key in key_aliases:
        value = item.get(key)
        if value in (None, "") or isinstance(value, (dict, list)):
            continue
        fingerprint = _fingerprint(value)
        result.append(
            {
                "field": key,
                "fingerprint": fingerprint,
                "matches_uuid": bool(
                    uuid_fp is not None and fingerprint == uuid_fp
                ),
            }
        )
    return result


def _decode_embedded_device_info(value):
    """Return devies_info as a Python object when the backend embeds JSON."""
    if isinstance(value, (dict, list)):
        return value

    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(decoded, (dict, list)):
            return decoded

    return None


def _iter_nested_device_items(value):
    """Yield device dictionaries from nested devies_info structures."""
    decoded = _decode_embedded_device_info(value)

    if isinstance(decoded, dict):
        yield decoded
        return

    if isinstance(decoded, list):
        for item in decoded:
            if isinstance(item, dict):
                yield item


def _iter_candidate_device_items(item: dict):
    """Yield a bucket item and any device records nested in devies_info."""
    if not isinstance(item, dict):
        return

    yield item
    yield from _iter_nested_device_items(item.get("devies_info"))


# Only fixed schema keys may appear in logs. JSON object keys may themselves
# be identifiers or user-supplied data (including those in custom_info).
_DISCOVERY_LOG_KEYS = frozenset({
    "uuid", "UID", "uid", "device_uuid", "uuid_type", "uuidType", "UUIDType",
    "devies_type", "devices_type", "device_type", "deviceType",
    "product_type", "productType", "iot_endpoint", "awsEndpoint", "aws_endpoint",
    "endpoint", "bt_mac_address", "btMacAddress", "pin_code", "pinCode",
    "admin_user", "adminUser", "organization", "devies_info", "thing", "thing_name",
    "thingName", "thing_id", "thingId", "aws_thing", "awsThing", "aws_thing_name",
    "awsThingName", "iot_thing", "iotThing", "iot_thing_name", "iotThingName",
    "client_id", "clientId", "device_id", "deviceId",
})


def _safe_discovery_type(value: object) -> str | int | None:
    """Retain bounded model-shaped identifiers or small numeric type codes."""
    if type(value) is int and 0 <= value <= 255:
        return value
    if isinstance(value, str) and re.fullmatch(r"(?:PS[0-9]{5}[A-Z]{0,2}|WBT[0-9]{2})", value):
        return value
    return None


# EyeOpen Android V3.5.3 and V3.6.1 normalize these backend UUID type
# codes before choosing the connection implementation. Type 1 selects
# OURANOS (PKRdtConnection / TUTK IOTC-RDT), not WBT01. This table is
# diagnostic evidence, not proof of working communication with a device.
_UUID_TYPE_KEYS = ("uuid_type", "uuidType", "UUIDType")
_UUID_TYPE_NAMES = {
    1: "OURANOS",
    2: "IPCam",
    3: "DoorBell",
    4: "APHCAM",
    5: "WBT01",
    6: "WBT01_ONLY_BT",
    7: "TUYA",
    8: "TUYA",
    9: "TUYA",
}
_UUID_TRANSPORTS = {
    "OURANOS": "ouranos_p2p",
    "WBT01": "aws_wbt",
    "WBT01_ONLY_BT": "bluetooth_only",
    "TUYA": "tuya",
}


def _safe_uuid_type(value: object) -> str | int | None:
    """Retain only bounded values and exact UUID type names/codes."""
    if type(value) is str:
        if value in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
            return int(value)
        if value in _UUID_TYPE_NAMES.values():
            return value
    return _safe_discovery_type(value)


def _uuid_type_metadata(item: dict) -> tuple[str | int | None, str]:
    """Classify a device without exposing arbitrary backend type strings.

    Missing, unknown and conflicting aliases never imply a non-AWS device.
    In particular, do not select a transport from the gate model name.
    """
    values = [
        item[key] for key in _UUID_TYPE_KEYS
        if key in item and item[key] not in (None, "")
    ]
    if not values:
        return None, "missing"

    safe_values = [_safe_uuid_type(value) for value in values]
    names = [_UUID_TYPE_NAMES.get(value, value) for value in safe_values]
    if None in names or any(name not in _UUID_TYPE_NAMES.values() for name in names):
        return safe_values[0], "unknown"
    if len(set(names)) != 1:
        return safe_values[0], "conflicting"
    return safe_values[0], _UUID_TRANSPORTS.get(names[0], "other_known")


def _redact_device_for_debug(item: dict) -> dict:
    """Return only non-secret device discovery metadata for logs."""
    if not isinstance(item, dict):
        return {}

    embedded = _decode_embedded_device_info(item.get("devies_info"))
    if isinstance(embedded, dict):
        embedded_keys = sorted(_DISCOVERY_LOG_KEYS.intersection(embedded))
        embedded_items = 1
        embedded_identifier_candidates = _identifier_candidates_for_debug(
            embedded
        )
    elif isinstance(embedded, list):
        embedded_keys = sorted(
            {
                key
                for child in embedded
                if isinstance(child, dict)
                for key in child.keys()
                if key in _DISCOVERY_LOG_KEYS
            }
        )
        embedded_items = sum(isinstance(child, dict) for child in embedded)
        embedded_identifier_candidates = [
            {
                "item": index,
                "identifiers": identifiers,
            }
            for index, child in enumerate(embedded)
            if isinstance(child, dict)
            and (identifiers := _identifier_candidates_for_debug(child))
        ]
    else:
        embedded_keys = None
        embedded_items = 0
        embedded_identifier_candidates = []

    uuid_type, uuid_transport = _uuid_type_metadata(item)
    return {
        "keys": sorted(_DISCOVERY_LOG_KEYS.intersection(item)),
        "unknown_key_count": len(set(item) - _DISCOVERY_LOG_KEYS),
        "uuid_fingerprint": _fingerprint(
            item.get("uuid")
            or item.get("UID")
            or item.get("uid")
            or item.get("device_uuid")
        ),
        "identifier_candidates": _identifier_candidates_for_debug(item),
        "uuid_type": uuid_type,
        "uuid_transport": uuid_transport,
        "device_type": _safe_discovery_type(_device_value(
            item, "devies_type", "devices_type", "device_type", "deviceType",
        )),
        "product_type": _safe_discovery_type(_device_value(item, "product_type", "productType")),
        "has_iot_endpoint": bool(
            item.get("iot_endpoint")
            or item.get("awsEndpoint")
            or item.get("aws_endpoint")
            or item.get("endpoint")
        ),
        "has_bt_mac": bool(
            item.get("bt_mac_address")
            or item.get("btMacAddress")
        ),
        "has_pin_code": bool(
            item.get("pin_code")
            or item.get("pinCode")
        ),
        "admin_user_present": bool(
            item.get("admin_user")
            or item.get("adminUser")
        ),
        "organization_present": bool(
            item.get("organization")
        ),
        "devies_info_type": (
            type(item.get("devies_info")).__name__
            if item.get("devies_info") is not None
            else None
        ),
        "devies_info_items": embedded_items,
        "devies_info_keys": embedded_keys,
        "devies_info_identifier_candidates": embedded_identifier_candidates,
    }


def _log_device_bucket(bucket: str, value) -> None:
    """Log Powertech device-list schema without leaking credentials."""
    entries = list(_iter_device_items(value) or [])
    _LOGGER.debug(
        "Powertech discovery bucket=%s entries=%d",
        bucket,
        len(entries),
    )
    for index, item in enumerate(entries):
        _LOGGER.debug(
            "Powertech discovery item bucket=%s index=%d metadata=%s",
            bucket,
            index,
            _redact_device_for_debug(item),
        )


def _iter_device_items(value):
    """Yield objects from a device bucket that can be object/list/null."""
    if value is None:
        return

    if isinstance(value, dict):
        yield value
        return

    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                yield item


def _extract_custom_names(value) -> dict[str, str]:
    """Best-effort extraction of UUID -> display name from backend custom_info."""
    result: dict[str, str] = {}

    def walk(item):
        if isinstance(item, dict):
            uuid = str(item.get("uuid") or item.get("uid") or "").strip()
            name = (
                item.get("display_name")
                or item.get("displayName")
                or item.get("device_name")
                or item.get("deviceName")
                or item.get("name")
            )
            if uuid and isinstance(name, str) and name.strip():
                result[uuid] = name.strip()
            for child in item.values():
                walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return result


def _device_value(item: dict, *keys: str):
    """Return the first populated value from alternative device field names."""
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return value
    return None


def get_devices(access_token: str) -> list[PowertechDevice]:
    """Read candidate Powertech AWS IoT gate devices from the account."""
    response = _request(
        "GET",
        "/v4.0/user/devices/",
        authorization=f"Bearer {access_token}",
    )

    custom_names = _extract_custom_names(response.get("custom_info"))

    for _bucket_name in (
        "admin_devices",
        "user_devices",
        "share_devices",
    ):
        _log_device_bucket(
            _bucket_name,
            response.get(_bucket_name),
        )

    custom_info = response.get("custom_info")
    if custom_info is not None:
        if isinstance(custom_info, dict):
            _LOGGER.debug(
                "Powertech discovery custom_info key_count=%d",
                len(custom_info),
            )
        elif isinstance(custom_info, list):
            _LOGGER.debug(
                "Powertech discovery custom_info list_items=%d",
                len(custom_info),
            )
        else:
            _LOGGER.debug(
                "Powertech discovery custom_info type=%s",
                type(custom_info).__name__,
            )

    devices: list[PowertechDevice] = []
    seen: set[str] = set()
    skipped_ouranos = False

    for bucket in ("admin_devices", "user_devices", "share_devices"):
        for raw_item in _iter_device_items(response.get(bucket)):
            for item in _iter_candidate_device_items(raw_item):
                uuid = str(
                    _device_value(
                        item,
                        "uuid",
                        "UID",
                        "uid",
                        "device_uuid",
                    )
                    or ""
                ).strip()
                endpoint = str(
                    _device_value(
                        item,
                        "iot_endpoint",
                        "awsEndpoint",
                        "aws_endpoint",
                        "endpoint",
                    )
                    or ""
                ).strip()

                if not uuid or uuid in seen:
                    continue

                device_type = _device_value(
                    item,
                    "devies_type",
                    "devices_type",
                    "device_type",
                    "deviceType",
                )
                product_type = _device_value(
                    item,
                    "product_type",
                    "productType",
                )
                uuid_type = _device_value(item, *_UUID_TYPE_KEYS)
                safe_uuid_type, uuid_transport = _uuid_type_metadata(item)

                # Explicit non-AWS records without an AWS endpoint do not
                # need AWS provisioning. Preserve passive validation for
                # ambiguous or endpoint-bearing records. Never infer the
                # transport from the model name (including PS19001).
                if (
                    uuid_transport in ("bluetooth_only", "tuya", "ouranos_p2p")
                    and not endpoint
                ):
                    if uuid_transport == "ouranos_p2p":
                        skipped_ouranos = True
                    _LOGGER.debug(
                        "Powertech discovery skipped non-AWS transport; "
                        "fingerprint=%s uuid_type=%s uuid_transport=%s",
                        _fingerprint(uuid), safe_uuid_type, uuid_transport,
                    )
                    continue

                friendly_name = custom_names.get(uuid)
                if not friendly_name and bucket == "share_devices":
                    share_name = (
                        raw_item.get("custom_group_name")
                        or raw_item.get("custom_user_display_name")
                    )
                    if isinstance(share_name, str) and share_name.strip():
                        friendly_name = share_name.strip()

                if friendly_name:
                    label = friendly_name
                else:
                    model_text = str(device_type or "Powertech Gate")
                    label = f"{model_text} · {uuid[:8]}"

                normalized_device_type = str(device_type or "").upper()
                pedestrian_supported = (
                    normalized_device_type in KNOWN_PEDESTRIAN_MODELS
                )
                experimental_model = not pedestrian_supported

                _LOGGER.debug(
                    "Powertech selected AWS Thing identifier source=uuid "
                    "fingerprint=%s alternative_identifier_candidates=%s "
                    "uuid_type=%s uuid_transport=%s",
                    _fingerprint(uuid),
                    _identifier_candidates_for_debug(item),
                    safe_uuid_type,
                    uuid_transport,
                )

                devices.append(
                    PowertechDevice(
                        uuid=uuid,
                        endpoint=endpoint,
                        label=label,
                        device_type=(
                            str(device_type)
                            if device_type is not None
                            else None
                        ),
                        product_type=(
                            str(product_type)
                            if product_type is not None
                            else None
                        ),
                        uuid_type=(
                            str(uuid_type)
                            if uuid_type is not None
                            else None
                        ),
                        pedestrian_supported=pedestrian_supported,
                        experimental_model=experimental_model,
                    )
                )
                seen.add(uuid)

    _LOGGER.debug(
        "Powertech device list parsed; candidate_devices=%d",
        len(devices),
    )
    if not devices and skipped_ouranos:
        raise UnsupportedOuranosTransport("OURANOS P2P transport is not supported")
    return devices


def _pick(response: dict, *keys: str):
    """Pick the first populated response key."""
    for key in keys:
        value = response.get(key)
        if value not in (None, ""):
            return value
    return None


def create_user_certificate(
    access_token: str,
) -> tuple[str, str, str, str]:
    """Create an AWS IoT user certificate.

    RequestAwsUserCertificateCreate extends RequestAwsAppType, whose Android
    body is exactly {"app": 0}.
    """
    response = _request(
        "PUT",
        "/v4.0/devices/iot/user/certificate/",
        body={"app": 0},
        authorization=f"Bearer {access_token}",
    )

    endpoint = _pick(response, "endpoint")
    certificate_arn = _pick(
        response,
        "user_certificateArn",
        "user_certificate_arn",
        "certificateArn",
        "certificate_arn",
        "certificateARN",
    )
    certificate_pem = _pick(
        response,
        "certificatePem",
        "certificate_pem",
        "certificatePEM",
        "certificate",
    )
    private_key = _pick(
        response,
        "PrivateKey",
        "privateKey",
        "private_key",
        "privateKeyPem",
        "private_key_pem",
    )

    missing = [name for name, value in (
        ("endpoint", endpoint),
        ("certificate_arn", certificate_arn),
        ("certificate_pem", certificate_pem),
        ("private_key", private_key),
    ) if not value]
    if missing:
        # Only fixed field names are safe; response keys are untrusted.
        raise CertificateProvisionError(
            f"Incomplete certificate response. Missing fields: {', '.join(missing)}"
        )

    endpoint_text = str(endpoint)
    endpoint_matches_official = endpoint_text == OFFICIAL_WBT_AWS_ENDPOINT
    log_endpoint = _LOGGER.debug if endpoint_matches_official else _LOGGER.warning
    log_endpoint(
        "Powertech AWS endpoint diagnostic; "
        "certificate_endpoint_matches_official=%s certificate_region=%s",
        endpoint_matches_official,
        _endpoint_region(endpoint_text),
    )

    return (
        endpoint_text,
        str(certificate_arn),
        str(certificate_pem),
        str(private_key),
    )


def attach_policy(
    access_token: str,
    *,
    endpoint: str,
    certificate_arn: str,
    uuid: str,
) -> None:
    """Attach the AWS IoT certificate policy to one device."""
    try:
        _request(
            "PUT",
            "/v4.0/devices/iot/device/policy/",
            body={
                "endpoint": endpoint,
                "user_certificateArn": certificate_arn,
                "uuid": uuid,
            },
            authorization=f"Bearer {access_token}",
        )
    except (InvalidAuth, CannotConnect):
        raise PolicyAttachError("Powertech AWS policy attach failed") from None


def discard_candidate_credentials(
    base_directory: str,
    cert_path: str,
    key_path: str,
) -> None:
    """Remove only the two files in a generated candidate directory."""
    certificate = Path(cert_path)
    key = Path(key_path)
    target = certificate.parent
    if (
        target.parent != Path(base_directory)
        or not target.name.startswith("candidate-")
        or certificate.name != "client.crt.pem"
        or key != target / "client.key.pem"
        or target.is_symlink()
    ):
        raise ValueError("Not an owned Powertech credential candidate")

    # Never recursively remove directories or follow a symlink to a file.
    certificate.unlink(missing_ok=True)
    key.unlink(missing_ok=True)
    try:
        target.rmdir()
    except FileNotFoundError:
        pass


def save_credentials(
    base_directory: str,
    *,
    uuid: str,
    certificate_pem: str,
    private_key: str,
) -> tuple[str, str]:
    """Write a new private pair without modifying any existing credentials."""
    base = Path(base_directory)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    # mkdtemp creates a private, unique directory (0700). The identifier is
    # hashed rather than used as a filesystem path.
    target = Path(tempfile.mkdtemp(prefix=f"candidate-{_fingerprint(uuid)}-", dir=base))
    cert_path = target / "client.crt.pem"
    key_path = target / "client.key.pem"

    try:
        for path, pem in ((cert_path, certificate_pem), (key_path, private_key)):
            # Exclusive creation with private permissions from the first write.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(pem.strip() + "\n")
    except BaseException:
        try:
            discard_candidate_credentials(base_directory, str(cert_path), str(key_path))
        except (OSError, ValueError):
            _LOGGER.warning("Could not clean incomplete Powertech credential candidate")
        raise

    return str(cert_path), str(key_path)


def provision(
    *,
    access_token: str,
    device: PowertechDevice,
    credentials_base_directory: str,
) -> tuple[str, str, str]:
    """Provision AWS credentials for one selected Powertech device."""
    (
        certificate_endpoint,
        certificate_arn,
        certificate_pem,
        private_key,
    ) = create_user_certificate(access_token)

    endpoint = certificate_endpoint or device.endpoint

    _LOGGER.debug(
        "Powertech AWS endpoint source diagnostic; "
        "discovery_endpoint_present=%s "
        "discovery_endpoint_matches_official=%s "
        "certificate_matches_discovery=%s",
        bool(device.endpoint),
        (
            device.endpoint == OFFICIAL_WBT_AWS_ENDPOINT
            if device.endpoint
            else None
        ),
        (
            certificate_endpoint == device.endpoint
            if device.endpoint
            else None
        ),
    )

    attach_policy(
        access_token,
        endpoint=endpoint,
        certificate_arn=certificate_arn,
        uuid=device.uuid,
    )

    _LOGGER.debug(
        "AWS IoT policy attach completed for device=%s",
        _fingerprint(device.uuid),
    )

    cert_path, key_path = save_credentials(
        credentials_base_directory,
        uuid=device.uuid,
        certificate_pem=certificate_pem,
        private_key=private_key,
    )

    _LOGGER.debug(
        "Automatic Powertech provisioning completed for device=%s",
        _fingerprint(device.uuid),
    )
    return endpoint, cert_path, key_path
