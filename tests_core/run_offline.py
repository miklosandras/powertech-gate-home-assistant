"""Run the real-Core tests with an additional fail-closed network guard."""

import socket
import sys

blocked = []


def deny_network(event, args):
    """Permit local event-loop sockets, but not external communication."""
    if (
        event == "socket.__new__"
        and args[1] in (socket.AF_INET, socket.AF_INET6)
        or event in {
            "socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
            "socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo",
            "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
        }
    ):
        blocked.append(event)
        raise RuntimeError("Network or child process blocked during Core tests")


sys.addaudithook(deny_network)

import pytest

result = pytest.main(["-c", "pytest-core.ini", "-v"])
print("Blocked network/process attempts:", len(blocked))
sys.exit(int(bool(result or blocked)))
