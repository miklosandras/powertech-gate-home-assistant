"""Run the real-Core tests with an additional fail-closed network guard."""

import os
import socket
import sys

# Fail closed even if this script is invoked outside the CI isolation step.
if os.geteuid() == 0 or {name for _, name in socket.if_nameindex()} != {"lo"}:
    raise SystemExit("Core tests require an unprivileged, isolated network namespace")

blocked = []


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
    # Core dependencies can allocate sockets to check platform capabilities.
    # They cannot communicate: the namespace has no external interface, and
    # connection, bind, DNS, and send operations still fail the test.
    if event in {
        "socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
        "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
        "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
    }:
        blocked.append(event)
        raise RuntimeError("Network or child process blocked during Core tests")


sys.addaudithook(deny_network)

import pytest

result = pytest.main(["-c", "pytest-core.ini", "-v"])
print("Blocked network/process attempts:", len(blocked), sorted(set(blocked)))
sys.exit(int(bool(result or blocked)))
