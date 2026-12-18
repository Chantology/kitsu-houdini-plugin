"""Publish Capture: a named full-scene video of the playback range (or a
range the artist picks), published to Kitsu as the task's new revision —
using the open, logged-in Kitsu panel's already-resolved project/task.

Same flow as the Blender pilot and the other DCC plugins:

    prepare(panel)        checks and scene facts -> the dialog's `info`
    show_dialog(panel)    capture_ui.CaptureDialog (options, overwrite
                          prompt, progress, result)
    start_job(...)        builds the capture_job.CaptureJob it drives

The video itself is made by the shared capture_job / ffmpeg_encode /
capture_burnins modules: frames from a flipbook (houdini_capture), audio
from the Audio panel, encoded with ffmpeg — the one set in the panel's
settings, else the PATH, else Houdini's own bundled hffmpeg.

Naming stays in capture_naming.py so a studio can swap the convention
without touching this flow.
"""

import os

from . import capture_job, capture_naming, ffmpeg_encode, houdini_capture, houdini_scene, settings
from .versioning import parse_version_number


class PublishCaptureError(Exception):
    """A specific, user-facing reason the capture can't start."""


def ensure_ready(panel):
    """Raise PublishCaptureError unless `panel` is open, logged in and has
    a task — checked before anything else so no dialog opens only to fail."""
    if not (panel and panel.session and panel.project):
        raise PublishCaptureError("Open the Kitsu panel, log in, and detect a task first.")
    if not (panel.task and panel.task_breadcrumb):
        raise PublishCaptureError("Detect a task before exporting a capture.")


def find_ffmpeg():
    """(ffmpeg executable, label for the dialog). Raises PublishCaptureError
    when none can be used — Houdini always ships hffmpeg, so this only
    happens with a broken setting or install."""
    bundled = houdini_capture.hffmpeg_path()
    try:
        exe = ffmpeg_encode.find_ffmpeg(settings.load_ffmpeg_path(), fallbacks=[bundled])
    except ffmpeg_encode.FFmpegError as exc:
        raise PublishCaptureError(str(exc)) from exc
    same = bundled and os.path.normcase(os.path.abspath(exe)) == os.path.normcase(os.path.abspath(bundled))
    return exe, ("Houdini's bundled ffmpeg (hffmpeg)" if same else "ffmpeg")


def prepare(panel):
    """Everything the dialog shows, plus what start_job needs. Raises
    PublishCaptureError with a clear reason when a capture can't start."""
    ensure_ready(panel)
    scene_path = houdini_scene.scene_path()
    if not scene_path:
        raise PublishCaptureError(
            "This scene has not been saved yet, so it has no version number or output folder to use."
        )
    try:
        houdini_capture.preflight_capture()
    except houdini_scene.HoudiniSceneError as exc:
        raise PublishCaptureError(str(exc)) from exc
    ffmpeg, encoder_label = find_ffmpeg()

    user = panel.current_user
    if user is None:
        try:
            user = panel.session.current_user()
        except Exception as exc:  # noqa: BLE001 - shown to the artist
            raise PublishCaptureError(f"Could not resolve the logged-in user: {exc}") from exc

    revision = parse_version_number(scene_path)
    filename = capture_naming.build_capture_filename(
        panel.project.get("name", ""), panel.task_breadcrumb, panel.task_context, revision, user
    )
    output_path = os.path.normpath(os.path.join(os.path.dirname(scene_path), "capture", f"{filename}.mp4"))

    # One quick request, so the dialog can already say whether this
    # version will overwrite something on Kitsu.
    existing, existing_error = [], None
    try:
        existing = panel.session.previews_for_revision(panel.task, revision)
    except Exception as exc:  # noqa: BLE001 - shown in the dialog, not fatal
        existing_error = str(exc)

    info = dict(houdini_capture.capture_defaults())
    info.update(
        {
            "filename": filename,
            "output_path": output_path,
            "revision": revision,
            "encoder": encoder_label,
            "encoder_note": "",
            "existing_previews": existing,
            "existing_error": existing_error,
            # Not shown by the dialog; start_job reads them back.
            "ffmpeg": ffmpeg,
            "user_token": capture_naming.user_initials(user),
        }
    )
    return info


def start_job(panel, info, options):
    """The CaptureJob for the dialog's `options` (see capture_ui)."""
    breadcrumb = list(panel.task_breadcrumb or [])
    spec = capture_job.CaptureSpec(
        output_path=info["output_path"],
        first_frame=options["first_frame"],
        last_frame=options["last_frame"],
        fps=info["fps"],
        width=info["width"],
        height=info["height"],
        burnins=options["burnins"],
        burnin_context={
            "filename": info["filename"],
            "show": (panel.project or {}).get("name", ""),
            "entities": breadcrumb[:-1],
            "task_type": breadcrumb[-1] if breadcrumb else "",
            "version": info["revision"],
            "user": info["user_token"],
            "camera": info["camera"],
        },
        include_audio=True,
    )
    publish = capture_job.KitsuPublish(
        panel.session,
        panel.task,
        options["status"],
        options["comment"],
        info["revision"],
        replace=options["replace"],
    )
    host = houdini_capture.CaptureHost(info["width"], info["height"], ffmpeg=info["ffmpeg"])
    return capture_job.CaptureJob(host, spec, info["ffmpeg"], publish)


def show_dialog(panel, parent=None):
    """The whole Publish Capture flow from the shelf: checks, dialog,
    capture, upload. Returns the finished CaptureJob, or None when the
    artist cancelled before it started. Raises PublishCaptureError when
    the capture can't start at all."""
    from .capture_ui import CaptureDialog
    from .qt import exec_dialog

    info = prepare(panel)
    try:
        statuses = panel.session.all_task_statuses(panel.project)
    except Exception as exc:  # noqa: BLE001 - shown to the artist
        raise PublishCaptureError(f"Could not load task statuses: {exc}") from exc

    dialog = CaptureDialog(info, statuses, lambda options: start_job(panel, info, options), parent)
    exec_dialog(dialog)
    job = dialog.job
    if job is not None and job.uploaded:
        panel.after_capture_published()
    return job
