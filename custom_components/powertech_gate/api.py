"""AWS IoT client used by the Powertech PW200 integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import json
import logging
import re
from pathlib import Path
import ssl
import threading
import time
import uuid

import paho.mqtt.client as mqtt

from .legacy_status import parse_command_ack, parse_status_reply
from .status_feedback import FEEDBACK_MAX_AGE, StatusPoller

from .const import (
    DEFAULT_PORT,
    STATE_CLOSED,
    STATE_CLOSING,
    STATE_FACTORY,
    STATE_OPEN,
    STATE_OPENING,
    STATE_PARTIAL_OPEN,
    STATE_PARTIAL_OPENING,
    STATE_STOPPED,
    STATE_UNKNOWN,
)

_LOGGER = logging.getLogger(__name__)


def _mqtt_reason_code(reason: object) -> str:
    """Return only a bounded numeric MQTT reason code or a fixed fallback."""
    value = reason if type(reason) is int else getattr(reason, "value", None)
    return str(value) if type(value) is int and 0 <= value <= 255 else "unknown"


def _reported_text(value: object) -> str | None:
    """Keep nonempty text without guessing a device-specific format."""
    return value if isinstance(value, str) and value.strip() else None


def _reported_bool(value: object) -> bool | None:
    """Do not coerce descriptive text or integers to connection state."""
    return value if type(value) is bool else None


def format_mac(raw: object) -> str | None:
    """Normalize conventional MAC formats; reject invalid registry identifiers."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not re.fullmatch(
        r"(?:[0-9A-Fa-f]{12}|(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}"
        r"|(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}|(?:[0-9A-Fa-f]{2} ){5}[0-9A-Fa-f]{2}"
        r"|(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4})", text,
    ):
        return None
    cleaned = re.sub(r"[:. -]", "", text).upper()
    if cleaned in ("000000000000", "FFFFFFFFFFFF"):
        return None
    return ":".join(cleaned[i:i + 2] for i in range(0, 12, 2))


def _reported_metadata(reported: dict, key: str, previous, normalize):
    """Keep omitted fields; clear explicit invalid values without logging them."""
    if key not in reported:
        return previous
    value = reported[key]
    normalized = normalize(value)
    if normalized is None and value is not None:
        _LOGGER.warning("Invalid Powertech shadow metadata; field=%s", key)
    return normalized


def _valid_device_info(value: object) -> bool:
    """Accept nonempty reported device information without assuming a model."""
    return isinstance(value, str) and any(part.strip() for part in value.split(","))


def _valid_uart_version(value: object) -> bool:
    """UART versions are byte-sized integers, never booleans or floats."""
    return type(value) is int and 0 <= value <= 255


def _parse_hex_bytes(value: object) -> list[int] | None:
    """Accept comma-separated ASCII hexadecimal bytes, without coercion."""
    if not isinstance(value, str):
        return None
    parts = [part.strip(" \t") for part in value.split(",")]
    if not all(re.fullmatch(r"[0-9A-Fa-f]{1,2}", part) for part in parts):
        return None
    return [int(part, 16) for part in parts]


def _parse_dev_status(value: object) -> list[int] | None:
    """Validate all status fields, including bytes beyond the first four."""
    values = _parse_hex_bytes(value)
    return values if values is not None and len(values) >= 4 else None


def _parse_position_payload(payload: str) -> int | None:
    """Accept bounded ASCII decimal travel with an optional percent suffix."""
    match = re.fullmatch(r"([0-9]{1,3})%?", payload.strip(" \t\r\n"))
    if match is None:
        return None
    position = int(match[1])
    return position if position <= 100 else None


@dataclass(slots=True)
class PW200State:
    """Current PW200 state."""

    gate_state: str = STATE_UNKNOWN
    position: int | None = None
    online: bool | None = None
    ip_address: str | None = None
    wifi_mac: str | None = None
    wbt_version: str | None = None
    uart_version: int | None = None
    device_info: str | None = None
    raw_status: str | None = None
    last_ack: str | None = None
    # An invalid or replayed ACK must not expose a cached legacy shadow as
    # new pedestrian closure evidence.
    legacy_ack_uncertain: bool = False
    # PS19001 shadow status does not reliably represent movement. Keep the
    # event-based position separate from shadow-derived endpoint estimates.
    position_received: bool = False
    pedestrian_open_pending: bool = False
    status_received: bool = False
    status_text: str | None = None
    opening_mode: str = "unknown"
    feedback_updated_at: float | None = None
    # Missing metadata at startup is distinct from explicitly invalid reports.
    device_info_invalid: bool = False
    uart_version_invalid: bool = False

    @property
    def feedback_metadata_invalid(self) -> bool:
        return (
            self.device_info_invalid or self.uart_version_invalid
            or (self.device_info is not None and not _valid_device_info(self.device_info))
            or (self.uart_version is not None and not _valid_uart_version(self.uart_version))
        )


