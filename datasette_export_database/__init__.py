import asyncio
from datetime import datetime, timezone
from datasette import hookimpl, Response
from datasette.permissions import Action
from datasette.resources import DatabaseResource
from datasette.utils import tilde_decode
from datasette.utils.asgi import asgi_send_file
import itsdangerous
from jinja2.filters import do_filesizeformat
import pathlib
import shutil
import sys
import tempfile
import time

SIGNED_URL_TTL = 3600

TMP_PREFIX = "datasette-export-database-"
tmp_dir = tempfile.gettempdir()

EXPORT_SCRIPT = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute("VACUUM INTO ?", [sys.argv[2]])
conn.close()
"""


@hookimpl
def register_actions(datasette):
    return [
        Action(
            name="export-database",
            description="Export snapshots of the database",
            resource_class=DatabaseResource,
        )
    ]


@hookimpl
def register_routes():
    return [
        ("^/(?P<database>[^/]+)/-/export-database", export_database),
    ]


@hookimpl
def startup(datasette):
    cleanup_task_sync()


def cleanup_task_sync():
    path = pathlib.Path(tmp_dir)
    for file in path.glob(TMP_PREFIX + "*"):
        # We use modified not created time because our tests can
        # fake the modified time but harder to create created time
        age_in_seconds = time.time() - file.stat().st_mtime
        if age_in_seconds > 3600:
            file.unlink()


@hookimpl
async def export_database(datasette, request, send):
    # The name as it appears in the URL is also safe to use in filenames
    encoded_name = request.url_vars["database"]
    database = tilde_decode(encoded_name)
    try:
        db = datasette.get_database(database)
    except KeyError:
        return Response.text("Database not found", status=404)
    db_path = db.path
    if db_path is None:
        # Must be _internal or an in-memory database
        return Response.text(
            "Database cannot be exported, it does not exist on disk", status=403
        )

    # Check signature
    signature = request.args.get("s") or ""
    try:
        unsigned = datasette.unsign(signature, "export-database")
    except itsdangerous.exc.BadSignature:
        return Response.text("Bad signature", status=403)
    if unsigned.get("exp", 0) < time.time():
        return Response.text("Signature expired", status=403)
    actor_id = (request.actor or {}).get("id")
    if actor_id != unsigned.get("actor_id"):
        return Response.text("Signature actor did not match", status=403)
    if unsigned.get("database") != database:
        return Response.text("Signature database did not match", status=403)

    # Is there enough space in /tmp ?
    db_size_bytes = pathlib.Path(db_path).stat().st_size
    free_tmp_bytes = shutil.disk_usage(tmp_dir)[2]
    if free_tmp_bytes < db_size_bytes:
        return Response.text(
            "Not enough space in {} to export this database".format(tmp_dir), status=403
        )

    # Generate a unique filename for the new SQLite database in the /tmp directory
    with tempfile.NamedTemporaryFile(
        prefix="{}{}".format(
            TMP_PREFIX,
            encoded_name,
        ),
        suffix=".db",
        delete=False,
        dir=tmp_dir,
    ) as tmp_file:
        new_db_path = tmp_file.name

    try:
        # This is not run using a shell, and the paths are passed as arguments,
        # so nothing in them can be treated as code
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",  # Do not import modules from the current directory
            "-c",
            EXPORT_SCRIPT,
            str(db_path),
            new_db_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Wait for the subprocess to complete
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            # Handle any errors that occurred during the subprocess execution
            error_message = stderr.decode().strip()
            return Response.text(error_message, status=500)

        await asgi_send_file(
            send,
            new_db_path,
            filename="{}-{}.db".format(
                encoded_name, datetime.now(timezone.utc).strftime("%Y-%m-%d-%H-%M")
            ),
            content_type="application/octet-stream",
            chunk_size=4096,
        )
    finally:
        # Now delete the temp file
        pathlib.Path(new_db_path).unlink(missing_ok=True)


@hookimpl
def database_actions(datasette, actor, database, request):
    async def inner():
        allowed = await datasette.allowed(
            actor=actor,
            action="export-database",
            resource=DatabaseResource(database),
        )
        if not allowed:
            return
        db = datasette.get_database(database)
        if db.path is None:
            return
        # Sign a short-lived URL tied to the current actor
        href = (
            datasette.urls.database(database)
            + "/-/export-database?s="
            + datasette.sign(
                {
                    "actor_id": (actor or {}).get("id"),
                    "database": database,
                    "exp": int(time.time()) + SIGNED_URL_TTL,
                },
                "export-database",
            )
        )
        return [
            {
                "href": href,
                "label": "Export this database",
                "description": "Create and download a snapshot of this SQLite database ({})".format(
                    do_filesizeformat(pathlib.Path(db.path).stat().st_size)
                ),
            }
        ]

    return inner
