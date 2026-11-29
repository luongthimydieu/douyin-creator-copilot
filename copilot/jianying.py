"""Build a JianYing (剪映) / CapCut draft from the generated shots of an episode.

ROADMAP item: "导入剪映草稿/导出素材清单". The export of the asset list already existed; what
was missing was getting the shots *into* the editor. Placing dozens of generated clips on a
timeline by hand, each cut to its storyboard length, is the slowest step of the edit, and it is
pure bookkeeping: every shot already has a start time and a duration in the storyboard.

This writes a draft. It does not read one.

The layout follows the public draft template of pyJianYingDraft (Apache-2.0), so the field
names are the ones JianYing reads. Verified on JianYing 11.9.1 (Windows): a draft written here
shows up on the home screen under "本地草稿", opens into an editor with the clips on the
timeline at their storyboard lengths, and plays the right file for each clip. On opening,
11.9 rewrites ``draft_content.json`` into its own layout and keeps the original as
``draft_content.json.bak``; what it keeps is the timeline, the source ranges, the speed
reference and the video materials, so those are the fields that matter here.

Known limits, observed in that editor:

* The media bin ("素材库") is left empty. The clips are on the timeline but not in the bin, so
  pulling one back in means importing the files from the draft's ``assets/video`` by hand.
  Where JianYing records the bin is not known: no file it writes lists it.
* Drafts are listed by their folder name, not by the ``name`` inside the content file.
"""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime
from pathlib import Path

MICROSECOND = 1_000_000
DEFAULT_FPS = 30
# A photo material in a draft has no real length; JianYing uses a 3 hour placeholder.
PHOTO_DURATION_US = 10_800_000_000
WINDOWS_DRAFT_DIR = Path("~/AppData/Local/JianyingPro/User Data/Projects/com.lveditor.draft")
MAC_DRAFT_DIR = Path("~/Movies/JianYingPro/User Data/Projects/com.lveditor.draft")

_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def default_draft_root() -> Path:
    """The folder JianYing keeps its drafts in on this machine.

    On Windows this is where JianYing 11.9 was confirmed to pick up a draft folder that was
    placed there while it was closed; no index file needs writing. Other versions and macOS
    follow the same layout as far as is documented, but were not tested.
    """
    from sys import platform

    root = MAC_DRAFT_DIR if platform == "darwin" else WINDOWS_DRAFT_DIR
    return root.expanduser()


def _uid() -> str:
    return uuid.uuid4().hex


def _frame_aligned(seconds: float, fps: int) -> int:
    """Duration in microseconds, rounded to a whole number of frames.

    JianYing snaps segment edges to the frame grid when it opens a draft. Rounding here keeps
    the timeline contiguous instead of leaving sub-frame gaps between shots.
    """
    frames = max(1, round(float(seconds) * fps))
    return frames * MICROSECOND // fps


def _find_box(data: bytes, kind: bytes) -> tuple[int, int] | None:
    """Payload start and payload length of the first ISO-BMFF box of ``kind`` in ``data``.

    Boxes are ``size(4) type(4) payload``. Only the size is used; the nesting (moov/trak/...)
    is not walked, since the box types looked for here have distinct four-character names.
    """
    at = data.find(kind)
    if at < 4:
        return None
    size = int.from_bytes(data[at - 4 : at], "big")
    if size < 8 or at - 4 + size > len(data):
        return None
    return at + 4, size - 8


def _mvhd_duration_us(payload: bytes) -> int:
    """Duration in microseconds from an ``mvhd`` payload (version, flags, then the fields)."""
    if not payload:
        return 0
    version = payload[0]
    if version == 0:
        # creation(4) modification(4) timescale(4) duration(4)
        if len(payload) < 20:
            return 0
        timescale = int.from_bytes(payload[12:16], "big")
        duration = int.from_bytes(payload[16:20], "big")
    else:
        # version 1 widens creation, modification and duration to 8 bytes
        if len(payload) < 32:
            return 0
        timescale = int.from_bytes(payload[20:24], "big")
        duration = int.from_bytes(payload[24:32], "big")
    if not timescale:
        return 0
    return duration * MICROSECOND // timescale


