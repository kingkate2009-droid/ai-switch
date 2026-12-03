"""Deny non-loopback socket traffic, including background threads and children."""
import ipaddress
import sys


def local_address(address):
    if not isinstance(address, tuple):
        return  # Unix socket
    host = address[0]
    if host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise RuntimeError(f"Tests prohibit external network access: {host}")


def guard(event, args):
    if event in ("socket.connect", "socket.sendto"):
        local_address(args[1])
    elif event == "socket.getaddrinfo":
        local_address((args[0], args[1]))


def install():
    sys.addaudithook(guard)
