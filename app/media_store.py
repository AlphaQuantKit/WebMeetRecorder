from pathlib import Path


MEDIA_SUFFIXES = {".mkv", ".mp4"}


class RecordingPathError(ValueError):
    """The requested path is outside the recordings directory or unsupported."""


class RecordingNotFoundError(FileNotFoundError):
    """The requested recording does not exist."""


def resolve_recording_file(root: Path, requested: str) -> Path:
    recordings_root = root.resolve()
    if not isinstance(requested, str) or not requested.strip():
        raise RecordingPathError("录像文件路径不能为空")

    requested_path = Path(requested)
    if requested_path.is_absolute() or ".." in requested_path.parts:
        raise RecordingPathError("非法录像文件路径")

    candidate = recordings_root / requested_path
    current = recordings_root
    for part in requested_path.parts:
        current /= part
        if current.is_symlink():
            raise RecordingPathError("录像文件路径不能包含符号链接")

    target = candidate.resolve()
    try:
        target.relative_to(recordings_root)
    except ValueError as exc:
        raise RecordingPathError("非法录像文件路径") from exc

    if target.suffix.lower() not in MEDIA_SUFFIXES:
        raise RecordingPathError("只允许删除 MKV 或 MP4 录像文件")
    if not target.is_file():
        raise RecordingNotFoundError("录像文件不存在或已被删除")
    return target


def delete_recording_file(
    root: Path,
    requested: str,
    *,
    active_output: str | None = None,
) -> str:
    target = resolve_recording_file(root, requested)
    recordings_root = root.resolve()

    if active_output:
        try:
            active_target = (recordings_root / active_output).resolve()
        except (OSError, RuntimeError):
            active_target = None
        if active_target == target:
            raise RuntimeError("正在录制的文件不能删除，请先停止录制")

    relative = str(target.relative_to(recordings_root))
    try:
        target.unlink()
    except FileNotFoundError as exc:
        raise RecordingNotFoundError("录像文件不存在或已被删除") from exc
    return relative
