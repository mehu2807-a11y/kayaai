"""CLI for verifying, viewing, and exporting KayaAI tamper-evident audit logs."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from engine.audit import export_ecs, render_audit_view, verify_audit_log
from engine.events import EventStore


@click.group()
def main() -> None:
    """Verify, view, and export KayaAI tamper-evident audit logs and job event chains."""


@main.command("verify")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--job-id", default=None, help="Job ID when verifying a SQLite job event database.")
def verify_cmd(path: Path, job_id: str | None) -> None:
    """Verify an audit JSONL log or SQLite job event chain."""
    if path.suffix == ".db":
        jid = job_id or path.stem
        ok, msg = EventStore(path).verify_chain(jid)
    else:
        ok, msg = verify_audit_log(path)
    click.echo(msg)
    sys.exit(0 if ok else 1)


@main.command("view")
@click.argument("log", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def view_cmd(log: Path) -> None:
    """Print a PM-readable view of the signed audit log."""
    click.echo(render_audit_view(log))


@main.command("export")
@click.argument("log", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path), default=None)
def export_cmd(log: Path, out: Path | None) -> None:
    """Export audit records in ECS-compatible JSON."""
    payload = json.dumps(export_ecs(log), indent=2)
    if out is None:
        click.echo(payload)
    else:
        out.write_text(payload, encoding="utf-8")
        click.echo(f"wrote {out}")


if __name__ == "__main__":
    main()
