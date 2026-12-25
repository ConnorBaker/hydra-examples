"""Linux-only checks using throwaway unconnected loopback sockets."""
import os
import socket
import subprocess
import sys
import unittest

from listener_service import exclusive_listener


class Endpoint(unittest.TestCase):
    def test_wrong_process(self):
        with subprocess.Popen([sys.executable, '-I', '-c',
                               'import sys;print("ready",flush=True);sys.stdin.readline()'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            self.assertEqual(child.stdout.readline(), b'ready\n')
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                sock.listen()
                port = sock.getsockname()[1]
                exclusive_listener(os.getpid(), port)
                with self.assertRaisesRegex(ValueError, 'wrong listener socket owner'):
                    exclusive_listener(child.pid, port)

    def test_reused_port(self):
        with socket.socket() as first, socket.socket() as second:
            for s in first, second:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                s.bind(('127.0.0.1', first.getsockname()[1]))
                s.listen()
            with self.assertRaisesRegex(ValueError, 'ambiguous listener socket'):
                exclusive_listener(os.getpid(), first.getsockname()[1])


if __name__ == '__main__':
    unittest.main()
