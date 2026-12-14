"""Parse known legacy acknowledgements without retaining metadata."""

import re

_STATUS = re.compile(
    r"ACK STATUS:(?P<status>(?:PED |FULL |SINGLE )?"
    r"(?:CLOSED|OPEN|OPENED|OPENING|CLOSING|CLOSEING|STOPPED)),"
    r"(?P<position>[0-9]{1,3})"
)


_COMMAND_ACKS = frozenset({
    "ACK FULL OPEN", "ACK FULL CLOSE", "ACK PED OPEN", "ACK PED CLOSE", "ACK STOP",
})


def parse_command_ack(payload: object) -> str | None:
    """Return an exact known command token, discarding optional metadata."""
    if not isinstance(payload, str):
        return None
    token = payload.split(";", 1)[0].strip()
    return token if token in _COMMAND_ACKS else None


def parse_status_reply(payload: object) -> dict:
    """Accept only known status words and travel values from 0 to 100."""
    if not isinstance(payload, str):
        return {}
    match = _STATUS.fullmatch(payload.split(";", 1)[0].strip())
    if match is None or int(match["position"]) > 100:
        return {}
    return {"ack": "ACK STATUS", "status": match["status"],
            "status_position": int(match["position"])}
