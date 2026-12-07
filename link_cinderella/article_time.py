"""Wall-clock limits on network waits while reading an article and its public copies."""
import socket
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from threading import BoundedSemaphore, Thread, Timer

ARTICLE_SECONDS = 24.0
AUTOMATIC_ARCHIVE_SECONDS = 60.0

_deadline = ContextVar("article_network_deadline", default=None)
_dns_slots = BoundedSemaphore(8)


class DeadlineExpired(TimeoutError):
    pass


@contextmanager
def window(seconds):
    end = time.monotonic() + max(seconds, 0)
    parent = _deadline.get()
    token = _deadline.set(min(parent, end) if parent is not None else end)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining():
    end = _deadline.get()
    if end is None:
        return None
    left = end - time.monotonic()
    if left <= 0:
        raise DeadlineExpired("Article network wait limit reached")
    return left


def timeout(default):
    left = remaining()
    return default if left is None else min(left, default)


def acquire(lock):
    left = remaining()
    if left is None:
        lock.acquire()
    elif not lock.acquire(timeout=left):
        raise DeadlineExpired("Article wait limit reached while waiting for the host")


@contextmanager
def locked(lock):
    acquire(lock)
    try:
        yield
    finally:
        lock.release()


def sleep(seconds):
    time.sleep(timeout(seconds))
    remaining()


def resolve(resolver, host, port):
    # System DNS has no portable per-call timeout. Late workers only return addresses,
    # never open a connection. Bound their number even during a resolver outage.
    if remaining() is None:
        return resolver(host, port)
    acquire(_dns_slots)
    done = Future()

    def lookup():
        try:
            done.set_result(resolver(host, port))
        except BaseException as exc:
            done.set_exception(exc)
        finally:
            _dns_slots.release()

    try:
        Thread(target=lookup, daemon=True).start()
    except RuntimeError:
        _dns_slots.release()
        raise
    try:
        return done.result(remaining())
    except TimeoutError as exc:
        remaining()
        if done.done():
            raise
        raise DeadlineExpired("Article network wait limit reached") from exc


def stop_socket_at_deadline(sock):
    # A peer can send headers or a body one byte at a time without ever hitting
    # a socket inactivity timeout. Interrupt this exact connection at the deadline.
    left = remaining()
    if left is None or sock is None:
        return None

    def interrupt():
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = Timer(left, interrupt)
    timer.daemon = True
    timer.start()
    return timer