class PW200Client:
    """Powertech/EyeOpen AWS IoT client."""

    def __init__(
        self,
        *,
        endpoint: str,
        thing_id: str,
        source_id: str,
        cert_path: str,
        key_path: str,
        ca_path: str | None,
        event_loop,
        device_label: str | None = None,
        device_type: str | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.thing_id = thing_id
        self.source_id = source_id
        self.cert_path = cert_path
        self.key_path = key_path
        self.ca_path = ca_path or None
        self._event_loop = event_loop
        self.device_label = device_label or "Powertech Gate"
        self.device_type = device_type

        self.state = PW200State()
        self.status_poller = StatusPoller(self)
        self.status_feedback_enabled = False
        self._system_status_generation = 0
        self._live_position_generation = 0
        self._status_read_position_generation = 0
        self._status_publish_generation: int | None = None
        self._status_publish_reply: dict | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._connected = threading.Event()
        self._last_disconnect_reason: str | None = None

        # AWS shadow GET is safe only after both response subscriptions are
        # acknowledged. These flags/counters contain no sensitive payloads.
        self._shadow_subscribed = threading.Event()
        self._shadow_subscription_status: dict[str, bool] = {}
        self._pending_subscriptions: dict[int, str] = {}
        # Serialise message-state changes with completion of a status publish.
        # Never hold this lock while calling Paho publish.
        self._shadow_lock = threading.RLock()
        self._shadow_get_requests = 0
        self._shadow_get_accepted = 0
        self._shadow_get_rejected = 0
        self._last_shadow_get_at = 0.0
        self._shadow_publish_failures = 0

        # Passive activity counters used only for privacy-safe diagnostics.
        self._passive_command_ack_messages = 0
        self._passive_position_messages = 0

        # Validation-session MQTT lifecycle diagnostics. These counters are
        # deliberately preserved across reconnects.
        self._successful_connects = 0
        self._disconnect_events = 0
        self._manual_reconnect_attempts = 0
        self._manual_reconnect_failures = 0
        self._last_manual_reconnect_at = 0.0

        # Transient only; never persisted or logged. A reported but invalid
        # PIN is distinct from a PIN that has never been reported.
        self._pin_observation: tuple[bool, str | None] = (False, None)

        self._topic_shadow_get = (
            f"$aws/things/{thing_id}/shadow/get"
        )
        self._topic_shadow_ok = (
            f"$aws/things/{thing_id}/shadow/get/accepted"
        )
        self._topic_shadow_err = (
            f"$aws/things/{thing_id}/shadow/get/rejected"
        )
        self._topic_shadow_update = (
            f"$aws/things/{thing_id}/shadow/update/accepted"
        )
        self._topic_position = f"{thing_id}/position"
        self._topic_cmd_rx = f"{thing_id}/wbt01Rx"
        self._topic_cmd_tx = f"{thing_id}/wbt01Tx"

        self._mqtt = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"ha-pw200-{uuid.uuid4()}",
            protocol=mqtt.MQTTv311,
        )
        self._mqtt.on_connect = self._on_connect
        self._mqtt.on_disconnect = self._on_disconnect
        self._mqtt.on_subscribe = self._on_subscribe
        self._mqtt.on_message = self._on_message
        self._mqtt.reconnect_delay_set(min_delay=1, max_delay=3)

        self._mqtt.tls_set(
            ca_certs=self.ca_path,
            certfile=self.cert_path,
            keyfile=self.key_path,
            cert_reqs=ssl.CERT_REQUIRED,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )

    @property
    def decoded_pin(self) -> str | None:
        """Return the transient gate PIN decoded from the current shadow."""
        return self._pin_observation[1]

    @staticmethod
    def decode_wbt_pin(value: object) -> str | None:
        """Decode EyeOpen's reversible WBT PIN representation."""
        values = _parse_hex_bytes(value)
        if values is None or len(values) != 6:
            return None
        try:
            decoded = bytearray()
            for index, raw in enumerate(values):
                transformed = (~raw) & 0xFF
                transformed = ((transformed + 1) if index % 2 == 0 else (transformed - 1)) & 0xFF
                decoded.append(transformed)
            result = decoded.decode("ascii")
        except UnicodeDecodeError:
            return None
        return result if len(result) == 6 and result.isdigit() else None

    @property
    def is_connected(self) -> bool:
        """Return whether MQTT is currently connected."""
        return self._connected.is_set()

    @property
    def runtime_mqtt_ready(self) -> bool:
        """Whether the broker and both shadow response subscriptions are ready."""
        with self._shadow_lock:
            return self.is_connected and self._shadow_subscribed.is_set()

    @property
    def last_disconnect_reason(self) -> str | None:
        """Return the last safe disconnect code, or None before a disconnect."""
        return self._last_disconnect_reason

    @property
    def display_model(self) -> str:
        """Best available model/product identifier."""
        state = self.state
        info = state.device_info
        if state.device_info_invalid or (info is not None and not _valid_device_info(info)):
            return "unknown"
        if info:
            parts = [part.strip() for part in info.split(",")]
            if len(parts) >= 2 and parts[1]:
                return parts[1]
            if parts and parts[0]:
                return parts[0]
        if self.device_type:
            return self.device_type
        return "WBT01"

    @property
    def uses_position_feedback(self) -> bool:
        """Use the validated position stream for PS19001 cover feedback."""
        return self.display_model == "PS19001"

    @property
    def display_name(self) -> str:
        """Human-readable Home Assistant device name."""
        label = (self.device_label or "").strip()
        if label and not label.lower().startswith("powertech iot device"):
            return label
        model = self.display_model
        return f"Powertech {model}" if model else "Powertech Gate"

    @staticmethod
    def validate_files(
        cert_path: str,
        key_path: str,
        ca_path: str | None,
    ) -> None:
        """Validate certificate files without connecting."""
        for item in (cert_path, key_path):
            if not Path(item).is_file():
                raise FileNotFoundError(item)

        if ca_path and not Path(ca_path).is_file():
            raise FileNotFoundError(ca_path)

        context = (
            ssl.create_default_context(cafile=ca_path)
            if ca_path
            else ssl.create_default_context()
        )
        context.load_cert_chain(
            certfile=cert_path,
            keyfile=key_path,
        )

    def start(self) -> None:
        """Connect and start the Paho network thread."""
        _LOGGER.info(
            "Connecting Powertech Gate MQTT client"
        )
        self._mqtt.connect(
            self.endpoint,
            DEFAULT_PORT,
            keepalive=60,
        )
        self._mqtt.loop_start()

    def stop(self) -> None:
        """Disconnect MQTT."""
        try:
            self._mqtt.disconnect()
        finally:
            self._mqtt.loop_stop()

    # Keep retries inside the existing 12-second validation window; no gate
    # movement commands are sent during this process.
    SHADOW_RETRY_INTERVAL_SECONDS = 3.0

    def request_shadow(self) -> bool:
        """Request shadow only after MQTT confirms response subscriptions.

        Returns whether MQTT accepted the publish request (not whether AWS
        delivered a shadow). The payload is fixed and contains no identifiers.
        """
        if not self.is_connected or not self._shadow_subscribed.is_set():
            _LOGGER.debug(
                "Powertech shadow GET deferred; mqtt_connected=%s "
                "subscriptions_ready=%s",
                self.is_connected,
                self._shadow_subscribed.is_set(),
            )
            return False

        with self._shadow_lock:
            # Set before publish: the callback could receive the response
            # immediately on a different thread.
            self._last_shadow_get_at = time.monotonic()
            self._shadow_get_requests += 1
            request_number = self._shadow_get_requests

        info = self._mqtt.publish(self._topic_shadow_get, "{}", qos=0)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            with self._shadow_lock:
                self._shadow_publish_failures += 1
            _LOGGER.warning(
                "Powertech shadow GET publish failed; rc=%s",
                info.rc,
            )
            return False

        _LOGGER.debug(
            "Powertech shadow GET queued; attempt=%d", request_number
        )
        return True

    def wait_for_shadow_capabilities(
        self,
        timeout: float = 12.0,
    ) -> tuple[bool, dict[str, bool]]:
        """Passively validate AWS/WBT shadow and retry missed GETs safely.

        No OPEN, CLOSE, STOP or pedestrian commands are sent here.
        """
        timeout = max(timeout, 30.0)
        deadline = time.monotonic() + timeout
        _LOGGER.debug(
            "Powertech passive MQTT observation window started; "
            "duration_seconds=%d",
            int(timeout),
        )

        while time.monotonic() < deadline:
            now = time.monotonic()
            valid, capabilities, _ = self.shadow_validation_result()
            if valid:
                return True, capabilities

            if not self.is_connected:
                with self._shadow_lock:
                    last_manual_reconnect = self._last_manual_reconnect_at

                if (
                    not last_manual_reconnect
                    or now - last_manual_reconnect >= 5.0
                ):
                    with self._shadow_lock:
                        self._last_manual_reconnect_at = now
                        self._manual_reconnect_attempts += 1
                        reconnect_attempt = self._manual_reconnect_attempts

                    _LOGGER.debug(
                        "Powertech MQTT reconnect attempt; attempt=%d",
                        reconnect_attempt,
                    )
                    try:
                        reconnect_rc = self._mqtt.reconnect()
                    except Exception as err:
                        with self._shadow_lock:
                            self._manual_reconnect_failures += 1
                        _LOGGER.warning(
                            "Powertech MQTT reconnect attempt failed; "
                            "error_type=%s",
                            type(err).__name__,
                        )
                    else:
                        _LOGGER.debug(
                            "Powertech MQTT reconnect call returned; rc=%s",
                            reconnect_rc,
                        )

            if self._shadow_subscribed.is_set():
                with self._shadow_lock:
                    last_request = self._last_shadow_get_at

                if (
                    not last_request
                    or time.monotonic() - last_request
                    >= self.SHADOW_RETRY_INTERVAL_SECONDS
                ):
                    self.request_shadow()


            time.sleep(0.1)

        with self._shadow_lock:
            attempts = self._shadow_get_requests
            accepted = self._shadow_get_accepted
            rejected = self._shadow_get_rejected
            publish_failures = self._shadow_publish_failures
            passive_command_ack_messages = (
                self._passive_command_ack_messages
            )
            passive_position_messages = (
                self._passive_position_messages
            )
            successful_connects = self._successful_connects
            disconnect_events = self._disconnect_events
            manual_reconnect_attempts = self._manual_reconnect_attempts
            manual_reconnect_failures = self._manual_reconnect_failures
            confirmed = sorted(
                topic
                for topic, ok in self._shadow_subscription_status.items()
                if ok
            )
            failed = sorted(
                topic
                for topic, ok in self._shadow_subscription_status.items()
                if not ok
            )

        _LOGGER.warning(
            "Powertech shadow validation timed out; mqtt_connected=%s "
            "subscriptions_ready=%s confirmed=%s failed=%s "
            "get_attempts=%d get_accepted=%d get_rejected=%d "
            "publish_failures=%d "
            "passive_command_ack_messages=%d "
            "passive_position_messages=%d successful_connects=%d "
            "disconnect_events=%d reconnect_attempts=%d "
            "reconnect_failures=%d",
            self.is_connected,
            self._shadow_subscribed.is_set(),
            confirmed,
            failed,
            attempts,
            accepted,
            rejected,
            publish_failures,
            passive_command_ack_messages,
            passive_position_messages,
            successful_connects,
            disconnect_events,
            manual_reconnect_attempts,
            manual_reconnect_failures,
        )
        return False, self._shadow_capabilities()

    def shadow_validation_result(self) -> tuple[bool, dict[str, bool], str | None]:
        """Read one validation observation; the PIN itself is never diagnostic data."""
        with self._shadow_lock:
            state = self.state
            pin_reported, pin = self._pin_observation
        capabilities = {
            "dev_info": not state.device_info_invalid and _valid_device_info(state.device_info),
            "dev_status": _parse_dev_status(state.raw_status) is not None,
            "wbt_version": bool(state.wbt_version),
            "uart_version": not state.uart_version_invalid and _valid_uart_version(state.uart_version),
            "pin_verification": pin is not None,
            "pin_invalid": pin_reported and pin is None,
        }
        valid = (not state.feedback_metadata_invalid and capabilities["dev_info"]
                 and capabilities["dev_status"] and not capabilities["pin_invalid"])
        return valid, capabilities, pin

    def _shadow_capabilities(self) -> dict[str, bool]:
        """Return only boolean capability indicators for diagnostics."""
        return self.shadow_validation_result()[1]

    @property
    def system_status_generation(self) -> int:
        """Count valid non-retained status replies, not physical confirmations."""
        with self._shadow_lock:
            return self._system_status_generation

    @property
    def uses_access_mode_feedback(self) -> bool:
        state = self.state
        return (self.status_feedback_enabled and not state.feedback_metadata_invalid
                and self.uses_position_feedback and type(state.uart_version) is int
                and state.uart_version == 1)

    @property
    def live_feedback_available(self) -> bool:
        stamp = self.state.feedback_updated_at
        return (self.is_connected and self.uses_access_mode_feedback
                and stamp is not None and time.monotonic() - stamp <= FEEDBACK_MAX_AGE)

    @property
    def physical_gate_closed(self) -> bool | None:
        if not self.live_feedback_available:
            return None
        if self.state.status_received:
            return self.state.gate_state == STATE_CLOSED
        # A zero travel value alone is ambiguous during opening, closing or
        # an interrupted cycle. Only a fresh CLOSED status establishes closure.
        if self.state.position_received and self.state.position not in (None, 0):
            return False
        return None

    def _invalidate_live_feedback(self, state: PW200State | None = None) -> None:
        """Discard physical observations and require a new local status read."""
        with self._shadow_lock:
            self._live_position_generation += 1
            self.state = replace(
                self.state if state is None else state, gate_state=STATE_UNKNOWN, position=None,
                position_received=False, status_received=False, status_text=None,
                opening_mode="unknown", feedback_updated_at=None,
                pedestrian_open_pending=False,
            )

    def _apply_live_status(self, parsed: dict) -> None:
        """Apply verified legacy feedback without treating PED as a mode."""
        text, position = parsed["status"], parsed["status_position"]
        word = text.rsplit(" ", 1)[-1]
        # A gap in physical observations may hide a complete movement cycle.
        # Do not infer the current access mode from expired feedback.
        mode = self.state.opening_mode if self.live_feedback_available else "unknown"
        if word == "CLOSED" and position <= 5:
            gate_state, mode = STATE_CLOSED, "closed"
        elif word == "OPENING":
            gate_state = STATE_OPENING
            if self.physical_gate_closed is True:
                mode = "unknown"
        elif word in ("CLOSING", "CLOSEING"):
            gate_state = STATE_CLOSING
        elif word in ("OPEN", "OPENED"):
            gate_state = STATE_OPEN
            if position >= 95:
                mode = "full"
        else:
            gate_state = STATE_STOPPED
            if text == "SINGLE STOPPED" and position > 5:
                mode = "pedestrian"
        self.state = replace(
            self.state, gate_state=gate_state, position=position,
            position_received=True, status_received=True, status_text=text,
            opening_mode=mode, feedback_updated_at=time.monotonic(),
            pedestrian_open_pending=False,
        )

    def request_fresh_system_status(self) -> bool:
        """Publish only the verified PS19001 UART1 read-only command."""
        with self._shadow_lock:
            if not self.uses_access_mode_feedback or not self.is_connected:
                return False
            if self._shadow_subscription_status.get("command_ack") is not True:
                return False
            if self._status_publish_generation is not None:
                return False
            position_generation = self._live_position_generation
            self._status_publish_generation = position_generation
            self._status_publish_reply = None

        published = False
        try:
            info = self._mqtt.publish(
                self._topic_cmd_rx, payload=f"c=READ STATUS;src={self.source_id}", qos=0,
            )
            published = info.rc == mqtt.MQTT_ERR_SUCCESS
            return published
        finally:
            # The network thread can deliver a status before publish returns.
            # Commit it only after success, and only if no intervening
            # observation/scope transition invalidated the read boundary.
            with self._shadow_lock:
                reply = self._status_publish_reply
                self._status_publish_generation = None
                self._status_publish_reply = None
                if published:
                    self._status_read_position_generation = position_generation
                    if (reply is not None and
                            self._live_position_generation == position_generation
                            and self.uses_access_mode_feedback and self.is_connected):
                        self._apply_live_status(reply)
                        self._notify()

    def open_gate(self) -> None:
        self._publish_command("FULL OPEN")

    def close_gate(self) -> None:
        self._publish_command("FULL CLOSE")

    def stop_gate(self) -> None:
        self._publish_command("STOP")

    def pedestrian_open(self) -> None:
        self._publish_command("PED OPEN")

    def pedestrian_close(self) -> None:
        # Match the official EyeOpen Android app: pedestrian mode is opened
        # with PED OPEN, but closing uses the normal FULL CLOSE command.
        self._publish_command("FULL CLOSE")

    def _publish_command(self, command: str) -> None:
        if not self._connected.is_set():
            raise RuntimeError(
                "Powertech MQTT client is not connected"
            )

        payload = (
            f"c={command};src={self.source_id}"
        )
        _LOGGER.info(
            "Powertech TX: %s",
            command,
        )

        info = self._mqtt.publish(
            self._topic_cmd_rx,
            payload=payload,
            qos=0,
        )

        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(
                f"Powertech publish failed, rc={info.rc}"
            )

        info.wait_for_publish(timeout=5)

    def add_listener(
        self,
        listener: Callable[[], None],
    ) -> Callable[[], None]:
        """Register a state listener with an independently cancellable callback."""
        def notify_if_registered() -> None:
            # The MQTT thread may already have queued a callback when HA
            # removes an entity or unloads an entry. Do not deliver it then.
            if notify_if_registered in self._listeners:
                listener()

        self._listeners.add(notify_if_registered)

        def remove() -> None:
            self._listeners.discard(notify_if_registered)

        return remove

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            self._event_loop.call_soon_threadsafe(
                listener
            )

    def _on_connect(
        self,
        client,
        userdata,
        flags,
        reason_code,
        properties=None,
    ) -> None:
        _LOGGER.info(
            "Powertech MQTT connect result: code=%s",
            _mqtt_reason_code(reason_code),
        )

        if reason_code.is_failure:
            return

        with self._shadow_lock:
            self._successful_connects += 1
            successful_connects = self._successful_connects

        if successful_connects > 1:
            _LOGGER.info(
                "Powertech MQTT reconnected; reconnect_count=%d",
                successful_connects - 1,
            )
            # A late callback from the previous session must not restore
            # availability with old physical observations or command hints.
            self._invalidate_live_feedback(replace(
                self.state, online=False, last_ack=None, legacy_ack_uncertain=True,
            ))

        # Reconnects start with a new set of SUBACKs. Avoid accepting an
        # earlier connection's subscription readiness.
        self._shadow_subscribed.clear()
        with self._shadow_lock:
            self._pending_subscriptions.clear()
            self._shadow_subscription_status.clear()
            self._last_shadow_get_at = 0.0

        self._connected.set()
        self._last_disconnect_reason = None
        self._notify()

        topics = (
            ("shadow_accepted", self._topic_shadow_ok),
            ("shadow_rejected", self._topic_shadow_err),
            ("shadow_updated", self._topic_shadow_update),
            ("position", self._topic_position),
            ("command_ack", self._topic_cmd_tx),
        )
        for name, topic in topics:
            rc, mid = client.subscribe(topic, qos=0)
            if rc != mqtt.MQTT_ERR_SUCCESS:
                with self._shadow_lock:
                    self._shadow_subscription_status[name] = False
                _LOGGER.warning(
                    "Powertech MQTT subscribe request failed; "
                    "topic_kind=%s rc=%s", name, rc,
                )
            else:
                with self._shadow_lock:
                    self._pending_subscriptions[mid] = name
                _LOGGER.debug(
                    "Powertech MQTT subscription requested; topic_kind=%s",
                    name,
                )
        # Do not request the shadow yet: wait for both GET response SUBACKs.

    def _on_subscribe(
        self,
        client,
        userdata,
        mid,
        reason_code_list,
        properties=None,
    ) -> None:
        """Confirm AWS subscription readiness before the first shadow GET."""
        with self._shadow_lock:
            name = self._pending_subscriptions.pop(mid, None)
        if name is None:
            _LOGGER.debug("Powertech MQTT received untracked SUBACK")
            return

        accepted = bool(reason_code_list) and all(
            not (
                reason.is_failure
                if hasattr(reason, "is_failure")
                else int(reason) >= 128
            )
            for reason in reason_code_list
        )
        with self._shadow_lock:
            self._shadow_subscription_status[name] = accepted
            ready = (
                self._shadow_subscription_status.get("shadow_accepted") is True
                and self._shadow_subscription_status.get("shadow_rejected") is True
            )

        _LOGGER.debug(
            "Powertech MQTT subscription acknowledged; "
            "topic_kind=%s accepted=%s", name, accepted,
        )
        if not accepted:
            _LOGGER.warning(
                "Powertech MQTT subscription rejected; topic_kind=%s",
                name,
            )

        if ready and not self._shadow_subscribed.is_set():
            self._shadow_subscribed.set()
            _LOGGER.debug("Powertech MQTT shadow response subscriptions ready")
            self.request_shadow()

    def _on_disconnect(
        self,
        client,
        userdata,
        disconnect_flags,
        reason_code,
        properties=None,
    ) -> None:
        safe_reason_code = _mqtt_reason_code(reason_code)

        with self._shadow_lock:
            self._disconnect_events += 1
            disconnect_count = self._disconnect_events

        _LOGGER.warning(
            "Powertech MQTT disconnected during validation; "
            "code=%s disconnect_count=%d",
            safe_reason_code,
            disconnect_count,
        )
        self._connected.clear()
        self._shadow_subscribed.clear()
        self._last_disconnect_reason = safe_reason_code
        # Feedback from the previous connection cannot confirm physical
        # closure or an access mode after reconnecting.
        # Keep passive protocol/PIN validation metadata for the final
        # validation snapshot, but discard runtime feedback for every model.
        self._invalidate_live_feedback(replace(
            self.state, online=False, last_ack=None, legacy_ack_uncertain=True,
        ))
        self._notify()

    def _on_message(
        self,
        client,
        userdata,
        msg,
    ) -> None:
        # The Paho callback and the executor completing a status publish can
        # run concurrently. Keep their state updates ordered, without holding
        # the lock across any MQTT operation.
        with self._shadow_lock:
            self._process_message(msg)

    def _process_message(self, msg) -> None:
        payload = msg.payload.decode(
            "utf-8",
            errors="replace",
        )

        if msg.topic == self._topic_cmd_tx:
            with self._shadow_lock:
                self._passive_command_ack_messages += 1
                command_ack_count = self._passive_command_ack_messages
            _LOGGER.debug(
                "Powertech passive MQTT activity observed; "
                "topic_kind=command_ack count=%d",
                command_ack_count,
            )

            if self.state.feedback_metadata_invalid:
                return

            parsed = parse_status_reply(payload)
            command_ack = parse_command_ack(payload)
            retained = getattr(msg, "retain", False)
            duplicate = getattr(msg, "dup", False)
            if (parsed.get("ack") == "ACK STATUS" and 0 <= parsed["status_position"] <= 100
                    and not retained):
                if self.uses_access_mode_feedback:
                    if self.is_connected:
                        with self._shadow_lock:
                            if not duplicate:
                                self._system_status_generation += 1
                            read_after_position = (
                                self._status_read_position_generation == self._live_position_generation
                            )
                        if not duplicate and read_after_position:
                            self._apply_live_status(parsed)
                        else:
                            if (not duplicate
                                    and self._status_publish_generation == self._live_position_generation):
                                # A fast reply is provisional until the publish
                                # result is known. A later observation invalidates it.
                                self._status_publish_reply = parsed
                            if (self.physical_gate_closed is True
                                    and not (parsed["status"].rsplit(" ", 1)[-1] == "CLOSED"
                                             and parsed["status_position"] <= 5)):
                                # An uncorrelated adverse observation may revoke
                                # closure, but cannot establish a new direction.
                                self._invalidate_live_feedback()
                else:
                    with self._shadow_lock:
                        self._system_status_generation += 1

            # Store only a canonical, fresh acknowledgement. Status replies
            # already passed the bounded parser; metadata suffixes are never
            # copied to entity state or diagnostics.
            accepted_ack = None
            if not retained and not duplicate:
                accepted_ack = (f"ACK STATUS:{parsed['status']},{parsed['status_position']}"
                                if parsed else command_ack)
            legacy_ack_uncertain = (
                accepted_ack is None
                or (self.state.legacy_ack_uncertain
                    and accepted_ack not in ("ACK PED OPEN", "ACK PED CLOSE", "ACK FULL CLOSE"))
            )
            self.state = replace(
                self.state,
                last_ack=accepted_ack,
                legacy_ack_uncertain=legacy_ack_uncertain,
                pedestrian_open_pending=(
                    True if self.uses_position_feedback
                    and not retained
                    and command_ack == "ACK PED OPEN"
                    else self.state.pedestrian_open_pending
                ),
            )
            self._notify()
            return

        if msg.topic == self._topic_position:
            with self._shadow_lock:
                self._passive_position_messages += 1
                position_count = self._passive_position_messages
            _LOGGER.debug(
                "Powertech passive MQTT activity observed; "
                "topic_kind=position count=%d",
                position_count,
            )

            if self.state.feedback_metadata_invalid:
                return

            position = _parse_position_payload(payload)
            if position is None:
                _LOGGER.warning("Invalid Powertech position payload")
                return

            retained = getattr(msg, "retain", False)
            if self.uses_position_feedback and retained:
                # Retained values have no timestamp and cannot supersede a
                # live observation or a just-acknowledged command.
                return

            access_mode_feedback = self.uses_access_mode_feedback
            if access_mode_feedback:
                if not self.is_connected:
                    return
                if getattr(msg, "dup", False):
                    if position > 0 and self.physical_gate_closed is True:
                        self._invalidate_live_feedback()
                        self._notify()
                    return
                # Independent observations invalidate the previous local read
                # boundary; a later successful read is required for status.
                with self._shadow_lock:
                    self._live_position_generation += 1
            elif retained or getattr(msg, "dup", False):
                # A replay cannot re-establish an endpoint after reconnect.
                if position > 0 and (self.state.gate_state == STATE_CLOSED
                                     or self.state.position == 0):
                    self._invalidate_live_feedback(replace(
                        self.state, last_ack=None, legacy_ack_uncertain=True,
                    ))
                    self._notify()
                return
            if access_mode_feedback and position == 0 and self.physical_gate_closed is True:
                # The zero corroborates a fresh CLOSED reply, but does not
                # renew its timestamp or independently establish closure.
                self.state = replace(
                    self.state, position=position, position_received=True,
                    pedestrian_open_pending=False,
                )
                self._notify()
                return

            mode = self.state.opening_mode
            if access_mode_feedback and (position == 0 or not self.live_feedback_available):
                mode = "unknown"
            self.state = replace(
                self.state,
                position=position,
                gate_state=STATE_UNKNOWN if access_mode_feedback else self.state.gate_state,
                position_received=True,
                pedestrian_open_pending=False,
                status_received=False,
                status_text=None,
                opening_mode=("closed" if position == 0 and not access_mode_feedback else (
                    "unknown" if mode == "closed" else mode
                )),
                feedback_updated_at=(time.monotonic() if access_mode_feedback
                                     else self.state.feedback_updated_at),
            )
            self._notify()
            return

        if msg.topic == self._topic_shadow_err:
            with self._shadow_lock:
                self._shadow_get_rejected += 1
            # AWS IoT shadow/get/rejected normally includes a numeric error
            # code. Record only that code: the full error response may contain
            # request metadata and must not be copied into public logs.
            try:
                error = json.loads(payload)
            except (ValueError, RecursionError):
                error = None

            code = error.get("code") if isinstance(error, dict) else None
            if type(code) is not int:
                code = None

            _LOGGER.warning(
                "Powertech shadow request rejected; code=%s",
                code,
            )
            return

        if msg.topic not in (
            self._topic_shadow_ok,
            self._topic_shadow_update,
        ):
            return

        if msg.topic == self._topic_shadow_ok:
            with self._shadow_lock:
                self._shadow_get_accepted += 1
            _LOGGER.debug("Powertech shadow GET accepted")

        try:
            data = json.loads(payload)
        except (ValueError, RecursionError):
            _LOGGER.warning(
                "Invalid Powertech shadow JSON"
            )
            return

        if not isinstance(data, dict):
            _LOGGER.warning("Invalid Powertech shadow structure")
            return

        # A response without reported state (for example a desired-only
        # update) contains no new device observations.
        if "state" not in data:
            return
        shadow_state = data["state"]
        if not isinstance(shadow_state, dict):
            _LOGGER.warning("Invalid Powertech shadow structure")
            return
        if "reported" not in shadow_state:
            return
        reported = shadow_state["reported"]
        if not isinstance(reported, dict):
            _LOGGER.warning("Invalid Powertech shadow structure")
            return

        state = self.state
        device_info, device_info_invalid = state.device_info, state.device_info_invalid
        uart_version, uart_version_invalid = state.uart_version, state.uart_version_invalid
        if "DEV INFO" in reported:
            value = reported["DEV INFO"]
            device_info_invalid = not _valid_device_info(value)
            device_info = None if device_info_invalid else value
            if device_info_invalid:
                _LOGGER.warning("Invalid Powertech shadow device information")
        if "UART VER" in reported:
            value = reported["UART VER"]
            uart_version_invalid = not _valid_uart_version(value)
            uart_version = None if uart_version_invalid else value
            if uart_version_invalid:
                _LOGGER.warning("Invalid Powertech shadow UART version")
        metadata = replace(
            state, device_info=device_info, device_info_invalid=device_info_invalid,
            uart_version=uart_version, uart_version_invalid=uart_version_invalid,
        )
        metadata_invalid = metadata.feedback_metadata_invalid

        status_present = "DEV STATUS" in reported
        raw_status = reported["DEV STATUS"] if status_present else state.raw_status
        status_valid = _parse_dev_status(raw_status) is not None
        if status_present and not status_valid:
            _LOGGER.warning("Invalid Powertech shadow device status")
        pin_observation = self._pin_observation
        if "WBT PIN" in reported:
            decoded_pin = self.decode_wbt_pin(reported["WBT PIN"])
            pin_observation = (True, decoded_pin)
            if decoded_pin is None:
                _LOGGER.warning("Invalid Powertech shadow PIN metadata")

        previous_access_mode_feedback = self.uses_access_mode_feedback
        gate_state = self.state.gate_state
        position = self.state.position
        position_received = state.position_received
        last_ack = state.last_ack
        legacy_ack_uncertain = state.legacy_ack_uncertain

        if not metadata_invalid and status_present and not status_valid:
            # Malformed status cannot confirm a shadow-derived endpoint.
            # An independent PS19001 observation is not shadow evidence.
            if not (previous_access_mode_feedback and state.position_received):
                gate_state = STATE_UNKNOWN
                if not (self.uses_position_feedback and state.position_received):
                    position = None
                    position_received = False
                    last_ack = None
                    legacy_ack_uncertain = True
        elif (not metadata_invalid and status_present and status_valid
              and not getattr(msg, "retain", False) and not getattr(msg, "dup", False)):
            # Passive metadata may still be useful for protocol validation,
            # but a replayed shadow cannot establish current gate feedback.
            legacy_ack_uncertain = False
            if not (self.uses_access_mode_feedback and self.state.position_received):
                gate_state = self.decode_gate_state(raw_status)

            # Position topic is event based, so force
            # known physical end positions.
            preserve_position = self.uses_position_feedback and self.state.position_received
            if gate_state == STATE_CLOSED and not preserve_position:
                position = 0
            elif gate_state == STATE_OPEN and not preserve_position:
                position = 100

        elif (not metadata_invalid and status_present and status_valid
              and not previous_access_mode_feedback
              and gate_state == STATE_CLOSED
              and self.decode_gate_state(raw_status) != STATE_CLOSED
              and not (self.uses_position_feedback and position_received)):
            # An adverse replay can withdraw a shadow-derived closure,
            # but cannot establish a different endpoint.
            gate_state = STATE_UNKNOWN
            position = None
            position_received = False
            last_ack = None
            legacy_ack_uncertain = True

        updated = replace(
            metadata,
            gate_state=gate_state,
            position=position,
            position_received=position_received,
            online=_reported_metadata(reported, "Connected", state.online, _reported_bool),
            ip_address=_reported_metadata(reported, "IP", state.ip_address, _reported_text),
            wifi_mac=_reported_metadata(reported, "WiFi MAC", state.wifi_mac, format_mac),
            wbt_version=_reported_metadata(reported, "WBT VER", state.wbt_version, _reported_text),
            raw_status=raw_status if not metadata_invalid and status_valid else None,
            last_ack=None if metadata_invalid else last_ack,
            legacy_ack_uncertain=metadata_invalid or legacy_ack_uncertain,
        )

        if metadata_invalid:
            # Invalid metadata is not a legacy model fallback. Clear evidence
            # atomically and require corrected metadata and a new observation.
            self._invalidate_live_feedback(updated)
            with self._shadow_lock:
                self._pin_observation = pin_observation
            self._notify()
            return

        with self._shadow_lock:
            self.state = updated
            self._pin_observation = pin_observation
        # A model or UART metadata change can leave the validated feedback
        # scope without an MQTT disconnect. Never revive its cached evidence.
        if ((previous_access_mode_feedback or self.state.feedback_updated_at is not None)
                and not self.uses_access_mode_feedback):
            self._invalidate_live_feedback()
        self._notify()

    @staticmethod
    def decode_gate_state(
        status_string: object,
    ) -> str:
        """Decode DEV STATUS using EyeOpen's status logic."""
        values = _parse_dev_status(status_string)
        if values is None:
            return STATE_UNKNOWN

        b0 = values[0]
        b2 = values[2]
        b3 = values[3]

        factory_default = bool(b0 & 0x80)
        is_operation = bool(b2 & 0x40)
        is_stopped = bool(b2 & 0x20)
        is_pedestrian = bool(b2 & 0x10)
        is_open = bool(b3 & 0x80)

        if factory_default:
            return STATE_FACTORY

        if is_stopped and is_pedestrian:
            return STATE_PARTIAL_OPEN

        if not is_operation:
            return (
                STATE_OPEN
                if is_open
                else STATE_CLOSED
            )

        if is_stopped:
            return STATE_STOPPED

        if not is_open:
            return STATE_CLOSING

        if is_pedestrian:
            return STATE_PARTIAL_OPENING

        return STATE_OPENING
