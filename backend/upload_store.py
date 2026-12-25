"""Temporary in-memory server-side storage for extracted document uploads.

Retains an extracted `StudyMaterial` and upload metadata on the backend under an
unpredictable `upload_id` so AI question generation can reference uploaded study
material without trusting client-supplied `source_text`.

Single-Process MVP Limitations:
- Stored in process memory only (not shared across multiple worker processes and
  cleared if the server restarts).
- Entries automatically expire after `ttl_seconds` and oldest entries are evicted
  when storage capacity limits (`max_entries` or `max_total_chars`) are reached.
- `StudyMaterial` is stored once per `StoredUploadRecord` without duplicating
  large `extracted_text` copies on separate record fields.
"""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
import secrets
from threading import Lock

from backend.database import DEFAULT_USER_SCOPE
from backend.document_models import StudyMaterial
from backend.pdf_processor import PDFExtractionResult

logger = logging.getLogger("examforge.upload_store")

DEFAULT_UPLOAD_TTL_SECONDS = 30 * 60  # 30 minutes
DEFAULT_MAX_UPLOAD_ENTRIES = 50
DEFAULT_MAX_TOTAL_CHARS = 2_000_000
DEFAULT_MAX_ITEM_CHARS = 500_000
MAX_EXPIRED_HISTORY_IDS = 200
UPLOAD_ID_PATTERN = re.compile(r"^upl-[A-Za-z0-9_-]{12,120}$")


