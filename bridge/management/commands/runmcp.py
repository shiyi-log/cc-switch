from django.core.management.base import BaseCommand, CommandError

import uvicorn

from bridge.mcp_server import create_app


class Command(BaseCommand):
    help = "Run the read-only CC Switch MCP server for private-network clients."

    def add_arguments(self, parser):
        parser.add_argument("--host", default="0.0.0.0")
        parser.add_argument("--port", type=int, default=8765)

    def handle(self, *args, **options):
        try:
            app = create_app(port=options["port"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Starting CC Switch MCP on {options['host']}:{options['port']}/mcp "
                "(private-network clients with BRIDGE_TOKEN only)"
            )
        )
        uvicorn.run(app, host=options["host"], port=options["port"], workers=1)
