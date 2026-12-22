import asyncio
from datasette.app import Datasette
import datasette_export_database
import html
import os
import pathlib
import pytest
import re
import tempfile
import time
import shutil
import sqlite3


@pytest.fixture(scope="session")
def db_path(tmp_path_factory):
    tmpdir = tmp_path_factory.mktemp("dbs")
    path = str(tmpdir / "data.db")
    conn = sqlite3.connect(path)
    with conn:
        for i in range(10):
            conn.execute(f"create table big{i} (id integer primary key, string text)")
            conn.executemany(
                f"insert into big{i} (string) values (?)",
                (["12349871243987213948 " * 100] for i in range(1001)),
            )
    return path


@pytest.mark.asyncio
async def test_permissions_and_test_fetch(db_path, tmpdir):
    datasette = Datasette([db_path])
    datasette.root_enabled = True
    await datasette.invoke_startup()
    anon_response1 = await datasette.client.get("/data/-/export-database")
    assert anon_response1.status_code == 403
    anon_response2 = await datasette.client.get("/data")
    assert "/export-database" not in anon_response2.text
    # Now get the signed URL
    cookies = {"ds_actor": datasette.sign({"a": {"id": "root"}}, "actor")}
    root_response1 = await datasette.client.get("/data", cookies=cookies)
    assert "/export-database" in root_response1.text
    # Now find the signature
    signature = root_response1.text.split("/export-database?s=")[1].split('"')[0]

    # Check we don't leave stale files at the end:
    tmp = pathlib.Path(tempfile.gettempdir())

    def prefixed_files():
        return {
            str(filepath) for filepath in tmp.glob("datasette-export-database-*.db")
        }

    before_files = prefixed_files()

    root_response = await datasette.client.get(
        "/data/-/export-database?s=" + signature,
        cookies=cookies,
    )
    assert root_response.status_code == 200
    content_disposition = root_response.headers["content-disposition"]
    assert content_disposition.startswith('attachment; filename="data-')
    assert content_disposition.endswith('.db"')

    # Write that out to disk so we can query it
    restored = str(tmpdir / "restored.db")
    with open(restored, "wb") as fp:
        for b in root_response.iter_bytes():
            fp.write(b)
    conn = sqlite3.connect(restored)
    assert conn.execute("select count(*) from big1").fetchone()[0] == 1001

    # Should not have left any stale files in /tmp
    after_files = prefixed_files() - before_files
    assert not after_files


@pytest.mark.asyncio
async def test_no_space(db_path, tmpdir, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda x: (100, 50, 20))
    datasette = Datasette([db_path])
    datasette.root_enabled = True
    await datasette.invoke_startup()
    cookies = {"ds_actor": datasette.sign({"a": {"id": "root"}}, "actor")}
    root_response1 = await datasette.client.get("/data", cookies=cookies)
    assert "/export-database" in root_response1.text
    # Now find the signature
    signature = root_response1.text.split("/export-database?s=")[1].split('"')[0]
    root_response = await datasette.client.get(
        "/data/-/export-database?s=" + signature,
        cookies=cookies,
    )
    assert root_response.status_code == 403
    assert (
        root_response.text
        == "Not enough space in {} to export this database".format(
            tempfile.gettempdir()
        )
    )


@pytest.mark.asyncio
async def test_cleans_up_stale_tmp_files_on_startup(db_path):
    tmp = pathlib.Path(tempfile.gettempdir())
    # Create two tmp files with fake last-modified dates
    # one two hours ago, one two minutes ago
    two_hours_ago = tmp / "datasette-export-database-two-hours-ago.db"
    two_hours_ago.write_bytes(b"hello")
    os.utime(str(two_hours_ago), times=(time.time() - 2 * 3600, time.time() - 2 * 3600))
    two_minutes_ago = tmp / "datasette-export-database-two-minutes-ago.db"
    two_minutes_ago.write_bytes(b"hello")
    os.utime(str(two_minutes_ago), times=(time.time() - 2 * 60, time.time() - 2 * 60))
    assert two_hours_ago.exists()
    assert two_minutes_ago.exists()
    # Starting Datasette should delete one but not the other
    datasette = Datasette()
    await datasette.invoke_startup()
    assert not two_hours_ago.exists()
    assert two_minutes_ago.exists()