def _tkhd_size(payload: bytes) -> tuple[int, int] | None:
    """Width and height from a ``tkhd`` payload: its last 8 bytes, 16.16 fixed point."""
    if len(payload) < 8:
        return None
    width = int.from_bytes(payload[-8:-4], "big") / 65536
    height = int.from_bytes(payload[-4:], "big") / 65536
    # Some files mark an unfilled track with these sentinel values.
    if width <= 0 or height <= 0 or width >= 0xFFFFFFFF or height >= 0xFFFFFFFF:
        return None
    return int(width), int(height)


def probe(path: Path) -> dict:
    """Width, height, duration (microseconds) and kind of a media file.

    Width, height and duration are read from the MP4 boxes so the draft can size the canvas
    and cut each clip to a length the file actually has. Only what an MP4 (``.mp4``, ``.mov``,
    ``.m4v``) carries in its ``mvhd`` and ``tkhd`` is understood. For other formats, and for a
    file whose header does not yield them, the value is 0: unknown, not zero. ``kind`` is
    ``video`` or ``photo``.
    """
    suffix = path.suffix.lower()
    if suffix not in _MIME_TYPES:
        raise ValueError(f"不支持的素材格式: {path.name}（支持 {', '.join(sorted(_MIME_TYPES))}）")
    info = {
        "width": 0,
        "height": 0,
        "duration_us": 0,
        "kind": "photo" if _MIME_TYPES[suffix].startswith("image/") else "video",
    }
    try:
        head = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"读不了素材文件: {path.name}（{exc}）") from exc

    if info["kind"] == "video" and suffix in (".mp4", ".mov", ".m4v"):
        if mvhd := _find_box(head, b"mvhd"):
            info["duration_us"] = _mvhd_duration_us(head[mvhd[0] : mvhd[0] + mvhd[1]])
        if tkhd := _find_box(head, b"tkhd"):
            size = _tkhd_size(head[tkhd[0] : tkhd[0] + tkhd[1]])
            if size:
                info["width"], info["height"] = size
    return info


def _video_material(path: Path, name: str, info: dict) -> dict:
    material_id = _uid()
    return {
        "audio_fade": None,
        "category_id": "",
        "category_name": "local",
        "check_flag": 63487,
        "crop": {
            "upper_left_x": 0.0,
            "upper_left_y": 0.0,
            "upper_right_x": 1.0,
            "upper_right_y": 0.0,
            "lower_left_x": 0.0,
            "lower_left_y": 1.0,
            "lower_right_x": 1.0,
            "lower_right_y": 1.0,
        },
        "crop_ratio": "free",
        "crop_scale": 1.0,
        "duration": info["duration_us"],
        "height": info["height"],
        "id": material_id,
        "local_material_id": "",
        "material_id": material_id,
        "material_name": name,
        "media_path": "",
        "path": str(path),
        "type": info["kind"],
        "width": info["width"],
    }


def _speed(value: float = 1.0) -> dict:
    return {"curve_speed": None, "id": _uid(), "mode": 0, "speed": value, "type": "speed"}


def _video_segment(material: dict, speed: dict, target_start: int, seconds: int, source_seconds: int) -> dict:
    """One clip on the timeline: ``seconds`` long, starting ``target_start`` into the timeline.

    It references its material and its speed material by id. The keys are those of a plain
    local video segment; effects, transitions and keyframes are left out on purpose, since a
    draft is a starting point for the edit and this module does not author them.

    ``source_seconds`` is how much of the file the clip reads, from the start. With speed 1.0
    it is normally ``seconds``.
    """
    return {
        "clip": {
            "alpha": 1.0,
            "flip": {"horizontal": False, "vertical": False},
            "rotation": 0.0,
            "scale": {"x": 1.0, "y": 1.0},
            "transform": {"x": 0.0, "y": 0.0},
        },
        "common_keyframes": [],
        "enable_adjust": True,
        "enable_color_correct_adjust": False,
        "enable_color_curves": True,
        "enable_color_match_adjust": False,
        "enable_color_wheels": True,
        "enable_lut": True,
        "enable_smart_color_adjust": False,
        # Links this segment to its entries in materials.speeds.
        "extra_material_refs": [speed["id"]],
        "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
        "id": _uid(),
        "is_tone_modify": False,
        "keyframe_refs": [],
        "last_nonzero_volume": 1.0,
        "material_id": material["id"],
        "reverse": False,
        "source_timerange": {"duration": source_seconds, "start": 0},
        "speed": speed["speed"],
        "target_timerange": {"duration": seconds, "start": target_start},
        "track_attribute": 0,
        "track_render_index": 0,
        "uniform_scale": {"on": True, "value": 1.0},
        "visible": True,
        "volume": 1.0,
    }


