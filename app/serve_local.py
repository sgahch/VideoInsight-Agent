"""Start the original local workspace with its configured transport."""

import argparse
import asyncio
import logging
import os
import socket
import ssl
from functools import partial

import uvicorn
from dotenv import load_dotenv


class LocalWorkspaceServer(uvicorn.Server):
    """Keep the IPv4 workspace and IPv6 HTTPS on the same app and port."""

    def __init__(self, config: uvicorn.Config, context: ssl.SSLContext) -> None:
        super().__init__(config)
        self.https_context = context

    async def startup(self, sockets=None) -> None:
        await super().startup(sockets=sockets)
        protocol = partial(
            self.config.http_protocol_class, config=self.config,
            server_state=self.server_state, app_state=self.lifespan.state,
        )
        try:
            listener = await asyncio.get_running_loop().create_server(
                protocol, host="::1", port=self.config.port,
                ssl=self.https_context, backlog=self.config.backlog,
            )
        except OSError:
            await self.shutdown(sockets=sockets)
            raise
        self.servers.append(listener)
        logging.getLogger("uvicorn.error").info("Local HTTPS available at https://localhost:%d/", self.config.port)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--check", action="store_true", help="Validate local startup settings without listening.")
    args = parser.parse_args(argv)
    load_dotenv()

    cert = os.getenv("VIDEOINSIGHT_LOCAL_TLS_CERTFILE")
    key = os.getenv("VIDEOINSIGHT_LOCAL_TLS_KEYFILE")
    if bool(cert) != bool(key):
        parser.error("Set both VIDEOINSIGHT_LOCAL_TLS_CERTFILE and VIDEOINSIGHT_LOCAL_TLS_KEYFILE for HTTPS.")

    if not cert or not key:
        if not args.check:
            uvicorn.run("app.main:app", host="127.0.0.1", port=args.port)
        return

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        context.load_cert_chain(cert, key)
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError as error:
        parser.error(f"Could not prepare local HTTPS: {error}")
    if args.check:
        return

    os.environ["VIDEOINSIGHT_LOCAL_HTTPS_ORIGIN"] = f"https://localhost:{args.port}"
    config = uvicorn.Config("app.main:app", host="127.0.0.1", port=args.port, proxy_headers=False)
    LocalWorkspaceServer(config, context).run()


if __name__ == "__main__":
    main()