@pytest.mark.asyncio
async def test_anonymous_with_permission(db_path):
    # When export-database is granted to anon, the link is shown with a
    # signature carrying actor_id=None, and any anonymous request can use it.
    datasette = Datasette([db_path], config={"permissions": {"export-database": True}})
    await datasette.invoke_startup()
    page = await datasette.client.get("/data")
    assert "/export-database" in page.text
    signature = page.text.split("/export-database?s=")[1].split('"')[0]
    response = await datasette.client.get("/data/-/export-database?s=" + signature)
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_signature_tied_to_actor(db_path):
    # Use root's signed URL but send it with a different actor cookie.
    datasette = Datasette([db_path])
    datasette.root_enabled = True
    await datasette.invoke_startup()
    root_cookies = {"ds_actor": datasette.sign({"a": {"id": "root"}}, "actor")}
    other_cookies = {"ds_actor": datasette.sign({"a": {"id": "other"}}, "actor")}
    root_response = await datasette.client.get("/data", cookies=root_cookies)
    signature = root_response.text.split("/export-database?s=")[1].split('"')[0]
    # A different actor cannot use root's signed URL
    response = await datasette.client.get(
        "/data/-/export-database?s=" + signature,
        cookies=other_cookies,
    )
    assert response.status_code == 403
    assert response.text == "Signature actor did not match"
    # But root can
    good_response = await datasette.client.get(
        "/data/-/export-database?s=" + signature,
        cookies=root_cookies,
    )
    assert good_response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    (
        "$(touch marker)/data.db",
        "`touch marker`/data.db",
        "it's/data.db",
        'a "quoted" folder/data.db',
        "folder/my data.db",
        "folder/$(touch marker).db",
        'folder/it\'s "data".v2.db',
    ),
)
async def test_paths_are_not_treated_as_code(path, tmp_path, monkeypatch):
    if os.name == "nt" and '"' in path:
        pytest.skip("Not a valid path on Windows")
    monkeypatch.chdir(tmp_path)
    # These must not be used either
    monkeypatch.setenv("PATH", "")
    pathlib.Path("sqlite3.py").write_text("open('marker', 'w')")
    pathlib.Path(path).parent.mkdir()
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("create table t (id integer primary key)")
    conn.close()

    datasette = Datasette([path], config={"permissions": {"export-database": True}})
    await datasette.invoke_startup()
    name = pathlib.Path(path).stem
    assert name in datasette.databases
    page = await datasette.client.get(datasette.urls.database(name))
    href = html.unescape(
        re.search(r'href="([^"]+/export-database[^"]+)"', page.text).group(1)
    )
    response = await datasette.client.get(href)
    assert response.status_code == 200, response.text
    pathlib.Path("restored.db").write_bytes(response.content)
    conn = sqlite3.connect("restored.db")
    assert conn.execute("select name from sqlite_master").fetchall() == [("t",)]
    conn.close()
    assert not pathlib.Path("marker").exists()


@pytest.mark.asyncio
async def test_failed_export_does_not_leave_file(tmp_path, monkeypatch):
    monkeypatch.setattr(datasette_export_database, "tmp_dir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    path = tmp_path / "data.db"
    sqlite3.connect(path).execute("create table t (id integer primary key)")
    datasette = Datasette(
        [str(path)], config={"permissions": {"export-database": True}}
    )
    await datasette.invoke_startup()
    page = await datasette.client.get("/data")
    signature = page.text.split("/export-database?s=")[1].split('"')[0]
    path.write_bytes(b"This is not a database" * 100)
    response = await datasette.client.get("/data/-/export-database?s=" + signature)
    assert response.status_code == 500
    assert not list((tmp_path / "tmp").iterdir())


@pytest.mark.asyncio
async def test_database_not_found():
    response = await Datasette().client.get("/missing/-/export-database")
    assert response.status_code == 404
