"""Web UI (FastAPI, server-rendered).

Thin shell around gusto.core -- just like the CLI. Every action here has its
counterpart in the core and thus in the CLI; there is no web-only feature.
Visible UI text lives in the templates and stays German.
"""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import tempfile
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import (HTMLResponse, RedirectResponse, PlainTextResponse,
                               JSONResponse, FileResponse, Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.concurrency import run_in_threadpool

from . import api, rendering
import gusto.core.records as core_records
import gusto.core.backup as core_backup
import gusto.core.catalog.archive as core_archive
import gusto.core.catalog.categories as core_categories
import gusto.core.catalog.images as core_images
import gusto.core.catalog.recipes as core_recipes
import gusto.core.catalog.search as core_search
import gusto.core.catalog.snapshots as core_snapshots
import gusto.core.errors as core_errors
import gusto.core.favorites as core_favorites
import gusto.core.shopping as core_shopping
import gusto.core.storage as core_storage

BASE = Path(__file__).resolve().parent
app = FastAPI(title="Gusto")
app.include_router(api.router)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.globals["gusto_change_state"] = core_storage.change_state

MAX_WEB_IMAGE_BYTES = 25 * 1024 * 1024
MAX_WEB_IMAGE_EDGE = 1920
MAX_BACKUP_BYTES = 256 * 1024 * 1024
RECIPE_IMAGE_ROLES = [
    ("result", "Fertiges Gericht"),
    ("ingredients", "Zutaten"),
    ("step", "Zubereitung"),
    ("gallery", "Weitere Ansicht"),
]

# Fixed German notices for code-chosen redirect markers. The "error" query
# parameter is user-controlled; only these known markers produce visible
# text, so no user input is ever rendered (project security rule).
SHOPPING_EMPTY_MARKER = "einkauf-leer"
SHOPPING_NOTICES = {
    SHOPPING_EMPTY_MARKER: "Bitte gib an, was auf die Einkaufsliste soll.",
}
MUTATION_UNCERTAIN_NOTICE = (
    "Die Aktion konnte nicht vollständig abgeschlossen werden. "
    "Die Änderung kann bereits gespeichert sein. "
    "Prüfe den aktuellen Stand, bevor du die Aktion erneut ausführst."
)


# --- Helpers ----------------------------------------------------------------

def _origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        port = parsed.port
        return (parsed.scheme, parsed.hostname,
                port if port is not None else (443 if parsed.scheme == "https" else 80))
    except ValueError:
        return None


@app.middleware("http")
async def require_same_origin_writes(request: Request, call_next):
    """Keep anonymous CLI access, but reject writes from foreign web pages."""
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        source = request.headers.get("origin")
        if source is None:
            source = request.headers.get("referer")
        fetch_site = request.headers.get("sec-fetch-site")
        if ((source is not None and _origin(source) != _origin(str(request.url)))
                or fetch_site not in {None, "same-origin", "none"}):
            return JSONResponse({
                "ok": False,
                "error": (
                    "Anfragen von einer anderen Website sind nicht erlaubt. "
                    "Es wurde nichts geändert. "
                    "Öffne Gusto direkt oder verwende die Gusto-CLI."
                ),
            }, status_code=403)
    return await call_next(request)


def _int_or_none(v: str | None):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return int(v)
    except ValueError as error:
        raise ValueError("Dauer und Portionen müssen ganze Zahlen sein.") from error


def _tags(s: str | None):
    return [t.strip() for t in (s or "").split(",") if t.strip()]


def _filter_href(q: str, tags: list[str]) -> str:
    """Link to the recipe list with the given search + tag selection."""
    params = ([("q", q)] if q else []) + [("tag", t) for t in tags]
    return "/?" + urlencode(params) if params else "/"


def _tag_bar(q: str, selected: list[str]) -> list[dict]:
    """Grouped tag chips for the filter bar. Each chip knows its toggle link,
    which adds its tag to the selection or removes it -- the rest of the
    selection and the search stay intact."""
    sel = {t.lower() for t in selected}
    bar = []
    displayed = set()
    for g in core_categories.tag_groups(only_used=True):
        chips = []
        for name in g["tags"]:
            displayed.add(name.lower())
            on = name.lower() in sel
            new = ([t for t in selected if t.lower() != name.lower()]
                   if on else selected + [name])
            chips.append({"name": name, "on": on, "href": _filter_href(q, new)})
        bar.append({"label": g["label"], "chips": chips})
    # Bookmarks can retain a tag after the last recipe using it was archived
    # or retagged. Keep that active filter visible and individually removable.
    remaining = []
    for name in selected:
        if name.lower() in displayed:
            continue
        displayed.add(name.lower())
        remaining.append({
            "name": name, "on": True,
            "href": _filter_href(q, [t for t in selected if t.lower() != name.lower()]),
        })
    if remaining:
        bar.append({"label": "Weitere Filter", "chips": remaining})
    return bar


def _favorite_dict(need: core_records.ShoppingNeed) -> dict:
    data = need.to_dict()
    for product in data["products"]:
        filename = product.get("image_filename")
        product["image_url"] = (f"/media/favorite/{filename}" if filename else None)
    return data


def _safe_return_to(value: str, fallback: str) -> str:
    if (not value.startswith("/") or value.startswith("//")
            or "\\" in value
            or any(ord(character) < 32 or ord(character) == 127
                   for character in value)):
        return fallback
    return value


def _recipe_reference_map() -> dict[str, dict]:
    references = core_snapshots.recipe_references()
    for reference in references.values():
        prefix = "/archive/" if reference["archived"] else "/recipe/"
        reference["url"] = prefix + reference["slug"]
    return references


def _error_redirect(path: str, message: str) -> RedirectResponse:
    separator = "&" if "?" in path else "?"
    return RedirectResponse(
        path + separator + urlencode({"error": message}), status_code=303,
    )


def _chosen_photo(camera: UploadFile | None,
                  library: UploadFile | None) -> UploadFile | None:
    chosen = [upload for upload in (camera, library)
              if upload is not None and upload.filename]
    if len(chosen) > 1:
        raise ValueError("Bitte nur eine Aufnahme oder eine Bilddatei auswählen.")
    return chosen[0] if chosen else None


@contextmanager
def _prepared_photo(camera: UploadFile | None,
                    library: UploadFile | None):
    """Normalize a browser photo before core copies it into owned storage."""
    upload = _chosen_photo(camera, library)
    if upload is None:
        yield None
        return

    upload.file.seek(0, 2)
    size = upload.file.tell()
    upload.file.seek(0)
    if size > MAX_WEB_IMAGE_BYTES:
        raise ValueError("Das Foto ist größer als 25 MB.")

    prepared_path: Path | None = None
    try:
        # Only the preparation (read/validate/convert) translates errors into
        # the "unreadable photo" hint. Failures from the consumer body below
        # (e.g. core failing to copy the prepared file onto a full/locked
        # target) are server-side errors and must propagate unchanged.
        try:
            with Image.open(upload.file) as photo:
                # JPEG can decode at a smaller scale before allocating pixels.
                longest_edge = max(photo.size)
                if photo.format == "JPEG" and longest_edge > MAX_WEB_IMAGE_EDGE:
                    width, height = photo.size
                    photo.draft(None, (
                        max(1, width * MAX_WEB_IMAGE_EDGE // longest_edge),
                        max(1, height * MAX_WEB_IMAGE_EDGE // longest_edge),
                    ))
                # Rotate the smaller image. Both orientations have the same edge cap.
                photo.thumbnail(
                    (MAX_WEB_IMAGE_EDGE, MAX_WEB_IMAGE_EDGE),
                    Image.Resampling.LANCZOS,
                )
                ImageOps.exif_transpose(photo, in_place=True)
                has_alpha = photo.mode in {"RGBA", "LA"} or (
                    photo.mode == "P" and "transparency" in photo.info
                )
                with tempfile.NamedTemporaryFile(delete=False, suffix=".webp") as handle:
                    prepared_path = Path(handle.name)
                mode = "RGBA" if has_alpha else "RGB"
                if photo.mode == mode:
                    photo.save(prepared_path, format="WEBP", quality=84, method=4)
                else:
                    with photo.convert(mode) as converted:
                        converted.save(prepared_path, format="WEBP", quality=84, method=4)
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
            raise ValueError(
                "Das Foto konnte nicht gelesen werden. Bitte JPG, PNG, WebP oder GIF verwenden."
            ) from error
        yield prepared_path
    finally:
        if prepared_path is not None:
            prepared_path.unlink(missing_ok=True)


# --- Pages ------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", tag: list[str] = Query(default=[])):
    recipes = sorted(core_search.search(query=q, tags=tag), key=lambda r: r.title.lower())
    selected_count = len({item.lower() for item in tag})
    return templates.TemplateResponse(request, "list.html", {
        "nav": "recipes", "title": "Rezepte",
        "recipes": recipes, "q": q,
        "tag_bar": _tag_bar(q, tag),
        "selected": bool(tag),
        "selected_tags": tag,
        "selected_count": selected_count,
        "reset_href": _filter_href(q, []),
    })


@app.get("/archive", response_class=HTMLResponse)
def archive_page(request: Request, error: str = ""):
    try:
        entries = core_snapshots.load_archive()
    except ValueError as archive_error:
        entries = []
        error = str(archive_error)
    return templates.TemplateResponse(request, "archive.html", {
        "nav": "archive", "title": "Archiv",
        "entries": entries, "error": error,
    })


@app.get("/archive/{slug}", response_class=HTMLResponse)
def archive_detail(request: Request, slug: str, error: str = ""):
    try:
        entry = core_snapshots.get_archived(slug)
    except ValueError as archive_error:
        return _error_redirect("/archive", str(archive_error))
    if entry is None:
        raise StarletteHTTPException(status_code=404)
    return templates.TemplateResponse(request, "archive_recipe.html", {
        "nav": "archive", "title": entry.title,
        "entry": entry, "r": entry.recipe,
        "content_html": rendering.render_recipe(entry.content()), "error": error,
    })


@app.post("/archive/{slug}/restore")
def archive_restore_route(slug: str):
    try:
        recipe = core_archive.restore_archived_recipe(slug)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/archive/{slug}", str(error))
    return RedirectResponse(f"/recipe/{recipe.slug}", status_code=303)


@app.post("/archive/{slug}/purge")
def archive_purge_route(slug: str, confirm: str = Form("")):
    if confirm != "1":
        return _error_redirect(
            f"/archive/{slug}",
            "Das endgültige Löschen muss ausdrücklich bestätigt werden.",
        )
    try:
        core_archive.purge_archived_recipe(slug)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        if core_snapshots.get_archived(slug) is None:
            raise StarletteHTTPException(status_code=404)
        return _error_redirect(f"/archive/{slug}", str(error))
    return RedirectResponse("/archive", status_code=303)


@app.get("/recipe/{slug}", response_class=HTMLResponse)
def recipe_detail(request: Request, slug: str, error: str = ""):
    r = core_recipes.get(slug)
    if r is None:
        raise StarletteHTTPException(status_code=404)
    return templates.TemplateResponse(request, "recipe.html", {
        "nav": "recipes", "title": r.title,
        "r": r, "content_html": rendering.render_recipe(r.content()), "error": error,
    })


@app.get("/media/recipe/{slug}/{image_id}", include_in_schema=False)
def recipe_image(slug: str, image_id: str):
    image = core_images.get_recipe_image(slug, image_id)
    if image is None:
        raise StarletteHTTPException(status_code=404)
    path = core_images.recipe_image_path(slug, image)
    if not path.is_file():
        raise StarletteHTTPException(status_code=404)
    return FileResponse(str(path))


@app.get("/media/archive/{slug}/{image_id}", include_in_schema=False)
def archived_recipe_image(slug: str, image_id: str):
    try:
        image = core_images.get_archived_recipe_image(slug, image_id)
    except ValueError:
        raise StarletteHTTPException(status_code=404)
    if image is None:
        raise StarletteHTTPException(status_code=404)
    path = core_images.archived_recipe_image_path(slug, image)
    if not path.is_file():
        raise StarletteHTTPException(status_code=404)
    return FileResponse(str(path))


@app.get("/media/favorite/{filename}", include_in_schema=False)
def favorite_image(filename: str):
    if not core_favorites.favorite_image_is_referenced(filename):
        raise StarletteHTTPException(status_code=404)
    path = core_favorites.favorite_image_path(filename)
    if not path.is_file():
        raise StarletteHTTPException(status_code=404)
    return FileResponse(str(path))


@app.get("/new", response_class=HTMLResponse)
def new_form(request: Request):
    form = {"title": "", "tags": "", "duration": "", "servings": "",
            "content": "## Zutaten\n\n- \n\n## Zubereitung\n\n1. "}
    return templates.TemplateResponse(request, "form.html", {
        "nav": "new", "title": "Neues Rezept",
        "r": None, "form": form, "form_action": "/new",
    })


@app.post("/new")
def create(request: Request, title: str = Form(...), tags: str = Form(""),
           duration: str = Form(""), servings: str = Form(""),
           content: str = Form("")):
    body_content = content.strip("\r\n")
    body = f"# {title.strip()}\n\n{body_content}\n"
    try:
        r = core_recipes.add_recipe(title.strip(), tags=_tags(tags),
                            duration_min=_int_or_none(duration),
                            servings=_int_or_none(servings), content=body)
    except core_errors.PostMutationError:
        raise
    except ValueError as e:
        form = {"title": title, "tags": tags, "duration": duration,
                "servings": servings, "content": content}
        return templates.TemplateResponse(request, "form.html", {
            "nav": "new", "title": "Neues Rezept",
            "r": None, "form": form, "form_action": "/new", "error": str(e),
        }, status_code=400)
    return RedirectResponse(f"/recipe/{r.slug}", status_code=303)


@app.get("/recipe/{slug}/edit", response_class=HTMLResponse)
def edit_form(request: Request, slug: str):
    try:
        snapshot = core_recipes.get_edit_snapshot(slug)
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    r = snapshot["recipe"]
    form = {"title": r.title, "tags": ", ".join(r.tags),
            "duration": r.duration_min or "", "servings": r.servings or "",
            "content": rendering.without_title(snapshot["content"])}
    return templates.TemplateResponse(request, "form.html", {
        "nav": "recipes", "title": f"{r.title} bearbeiten",
        "r": r, "form": form, "form_action": f"/recipe/{slug}/edit",
        "revision": snapshot["revision"],
    })


@app.post("/recipe/{slug}/edit")
def update(request: Request, slug: str, title: str = Form(...), tags: str = Form(""),
           duration: str = Form(""), servings: str = Form(""),
           content: str = Form(""), revision: str = Form(...)):
    form = {"title": title, "tags": tags, "duration": duration,
            "servings": servings, "content": content}
    body_content = content.strip("\r\n")
    body = f"# {title.strip()}\n\n{body_content}\n"
    try:
        core_recipes.update_recipe(slug, title=title.strip(), tags=_tags(tags),
                           duration_min=_int_or_none(duration),
                           servings=_int_or_none(servings), content=body,
                           clear_duration=not duration.strip(),
                           clear_servings=not servings.strip(),
                           expected_revision=revision)
    except core_errors.PostMutationError:
        raise
    except (core_errors.RevisionConflictError, core_errors.NotFoundError):
        try:
            current = core_recipes.get_edit_snapshot(slug)
        except core_errors.NotFoundError:
            current = None
        return templates.TemplateResponse(request, "edit_conflict.html", {
            "nav": "recipes", "title": "Änderungen vergleichen", "slug": slug,
            "form": form, "current": current,
            "current_body": rendering.without_title(current["content"]) if current else "",
        }, status_code=409)
    except ValueError as error:
        recipe = core_recipes.get(slug) or {"slug": slug}
        return templates.TemplateResponse(request, "form.html", {
            "nav": "recipes", "title": "Rezept bearbeiten",
            "r": recipe, "form": form,
            "form_action": f"/recipe/{slug}/edit", "error": str(error), "revision": revision,
        }, status_code=400)
    return RedirectResponse(f"/recipe/{slug}", status_code=303)


@app.get("/recipe/{slug}/images", response_class=HTMLResponse)
def recipe_images_page(request: Request, slug: str, error: str = ""):
    recipe = core_recipes.get(slug)
    if recipe is None:
        raise StarletteHTTPException(status_code=404)
    return templates.TemplateResponse(request, "recipe_images.html", {
        "nav": "recipes", "title": f"Bilder · {recipe.title}",
        "r": recipe, "role_options": RECIPE_IMAGE_ROLES, "error": error,
    })


@app.post("/recipe/{slug}/images/add")
def recipe_image_add_route(
        slug: str, role: str = Form("gallery"), caption: str = Form(""),
        cover: str = Form(""),
        image_camera: UploadFile | None = File(None),
        image_file: UploadFile | None = File(None)):
    try:
        with _prepared_photo(image_camera, image_file) as image_path:
            if image_path is None:
                raise ValueError("Bitte ein Foto aufnehmen oder ein Bild auswählen.")
            core_images.add_recipe_image(
                slug, image_path, role=role, caption=caption, cover=cover == "1",
            )
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/recipe/{slug}/images", str(error))
    return RedirectResponse(f"/recipe/{slug}/images", status_code=303)


@app.post("/recipe/{slug}/images/{image_id}/set")
def recipe_image_set_route(
        slug: str, image_id: str, role: str = Form("gallery"),
        caption: str = Form(""), cover: str = Form("")):
    try:
        core_images.update_recipe_image(slug, image_id, role=role, caption=caption)
        if cover == "1":
            try:
                core_images.set_recipe_cover(slug, image_id)
            except (OSError, ValueError) as error:
                # The metadata write above already returned successfully.
                raise core_errors.PostMutationError(str(error)) from error
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/recipe/{slug}/images", str(error))
    return RedirectResponse(f"/recipe/{slug}/images", status_code=303)


@app.post("/recipe/{slug}/images/{image_id}/remove")
def recipe_image_remove_route(slug: str, image_id: str):
    try:
        core_images.remove_recipe_image(slug, image_id)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/recipe/{slug}/images", str(error))
    return RedirectResponse(f"/recipe/{slug}/images", status_code=303)


@app.post("/recipe/{slug}/cooked")
def mark_cooked(slug: str):
    try:
        core_recipes.log_cooked(slug)
    except core_errors.PostMutationError:
        raise
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    except ValueError as error:
        raise StarletteHTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse(f"/recipe/{slug}", status_code=303)


@app.post("/recipe/{slug}/delete")
def delete_recipe_route(slug: str):
    try:
        archived = core_archive.archive_recipe(slug)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        if core_recipes.get(slug) is None:
            raise StarletteHTTPException(status_code=404)
        return _error_redirect(f"/recipe/{slug}", str(error))
    return RedirectResponse(f"/archive/{archived.slug}", status_code=303)


@app.get("/suggestions", response_class=HTMLResponse)
def suggestions(request: Request, days: int = Query(7, ge=1)):
    return templates.TemplateResponse(request, "suggest.html", {
        "nav": "suggestions", "title": "Was koche ich?",
        "candidates": core_recipes.suggest(days=days), "days": days,
    })


@app.get("/log", response_class=HTMLResponse)
def log_page(request: Request):
    entries = list(reversed(core_recipes.load_log()))
    references = _recipe_reference_map()
    return templates.TemplateResponse(request, "log.html", {
        "nav": "log", "title": "Logbuch",
        "entries": entries, "references": references,
    })


# --- Preferred products -----------------------------------------------------

@app.get("/favorites", response_class=HTMLResponse)
def favorites_page(request: Request, error: str = ""):
    needs = sorted(core_favorites.favorites_load(), key=lambda item: item.name.casefold())
    return templates.TemplateResponse(request, "favorites.html", {
        "nav": "shopping", "title": "Lieblingsprodukte",
        "needs": needs, "error": error,
    })


@app.get("/favorites/match", response_class=HTMLResponse)
def favorite_match_page(request: Request, text: str = "", error: str = ""):
    needs = sorted(core_favorites.favorites_load(), key=lambda item: item.name.casefold())
    need = core_favorites.favorite_match(text, needs)
    return templates.TemplateResponse(request, "favorite_match.html", {
        "nav": "shopping", "title": need.name if need else "Lieblingsprodukt",
        "text": text, "need": need, "needs": needs, "error": error,
    })


@app.post("/favorites/add")
def favorite_add_route(name: str = Form(...), alias: str = Form(""),
                       return_to: str = Form("")):
    try:
        need = core_favorites.favorite_add_need(name.strip(), aliases=[alias] if alias else [])
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        path = ("/favorites/match?" + urlencode({"text": alias})
                if return_to == "/shopping" and alias else "/favorites")
        return _error_redirect(path, str(error))
    destination = _safe_return_to(return_to, f"/favorites/{need.id}")
    return RedirectResponse(destination, status_code=303)


@app.post("/favorites/assign")
def favorite_assign_route(need_id: str = Form(...), alias: str = Form(...),
                          return_to: str = Form("/shopping")):
    try:
        core_favorites.favorite_add_alias(need_id, alias)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        match_path = "/favorites/match?" + urlencode({"text": alias})
        return _error_redirect(match_path, str(error))
    return RedirectResponse(_safe_return_to(return_to, "/shopping"), status_code=303)


@app.get("/favorites/{need_id}", response_class=HTMLResponse)
def favorite_detail_page(request: Request, need_id: str, error: str = ""):
    need = core_favorites.favorite_get_need(need_id)
    if need is None:
        raise StarletteHTTPException(status_code=404)
    return templates.TemplateResponse(request, "favorite_detail.html", {
        "nav": "shopping", "title": need.name,
        "need": need, "error": error,
    })


@app.post("/favorites/{need_id}/set")
def favorite_set_route(need_id: str, name: str = Form(...)):
    try:
        core_favorites.favorite_update_need(need_id, name)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/delete")
def favorite_delete_route(need_id: str):
    try:
        core_favorites.favorite_remove_need(need_id)
    except core_errors.PostMutationError:
        raise
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    except ValueError as error:
        raise StarletteHTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse("/favorites", status_code=303)


@app.post("/favorites/{need_id}/alias/add")
def favorite_alias_add_route(need_id: str, alias: str = Form(...)):
    try:
        core_favorites.favorite_add_alias(need_id, alias)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/alias/remove")
def favorite_alias_remove_route(need_id: str, alias: str = Form(...)):
    try:
        core_favorites.favorite_remove_alias(need_id, alias)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/product/add")
def favorite_product_add_route(
        need_id: str, name: str = Form(...), brand: str = Form(""),
        store: str = Form(""), note: str = Form(""),
        image_camera: UploadFile | None = File(None),
        image_file: UploadFile | None = File(None)):
    try:
        with _prepared_photo(image_camera, image_file) as image_path:
            core_favorites.favorite_add_product(
                need_id, name, brand=brand, store=store, note=note,
                image=image_path,
            )
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/product/{product_id}/set")
def favorite_product_set_route(
        need_id: str, product_id: str, name: str = Form(...),
        brand: str = Form(""), store: str = Form(""), note: str = Form(""),
        remove_image: str = Form(""),
        image_camera: UploadFile | None = File(None),
        image_file: UploadFile | None = File(None)):
    try:
        with _prepared_photo(image_camera, image_file) as image_path:
            core_favorites.favorite_update_product(
                need_id, product_id, name=name, brand=brand, store=store,
                note=note, image=image_path, remove_image=remove_image == "1",
            )
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/product/{product_id}/move")
def favorite_product_move_route(need_id: str, product_id: str,
                                position: int = Form(...)):
    try:
        core_favorites.favorite_move_product(need_id, product_id, position)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


@app.post("/favorites/{need_id}/product/{product_id}/remove")
def favorite_product_remove_route(need_id: str, product_id: str):
    try:
        core_favorites.favorite_remove_product(need_id, product_id)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return _error_redirect(f"/favorites/{need_id}", str(error))
    return RedirectResponse(f"/favorites/{need_id}", status_code=303)


# --- Shopping list ----------------------------------------------------------

@app.get("/shopping", response_class=HTMLResponse)
def shopping_page(request: Request, error: str = ""):
    items = core_shopping.shopping_list()
    needs = core_favorites.favorites_load()
    open_items = [i for i in items if not i.checked]
    done_items = [i for i in items if i.checked]
    source_references = _recipe_reference_map()
    return templates.TemplateResponse(request, "shopping.html", {
        "nav": "shopping", "title": "Einkaufsliste",
        "open_items": open_items, "done_items": done_items,
        "source_references": source_references,
        "favorite_matches": {item.id: core_favorites.favorite_match(item.text, needs)
                             for item in items},
        "error": SHOPPING_NOTICES.get(error, ""),
    })


@app.post("/shopping/add")
def shopping_add_route(text: str = Form(...), quantity: str = Form("")):
    if not text.strip():
        # An empty/whitespace submit used to be swallowed by a silent 303.
        # The marker shows a fixed German notice on the page instead; no user
        # data goes into the parameter (project security rule).
        return RedirectResponse(
            f"/shopping?error={SHOPPING_EMPTY_MARKER}", status_code=303,
        )
    core_shopping.shopping_add(text.strip(), quantity=quantity.strip())
    return RedirectResponse("/shopping", status_code=303)


@app.post("/shopping/{item_id}/toggle")
def shopping_toggle_route(item_id: str):
    try:
        core_shopping.shopping_toggle(item_id)
    except core_errors.PostMutationError:
        raise
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    except ValueError as error:
        raise StarletteHTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse("/shopping", status_code=303)


@app.post("/shopping/{item_id}/remove")
def shopping_remove_route(item_id: str):
    try:
        core_shopping.shopping_remove(item_id)
    except core_errors.PostMutationError:
        raise
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    except ValueError as error:
        raise StarletteHTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse("/shopping", status_code=303)


@app.post("/shopping/remove-done")
def shopping_remove_done_route():
    core_shopping.shopping_remove_done()
    return RedirectResponse("/shopping", status_code=303)


@app.post("/shopping/clear")
def shopping_clear_route():
    core_shopping.shopping_clear()
    return RedirectResponse("/shopping", status_code=303)


@app.get("/recipe/{slug}/shopping", response_class=HTMLResponse)
def recipe_shopping_preview(request: Request, slug: str, servings: str = "", changed: str = ""):
    recipe = core_recipes.get(slug)
    if recipe is None:
        raise StarletteHTTPException(status_code=404)
    try:
        target = _int_or_none(servings)
        preview = core_shopping.shopping_preview_recipe(slug, servings=target)
        error = ""
    except core_errors.NotFoundError:
        raise StarletteHTTPException(status_code=404)
    except ValueError as exc:
        preview, error = None, str(exc)
    return templates.TemplateResponse(request, "shopping_preview.html", {
        "nav": "shopping", "title": "Zutaten einkaufen", "r": recipe,
        "preview": preview, "servings": servings, "error": error,
        "source_servings": preview["source_servings"] if preview else recipe.servings,
        "changed": changed == "1",
    }, status_code=400 if error else 200)


@app.post("/recipe/{slug}/shopping")
def recipe_to_shopping(slug: str, revision: str = Form(...), servings: str = Form(""),
                       preview_servings: str = Form("")):
    try:
        target = _int_or_none(servings)
        if target != _int_or_none(preview_servings):
            return RedirectResponse(f"/recipe/{slug}/shopping?" + urlencode({
                "servings": servings, "changed": "1",
            }), status_code=303)
        core_shopping.shopping_add_recipe(slug, servings=target,
                                          expected_revision=revision)
    except core_errors.PostMutationError:
        raise
    except core_errors.RevisionConflictError:
        return _error_redirect(f"/recipe/{slug}",
                               "Das Rezept wurde geändert. Bitte prüfe die Zutaten erneut.")
    except ValueError as error:
        if core_recipes.get(slug) is None:
            raise StarletteHTTPException(status_code=404)
        return _error_redirect(f"/recipe/{slug}", str(error))
    return RedirectResponse("/shopping", status_code=303)


def _backup_bytes(upload: UploadFile) -> bytes:
    upload.file.seek(0, 2)
    size = upload.file.tell()
    upload.file.seek(0)
    if size > MAX_BACKUP_BYTES:
        raise ValueError("Die Sicherung ist größer als 256 MiB.")
    return upload.file.read()


@app.get("/backup", response_class=HTMLResponse)
def backup_page(request: Request, restored: str = ""):
    return templates.TemplateResponse(request, "backup.html", {
        "nav": "", "title": "Sicherung", "restored": restored,
    })


@app.get("/backup/download")
def backup_download():
    return Response(core_backup.create_backup(), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="gusto-sicherung.zip"',
        "Cache-Control": "no-store",
    })


@app.get("/backup/safety/{backup_id}")
def backup_safety_download(backup_id: str):
    try:
        archive = core_backup.read_safety_backup(backup_id)
    except ValueError:
        raise StarletteHTTPException(status_code=404)
    return Response(archive, media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="gusto-vor-wiederherstellung.zip"',
        "Cache-Control": "no-store",
    })


@app.post("/backup/preview", response_class=HTMLResponse)
def backup_preview(request: Request, archive: UploadFile = File(...)):
    try:
        preview = core_backup.preview_restore(_backup_bytes(archive))
    except ValueError as error:
        return templates.TemplateResponse(request, "backup.html", {
            "nav": "", "title": "Sicherung", "error": str(error),
        }, status_code=400)
    return templates.TemplateResponse(request, "backup.html", {
        "nav": "", "title": "Sicherung", "preview": preview,
        "filename": archive.filename,
    })


@app.post("/backup/restore", response_class=HTMLResponse)
def backup_restore(request: Request, archive: UploadFile = File(...),
                   token: str = Form(...), confirm: str = Form("")):
    try:
        if confirm != "1":
            raise ValueError("Bitte bestätige das Ersetzen des aktuellen Datenbestands.")
        result = core_backup.restore_backup(_backup_bytes(archive), token)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return templates.TemplateResponse(request, "backup.html", {
            "nav": "", "title": "Sicherung", "error": str(error),
        }, status_code=400)
    return RedirectResponse("/backup?" + urlencode({"restored": result["safety_backup_id"]}),
                            status_code=303)


# --- Shopping sync API (contract: docs/sync-kontrakt.md) --------------------
# Full-state sync as JSON for the PWA.

@app.get("/api/shopping")
def api_shopping_get():
    """All items incl. tombstones as {"items": [<item-dict>, ...]}.

    Read-only starting point for the PWA and for agents/scripts."""
    return JSONResponse(core_shopping.shopping_exchange([]))


@app.get("/api/favorites")
def api_favorites_get():
    """Shared preference catalog for the offline-readable shopping client."""
    return JSONResponse({
        "needs": [_favorite_dict(need) for need in core_favorites.favorites_load()],
    })


@app.post("/api/shopping/sync")
async def api_shopping_sync(request: Request):
    """Full-state sync. Body: {"items": [<item-dict>, ...]} (the client's local
    state). Response: {"items": [...]} = server-side merged total state
    (core_shopping.shopping_merge, "last writer wins" + tombstones)."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid shopping state"}, status_code=400)
    items = body.get("items")
    if items is None:
        # Sync contract: a missing "items" behaves like an empty list, so the
        # PWA first start receives the full server state.
        items = []
    if not isinstance(items, list):
        return JSONResponse({"error": "invalid shopping state"}, status_code=400)
    return await run_in_threadpool(_shopping_sync_response, items, body.get("generation"))


def _shopping_sync_response(items: list, generation: str | None = None) -> JSONResponse:
    try:
        merged = core_shopping.shopping_exchange(items, generation)
    except core_errors.PostMutationError:
        raise
    except ValueError as error:
        return JSONResponse({"error": "invalid shopping state", "detail": str(error)},
                            status_code=400)
    return JSONResponse(merged)


# --- PWA: serve the service worker from the root ----------------------------
# The file lives under static/, but the SW MUST be registered from the root,
# otherwise its scope is only /static/ and it cannot serve /shopping & co.
# offline.

@app.get("/sw.js", include_in_schema=False)
def service_worker():
    # Without no-cache a browser may keep serving a stale service worker from
    # its HTTP cache, which would delay SW and offline-shell updates.
    return FileResponse(str(BASE / "static" / "sw.js"),
                        media_type="application/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.exception_handler(StarletteHTTPException)
async def http_exception(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        return templates.TemplateResponse(request, "404.html", {
            "nav": "", "title": "Nicht gefunden",
        }, status_code=404)
    return PlainTextResponse(str(exc.detail or exc.status_code), status_code=exc.status_code)


@app.exception_handler(core_errors.PostMutationError)
async def post_mutation_exception(request: Request, exc: core_errors.PostMutationError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({
            "ok": False, "error": MUTATION_UNCERTAIN_NOTICE, "outcome_unknown": True,
        }, status_code=500)
    path = request.url.path
    if path.startswith("/shopping") or path.endswith("/shopping"):
        destination, label = "/shopping", "Einkaufsliste prüfen"
    elif path.startswith("/favorites"):
        destination, label = "/favorites", "Lieblingsprodukte prüfen"
    elif path.endswith("/restore"):
        destination, label = "/", "Rezepte prüfen"
    elif path.startswith("/archive") or path.endswith("/delete"):
        destination, label = "/archive", "Archiv prüfen"
    elif path.endswith("/cooked"):
        destination, label = "/log", "Logbuch prüfen"
    else:
        destination, label = "/", "Rezepte prüfen"
    # This page deliberately does not use base.html: reading the revision
    # there could fail again, and live reload must never repeat this POST.
    return templates.TemplateResponse(request, "mutation_error.html", {
        "notice": MUTATION_UNCERTAIN_NOTICE,
        "destination": destination, "label": label,
    }, status_code=500)
