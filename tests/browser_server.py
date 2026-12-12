"""Isolated browser-test host: never enables USB or loads developer data."""
import asyncio
import os
from pathlib import Path
import signal
import socket
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import uvicorn
from foxoe import server
from foxoe.admin import AdminGateway
from foxoe.admin_setup import configure
from foxoe.__main__ import SharedLoopServer


async def main():
    """Run isolated local and administrator listeners using explicitly supplied test data."""
    directory = Path(os.environ['FOXOE_TEST_DATA_DIR'])
    # Fail before creating a service if another installation owns either port.
    sockets = []
    try:
        for port in (8765, 8767):
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', port))
            sockets.append(listener)
        settings = configure(directory, 'browser-test-password-only', '127.0.0.1')
        server.ready_build = lambda _: ((directory / 'advertised-build').read_text().strip()
                                       if (directory / 'advertised-build').exists() else None)
        app = server.create_app(directory, hardware=False)
        servers = [SharedLoopServer(uvicorn.Config(app, access_log=False)),
                   SharedLoopServer(uvicorn.Config(AdminGateway(app, settings), access_log=False,
                       ssl_certfile=str(directory / 'admin/certificate.pem'),
                       ssl_keyfile=str(directory / 'admin/private-key.pem')))]
        loop = asyncio.get_running_loop()
        def stop():
            """Request shutdown from both test listeners before awaiting their tasks."""
            for service in servers:
                service.should_exit = True
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop)
        tasks = [asyncio.create_task(service.serve(sockets=[listener]))
                 for service, listener in zip(servers, sockets)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop()
            await asyncio.gather(*tasks)
    finally:
        for listener in sockets:
            listener.close()


if __name__ == '__main__':
    asyncio.run(main())
