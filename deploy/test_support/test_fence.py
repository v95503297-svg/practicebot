"""Fail closed on external network and production files; not an OS sandbox."""
import os
import ipaddress
from pathlib import Path
import sys
_installed = False

def install():
    global _installed
    if _installed:
        return
    root = Path(__file__).resolve().parents[2]
    protected = {os.path.normcase(str(root / name)) for name in
                 ('.env', 'service_account.json', 'clients.db', 'rclone.conf')}
    def audit(event, args):
        if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
            address = args[0] if event == 'socket.getaddrinfo' else args[-1]
            host = address[0] if isinstance(address, tuple) else address
            try:
                local = ipaddress.ip_address(host).is_loopback
            except (ValueError, TypeError):
                local = False
            # Windows asyncio implements socketpair over literal loopback TCP.
            # No DNS names or external destinations are allowed.
            if not local:
                raise PermissionError('External network is disabled in the test process.')
        if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
            path = os.path.normcase(os.path.abspath(os.fsdecode(args[0])))
            if (path in protected or path == os.path.normcase(str(root / 'practice.toml')) or
                    any(path.startswith(os.path.normcase(str(root / sub)) + os.sep) for sub in ('data', 'secrets'))):
                raise PermissionError('Production configuration/data is disabled in tests.')
        if event == 'subprocess.Popen':
            executable = Path(str(args[0])).name.lower().removesuffix('.exe')
            if executable in {'ssh', 'scp', 'sftp', 'rclone', 'curl', 'wget', 'docker'}:
                raise PermissionError('External operator commands are disabled in tests.')
    sys.addaudithook(audit)
    _installed = True
