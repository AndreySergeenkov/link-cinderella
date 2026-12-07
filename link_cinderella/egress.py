"""Small per-session browser proxy. DNS is checked and pinned at every connection."""
import select
import socket
import socketserver
import threading
import time
from urllib.parse import urlsplit

from .net import _public_addresses, url_for_fetch


class BrowserGateway:
    def __init__(self, *, seconds=25, max_bytes=10_000_000, max_connections=40):
        self.deadline = time.monotonic() + seconds
        self.max_bytes, self.max_connections = max_bytes, max_connections
        self.bytes = self.connections = 0
        self.limit = ''
        self.denials = []
        self.lock = threading.Lock()
        self.server = self.thread = None

    def __enter__(self):
        gateway = self
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(3)
                upstream = None
                host = 'unparsed-target'
                try:
                    line = self.rfile.readline(8193)
                    if len(line)>8192:
                        raise ValueError('request line limit')
                    method, address, version = line.decode('ascii').strip().split(' ')
                    headers, total = [], 0
                    while True:
                        line = self.rfile.readline(8193); total += len(line)
                        if total>32768 or len(line)>8192:
                            raise ValueError('header limit')
                        if line in {b'\r\n',b'\n',b''}:
                            break
                        headers.append(line)
                    if method=='CONNECT':
                        parsed=urlsplit('https://'+address)
                        if parsed.port != 443 or parsed.username or parsed.password:
                            raise ValueError('CONNECT requires public HTTPS:443')
                        host,port=parsed.hostname,443
                        prefix=None
                    elif method=='GET':
                        url=url_for_fetch(address); parsed=urlsplit(url)
                        if parsed.scheme!='http':
                            raise ValueError('invalid HTTP proxy request')
                        host,port=parsed.hostname,80
                        target=parsed.path+('?' + parsed.query if parsed.query else '')
                        filtered=[h for h in headers if h.split(b':',1)[0].lower() not in
                                  {b'host',b'connection',b'proxy-connection',b'proxy-authorization',b'content-length',b'transfer-encoding'}]
                        prefix=(f'GET {target} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n'.encode()+b''.join(filtered)+b'\r\n')
                    else:
                        raise ValueError('unsupported proxy method')
                    addresses=_public_addresses(host,port)
                    with gateway.lock:
                        if gateway.connections>=gateway.max_connections or time.monotonic()>=gateway.deadline:
                            gateway.limit='connection/time budget'
                            raise ValueError(gateway.limit)
                        gateway.connections+=1
                    # The socket uses an already checked IP; the browser keeps
                    # the original TLS SNI and validates the server certificate.
                    upstream=socket.create_connection((addresses[0],port),timeout=min(4,max(.1,gateway.deadline-time.monotonic())))
                    if prefix is None:
                        self.connection.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    else:
                        upstream.sendall(prefix)
                    while time.monotonic()<gateway.deadline:
                        readable,_,_=select.select([self.connection,upstream],[],[],.2)
                        for source in readable:
                            with gateway.lock:
                                available=gateway.max_bytes-gateway.bytes
                                if available<=0:
                                    gateway.limit='byte budget'
                                    return
                                block=source.recv(min(16384,available))
                                gateway.bytes+=len(block)
                                if gateway.bytes>=gateway.max_bytes:
                                    gateway.limit='byte budget'
                            if not block:
                                return
                            (upstream if source is self.connection else self.connection).sendall(block)
                            if gateway.limit:
                                return
                    gateway.limit='time budget'
                except (OSError,ValueError,UnicodeError) as exc:
                    with gateway.lock:
                        if len(gateway.denials)<12:
                            gateway.denials.append((str(host)+': '+str(exc))[:200])
                    try:
                        self.connection.sendall(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                    except OSError:
                        pass
                finally:
                    if upstream:
                        upstream.close()
        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address=True
            daemon_threads=True
        self.server=Server(('127.0.0.1',0),Handler)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        return self

    @property
    def address(self):
        return 'http://127.0.0.1:'+str(self.server.server_address[1])

    def __exit__(self,*args):
        self.deadline=time.monotonic()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)
