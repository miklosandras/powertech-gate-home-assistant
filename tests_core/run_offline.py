"""Run the real-Core tests with an additional fail-closed network guard."""

from importlib.metadata import version
import os
import socket
import sys
import traceback

# Fail closed even if this script is invoked outside the CI isolation step.
if os.geteuid() == 0 or {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Core tests require an unprivileged, isolated network namespace")

blocked = []
local_binds = []


def deny_network(event, args):
    """Permit local event-loop sockets, but not external communication."""
    # ctypes.util.find_library uses this fixed, read-only loader-cache query
    # when importing ifaddr on Linux. Do not allow arbitrary child processes.
    if (
        event in {"subprocess.Popen", "os.posix_spawn"}
        and args[0] == "/sbin/ldconfig"
        and tuple(args[1]) == ("/sbin/ldconfig", "-p")
    ):
        return
    # A dependency may probe an ephemeral local port. This does not contact
    # a remote device. Allow only this narrow bind inside the isolated namespace.
    if event == "socket.bind":
        sock, address = args
        if (
            sock.family in (socket.AF_INET, socket.AF_INET6)
            and isinstance(address, tuple)
            and address[:2] in {
                ("127.0.0.1", 0), ("::1", 0), ("0.0.0.0", 0), ("::", 0),
            }
        ):
            local_binds.append(sock.family.name)
            return
    # Core dependencies can allocate sockets to check platform capabilities.
    # They cannot communicate: the namespace has no external interface, and
    # connection, other bind, DNS, and send operations still fail the test.
    if event in {
        "socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
        "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
        "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
    }:
        blocked.append(event)
        # Report the call site, not address, payload, environment or arguments.
        print("Blocked audit event:", event, file=sys.stderr)
        traceback.print_stack(limit=8, file=sys.stderr)
        raise RuntimeError("Network or child process blocked during Core tests")


sys.addaudithook(deny_network)

import pytest

# Require the exact Core version requested by the matrix, not a nearby patch.
if len(sys.argv) > 2:
    raise SystemExit("Expected at most one Core version")
expected = sys.argv[1] if len(sys.argv) == 2 else "2026.12.2"
if expected not in {"2026.3.0", "2026.10.2", "2026.12.2"}:
    raise SystemExit("Unsupported Core test version")
installed = version("homeassistant")
print("Home Assistant Core version:", installed)
if installed != expected:
    raise SystemExit(f"Expected Core {expected}, installed {installed}")
config = "pytest-core.ini" if expected == "2026.12.2" else "pytest-core-compat.ini"
result = pytest.main(["-c", config, "-v"])
print("Allowed local ephemeral binds:", len(local_binds))
print("Blocked network/process attempts:", len(blocked), sorted(set(blocked)))
sys.exit(int(bool(result or blocked)))
