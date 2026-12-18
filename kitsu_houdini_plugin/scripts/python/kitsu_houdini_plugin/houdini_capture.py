"""capture_job's host adapter for Houdini, plus the scene facts the
Publish Capture dialog shows.

Frames come from a one-frame flipbook of the active Scene Viewer
viewport, so they look exactly like the viewport (shading, display
options and its color correction / OCIO view), at the camera's own
resolution when a camera is used:

- the camera the viewport is already looking through, else
- the only camera in /obj, when the scene has exactly one, else
- the viewport as it is framed (at the viewport's own pixel size).

That mirrors the Blender pilot's "scene camera first, viewport if none";
Houdini has no scene camera, and guessing between several cameras would
capture the wrong shot, so with several cameras the artist looks
through the right one before capturing.

Audio comes from the Audio panel when it plays an audio *file* (Timeline
mode, "Audio Files" source); its sync frame and offset are honored. CHOP
audio is not mixed down, and the capture then has no sound.
"""

import glob
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import wave

import hou

from . import houdini_scene

_SUBPROCESS_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def hffmpeg_path():
    """Houdini's bundled ffmpeg, used when none is set or on the PATH."""
    hfs = os.environ.get("HFS") or hou.text.expandString("$HFS")
    name = "hffmpeg.exe" if sys.platform == "win32" else "hffmpeg"
    return os.path.join(hfs, "bin", name) if hfs else ""


# ---------------------------------------------------------------------------
# Camera and resolution
# ---------------------------------------------------------------------------


def _scene_cameras():
    cam_type = hou.nodeType(hou.objNodeTypeCategory(), "cam")
    return list(cam_type.instances()) if cam_type is not None else []


def capture_camera(viewport=None):
    """The camera node a capture looks through, or None for the viewport."""
    viewport = viewport or houdini_scene._active_viewport()
    camera = viewport.camera()
    if camera is not None:
        return camera
    cameras = _scene_cameras()
    return cameras[0] if len(cameras) == 1 else None


def _camera_resolution(camera):
    return int(camera.evalParm("resx")), int(camera.evalParm("resy"))


def capture_defaults():
    """What a capture of the current scene uses unless the artist changes
    the frame range."""
    viewport = houdini_scene._active_viewport()
    camera = capture_camera(viewport)
    if camera is not None:
        width, height = _camera_resolution(camera)
    else:
        width, height = houdini_scene.viewport_resolution()
    first, last = houdini_scene.playback_range()
    audio = audio_panel_settings()
    return {
        "first_frame": first,
        "last_frame": last,
        "fps": houdini_scene.scene_fps(),
        "width": width,
        "height": height,
        "camera": camera.path() if camera is not None else "",
        "color": "As shown in the viewport (its color correction / OCIO view)",
        "audio": os.path.basename(audio["file"]) if audio else "",
    }


def preflight_capture():
    """Raise HoudiniSceneError if the scene can't be captured right now."""
    houdini_scene._active_viewport()  # raises when no Scene Viewer is open


# ---------------------------------------------------------------------------
# Audio panel
# ---------------------------------------------------------------------------


def audio_panel_settings():
    """{"file", "frame", "offset"} when the Audio panel plays a file in
    Timeline mode, else None.

    There is no hou API to read the panel, but the `audiopanel` hscript
    command prints its settings as `audiopanel` command lines when run
    without arguments; those are parsed here.
    """
    try:
        output, _error = hou.hscript("audiopanel")
    except Exception:  # noqa: BLE001 - no audio panel (e.g. hython)
        return None
    values = {}
    for line in output.splitlines():
        try:
            tokens = shlex.split(line, posix=True)
        except ValueError:
            continue
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in ("-s", "-t", "-o") and index + 2 < len(tokens):
                values[(token, tokens[index + 1])] = tokens[index + 2]
                index += 3
            elif token in ("-m", "-a", "-f", "-O") and index + 1 < len(tokens):
                values[token] = tokens[index + 1]
                index += 2
            else:
                index += 1

    if values.get(("-o", "d")) not in (None, "1"):
        return None  # audio off, time slice or test mode
    if values.get("-m") not in (None, "1"):
        return None  # CHOP source
    path = values.get("-a") or ""
    if not path:
        return None
    path = hou.text.expandString(path)
    if not os.path.isfile(path):
        return None
    try:
        frame = float(values.get("-f", "1"))
        offset = float(values.get("-O", "0"))
    except ValueError:
        frame, offset = 1.0, 0.0
    return {"file": path, "frame": frame, "offset": offset}


def _to_wav(source, target, ffmpeg):
    """Decode a non-WAV audio file to 16-bit PCM WAV with ffmpeg."""
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-y", "-i", source, "-vn", "-acodec", "pcm_s16le", target],
        capture_output=True,
        text=True,
        creationflags=_SUBPROCESS_FLAGS,
    )
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-5:])
        raise RuntimeError(f"Could not read the audio file {source}:\n{tail}")