def build_draft(
    clips: list[dict],
    *,
    name: str,
    width: int = 1080,
    height: int = 1920,
    fps: int = DEFAULT_FPS,
) -> dict:
    """The ``draft_content.json`` of a draft that plays ``clips`` back to back.

    ``clips`` is a list of ``{"path": Path, "seconds": float, "name": str}``, in timeline
    order. Each clip is cut to ``seconds`` starting from the beginning of the file.

    The timeline always follows ``seconds``, shot by shot, because narration, subtitles and
    beat cuts are timed against the storyboard. That holds even when a file turns out shorter
    than asked for: the clip still gets its full ``seconds`` on the timeline (the tail plays as
    a frozen frame in the editor) and is marked ``shortened``, so the problem is visible where
    it can be fixed. Pulling the later shots forward instead would desync them from the plan.

    When the file's length cannot be read it is trusted and the clip is marked
    ``duration_unknown``.
    """
    if not clips:
        raise ValueError("没有可放进草稿的素材")
    if width <= 0 or height <= 0:
        raise ValueError(f"画幅尺寸必须是正数，收到 {width}x{height}")
    if fps <= 0:
        raise ValueError(f"帧率必须是正数，收到 {fps}")

    videos: list[dict] = []
    speeds: list[dict] = []
    segments: list[dict] = []
    placed: list[dict] = []
    start = 0
    frame = MICROSECOND // fps
    for index, clip in enumerate(clips):
        path = Path(clip["path"])
        if not path.is_file():
            raise ValueError(f"素材不存在: {path}")
        info = probe(path)
        seconds = _frame_aligned(float(clip["seconds"]), fps)
        unknown = False
        shortened = False
        if info["kind"] == "photo":
            material_duration = PHOTO_DURATION_US
        elif info["duration_us"] <= 0:
            material_duration = seconds
            unknown = True
        else:
            material_duration = info["duration_us"]
            shortened = material_duration < seconds
        # How much of the file to read. A range that runs to the file's last frame can end on
        # a black frame, so a file that is exactly long enough is read one frame short and the
        # clip holds its last frame for that one frame. A file that is longer is read for the
        # full length of the shot. Nothing is held back when the file's length is unknown:
        # there is no last frame to stop short of.
        source_seconds = seconds
        if not unknown and info["kind"] == "video" and material_duration <= seconds + frame:
            source_seconds = max(frame, min(seconds, material_duration - frame))
        speed = _speed()
        # The file is read from where it is now; the draft names where it will be when the
        # editor opens it (``path_in_draft``, for a draft assembled in a staging folder).
        named = Path(clip.get("path_in_draft") or path)
        material = _video_material(named, clip.get("name") or named.name, info)
        material["duration"] = material_duration
        segment = _video_segment(material, speed, start, seconds, source_seconds)
        videos.append(material)
        speeds.append(speed)
        segments.append(segment)
        placed.append(
            {
                "index": index,
                "file": named.name,
                "path": str(named),
                "start_us": start,
                "duration_us": seconds,
                # shortened: the file is known to be shorter than the storyboard shot.
                "shortened": shortened,
                # duration_unknown: the file's length could not be read, so this was not checked.
                "duration_unknown": unknown,
                "probe": info,
            }
        )
        start += seconds

    return {
        "content": {
            "canvas_config": {"height": height, "ratio": "original", "width": width},
            "color_space": 0,
            "config": {
                "adjust_max_index": 1,
                "attachment_info": [],
                "combination_max_index": 1,
                "export_range": None,
                "extract_audio_last_index": 1,
                "lyrics_recognition_id": "",
                "lyrics_sync": True,
                "lyrics_taskinfo": [],
                "maintrack_adsorb": True,
                "material_save_mode": 0,
                "multi_language_current": "none",
                "multi_language_list": [],
                "multi_language_main": "none",
                "multi_language_mode": "none",
                "original_sound_last_index": 1,
                "record_audio_last_index": 1,
                "sticker_max_index": 1,
                "subtitle_keywords_config": None,
                "subtitle_recognition_id": "",
                "subtitle_sync": True,
                "subtitle_taskinfo": [],
                "system_font_list": [],
                "video_mute": False,
                "zoom_info_params": None,
            },
            "cover": None,
            "create_time": 0,
            "duration": start,
            "extra_info": None,
            "fps": float(fps),
            "free_render_index_mode_on": False,
            "group_container": None,
            "id": str(uuid.uuid4()).upper(),
            "keyframe_graph_list": [],
            "keyframes": {
                "adjusts": [],
                "audios": [],
                "effects": [],
                "filters": [],
                "handwrites": [],
                "stickers": [],
                "texts": [],
                "videos": [],
            },
            "last_modified_platform": {"app_id": 3704, "app_source": "lv", "app_version": "5.9.0", "os": "windows"},
            "materials": {
                "ai_translates": [],
                "audio_balances": [],
                "audio_effects": [],
                "audio_fades": [],
                "audio_track_indexes": [],
                "audios": [],
                "beats": [],
                "canvases": [],
                "chromas": [],
                "color_curves": [],
                "digital_humans": [],
                "drafts": [],
                "effects": [],
                "flowers": [],
                "green_screens": [],
                "handwrites": [],
                "hsl": [],
                "images": [],
                "log_color_wheels": [],
                "loudnesses": [],
                "manual_deformations": [],
                "masks": [],
                "material_animations": [],
                "material_colors": [],
                "multi_language_refs": [],
                "placeholders": [],
                "plugin_effects": [],
                "primary_color_wheels": [],
                "realtime_denoises": [],
                "shapes": [],
                "smart_crops": [],
                "smart_relights": [],
                "sound_channel_mappings": [],
                "speeds": speeds,
                "stickers": [],
                "tail_leaders": [],
                "text_templates": [],
                "texts": [],
                "time_marks": [],
                "transitions": [],
                "video_effects": [],
                "video_trackings": [],
                "videos": videos,
                "vocal_beautifys": [],
                "vocal_separations": [],
            },
            "mutable_config": None,
            "name": name,
            "new_version": "110.0.0",
            "relationships": [],
            "render_index_track_mode_on": False,
            "retouch_cover": None,
            "source": "default",
            "static_cover_image_path": "",
            "time_marks": None,
            "tracks": [
                {
                    "attribute": 0,
                    "flag": 0,
                    "id": _uid(),
                    "is_default_name": True,
                    "name": "",
                    "segments": segments,
                    "type": "video",
                }
            ],
            "update_time": 0,
            "version": 360000,
        },
        "clips": placed,
        "duration_us": start,
        "width": width,
        "height": height,
        "fps": fps,
    }


