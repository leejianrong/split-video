"""`split-video hosted`: run the hosted API process (see `hosted_app.py`). An operator command; configuration is environment only."""

from __future__ import annotations

import typer

from split_video.cli_errors import fail  # noqa: F401  (keeps the operator commands' import style)


def hosted_cmd(
    host: str = typer.Option("0.0.0.0", "--host", help="Address to listen on (the container's, behind the tunnel)."),
    port: int = typer.Option(8765, "--port"),
) -> None:
    """Serve the hosted API: Postgres projects, object-store media, OIDC sign-in, API keys."""
    from split_video.editor.serve import serve
    from split_video.hosted_app import create_hosted_app
    from split_video.observability import configure_logging

    configure_logging()

    try:
        app = create_hosted_app()
    except (RuntimeError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    serve(app, host, port)


def register(app: typer.Typer) -> None:
    app.command("hosted")(hosted_cmd)