def cut_wav(source, target, start_seconds, duration_seconds):
    """Write `duration_seconds` of WAV `source` starting at `start_seconds`
    to `target`, padding with silence before the file starts or after it
    ends, so the sound stays in sync with the frames."""
    with wave.open(source, "rb") as reader:
        channels = reader.getnchannels()
        width = reader.getsampwidth()
        rate = reader.getframerate()
        total = reader.getnframes()
        start = int(round(start_seconds * rate))
        count = max(0, int(round(duration_seconds * rate)))
        silence = b"\x00" * (channels * width)

        lead = min(count, max(0, -start))
        read_from = max(0, start)
        read_count = max(0, min(count - lead, total - read_from))
        data = b""
        if read_count:
            reader.setpos(read_from)
            data = reader.readframes(read_count)
        tail = count - lead - read_count

    # 8-bit WAV is unsigned: its silence is 0x80, not 0x00.
    if width == 1:
        silence = b"\x80" * channels
    with wave.open(target, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(silence * lead + data + silence * tail)


# ---------------------------------------------------------------------------
# Host adapter
# ---------------------------------------------------------------------------


class CaptureHost:
    """begin() looks the viewport through the capture camera (if any) and
    hides the reference grid; end() restores both and the current frame.
    render_frame() flipbooks one frame."""

    def __init__(self, width, height, ffmpeg=None):
        self.width = int(width)
        self.height = int(height)
        self.ffmpeg = ffmpeg
        self._viewer = None
        self._viewport = None
        self._camera = None
        self._frame_before = None
        self._view_before = None
        self._camera_before = None
        self._grid_before = None
        self._temp_dir = None

    def begin(self):
        self._viewer = houdini_scene._scene_viewer()
        self._viewport = self._viewer.curViewport()
        self._frame_before = hou.frame()
        self._camera_before = self._viewport.camera()
        self._view_before = self._viewport.defaultCamera().stash()
        self._camera = capture_camera(self._viewport)
        if self._camera is not None and self._camera_before is None:
            self._viewport.setCamera(self._camera)
        # The reference grid is a viewport guide, not part of the shot
        # (beautyPassOnly leaves it in).
        grid = self._viewer.referencePlane()
        self._grid_before = grid.isVisible()
        grid.setIsVisible(False)
        self._temp_dir = tempfile.mkdtemp(prefix="kitsu_flipbook_")

    def end(self):
        try:
            if self._viewport is not None and self._camera_before is None and self._camera is not None:
                # Back to the free (non-camera) view the artist had.
                self._viewport.setDefaultCamera(self._view_before)
            if self._viewer is not None and self._grid_before is not None:
                self._viewer.referencePlane().setIsVisible(self._grid_before)
            if self._frame_before is not None:
                hou.setFrame(self._frame_before)
        finally:
            if self._temp_dir:
                shutil.rmtree(self._temp_dir, ignore_errors=True)
                self._temp_dir = None

    def render_frame(self, frame, path):
        settings = self._viewer.flipbookSettings().stash()
        # Flipbook always expands a $F token, so render into a private
        # folder and move the one produced file to `path`.
        for old in glob.glob(os.path.join(self._temp_dir, "*")):
            os.remove(old)
        settings.output(os.path.join(self._temp_dir, "frame.$F4.png"))
        settings.frameRange((frame, frame))
        settings.frameIncrement(1)
        settings.outputToMPlay(False)
        settings.beautyPassOnly(True)  # no handles, guides or overlays
        settings.useResolution(self._camera is not None)
        if self._camera is not None:
            settings.resolution((self.width, self.height))
        self._viewer.flipbook(self._viewport, settings)

        produced = sorted(glob.glob(os.path.join(self._temp_dir, "frame.*")))
        if not produced:
            raise houdini_scene.HoudiniSceneError(
                f"Flipbook produced no image for frame {frame} — make sure a "
                "Scene Viewer pane tab is visible."
            )
        shutil.move(produced[0], path)

    def mixdown_audio(self, path, first_frame, last_frame):
        audio = audio_panel_settings()
        if audio is None:
            return False
        fps = houdini_scene.scene_fps()
        source = audio["file"]
        if not re.search(r"\.wave?$", source, re.IGNORECASE):
            if not self.ffmpeg:
                return False
            decoded = path + ".decoded.wav"
            _to_wav(source, decoded, self.ffmpeg)
            source = decoded
        # Frame `audio["frame"]` plays the file at `audio["offset"]` seconds.
        start = audio["offset"] + (first_frame - audio["frame"]) / fps
        duration = (last_frame - first_frame + 1) / fps
        cut_wav(source, path, start, duration)
        return True