def default_meta(name: str, duration_us: int) -> dict:
    """``draft_meta_info.json``, the file that makes a folder show up on JianYing's draft list.

    Key for key the public template of pyJianYingDraft, with the name, the id and the duration
    filled in. That library creates drafts by copying its template unchanged, so no other field
    is filled in here: what JianYing does with the empty ones is its business.
    """
    return {
        "cloud_package_completed_time": "",
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_materials": [],
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {"draft_enterprise_extra": "", "draft_enterprise_id": "", "draft_enterprise_name": "", "enterprise_material": []},
        "draft_fold_path": "",
        "draft_id": str(uuid.uuid4()).upper(),
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_ai_translate": False,
        "draft_is_article_video_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_invisible": False,
        "draft_materials": [{"type": t, "value": []} for t in (0, 1, 2, 3, 6, 7, 8)],
        "draft_materials_copied_info": [],
        "draft_name": name,
        "draft_new_version": "",
        "draft_removable_storage_device": "",
        "draft_root_path": "",
        "draft_segment_extra_info": [],
        "draft_type": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_modified": 0,
        "tm_draft_removed": 0,
        "tm_duration": duration_us,
    }


def _archive_existing(target_dir: Path) -> Path | None:
    """Move an existing draft folder aside and return where it went.

    A draft that has been opened in JianYing holds the edit: cuts, text, the lot. It must not
    be overwritten in place. The clips are copied in under fixed names, so a new shot 4 would
    silently replace the old one underneath the old timeline. So the whole folder is renamed
    with a time stamp and left for the user to delete, and the new draft gets a clean one.
    Nothing is deleted here.
    """
    if not target_dir.exists() or not any(target_dir.iterdir()):
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archived = target_dir.with_name(f"{target_dir.name}.prev-{stamp}")
    serial = 1
    while archived.exists():
        serial += 1
        archived = target_dir.with_name(f"{target_dir.name}.prev-{stamp}-{serial}")
    target_dir.rename(archived)
    return archived


