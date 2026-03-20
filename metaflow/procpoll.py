import platform
import select


class ProcPollEvent(object):
    def __init__(self, fd, can_read=False, is_terminated=False):
        self.fd = fd
        self.can_read = can_read
        self.is_terminated = is_terminated


class ProcPoll(object):
    def poll(self):
        raise NotImplementedError()

    def add(self, fd):
        raise NotImplementedError()

    def remove(self, fd):
        raise NotImplementedError()


class LinuxProcPoll(ProcPoll):
    def __init__(self):
        self._poll = select.poll()

    def add(self, fd):
        self._poll.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)

    def remove(self, fd):
        self._poll.unregister(fd)

    def poll(self, timeout):
        for fd, event in self._poll.poll(timeout):
            yield ProcPollEvent(
                fd=fd,
                can_read=bool(event & select.POLLIN),
                is_terminated=bool(event & select.POLLHUP)
                or bool(event & select.POLLERR),
            )


class DarwinProcPoll(ProcPoll):
    def __init__(self):
        self._kq = select.kqueue()

    def add(self, fd):
        ev = select.kevent(fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)
        self._kq.control([ev], 0, 0)

    def remove(self, fd):
        ev = select.kevent(fd, flags=select.KQ_EV_DELETE)
        self._kq.control([ev], 0, 0)

    def poll(self, timeout):
        for event in self._kq.control(None, 100, timeout):
            yield ProcPollEvent(
                fd=event.ident,
                can_read=True,
                is_terminated=event.flags & select.KQ_EV_EOF,
            )


class WindowsProcPoll(ProcPoll):
    def __init__(self):
        self._fds = set()
        import msvcrt
        import ctypes
        from ctypes import wintypes

        self._msvcrt = msvcrt
        self._ctypes = ctypes
        self._kernel32 = ctypes.windll.kernel32
        self._wintypes = wintypes
        self._ERROR_BROKEN_PIPE = 109

    def add(self, fd):
        self._fds.add(fd)

    def remove(self, fd):
        self._fds.discard(fd)

    def poll(self, timeout):
        import time

        if timeout is not None:
            # timeout is in ms for select.poll
            timeout_s = timeout / 1000.0
        else:
            timeout_s = None

        start = time.time()
        while True:
            events = []
            # We must use list(self._fds) because self._fds might be modified during iteration
            # in some usage patterns, although ProcPoll doesn't do it itself.
            for fd in list(self._fds):
                try:
                    handle = self._msvcrt.get_osfhandle(fd)
                    if handle == -1 or handle == 18446744073709551615: # -1 as uint64
                        events.append(ProcPollEvent(fd, is_terminated=True))
                        continue
                    
                    avail = self._wintypes.DWORD()
                    res = self._kernel32.PeekNamedPipe(
                        handle, None, 0, None, self._ctypes.byref(avail), None
                    )
                    if res:
                        if avail.value > 0:
                            events.append(ProcPollEvent(fd, can_read=True))
                    else:
                        err = self._kernel32.GetLastError()
                        if err == self._ERROR_BROKEN_PIPE:
                            events.append(ProcPollEvent(fd, is_terminated=True))
                        else:
                            events.append(ProcPollEvent(fd, is_terminated=True))
                except Exception:
                    # Handle might be invalid or something else went wrong
                    # We treat it as terminated so it can be removed from polling
                    events.append(ProcPollEvent(fd, is_terminated=True))

            if events:
                for ev in events:
                    yield ev
                return

            if timeout_s is not None:
                if (time.time() - start) >= timeout_s:
                    return

            if timeout_s == 0:
                return

            # Use a small sleep to avoid busy waiting. 10ms is a good compromise.
            time.sleep(0.01)


def make_poll():
    os = platform.system()
    if os == "Linux":
        return LinuxProcPoll()
    elif os == "Darwin":
        return DarwinProcPoll()
    elif os == "Windows":
        return WindowsProcPoll()
    else:
        raise Exception("Polling is not supported on your operating system (%s)" % os)


if __name__ == "__main__":
    import subprocess
    import sys
    import time

    print("Python version:", sys.version)
    p = subprocess.Popen(
        [sys.executable, "-c", "import time; print('hello', flush=True); time.sleep(1); print('world', flush=True)"],
        stdout=subprocess.PIPE,
        bufsize=0
    )
    
    poll = make_poll()
    print("Poller class:", poll.__class__.__name__)
    poll.add(p.stdout.fileno())
    
    print("Starting poll loop...")
    start = time.time()
    while time.time() - start < 3:
        for event in poll.poll(100):
            print("Event: fd=%d, read=%s, term=%s" % (event.fd, event.can_read, event.is_terminated))
            if event.can_read:
                line = p.stdout.readline()
                print("Data: %r" % line)
            if event.is_terminated:
                print("Terminated detected")
                active_fds = getattr(poll, '_fds', [])
                if event.fd in active_fds:
                     poll.remove(event.fd)
                if not active_fds:
                     print("All FDs done")
                     sys.exit(0)
    print("Poll loop timed out")
