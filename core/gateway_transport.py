"""Request-scoped connection interruption, without buffering or replay workers."""
import ipaddress
import json
import select
import socket
import ssl
import subprocess
import sys
import threading
import time

from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError
from urllib3.util import Timeout
from urllib3.util.connection import allowed_gai_family


class GatewayCancelled(Exception):
    pass


def resolve_addresses(host, port, guard):
    """Resolve in a short-lived process so a stuck OS resolver can be reaped."""
    family = allowed_gai_family()
    try:
        ipaddress.ip_address(host.split('%', 1)[0])
    except ValueError:
        pass
    else:
        return socket.getaddrinfo(host, port, family, socket.SOCK_STREAM, 0, socket.AI_NUMERICHOST)
    script = ('import json,socket,sys; '
              'print(json.dumps(socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),int(sys.argv[3]),socket.SOCK_STREAM)))')
    guard.check()
    process = subprocess.Popen([sys.executable, '-I', '-c', script, host, str(port), str(family)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            guard.check()
            try:
                output, _ = process.communicate(timeout=min(.05, max(.001, guard.deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                continue
        guard.check()
        if process.returncode:
            raise socket.gaierror('DNS resolution failed')
        return [(af, kind, proto, canon, tuple(address)) for af, kind, proto, canon, address in json.loads(output)]
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


class RequestGuard:
    """Shut down sockets on deadline/disconnect; their owning thread closes them."""
    def __init__(self, deadline, client_socket=None):
        self.deadline = deadline
        # WSGI does not standardize disconnect notifications. Werkzeug exposes its
        # plain socket; never peek/decrypt an SSL socket from a second thread.
        self.client_socket = client_socket if isinstance(client_socket, socket.socket) and not isinstance(client_socket, ssl.SSLSocket) else None
        self.reason = None
        self._lock = threading.Lock()
        self._sockets = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="gateway-deadline", daemon=True)
        self._thread.start()

    def attach(self, sock):
        with self._lock:
            # Keep an independent descriptor: TLS detaches the original socket
            # while handshaking, but shutdown on this duplicate still wakes it.
            # socket.dup uses Winsock on Windows. Duplicate the descriptor,
            # not the SSLSocket object (SSLSocket.dup is unsupported).
            fd = socket.dup(sock.fileno())
            try:
                guard_socket = socket.socket(sock.family, sock.type, sock.proto, fileno=fd)
            except Exception:
                socket.close(fd)
                raise
            self._sockets.append(guard_socket)
            if self.reason:
                self._shutdown(sock)
        self.check()

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError):
            pass

    def client_gone(self):
        if self.client_socket is None:
            return False
        try:
            ready, _, _ = select.select([self.client_socket], [], [], 0)
            return bool(ready and self.client_socket.recv(1, socket.MSG_PEEK | getattr(socket, 'MSG_DONTWAIT', 0)) == b'')
        except BlockingIOError:
            return False
        except (OSError, ValueError):
            return True

    def _watch(self):
        while not self._stop.wait(.05):
            reason = "timeout" if time.monotonic() >= self.deadline else None
            if not reason and self.client_gone():
                reason = 'cancelled'
            if reason:
                self.interrupt(reason)
                return

    def interrupt(self, reason):
        with self._lock:
            self.reason = self.reason or reason
            for sock in self._sockets:
                self._shutdown(sock)

    def check(self):
        if self.reason == "cancelled":
            raise GatewayCancelled()
        if self.reason == "timeout" or time.monotonic() >= self.deadline:
            raise TimeoutError("Gateway deadline exceeded")

    def timeout(self):
        self.check()
        remaining = self.deadline - time.monotonic()
        return Timeout(total=remaining, connect=min(10, remaining), read=min(30, remaining))

    def close(self):
        self._stop.set()
        self._thread.join()
        with self._lock:
            for sock in self._sockets:
                sock.close()
            self._sockets.clear()


class GuardedAdapter(HTTPAdapter):
    def __init__(self, guard):
        self.guard = guard
        super().__init__(max_retries=0)

    def _configure(self, manager):
        guard = self.guard

        class ConnectionMixin:
            def _new_conn(self):
                guard.check()
                # Register *before* connect so disconnect/deadline also interrupts
                # a pending TCP connection. Recompute the budget for every address.
                try:
                    addresses = resolve_addresses(self._dns_host, self.port, guard)
                    guard.check()
                    error = OSError("No addresses found")
                    for family, kind, proto, _, address in addresses:
                        guard.check()
                        sock = socket.socket(family, kind, proto)
                        try:
                            sock.settimeout(min(self.timeout, guard.deadline - time.monotonic()))
                            for option in self.socket_options or []:
                                sock.setsockopt(*option)
                            if self.source_address:
                                sock.bind(self.source_address)
                            guard.attach(sock)
                            sock.connect(address)
                            guard.check()
                            return sock
                        except OSError as exc:
                            error = exc
                            sock.close()
                            guard.check()
                        except Exception:
                            sock.close()
                            raise
                    raise error
                except (TimeoutError, GatewayCancelled):
                    raise
                except OSError as exc:
                    raise NewConnectionError(self, "Connection failed") from exc

            def connect(self):
                super().connect()
                # TLS wraps/detaches the original descriptor.
                guard.attach(self.sock)

        class PlainConnection(ConnectionMixin, HTTPConnection):
            pass

        class SecureConnection(ConnectionMixin, HTTPSConnection):
            pass

        class PlainPool(HTTPConnectionPool):
            ConnectionCls = PlainConnection

        class SecurePool(HTTPSConnectionPool):
            ConnectionCls = SecureConnection

        # Do not mutate urllib3's process-wide pool class registry.
        manager.pool_classes_by_scheme = {"http": PlainPool, "https": SecurePool}

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._configure(self.poolmanager)

    def proxy_manager_for(self, *args, **kwargs):
        manager = super().proxy_manager_for(*args, **kwargs)
        self._configure(manager)
        return manager