def write_draft(
    clips: list[dict],
    *,
    name: str,
    target_dir: Path,
    width: int = 1080,
    height: int = 1920,
    fps: int = DEFAULT_FPS,
    copy_media: bool = False,
    overwrite: bool = False,
) -> dict:
    """Write a complete draft folder and return what was written.

    ``target_dir`` is the draft's own folder. With ``copy_media`` the clip files are copied
    next to the draft, which is what makes a draft portable: the paths stored in the draft
    then point inside the folder instead of at this workspace.

    An existing draft is never overwritten in place. Without ``overwrite`` a non-empty folder
    is an error. With it the old folder is renamed aside (see ``_archive_existing``) and the
    new draft is written fresh; ``archived`` in the result says where the old one went.

    The new draft is built in a staging folder next to the target and only moved into place
    once it is complete, so a failure on the way leaves whatever was there untouched.
    """
    target_dir = Path(target_dir)
    if target_dir.exists() and any(target_dir.iterdir()) and not overwrite:
        raise ValueError(f"草稿文件夹已存在且不为空: {target_dir}（加 --force 会把旧草稿改名留作备份，再写新的）")

    # Every file is checked before anything is written, copied or moved.
    missing = [str(Path(clip["path"])) for clip in clips if not Path(clip["path"]).is_file()]
    if missing:
        raise ValueError("素材不存在: " + "；".join(missing))

    staging = target_dir.with_name(f".{target_dir.name}.new-{uuid.uuid4().hex[:8]}")
    try:
        staging.mkdir(parents=True, exist_ok=True)
        to_place = list(clips)
        if copy_media:
            (staging / "assets" / "video").mkdir(parents=True, exist_ok=True)
            to_place = []
            for index, clip in enumerate(clips):
                source = Path(clip["path"])
                # Numbered so that their sort order in the editor's media bin is the timeline order.
                final_name = f"{index + 1:03d}-{source.name}"
                shutil.copy2(source, staging / "assets" / "video" / final_name)
                # Read from the staging copy now; the draft names where it will be after the move.
                to_place.append({**clip, "path": staging / "assets" / "video" / final_name, "path_in_draft": target_dir / "assets" / "video" / final_name, "name": final_name})
        draft = build_draft(to_place, name=name, width=width, height=height, fps=fps)
        (staging / "draft_content.json").write_text(json.dumps(draft["content"], ensure_ascii=False, indent=4), encoding="utf-8")
        (staging / "draft_meta_info.json").write_text(json.dumps(default_meta(name, draft["duration_us"]), ensure_ascii=False, indent=4), encoding="utf-8")
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    # Nothing below can fail on account of the new draft: it is complete. Only the swap is left.
    archived = _archive_existing(target_dir)
    staging.rename(target_dir)

    return {
        "dir": str(target_dir.resolve()),
        "name": name,
        "duration_us": draft["duration_us"],
        "duration_sec": round(draft["duration_us"] / MICROSECOND, 2),
        "clips": draft["clips"],
        "copied": copy_media,
        "archived": str(archived) if archived else None,
    }