class UploadStoreError(Exception):
    """Error raised for missing, expired, invalid, or oversized upload lookups."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class StoredUploadRecord:
    """Server-side upload snapshot associated with an unpredictable upload_id.

    Holds a single `StudyMaterial` instance and exposes lightweight property
    accessors so extracted text is never duplicated in memory.
    """

    upload_id: str
    user_scope: str
    study_material: StudyMaterial
    created_at: datetime
    expires_at: datetime

    @property
    def material_id(self) -> str:
        return self.study_material.material_id

    @property
    def filename(self) -> str:
        return self.study_material.original_filename

    @property
    def file_type(self) -> str:
        return self.study_material.file_type

    @property
    def file_size(self) -> int:
        return self.study_material.file_size

    @property
    def total_pages_or_slides(self) -> int:
        return self.study_material.total_pages_or_slides

    @property
    def total_pages(self) -> int:
        return self.study_material.total_pages_or_slides

    @property
    def extracted_text(self) -> str:
        return self.study_material.extracted_text

    @property
    def extracted_character_count(self) -> int:
        return self.study_material.character_count

    @property
    def character_count(self) -> int:
        return self.study_material.character_count

    @property
    def word_count(self) -> int:
        return self.study_material.word_count

    @property
    def extraction_status(self) -> str:
        return self.study_material.extraction_status

    @property
    def extraction_warnings(self) -> tuple[str, ...]:
        return self.study_material.extraction_warnings


class InMemoryUploadStore:
    """Thread-safe temporary upload store with TTL expiration and capacity caps."""

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_UPLOAD_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_UPLOAD_ENTRIES,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
        max_item_chars: int = DEFAULT_MAX_ITEM_CHARS,
    ) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be at least 1.")
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1.")
        if max_total_chars < 1:
            raise ValueError("max_total_chars must be at least 1.")
        if max_item_chars < 1:
            raise ValueError("max_item_chars must be at least 1.")

        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._max_total_chars = max_total_chars
        self._max_item_chars = max_item_chars
        self._entries: OrderedDict[str, StoredUploadRecord] = OrderedDict()
        self._expired_ids: OrderedDict[str, datetime] = OrderedDict()
        self._total_chars = 0
        self._lock = Lock()

    def _record_expired_id(self, upload_id: str, expired_at: datetime) -> None:
        self._expired_ids[upload_id] = expired_at
        self._expired_ids.move_to_end(upload_id)
        while len(self._expired_ids) > MAX_EXPIRED_HISTORY_IDS:
            self._expired_ids.popitem(last=False)

    def _purge_expired_locked(self, now: datetime) -> int:
        expired_keys = [
            uid for uid, rec in self._entries.items() if now >= rec.expires_at
        ]
        for uid in expired_keys:
            removed = self._entries.pop(uid)
            self._total_chars = max(0, self._total_chars - len(removed.extracted_text))
            self._record_expired_id(uid, removed.expires_at)

        if expired_keys:
            logger.info("Purged %d expired upload entry(s).", len(expired_keys))
        return len(expired_keys)

    def purge_expired(self, now: datetime | None = None) -> int:
        """Remove all expired upload entries and return how many were cleared."""
        current_time = now or datetime.now(timezone.utc)
        with self._lock:
            return self._purge_expired_locked(current_time)

    def save_study_material(
        self,
        material: StudyMaterial,
        user_scope: str = DEFAULT_USER_SCOPE,
        now: datetime | None = None,
    ) -> StoredUploadRecord:
        """Store a validated StudyMaterial once under a fresh unpredictable upload_id."""
        if not isinstance(material, StudyMaterial):
            raise UploadStoreError("Cannot store an invalid study material object.", status_code=400)

        if material.extraction_status in {"empty", "failed"} or not material.extracted_text.strip():
            raise UploadStoreError(
                "Cannot store an empty or unsuccessful document extraction.",
                status_code=400,
            )

        text_length = material.character_count
        effective_item_limit = min(self._max_item_chars, self._max_total_chars)
        if text_length > effective_item_limit:
            raise UploadStoreError(
                f"Extracted {material.file_type.upper()} text ({text_length} characters) exceeds the "
                f"server upload storage limit of {effective_item_limit} characters.",
                status_code=413,
            )

        current_time = now or datetime.now(timezone.utc)
        expires_at = current_time + timedelta(seconds=self._ttl_seconds)
        upload_id = f"upl-{secrets.token_urlsafe(18)}"

        record = StoredUploadRecord(
            upload_id=upload_id,
            user_scope=user_scope,
            study_material=material,
            created_at=current_time,
            expires_at=expires_at,
        )

        with self._lock:
            self._purge_expired_locked(current_time)

            while self._entries and (
                len(self._entries) >= self._max_entries
                or (self._total_chars + text_length) > self._max_total_chars
            ):
                evicted_id, evicted = self._entries.popitem(last=False)
                self._total_chars = max(0, self._total_chars - len(evicted.extracted_text))
                logger.info(
                    "Evicted oldest stored upload %s to stay within storage limits.",
                    evicted_id,
                )

            self._entries[upload_id] = record
            self._total_chars += text_length

        logger.info(
            "Stored upload %s (file=%s, type=%s, units=%d, chars=%d, expires_at=%s).",
            record.upload_id,
            record.filename,
            record.file_type,
            record.total_pages_or_slides,
            record.character_count,
            record.expires_at.isoformat(),
        )
        return record

    def save_upload(
        self,
        extraction: StudyMaterial | PDFExtractionResult,
        user_scope: str = DEFAULT_USER_SCOPE,
        now: datetime | None = None,
    ) -> StoredUploadRecord:
        """Store StudyMaterial or legacy PDFExtractionResult under a fresh upload_id."""
        if isinstance(extraction, StudyMaterial):
            return self.save_study_material(
                material=extraction,
                user_scope=user_scope,
                now=now,
            )

        if not isinstance(extraction, PDFExtractionResult) or not extraction.success:
            raise UploadStoreError("Cannot store an unsuccessful PDF extraction.", status_code=400)

        material = StudyMaterial.from_extraction(
            original_filename=extraction.filename,
            file_type="pdf",
            file_size=len(extraction.extracted_text.encode("utf-8")),
            total_pages_or_slides=extraction.total_pages,
            extracted_text=extraction.extracted_text,
            structured_content={
                "unit": "page",
                "total_pages": extraction.total_pages,
            },
            extraction_status="success",
        )
        return self.save_study_material(
            material=material,
            user_scope=user_scope,
            now=now,
        )

    def get_upload(
        self,
        upload_id: str | None,
        user_scope: str = DEFAULT_USER_SCOPE,
        now: datetime | None = None,
    ) -> StoredUploadRecord:
        """Retrieve a non-expired upload record matching the requested user scope."""
        if not isinstance(upload_id, str) or not upload_id.strip():
            raise UploadStoreError(
                "A valid upload_id is required.",
                status_code=400,
            )

        normalized_id = upload_id.strip()
        if not UPLOAD_ID_PATTERN.fullmatch(normalized_id):
            raise UploadStoreError(
                "Invalid upload_id format. Please upload your document again.",
                status_code=400,
            )

        current_time = now or datetime.now(timezone.utc)
        with self._lock:
            self._purge_expired_locked(current_time)

            if normalized_id in self._expired_ids:
                raise UploadStoreError(
                    "The uploaded study material session has expired. Please upload your document again.",
                    status_code=410,
                )

            record = self._entries.get(normalized_id)
            if record is None or record.user_scope != user_scope:
                raise UploadStoreError(
                    "Uploaded study material not found for this session. Please upload your document again.",
                    status_code=404,
                )

            self._entries.move_to_end(normalized_id)
            return record

    def get_study_material(
        self,
        upload_id: str | None,
        user_scope: str = DEFAULT_USER_SCOPE,
        now: datetime | None = None,
    ) -> StudyMaterial:
        """Retrieve the stored StudyMaterial snapshot for a valid upload_id."""
        return self.get_upload(
            upload_id=upload_id,
            user_scope=user_scope,
            now=now,
        ).study_material

    def stats(self, now: datetime | None = None) -> dict[str, int]:
        """Return current entry and character usage after purging expired items."""
        current_time = now or datetime.now(timezone.utc)
        with self._lock:
            self._purge_expired_locked(current_time)
            return {
                "entry_count": len(self._entries),
                "total_chars": self._total_chars,
                "max_entries": self._max_entries,
                "max_total_chars": self._max_total_chars,
                "ttl_seconds": self._ttl_seconds,
            }
