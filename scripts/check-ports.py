#!/usr/bin/env python3
"""Validate requested loopback ports before a new installation."""
import argparse
import socket
from pathlib import Path

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('ports',nargs='+',type=int); p.add_argument('--existing-main',action='store_true'); p.add_argument('--persist-main',type=Path)
    a=p.parse_args()
    if len(set(a.ports))!=len(a.ports) or any(not 1024<=x<=65535 for x in a.ports): p.error('Ports must be distinct and between 1024 and 65535')
    if a.persist_main:
        if len(a.ports)!=2: p.error('Expected 2 primary ports')
        data=a.persist_main.read_text(); keys={line.split('=',1)[0] for line in data.splitlines() if '=' in line}
        with a.persist_main.open('a') as f:
            for k,v in zip(('MCP_PORT','AUTH_PORT'),a.ports):
                if k not in keys: f.write(f'\n{k}={v}\n')
        return
    for port in a.ports[2:] if a.existing_main else a.ports:
        with socket.socket() as sock:
            try: sock.bind(('127.0.0.1',port))
            except OSError as exc: p.error(f'Port {port} unavailable: {exc}. Choose another SETUP_*_PORT; do not stop unrelated services.')
if __name__=='__main__': main()
