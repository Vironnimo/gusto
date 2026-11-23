"""Hermetic contract checks for the versioned anonymous command API."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import date, timedelta
from unittest.mock import patch


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import gusto  # noqa: E402, F401 - configure checkout temp before allocating data

HOME = Path(tempfile.mkdtemp(prefix="gusto-api-test-"))
os.environ["GUSTO_HOME"] = os.fspath(HOME)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.requests import Request  # noqa: E402

from gusto import __version__, api, client as remote_client  # noqa: E402
import gusto.core.catalog.images as core_images  # noqa: E402
import gusto.core.catalog.recipes as core_recipes  # noqa: E402
import gusto.core.errors as core_errors  # noqa: E402
import gusto.core.favorites as core_favorites  # noqa: E402
import gusto.core.records as core_records  # noqa: E402
import gusto.core.shopping as core_shopping  # noqa: E402
import gusto.core.storage as core_storage  # noqa: E402


checks = 0


def check(condition, message):
    global checks
    assert condition, message
    checks += 1


app = FastAPI()
app.include_router(api.router)
client = TestClient(app)


def command(operation, arguments=None, attachments=None, status=200):
    response = client.post("/api/v1/command", json={
        "operation": operation,
        "arguments": arguments or {},
        "attachments": attachments or [],
    })
    check(
        response.status_code == status,
        f"{operation} must return HTTP {status}, got {response.status_code}: "
        f"{response.text}",
    )
    payload = response.json()
    check(
        payload.get("ok") is (status == 200),
        f"{operation} must use the command response envelope",
    )
    return payload.get("result") if status == 200 else payload


def attachment(name, filename, content):
    return {
        "name": name,
        "filename": filename,
        "content_base64": base64.b64encode(content).decode("ascii"),
    }


def png_pixel():
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )


def check_backup_transport():
    check(remote_client.MAX_BACKUP_BYTES == api.core_backup.MAX_ARCHIVE_BYTES,
          "client and service backup size limits must agree")
    archive = b"example zip bytes"
    preview = {"token": "review-token", "counts": {"file_count": 1},
               "effects": {"added": 1, "removed": 0, "replaced": 0}, "warnings": []}
    with patch.object(api.core_backup, "create_backup", return_value=archive), \
            patch.object(api.core_backup, "read_safety_backup", return_value=archive), \
            patch.object(api.core_backup, "preview_restore", return_value=preview) as inspect, \
            patch.object(api.core_backup, "restore_backup", return_value={
                "safety_backup_id": "saved",
            }) as restore:
        response = client.get("/api/v1/backup")
        check(response.status_code == 200 and response.content == archive
              and response.headers["content-type"] == "application/zip",
              "backup download must use a binary ZIP response")
        response = client.get("/api/v1/backup/safety/saved")
        check(response.status_code == 200 and response.content == archive,
              "safety backup download must return its binary archive")
        response = client.post("/api/v1/backup/preview", content=archive)
        check(response.json()["result"] == preview and inspect.call_args.args == (archive,),
              "backup preview must pass the archive without modifying the store")
        response = client.post("/api/v1/backup/restore", content=archive)
        check(response.status_code == 400 and not restore.called,
              "restore must require the preview token before invoking Core")
        response = client.post("/api/v1/backup/restore", content=archive,
                               headers={"X-Gusto-Restore-Token": "review-token"})
        check(response.json()["result"]["safety_backup_id"] == "saved"
              and restore.call_args.args == (archive, "review-token"),
              "restore must forward archive and reviewed token and return safety id")
    with patch.object(api.core_backup, "MAX_ARCHIVE_BYTES", 4), \
            patch.object(api.core_backup, "preview_restore") as inspect:
        response = client.post("/api/v1/backup/preview", content=archive)
        check(response.status_code == 413 and not inspect.called,
              "oversized binary archives must be rejected before Core")


def parse_sse(chunk):
    line = chunk.strip().splitlines()[0]
    check(line.startswith("data: "), "SSE changes must use a data field")
    return json.loads(line.removeprefix("data: "))


class ConnectedRequest:
    async def is_disconnected(self):
        return False


def body_request(chunks, headers=()):
    remaining = iter(chunks)

    async def receive():
        chunk = next(remaining, None)
        return {"type": "http.request", "body": chunk or b"",
                "more_body": chunk is not None}

    return Request({"type": "http", "method": "POST", "path": "/api/v1/command",
                    "headers": list(headers)}, receive)


async def check_command_scheduling_and_limits():
    payload = json.dumps({"operation": "catalog.list"}).encode()
    started = threading.Event()
    release = threading.Event()
    responsive = []

    def slow_command(*args):
        started.set()
        responsive.append(release.wait(timeout=2))
        return []

    async def other_request():
        while not started.is_set():
            await asyncio.sleep(0.001)
        release.set()

    with patch.object(api, "execute_command", side_effect=slow_command):
        response, _ = await asyncio.gather(
            api.command(body_request([payload])), other_request(),
        )
    check(response.status_code == 200 and responsive == [True],
          "a blocked command must leave the event loop available to other requests")

    with patch.object(api, "MAX_REQUEST_BYTES", len(payload) - 1), \
            patch.object(api, "execute_command") as execute:
        for headers in ((), ((b"content-length", b"1"),)):
            response = await api.command(body_request(
                [payload[:10], payload[10:]], headers,
            ))
            check(response.status_code == 413,
                  "actual streamed bytes must enforce the limit without trusting Content-Length")
        check(not execute.called, "oversized streams must never execute a command")
    with patch.object(api.tempfile, "TemporaryDirectory",
                      side_effect=AssertionError("unexpected scratch allocation")):
        check(api.execute_command("catalog.list", {}) is not None,
              "commands without attachments must not create temporary directories")


async def check_event_stream():
    stream = api.event_stream(
        ConnectedRequest(), poll_seconds=0.001, heartbeat_seconds=60,
    )
    initial = parse_sse(await anext(stream))
    item = core_shopping.shopping_add("SSE-Nachricht")
    changed = parse_sse(await asyncio.wait_for(anext(stream), timeout=1))
    await stream.aclose()
    check(
        changed["revision"] > initial["revision"],
        "SSE must deliver a later revision after a Core mutation",
    )
    check(
        changed["resources"] == ["shopping"],
        "SSE must identify the changed resource",
    )
    core_shopping.shopping_remove(item.id)

    replay_after = core_storage.change_state()["revision"]
    first = core_shopping.shopping_add("Replay A")
    second = core_shopping.shopping_add("Replay B")
    replay = api.event_stream(
        ConnectedRequest(), after_revision=replay_after,
        poll_seconds=0.001, heartbeat_seconds=60,
    )
    replayed_first = parse_sse(await anext(replay))
    replayed_second = parse_sse(await anext(replay))
    check(
        [replayed_first["revision"], replayed_second["revision"]]
        == [replay_after + 1, replay_after + 2],
        "SSE after=N must replay retained events in revision order",
    )
    third = core_shopping.shopping_add("Replay C")
    live_after_replay = parse_sse(
        await asyncio.wait_for(anext(replay), timeout=1),
    )
    await replay.aclose()
    check(
        live_after_replay["revision"] == replay_after + 3,
        "SSE must continue after replay without duplicating an event",
    )
    for created in (first, second, third):
        core_shopping.shopping_remove(created.id)


async def check_event_recovery_and_disconnect():
    current = core_storage.change_state()["revision"]
    request = ConnectedRequest()
    response = api.events(request, after=str(current + 100))
    check(response.media_type == "text/event-stream"
          and response.headers["cache-control"] == "no-cache"
          and response.headers["x-accel-buffering"] == "no",
          "canonical SSE cursors must keep the streaming response/cache contract")
    stream = response.body_iterator
    reset = parse_sse(await anext(stream))
    check(reset["revision"] == current,
          "a cursor ahead of this store must immediately receive its actual revision")
    item = core_shopping.shopping_add("Reset cursor")
    resumed = parse_sse(await asyncio.wait_for(anext(stream), timeout=1))
    check(resumed["revision"] == current + 1 and resumed["resources"] == ["shopping"],
          "an ahead-of-store cursor must not suppress subsequent changes")
    await stream.aclose()
    core_shopping.shopping_remove(item.id)

    class Disconnectable:
        disconnected = False

        async def is_disconnected(self):
            return self.disconnected

    request = Disconnectable()
    heartbeat = api.event_stream(request, after_revision=core_storage.change_state()["revision"],
                                 heartbeat_seconds=0, poll_seconds=0)
    check(await anext(heartbeat) == ": heartbeat\n\n",
          "idle SSE streams must emit comments rather than fake revisions")
    request.disconnected = True
    try:
        await anext(heartbeat)
    except StopAsyncIteration:
        check(True, "SSE must terminate when the client disconnects")
    else:
        raise AssertionError("disconnected SSE client kept streaming")


def check_compacted_event_replay():
    before = core_storage.change_state()["revision"]
    core_storage._record_change(("catalog",))
    for _ in range(core_storage._CHANGE_HISTORY_LIMIT):
        core_storage._record_change(("shopping",))
    replay = core_storage.change_events(before)
    check(
        replay[-1]["revision"] == before + core_storage._CHANGE_HISTORY_LIMIT + 1,
        "compacted replay must reach the current revision",
    )
    check(
        any("catalog" in event["resources"] for event in replay),
        "compacted replay must retain resources from dropped events",
    )
    replay[-1]["resources"].clear()
    check(core_storage.change_events(before)[-1]["resources"] == ["shopping"],
          "editing a returned event must leave subsequent replays intact")


def check_client_failure_recovery():
    """Exercise lost and malformed replies through a real disposable socket."""
    reply = {"status": 200, "body": b"", "drop": True}
    received = []

    class BrokenReplyHandler(BaseHTTPRequestHandler):
        def log_message(self, _format, *args):
            pass

        def do_POST(self):
            received.append(json.loads(self.rfile.read(
                int(self.headers["Content-Length"]),
            )))
            if reply["drop"]:
                return
            body = reply["body"]
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), BrokenReplyHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}"

    def failed(operation, *, unknown, message=None):
        before = len(received)
        try:
            remote_client.command(operation, server_url=url, timeout=2)
        except remote_client.ClientError as error:
            check(error.outcome_unknown is unknown,
                  f"{operation} must report its actual uncertainty")
            if message is not None:
                check(str(error) == message,
                      "a confirmed rejection must preserve its API explanation")
            elif unknown:
                check(url in str(error) and "erneut" in str(error),
                      "uncertain mutations must identify the same server and "
                      "explain recovery before repeating a write")
            else:
                check("erneut" in str(error) and "Änderung" not in str(error),
                      "failed read-only commands must explain that retrying "
                      "does not repeat a mutation")
        else:
            raise AssertionError(f"{operation} accepted a failed response")
        check(len(received) == before + 1,
              "the transport must not automatically replay a lost command")

    try:
        reads = {
            "catalog.list", "catalog.search", "tags.list", "categories.list",
            "recipe.show", "log.list", "suggest.list", "check.run",
            "archive.list", "archive.show", "image.list", "favorites.list",
            "favorites.show", "favorites.match", "shopping.list", "shopping.preview_recipe",
        }
        writes = {
            "categories.add", "categories.set", "categories.remove", "categories.assign",
            "categories.unassign", "categories.tag.move", "recipe.create", "recipe.update",
            "recipe.content.set", "recipe.cooked", "recipe.archive", "archive.restore",
            "archive.purge", "image.add", "image.set", "image.cover", "image.remove",
            "favorites.add", "favorites.set", "favorites.remove", "favorites.alias.add",
            "favorites.alias.remove", "favorites.product.add", "favorites.product.set",
            "favorites.product.move", "favorites.product.remove", "shopping.add",
            "shopping.add_many", "shopping.add_recipe", "shopping.check", "shopping.uncheck",
            "shopping.remove", "shopping.remove_done", "shopping.clear",
            "shopping.check_many", "shopping.uncheck_many", "shopping.remove_many",
        }
        check(reads.isdisjoint(writes) and reads | writes == api._OPERATIONS.keys(),
              "the independently curated failure matrix must cover every command")
        check(remote_client.READ_ONLY_OPERATIONS == reads,
              "only the independently specified read operations may be safely retried")
        for operation in sorted(reads):
            failed(operation, unknown=False)
        for operation in sorted(writes):
            failed(operation, unknown=True)
        failed("future.operation", unknown=True)

        for status, body, uncertain in [
            (200, b"not json", True),
            (200, b"[]", True),
            (200, b'{"ok":true}', True),
            (200, b'{"ok":false}', True),
            (400, b'{"detail":"not a Gusto error"}', True),
            (400, b'{"ok":true,"error":"contradictory"}', True),
            (400, b'{"ok":false,"error":"rejected"}', False),
            (500, b'{"ok":false,"error":"failed after saving"}', True),
            (200, b'{"ok":false,"error":"lost",'
                  b'"outcome_unknown":true}', True),
            (409, b'{"ok":false,"error":"lost",'
                  b'"outcome_unknown":true}', True),
        ]:
            reply.update(status=status, body=body, drop=False)
            failed("shopping.add", unknown=uncertain,
                   message=None if uncertain else "rejected")
            failed("shopping.list", unknown=False,
                   message=None if uncertain else "rejected")
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def check_post_mutation_failures():
    journal = core_storage.changes_path().read_text(encoding="utf-8")
    try:
        for number, broken in enumerate((
            "{broken",
            '{"revision": 1, "resources": [], "events": [null]}',
        )):
            core_storage.changes_path().write_text(broken, encoding="utf-8")
            text = f"Journal failure {number}"
            failure = command("shopping.add", {"text": text}, status=500)
            check(failure.get("outcome_unknown") is True
                  and any(item.text == text for item in core_shopping.shopping_list()),
                  "a broken journal must not turn a persisted add into a "
                  "confirmed rejection")
    finally:
        core_storage.changes_path().write_text(journal, encoding="utf-8")

    with patch.object(core_storage, "_record_change", side_effect=OSError("journal locked")):
        failure = command("shopping.add", {"text": "Journal locked"}, status=500)
    check(failure.get("outcome_unknown") is True
          and any(item.text == "Journal locked" for item in core_shopping.shopping_list()),
          "a journal I/O failure must preserve structured uncertainty "
          "after committing the item")

    categories = core_storage.categories_path().read_text(encoding="utf-8")
    try:
        core_storage.categories_path().write_text("{broken", encoding="utf-8")
        failure = command("recipe.create", {
            "title": "Post-save warning", "tags": ["new-tag"],
        }, status=500)
        recipe = core_recipes.get("post-save-warning")
        check(failure.get("outcome_unknown") is True and recipe is not None,
              "failed tag warnings must not hide a created recipe")
        failure = command("recipe.update", {
            "slug": recipe.slug, "tags": ["changed-tag"],
            "revision": core_recipes.get_edit_snapshot(recipe.slug)["revision"],
        }, status=500)
        check(failure.get("outcome_unknown") is True
              and core_recipes.get(recipe.slug).tags == ["changed-tag"],
              "failed tag warnings must not hide a saved recipe update")
    finally:
        core_storage.categories_path().write_text(categories, encoding="utf-8")

    with patch.object(core_records.Recipe, "content", side_effect=ValueError("unreadable body")):
        failure = command("recipe.content.set", {
            "slug": recipe.slug, "content": "# Ignored title\n\nSaved body.\n",
            "revision": core_recipes.get_edit_snapshot(recipe.slug)["revision"],
        }, status=500)
    check(failure.get("outcome_unknown") is True
          and "Saved body." in core_recipes.get(recipe.slug).content(),
          "a failed content reread must not hide a saved replacement")

    with patch.object(core_images, "list_recipe_images", side_effect=ValueError("reread failed")):
        failure = command("image.add", {"slug": recipe.slug}, [
            attachment("image", "image.png", png_pixel()),
        ], status=500)
    images, _ = core_images.list_recipe_images(recipe.slug)
    check(failure.get("outcome_unknown") is True and len(images) == 1,
          "a failed cover reread must not hide a saved image")
    with patch.object(core_images, "list_recipe_images", side_effect=ValueError("reread failed")):
        failure = command("image.set", {
            "slug": recipe.slug, "id": images[0].id, "caption": "Saved caption",
        }, status=500)
    check(failure.get("outcome_unknown") is True
          and core_images.list_recipe_images(recipe.slug)[0][0].caption == "Saved caption",
          "a failed cover reread must not hide saved image metadata")

    failure = command("shopping.add", {"text": ""}, status=400)
    check("outcome_unknown" not in failure,
          "pre-mutation validation errors must remain definite rejections")


def main():
    check_backup_transport()
    core_storage.data_dir().mkdir(parents=True)
    core_storage.categories_path().write_text(json.dumps({
        "diet": {"label": "Ernährung", "tags": ["vegan"]},
        "dish": {"label": "Art", "tags": ["suppe"]},
    }), encoding="utf-8")

    health = client.get("/api/v1/health")
    check(health.status_code == 200, "health must be reachable anonymously")
    health_data = health.json()
    check(
        health_data == {
            "ok": True,
            "status": "ready",
            "version": __version__,
            "data_path": os.fspath(HOME.resolve()),
            "revision": 0,
            "resources": [],
        },
        "health must expose version, active store and initial revision",
    )

    # Envelope, unknown/lifecycle operations, and strict argument validation.
    bad_json = client.post(
        "/api/v1/command",
        content=b"{",
        headers={"Content-Type": "application/json"},
    )
    check(
        bad_json.status_code == 400 and bad_json.json()["ok"] is False,
        "malformed JSON must return the error envelope",
    )
    command("serve", status=400)
    command("update", status=400)
    response = client.post("/api/v1/command", json={
        "operation": "catalog.list",
        "arguments": {},
        "unexpected": True,
    })
    check(response.status_code == 400, "unknown envelope fields must fail")
    for raw in (
        '{"operation":"recipe.create","operation":"shopping.clear",'
        '"arguments":{}}',
        '{"operation":"recipe.create","arguments":{"title":"First",'
        '"title":"Second"}}',
        '{"operation":"shopping.add","arguments":{"text":"First"},'
        '"arguments":{"text":"Second"}}',
    ):
        before = core_storage.change_state()
        response = client.post(
            "/api/v1/command", content=raw,
            headers={"Content-Type": "application/json"},
        )
        check(response.status_code == 400
              and response.json()["ok"] is False
              and "mehrfach" in response.json()["error"],
              "duplicate JSON fields must not silently choose the last value")
        check(core_storage.change_state() == before and core_recipes.load_recipes() == []
              and core_shopping.shopping_list() == [],
              "ambiguous JSON must be rejected before any durable effect")
    for after in ("-1", "+1", "01", " 1", "1.0", "bad"):
        invalid_after = client.get("/api/v1/events", params={"after": after})
        check(invalid_after.status_code == 400 and invalid_after.json()["ok"] is False,
              "SSE must reject every non-canonical or negative revision before streaming")

    # Catalog, text editing, cooking log, diagnostics, and suggestions.
    soup = command("recipe.create", {
        "title": "Kartoffelsuppe",
        "tags": ["vegan", "suppe"],
        "duration_min": 30,
        "servings": 4,
        "content": "# Transporttitel\n\n## Zutaten\n\n- Kartoffeln\n",
    })
    check(soup["content"].startswith("# Kartoffelsuppe\n")
          and "- Kartoffeln" in soup["content"]
          and soup["revision"] == command("recipe.show", {"slug": soup["slug"]})["revision"],
          "recipe.create must save a complete recipe and return its editable state")
    salad = command("recipe.create", {
        "title": "Salat",
        "tags": ["vegan"],
    })
    check(
        [item["slug"] for item in command("catalog.list")]
        == ["kartoffelsuppe", "salat"],
        "catalog.list must sort recipes by title",
    )
    check(
        command("catalog.search", {"query": "Kartoffel", "match": "all",
                                   "tags": [], "max_time": 40})[0]["slug"]
        == soup["slug"],
        "catalog.search must delegate all filters to Core",
    )
    check(
        command("tags.list", {"all": True})[0]["label"] == "Ernährung",
        "tags.list must return Core facet groups",
    )
    category = command("categories.add", {
        "key": "season", "label": "Jahreszeit", "position": 1,
    })
    check(category == {
        "key": "season", "label": "Jahreszeit", "tags": [],
    }, "categories.add must return the created category")
    category = command("categories.set", {
        "key": "season", "label": "Saison", "position": 2,
    })
    check(category["label"] == "Saison"
          and command("categories.list")[1]["key"] == "season",
          "categories.set must update label and display position")
    category = command("categories.assign", {
        "key": "season", "tags": ["saisonal", "regional"],
    })
    check(category["tags"] == ["saisonal", "regional"],
          "categories.assign must expose the resulting ordered tags")
    category = command("categories.tag.move", {
        "key": "season", "tag": "regional", "position": 1,
    })
    check(category["tags"] == ["regional", "saisonal"],
          "categories.tag.move must preserve explicit tag order")
    check(command("categories.unassign", {"tags": ["regional"]})
          == {"unassigned": ["regional"]},
          "categories.unassign must report tags moved to Sonstige")
    removed_category = command("categories.remove", {"key": "season"})
    check(removed_category["removed"] is True,
          "categories.remove must report the removed category")
    command("categories.set", {"key": "missing", "label": "Fehlt"}, status=404)
    command("categories.add", {"key": "bad", "label": "X", "extra": True},
            status=400)
    shown = command("recipe.show", {"slug": soup["slug"]})
    check(
        shown["content"].startswith("# Kartoffelsuppe"),
        "recipe.show must include Markdown content",
    )
    content = "# Falscher Transporttitel\n\n## Zutaten\n\n- Kartoffeln\n- Brühe\n"
    command("recipe.content.set", {"slug": soup["slug"], "content": content}, status=400)
    content_result = command("recipe.content.set", {
        "slug": soup["slug"],
        "content": content, "revision": shown["revision"],
    })
    check(
        content_result["content"].startswith("# Kartoffelsuppe\n"),
        "recipe.content.set must preserve the canonical metadata/H1 invariant",
    )
    check(content_result["revision"] != shown["revision"],
          "a content write must return the revision for the saved content")
    command("recipe.content.set", {"slug": soup["slug"], "content": "# Lost\n",
            "revision": shown["revision"]}, status=409)
    check(command("recipe.show", {"slug": soup["slug"]})["content"]
          == content_result["content"], "stale content must not overwrite the recipe")
    updated = command("recipe.update", {
        "slug": soup["slug"], "revision": command("recipe.show", {"slug": soup["slug"]})["revision"],
        "title": "Kartoffelsuppe fein",
        "tags": ["vegan", "saisonal"],
        "duration_min": 25,
        "servings": None,
        "clear_duration": False,
        "clear_servings": True,
        "content": content + "\n## Zubereitung\n\n1. Köcheln lassen.\n",
    })
    check(
        updated["title"] == "Kartoffelsuppe fein"
        and updated["duration_min"] == 25
        and updated["servings"] is None
        and updated["content"].startswith("# Kartoffelsuppe fein\n")
        and "Köcheln lassen" in updated["content"]
        and updated["revision"] != content_result["revision"]
        and updated["warnings"][0]["code"] == "uncategorized_tags",
        "recipe.update must preserve recipe shape and structured tag warnings",
    )
    unchanged_recipe = command("recipe.show", {"slug": soup["slug"]})
    command("recipe.update", {
        "slug": soup["slug"], "revision": content_result["revision"],
        "title": "Lost title", "content": "Lost body", "servings": 99,
    }, status=409)
    check(command("recipe.show", {"slug": soup["slug"]}) == unchanged_recipe,
          "a stale combined edit must change neither metadata nor content")
    command("recipe.update", {
        "slug": soup["slug"], "revision": command("recipe.show", {"slug": soup["slug"]})["revision"],
        "title": None, "tags": None, "duration_min": None, "servings": None,
        "clear_duration": False, "clear_servings": False,
    }, status=400)
    check(
        command("recipe.show", {"slug": soup["slug"]}) == unchanged_recipe,
        "recipe.update without an effective change must leave the recipe as is",
    )
    renamed = command("recipe.update", {
        "slug": soup["slug"], "title": "Kartoffelsuppe klassisch",
        "revision": command("recipe.show", {"slug": soup["slug"]})["revision"],
    })
    check(
        renamed["title"] == "Kartoffelsuppe klassisch"
        and renamed["tags"] == ["vegan", "saisonal"]
        and renamed["duration_min"] == 25,
        "recipe.update must still apply one single effective value",
    )
    served = command("recipe.update", {
        "slug": soup["slug"], "revision": command("recipe.show", {"slug": soup["slug"]})["revision"],
        "title": None, "tags": None, "duration_min": None, "servings": 2,
        "clear_duration": False, "clear_servings": False,
    })
    check(
        served["servings"] == 2
        and served["title"] == "Kartoffelsuppe klassisch",
        "recipe.update must keep working with the full CLI payload",
    )
    cleared = command("recipe.update", {"slug": soup["slug"], "tags": [], "revision": command("recipe.show", {"slug": soup["slug"]})["revision"]})
    check(
        cleared["tags"] == [],
        "recipe.update must clear tags with an explicit empty list",
    )
    today = date.today()
    before_midnight = today - timedelta(days=1)

    class Midnight(date):
        calls = 0

        @classmethod
        def today(cls):
            cls.calls += 1
            return before_midnight if cls.calls == 1 else today

    with patch.object(core_recipes, "date", Midnight):
        cooked = command("recipe.cooked", {"slug": soup["slug"], "date": None})
    check(cooked["ok"] is True
          and cooked["date"] == before_midnight.isoformat()
          and cooked["date"] == core_recipes.load_log()[-1]["date"],
          "recipe.cooked must acknowledge its committed date across midnight")
    check(
        command("log.list", {"days": 7})[-1]["slug"] == soup["slug"]
        and command("log.list", {"days": 7})[-1]["title"] == cleared["title"],
        "log.list must expose cooking history with its resolved recipe title",
    )
    check(
        command("suggest.list", {"days": 7, "limit": 1})[0]["slug"]
        == salad["slug"],
        "suggest.list must return serialized recipes",
    )
    diagnostics = command("check.run")
    check(
        diagnostics["ok"] is True,
        "check.run must return complete diagnostics as a successful command",
    )
    case_variant = command("recipe.create", {
        "title": "Tag-Varianten",
        "tags": ["pasta", "PASTA"],
    })
    check(
        len(case_variant["warnings"]) == 1
        and case_variant["warnings"][0]["code"] == "uncategorized_tags"
        and case_variant["warnings"][0]["tags"] == ["pasta"]
        and bool(case_variant["warnings"][0]["message"]),
        "tag warnings must describe the stored tags, not raw case variants",
    )

    # Attachments: strict shape/context, successful import, and cleanup.
    image_attachment = attachment("image", "pixel.png", png_pixel())
    temp_before = set(Path(tempfile.gettempdir()).glob("gusto-api-*"))
    image = command(
        "image.add",
        {"slug": soup["slug"], "role": "result", "caption": "Fertig",
         "cover": True},
        [image_attachment],
    )
    check(image["is_cover"] is True, "image.add must import its attachment")
    check(
        set(Path(tempfile.gettempdir()).glob("gusto-api-*")) == temp_before,
        "successful attachment materialization must be cleaned",
    )
    images = command("image.list", {"slug": soup["slug"]})
    check(images["cover_image_id"] == image["id"], "image.list must mark cover")
    changed_image = command("image.set", {
        "slug": soup["slug"], "id": image["id"],
        "role": "step", "caption": None,
    })
    check(changed_image["role"] == "step", "image.set must update metadata")
    null_change = command(
        "image.set", {"slug": soup["slug"], "id": image["id"], "role": None},
        status=400,
    )
    check("role" in null_change["error"],
          "image.set must reject a null-only change like its sibling updates")
    cleared_caption = command("image.set", {
        "slug": soup["slug"], "id": image["id"],
        "role": None, "caption": "",
    })
    check(cleared_caption["role"] == "step" and cleared_caption["caption"] == "",
          "image.set must still accept an empty caption as a real change")
    cover = command(
        "image.cover", {"slug": soup["slug"], "id": image["id"]},
    )
    check(cover["cover_image_id"] == image["id"], "image.cover must select image")

    command(
        "image.add",
        {"slug": "missing"},
        [image_attachment],
        status=404,
    )
    check(
        set(Path(tempfile.gettempdir()).glob("gusto-api-*")) == temp_before,
        "failed commands must clean materialized attachments",
    )
    command(
        "image.add",
        {"slug": soup["slug"]},
        [{"name": "image", "filename": "pixel.png",
          "content_base64": "not base64"}],
        status=400,
    )
    command(
        "catalog.list", attachments=[image_attachment], status=400,
    )
    command(
        "image.add",
        {"slug": soup["slug"]},
        [attachment("image", "../pixel.png", png_pixel())],
        status=400,
    )
    previous_limit = api.MAX_ATTACHMENT_BYTES
    api.MAX_ATTACHMENT_BYTES = 2
    try:
        command(
            "image.add",
            {"slug": soup["slug"]},
            [attachment("image", "large.png", b"123")],
            status=413,
        )
    finally:
        api.MAX_ATTACHMENT_BYTES = previous_limit
    command(
        "image.add",
        {"slug": soup["slug"]},
        [attachment("image", "a<b.png", png_pixel())],
        status=400,
    )
    command(
        "image.add",
        {"slug": soup["slug"]},
        [attachment("image", "x" * 300 + ".png", png_pixel())],
        status=400,
    )
    oversized = client.post(
        "/api/v1/command",
        json={"operation": "catalog.list"},
        headers={"Content-Length": str(50 * 1024 * 1024)},
    )
    check(
        oversized.status_code == 413 and oversized.json()["ok"] is False,
        "a request above the body limit must be rejected before reading it",
    )
    clean_filename = command(
        "image.add",
        {"slug": soup["slug"]},
        [attachment("image", "ok name.png", png_pixel())],
    )
    check(clean_filename["filename"].endswith(".png"),
          "a legal filename with spaces must still be importable")
    removed_image = command("image.remove", {
        "slug": soup["slug"], "id": image["id"],
    })
    check(removed_image["removed"] is True, "image.remove must remove owned media")

    # Favorite needs, aliases, ranked products, and optional product images.
    need = command("favorites.add", {
        "name": "Hafermilch", "aliases": ["Haferdrink"],
    })
    check(command("favorites.list")[0]["id"] == need["id"],
          "favorites.list must serialize needs")
    check(command("favorites.show", {"need": need["id"]})["name"] == "Hafermilch",
          "favorites.show must resolve an id")
    check(command("favorites.match", {"text": " Haferdrink "})["id"] == need["id"],
          "favorites.match must use Core exact matching")
    command("favorites.alias.add", {"need": need["id"], "alias": "Hafer Drink"})
    aliases = command(
        "favorites.alias.remove",
        {"need": need["id"], "alias": "Hafer Drink"},
    )
    check("Hafer Drink" not in aliases["aliases"],
          "favorite aliases must be mutable through the API")
    first_product = command(
        "favorites.product.add",
        {"need": need["id"], "name": "Barista", "brand": "Oat",
         "store": "", "note": ""},
        [image_attachment],
    )
    second_product = command("favorites.product.add", {
        "need": need["id"], "name": "Natur", "brand": "Oat",
    })
    set_product = command("favorites.product.set", {
        "need": need["id"], "id": first_product["id"],
        "name": "Barista Plus", "brand": None, "store": None, "note": None,
        "remove_image": True,
    })
    check(set_product["name"] == "Barista Plus"
          and set_product["image_filename"] == "",
          "favorites.product.set must support partial edits and image removal")
    unchanged_need = command("favorites.show", {"need": need["id"]})
    command("favorites.product.set", {
        "need": need["id"], "id": first_product["id"],
        "name": None, "brand": None, "store": None, "note": None,
        "remove_image": False,
    }, status=400)
    check(
        command("favorites.show", {"need": need["id"]}) == unchanged_need,
        "favorites.product.set without an effective change must leave the need as is",
    )
    stored = command("favorites.product.set", {
        "need": need["id"], "id": first_product["id"],
        "name": None, "brand": None, "store": "Edeka", "note": None,
        "remove_image": False,
    })
    check(
        stored["id"] == first_product["id"]
        and stored["name"] == "Barista Plus"
        and stored["store"] == "Edeka",
        "favorites.product.set must still apply one single effective field",
    )
    at_edeka = command("favorites.match", {"text": "Haferdrink", "store": "edeka"})
    check(at_edeka["store"] == "edeka"
          and [p["id"] for p in at_edeka["products"]]
          == [first_product["id"], second_product["id"]]
          and at_edeka["other_products"] == [],
          "favorites.match with store must keep products sold there or anywhere")
    at_rewe = command("favorites.show", {"need": need["id"], "store": "REWE"})
    check([p["id"] for p in at_rewe["products"]] == [second_product["id"]]
          and [p["id"] for p in at_rewe["other_products"]] == [first_product["id"]],
          "favorites.show with store must move other stores' products aside")
    check("store" not in command("favorites.show", {"need": need["id"]}),
          "favorites.show without store must keep the full ranking shape")
    command("favorites.match", {"text": "Haferdrink", "store": " "}, status=400)
    command("favorites.match", {"text": "Haferdrink", "store": 1}, status=400)
    blanked = command("favorites.product.set", {
        "need": need["id"], "id": first_product["id"],
        "name": None, "brand": None, "store": "", "note": None,
        "remove_image": False,
    })
    check(
        blanked["store"] == "",
        "favorites.product.set must treat empty strings as effective values",
    )
    moved = command("favorites.product.move", {
        "need": need["id"], "id": second_product["id"], "position": 1,
    })
    check(moved["products"][0]["id"] == second_product["id"],
          "favorites.product.move must preserve manual ranking")
    after_product_remove = command("favorites.product.remove", {
        "need": need["id"], "id": second_product["id"],
    })
    check(len(after_product_remove["products"]) == 1,
          "favorites.product.remove must return the owning need")
    renamed_need = command("favorites.set", {
        "need": need["id"], "name": "Haferdrink",
    })
    check(renamed_need["name"] == "Haferdrink",
          "favorites.set must update the need")

    # Shopping commands, including idempotent actions and ingredient import.
    free_item = command("shopping.add", {
        "text": "Äpfel", "quantity": "2", "source": None,
    })
    many = command("shopping.add_many", {"texts": ["Brot", "Salz"]})
    check(len(many) == 2, "shopping.add_many must preserve the requested group")
    preview = command("shopping.preview_recipe", {"slug": soup["slug"], "servings": 4})
    check(preview["target_servings"] == 4 and preview["source_servings"] == 2
          and preview["recipe_revision"] and len(preview["ingredients"]) == 2,
          "shopping preview must identify scaled ingredients and its recipe revision")
    command("shopping.add_recipe", {"slug": soup["slug"], "servings": 4}, status=400)
    command("shopping.add_recipe", {"slug": soup["slug"], "servings": 4,
            "revision": "stale"}, status=409)
    imported = command("shopping.add_recipe", {"slug": soup["slug"]})
    check(len(imported) == 2, "shopping.add_recipe must import each ingredient")
    check(len(command("shopping.list", {"pending": True})) == 5,
          "shopping.list must expose pending visible items")
    checked = command("shopping.check", {"id": free_item["id"]})
    check(checked["checked"] is True, "shopping.check must set checked=true")
    same_revision = core_storage.change_state()["revision"]
    command("shopping.check", {"id": free_item["id"]})
    check(core_storage.change_state()["revision"] == same_revision,
          "idempotent shopping.check must not emit a new revision")
    unchecked = command("shopping.uncheck", {"id": free_item["id"]})
    check(unchecked["checked"] is False, "shopping.uncheck must reopen an item")
    removed = command("shopping.remove", {"id": many[0]["id"]})
    check(removed == {"id": many[0]["id"], "deleted": True},
          "shopping.remove must preserve its CLI result shape")
    command("shopping.check", {"id": many[1]["id"]})
    check(command("shopping.remove_done")["removed"] == 1,
          "shopping.remove_done must tombstone checked visible items")
    check(command("shopping.clear")["removed"] == 3,
          "shopping.clear must tombstone every remaining visible item")

    batch = command("shopping.add_many", {"texts": ["Haferdrink", "Unbekannt"]})
    batch_ids = [item["id"] for item in batch]
    command("shopping.list", {"store": " "}, status=400)
    with patch.object(core_favorites, "favorites_load", wraps=core_favorites.favorites_load) as load_needs:
        trip = command("shopping.list", {"store": "REWE"})
    check(load_needs.call_count == 1 and trip[0]["favorite"]["id"] == need["id"]
          and "other_products" in trip[0]["favorite"] and trip[1]["favorite"] is None
          and "favorite" not in command("shopping.list")[0],
          "store shopping reads the preference catalog once and keeps ordinary JSON unchanged")
    before_batch = command("shopping.list")
    command("shopping.check_many", {"ids": [*batch_ids, "missing"]}, status=404)
    check(command("shopping.list") == before_batch,
          "a batch with a missing target must reject before changing valid items")
    checked_batch = command("shopping.check_many", {"ids": [*batch_ids, batch_ids[0]]})
    check(checked_batch["changed"] == 2 and checked_batch["unchanged"] == 0
          and [item["id"] for item in checked_batch["items"]] == batch_ids
          and all(item["checked"] for item in checked_batch["items"]),
          "batch checking must return unique saved states and actual change counts")
    repeated_batch = command("shopping.check_many", {"ids": batch_ids})
    check(repeated_batch["changed"] == 0 and repeated_batch["unchanged"] == 2,
          "batch checking must identify already checked targets")
    reopened = command("shopping.uncheck_many", {"ids": batch_ids})
    check(reopened["changed"] == 2 and all(not item["checked"] for item in reopened["items"]),
          "batch unchecking must reopen the selected items")
    removed_batch = command("shopping.remove_many", {"ids": batch_ids})
    check(removed_batch == {"removed": 2, "unchanged": 0, "ids": batch_ids}
          and command("shopping.remove_many", {"ids": batch_ids})["unchanged"] == 2,
          "batch removal must report selected IDs and repeated tombstone no-ops")

    # Reversible archive lifecycle exposed as domain commands, not app lifecycle.
    archived = command("recipe.archive", {"slug": salad["slug"]})
    check(archived["archived"] is True, "recipe.archive must be reversible")
    check(command("archive.list")[0]["slug"] == salad["slug"],
          "archive.list must serialize snapshots")
    check(command("archive.show", {"slug": salad["slug"]})["content"],
          "archive.show must include Markdown content")
    restored = command("archive.restore", {"slug": salad["slug"]})
    check(restored["recipe"]["slug"] == salad["slug"],
          "archive.restore must return the active recipe")
    command("recipe.archive", {"slug": salad["slug"]})
    purged = command("archive.purge", {"slug": salad["slug"], "yes": True})
    check(purged["purged"] is True, "archive.purge must require explicit yes")

    # Every operation rejects an invalid argument envelope consistently.
    for operation in api._OPERATIONS:
        result = command(operation, {"__invalid__": True}, status=400)
        check(isinstance(result["error"], str) and result["error"],
              f"{operation} must explain invalid input")

    # Representative entity lookups distinguish not-found from invalid input.
    for operation, arguments, attachments in [
        ("recipe.show", {"slug": "missing"}, None),
        ("recipe.content.set", {"slug": "missing", "content": "# Missing\n", "revision": "missing"}, None),
        ("recipe.update", {"slug": "missing", "title": "Missing", "revision": "missing"}, None),
        ("recipe.cooked", {"slug": "missing"}, None),
        ("recipe.archive", {"slug": "missing"}, None),
        ("archive.show", {"slug": "missing"}, None),
        ("archive.restore", {"slug": "missing"}, None),
        ("archive.purge", {"slug": "missing", "yes": True}, None),
        ("image.list", {"slug": "missing"}, None),
        ("image.add", {"slug": "missing"}, [image_attachment]),
        ("favorites.show", {"need": "missing"}, None),
        ("favorites.set", {"need": "missing", "name": "X"}, None),
        ("favorites.product.add",
         {"need": "missing", "name": "X", "brand": "Y"}, None),
        ("shopping.add",
         {"text": "X", "source": "missing"}, None),
        ("shopping.add_recipe", {"slug": "missing"}, None),
        ("shopping.check", {"id": "missing"}, None),
        ("shopping.uncheck", {"id": "missing"}, None),
        ("shopping.remove", {"id": "missing"}, None),
    ]:
        command(operation, arguments, attachments, status=404)

    # HTTP status belongs to the error type, independently of editable prose.
    for error, expected_status in (
        (core_errors.NotFoundError("Der gesuchte Eintrag fehlt."), 404),
        (ValueError("Kein Rezept ist hier ein ungültiger gespeicherter Zustand."), 400),
    ):
        with patch.object(core_shopping, "shopping_toggle", side_effect=error):
            command("shopping.check", {"id": "missing"}, status=expected_status)

    removed_need = command("favorites.remove", {"need": need["id"]})
    check(removed_need["removed"] is True,
          "favorites.remove must return the removed id")

    asyncio.run(check_command_scheduling_and_limits())
    asyncio.run(check_event_stream())
    asyncio.run(check_event_recovery_and_disconnect())
    check_compacted_event_replay()
    check_client_failure_recovery()
    check_post_mutation_failures()

    # Regression: corrupted persisted entries must surface as German 400
    # errors and check.run integrity findings, not as raw 500s from crashing
    # loaders (verified live with a log entry lacking 'date' and a null
    # index title).
    index_backup = core_storage.index_path().read_text(encoding="utf-8")
    log_backup = (
        core_storage.log_path().read_text(encoding="utf-8")
        if core_storage.log_path().exists() else None
    )
    try:
        core_storage.index_path().write_text(
            json.dumps([{"slug": "x", "title": None}]), encoding="utf-8")
        command("catalog.list", status=400)
        reported = command("check.run")
        check(any("recipes.json" in message
                  for message in reported["invalid_data_files"]),
              "check.run must report a null-title index entry as an "
              "integrity error")
        core_storage.index_path().write_text(index_backup, encoding="utf-8")
        core_storage.log_path().write_text(
            json.dumps([{"slug": "x"}]), encoding="utf-8")
        log_error = command("log.list", status=400)
        check("log.json" in log_error["error"],
              "log.list must map a corrupted log to a German 400 error")
        reported = command("check.run")
        check(any("log.json" in message
                  for message in reported["invalid_data_files"]),
              "check.run must report a broken log entry as an integrity error")
    finally:
        core_storage.index_path().write_text(index_backup, encoding="utf-8")
        if log_backup is None:
            core_storage.log_path().unlink(missing_ok=True)
        else:
            core_storage.log_path().write_text(log_backup, encoding="utf-8")

    final_health = client.get("/api/v1/health").json()
    check(final_health["revision"] > 0,
          "health must expose the latest persisted revision")
    check(isinstance(final_health["resources"], list),
          "health must expose the latest affected resources")

    print(f"OK - {checks} API checks passed (GUSTO_HOME={HOME})")


if __name__ == "__main__":
    main()
