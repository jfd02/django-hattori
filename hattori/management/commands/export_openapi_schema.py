import json
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.urls import Resolver404
from django.urls.base import resolve
from django.utils.module_loading import import_string

from hattori.main import HattoriAPI
from hattori.management.utils import command_docstring
from hattori.responses import json_dumps, json_loads


class Command(BaseCommand):
    """
    Example:

        ```terminal
        python manage.py export_openapi_schema
        ```

        ```terminal
        python manage.py export_openapi_schema --api project.urls.api
        ```
    """

    help = "Exports Open API schema"

    def _get_api_instance(self, api_path: str | None = None) -> HattoriAPI:
        if not api_path:
            # /api/ may not resolve at all (Resolver404), its view may not be a
            # partial (AttributeError), or the partial may lack the "api" keyword
            # (KeyError) — all mean "couldn't auto-discover the API".
            try:
                return resolve("/api/").func.keywords["api"]  # type: ignore
            except AttributeError, KeyError, Resolver404:
                raise CommandError(
                    "No HattoriAPI instance found; please specify one with --api"
                ) from None

        try:
            api = import_string(api_path)
        except ImportError:
            raise CommandError(
                f"Module or attribute for {api_path} not found!"
            ) from None

        if not isinstance(api, HattoriAPI):
            raise CommandError(f"{api_path} is not instance of HattoriAPI!")

        return api

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--api",
            dest="api",
            default=None,
            type=str,
            help="Specify api instance module",
        )
        parser.add_argument(
            "--include-internal",
            action="store_true",
            help="Also export operations marked schema_visibility='internal'.",
        )
        parser.add_argument(
            "--output",
            dest="output",
            default=None,
            type=str,
            help="Output schema to a file (outputs to stdout if omitted).",
        )
        parser.add_argument(
            "--indent",
            dest="indent",
            default=False,
            action="store_true",
            help="Indent JSON output",
        )
        parser.add_argument(
            "--sorted",
            dest="sort_keys",
            default=False,
            action="store_true",
            help="Sort JSON keys",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        # call_command() can supply values without going through argparse.
        include_internal = options["include_internal"]
        if not isinstance(include_internal, bool):
            raise CommandError("include_internal must be a boolean.")
        api = self._get_api_instance(options["api"])
        schema = (
            api.get_openapi_schema(include_internal=True)
            if include_internal
            else api.get_openapi_schema()
        )
        result = json_dumps(schema)
        if options["indent"] or options["sort_keys"]:
            # Laid out by the standard library, which can sort keys. Read back,
            # the schema holds only JSON values, encoded as an API serves them.
            result = json.dumps(
                json_loads(result),
                indent=2 if options["indent"] else None,
                separators=None if options["indent"] else (",", ":"),
                sort_keys=options["sort_keys"],
                ensure_ascii=False,
            ).encode()

        if options["output"]:
            Path(options["output"]).write_bytes(result)
        else:
            self.stdout.write(result.decode())


__doc__ = command_docstring(Command)
