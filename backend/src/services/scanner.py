from pathlib import Path
from datetime import datetime
from typing import Optional
from src.domain.models import ScannedFile, BundleStatus
from src.domain.transcription import EngineError
from src.services.output_bundle import BundlePaths, OutputBundleValidator
from src.services.audio_metadata import AudioMetadataService
from src.services.transcription_integrity import (
    BundleIntegrityChecker,
    IntegrityStatus,
    default_bundle_checker,
)

class FileScanner:
    def __init__(
        self,
        folder_path: str,
        audio_metadata_service: Optional[AudioMetadataService] = None,
        integrity_checker: Optional[BundleIntegrityChecker] = None,
    ):
        self.folder_path = Path(folder_path)
        self.audio_metadata_service = audio_metadata_service or AudioMetadataService()
        self.integrity_checker = integrity_checker

    def scan(self) -> list[ScannedFile]:
        if not self.folder_path.exists() or not self.folder_path.is_dir():
            return []

        results = []
        for file_path in self.folder_path.iterdir():
            if not file_path.is_file():
                continue

            if file_path.suffix.lower() == ".mp3":
                stat = file_path.stat()
                status = self.check_bundle(file_path)

                scanned_file = ScannedFile(
                    id=file_path.stem,
                    filename=file_path.name,
                    source_path=str(file_path.absolute()),
                    size=stat.st_size,
                    modified_at=datetime.fromtimestamp(stat.st_mtime),
                    completion_status=status,
                    duration_seconds=self.audio_metadata_service.duration_seconds(file_path),
                )
                results.append(scanned_file)

        return results

    def check_bundle(self, mp3_path: Path) -> BundleStatus:
        txt_path = mp3_path.with_suffix('.txt')
        json_path = mp3_path.with_suffix('.json')
        srt_path = mp3_path.with_suffix('.srt')

        # Missing members are incomplete. Empty TXT is decided with the JSON
        # completion contract by the same validator used during atomic writes.
        if not txt_path.exists():
            return BundleStatus.INCOMPLETE

        # Check SRT
        if not srt_path.exists():
            return BundleStatus.INCOMPLETE

        # Check JSON
        if not json_path.exists() or json_path.stat().st_size == 0:
            return BundleStatus.INCOMPLETE

        try:
            OutputBundleValidator().validate(BundlePaths.final_for(mp3_path))
        except EngineError as exc:
            return BundleStatus.INCOMPLETE if exc.code == "TXT_INVALID" else BundleStatus.INVALID_RESULT
        except (OSError, TypeError, ValueError):
            return BundleStatus.INVALID_RESULT

        # Well-formed files are not proof of a complete transcription (P0
        # 2026-12-12): a result that misses speech in its source is never
        # DONE, so it is neither auto-skipped nor uploaded.
        checker = self.integrity_checker or default_bundle_checker()
        try:
            report = checker.check(mp3_path)
        except Exception:  # noqa: BLE001 - an unexpected verifier error is not a verdict
            return BundleStatus.INVALID_RESULT
        if report.status == IntegrityStatus.VALID:
            return BundleStatus.DONE
        if report.status == IntegrityStatus.INCOMPLETE:
            return BundleStatus.INCOMPLETE
        return BundleStatus.INVALID_RESULT
