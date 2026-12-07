"""A wall-clock guard independent of a page's JavaScript/event loop."""
import os
import signal
from threading import Lock, Timer


class BrowserDeadline:
    def __init__(self, browser, seconds):
        session = browser.new_browser_cdp_session()
        try:
            processes = session.send('SystemInfo.getProcessInfo')['processInfo']
            self.pid = int(next(p['id'] for p in processes if p['type'] == 'browser'))
        finally:
            session.detach()
        if self.pid <= 0 or self.pid == os.getpid():
            raise ValueError('The isolated browser process was not initialized')
        self.expired = False
        self.active = True
        self.lock = Lock()
        self.timer = Timer(seconds, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        with self.lock:
            if not self.active:
                return
            self.expired = True
            self.active = False
            try:
                os.kill(self.pid, signal.SIGTERM)
            except OSError:
                pass

    def cancel(self):
        with self.lock:
            self.active = False
            self.timer.cancel()
