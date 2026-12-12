"""Read-only project links. Never grant the viewer access to the editor APIs."""

import os
import shutil
from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .models import Project, ProjectShare
from .pdf_response import serve_pdf
from .services import (
    TEXT_EXTENSIONS, _split_source_sections, _is_system_artifact_file, _is_template_zip_support_path,
    main_source_filename, pdf_file_path, project_dir, project_pdf_download_name,
)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage_share(request, project_id):
    project = get_object_or_404(Project, pk=project_id, owner=request.user)
    links = ProjectShare.objects.filter(project=project)
    if request.method == "GET":
        link = links.first()
    elif request.POST.get("action") == "enable":
        link, _ = ProjectShare.objects.get_or_create(project=project)
    elif request.POST.get("action") == "revoke":
        links.delete()
        link = None
    else:
        return JsonResponse({"error": "Невідома дія"}, status=400)
    return JsonResponse({"url": reverse("projects:shared", args=[link.token]) if link else None})


def _shared_files(project, *, include_support=False):
    """Use one file policy for both browsing and copying. Prune hidden trees early."""
    root = project_dir(project)
    if root.is_symlink() or not root.is_dir():
        raise Http404

    def check_walk_error(error):
        raise error

    for directory, folders, files in os.walk(root, onerror=check_walk_error):
        base = Path(directory)

        def allowed(path):
            if path.is_symlink():
                return False
            parts = path.relative_to(root).parts
            if parts[0] == ".smarttex":
                return include_support and (
                    parts == (".smarttex",) or _is_template_zip_support_path(root, path)
                )
            return not path.name.startswith(".")

        folders[:] = [name for name in folders if allowed(base / name)]
        for name in files:
            path = base / name
            if allowed(path) and path.is_file() and not _is_system_artifact_file(path):
                yield path.relative_to(root).as_posix(), path


def _preview(project):
    path = pdf_file_path(project)
    if not project_dir(project).is_symlink() and not path.parent.is_symlink() and not path.is_symlink() and path.is_file():
        return path
    return None


@never_cache
@require_http_methods(["GET", "HEAD"])
def shared(request, token):
    project = get_object_or_404(Project, share__token=token)
    preview = "preview" in request.GET
    files = {} if preview else dict(_shared_files(project))
    pdf = _preview(project)
    main = main_source_filename(project)
    names = sorted(files, key=lambda name: (name != main, name.casefold()))
    selected = request.GET.get("file", names[0] if names else "")
    path = pdf if preview else files.get(selected)
    if selected and not path:
        raise Http404

    extension = path.suffix.lower() if path else ""
    is_pdf = extension == ".pdf"
    is_image = extension in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
    if preview or "raw" in request.GET:
        if not path:
            raise Http404
        if is_pdf:
            filename = project_pdf_download_name(project) if preview else path.name
            response = serve_pdf(request, path.open("rb"), filename, project.pk)
        elif is_image:
            response = FileResponse(path.open("rb"))
        else:
            response = FileResponse(path.open("rb"), as_attachment=True, content_type="application/octet-stream")
    else:
        content = None
        sections = []
        if extension in TEXT_EXTENSIONS and path.stat().st_size <= 2 * 1024 * 1024:
            content = path.read_text(encoding="utf-8", errors="replace")
            if extension in {".tex", ".typ"}:
                sections = _split_source_sections(project, content)
        response = render(request, "projects/shared.html", {
            "project": project, "token": token, "sections": sections, "main": main, "names": names, "selected": selected,
            "has_pdf": bool(pdf), "is_pdf": is_pdf, "is_image": is_image, "content": content,
        })
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["Referrer-Policy"] = "same-origin"
    return response


@login_required
@require_POST
def copy_shared(request, token):
    source = get_object_or_404(Project, share__token=token)
    root = None
    try:
        with transaction.atomic():
            files = dict(_shared_files(source, include_support=True))
            if main_source_filename(source) not in files:
                raise ValueError("Missing main file")
            copy = Project.objects.create(
                owner=request.user, title=("Копія — " + source.title)[:255],
                markup_type=source.markup_type, main_file=source.main_file,
            )
            destination = project_dir(copy)
            destination.mkdir(parents=True, exist_ok=False)
            root = destination
            for name, path in files.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target, follow_symlinks=False)
                if target.is_symlink():
                    raise ValueError("Unexpected symlink")
    except Exception as error:
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        if not isinstance(error, (OSError, ValueError)):
            raise
        messages.error(request, "Не вдалося створити копію. Перевірте наявність головного файлу або спробуйте пізніше.")
        return redirect("projects:shared", token=token)
    return redirect("projects:editor", project_id=copy.pk)
