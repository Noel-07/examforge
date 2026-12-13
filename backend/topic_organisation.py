"""Topic organisation store for ExamForge AI.

Persists user-scoped display topic rename, merge, and hide/delete rules in a
JSON store (`data/topic_mappings.json`) so analytics reflect custom organisation
without altering historical `exam_questions` snapshots or the SQLite schema.
"""

from collections.abc import Iterable, Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import tempfile
from threading import Lock

from backend.database import DEFAULT_USER_SCOPE

logger = logging.getLogger("examforge.topics")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOPIC_MAPPINGS_PATH = (PROJECT_ROOT / "data" / "topic_mappings.json").resolve()
MAX_TOPIC_NAME_LENGTH = 100


class TopicOrganisationError(Exception):
    """Error raised for invalid topic rename/merge/delete requests or storage failures."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _validate_topic_name(raw_name: object, field_label: str) -> str:
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise TopicOrganisationError(f"{field_label} must be a non-empty string.", status_code=400)
    cleaned = " ".join(raw_name.strip().split())
    if len(cleaned) > MAX_TOPIC_NAME_LENGTH:
        raise TopicOrganisationError(
            f"{field_label} cannot exceed {MAX_TOPIC_NAME_LENGTH} characters.",
            status_code=400,
        )
    return cleaned


def resolve_topic_label(raw_topic: str, mappings: Mapping[str, str] | None) -> str:
    """Resolve an original topic name through custom rename/merge rules safely."""
    if not mappings:
        return raw_topic

    current = raw_topic
    visited: set[str] = set()
    while current in mappings and current not in visited:
        visited.add(current)
        next_label = mappings[current]
        if not next_label or next_label == current:
            break
        current = next_label
    return current


class TopicOrganisationStore:
    """Thread-safe JSON persistence for user-scoped topic rename/merge/delete rules."""

    def __init__(self, storage_path: Path | str | None = None) -> None:
        self._path = (
            Path(storage_path).resolve()
            if storage_path is not None
            else DEFAULT_TOPIC_MAPPINGS_PATH
        )
        self._lock = Lock()

    @property
    def storage_path(self) -> Path:
        return self._path

    @staticmethod
    def _normalize_scope_entry(raw_entry: object) -> dict[str, object]:
        if not isinstance(raw_entry, dict):
            return {"aliases": {}, "hidden_topics": []}

        # Support both structured {aliases, hidden_topics} and legacy flat {src: target} maps.
        if "aliases" in raw_entry or "hidden_topics" in raw_entry:
            raw_aliases = raw_entry.get("aliases", {})
            raw_hidden = raw_entry.get("hidden_topics", [])
            aliases = (
                {
                    str(k): str(v)
                    for k, v in raw_aliases.items()
                    if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                }
                if isinstance(raw_aliases, dict)
                else {}
            )
            hidden = (
                sorted(
                    {
                        str(item).strip()
                        for item in raw_hidden
                        if isinstance(item, str) and item.strip()
                    }
                )
                if isinstance(raw_hidden, list)
                else []
            )
            return {"aliases": aliases, "hidden_topics": hidden}

        aliases = {
            str(k): str(v)
            for k, v in raw_entry.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }
        return {"aliases": aliases, "hidden_topics": []}

    def _read_all_locked(self) -> dict[str, dict[str, object]]:
        if not self._path.is_file():
            return {}
        try:
            raw_text = self._path.read_text(encoding="utf-8")
            if not raw_text.strip():
                return {}
            parsed = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            logger.exception("Failed to read topic mappings from %s", self._path)
            raise TopicOrganisationError(
                "Unable to load saved topic organisation settings.",
                status_code=500,
            ) from exc

        if not isinstance(parsed, dict):
            return {}

        return {
            scope: self._normalize_scope_entry(entry)
            for scope, entry in parsed.items()
            if isinstance(scope, str)
        }

    def _write_all_locked(self, data: dict[str, dict[str, object]]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(data, indent=2, sort_keys=True)
            fd, temp_name = tempfile.mkstemp(
                prefix="topic_map_",
                suffix=".tmp",
                dir=str(self._path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(serialized)
                os.replace(temp_name, self._path)
            except Exception:
                Path(temp_name).unlink(missing_ok=True)
                raise
        except OSError as exc:
            logger.exception("Failed to persist topic mappings to %s", self._path)
            raise TopicOrganisationError(
                "Unable to save topic organisation settings.",
                status_code=500,
            ) from exc

    def get_scope_state(
        self, user_scope: str = DEFAULT_USER_SCOPE
    ) -> tuple[dict[str, str], set[str]]:
        """Return (aliases, hidden_topics) for the requested user scope."""
        with self._lock:
            all_data = self._read_all_locked()
            entry = all_data.get(user_scope, {"aliases": {}, "hidden_topics": []})
            aliases = dict(entry.get("aliases", {}))  # type: ignore[arg-type]
            hidden = set(entry.get("hidden_topics", []))  # type: ignore[arg-type]
            return aliases, hidden

    def get_mappings(self, user_scope: str = DEFAULT_USER_SCOPE) -> dict[str, str]:
        aliases, _ = self.get_scope_state(user_scope=user_scope)
        return aliases

    def get_hidden_topics(self, user_scope: str = DEFAULT_USER_SCOPE) -> set[str]:
        _, hidden = self.get_scope_state(user_scope=user_scope)
        return hidden

    @staticmethod
    def _visible_topics_set(
        raw_set: set[str],
        aliases: Mapping[str, str],
        hidden: set[str],
    ) -> set[str]:
        visible: set[str] = set()
        for raw_topic in raw_set:
            if raw_topic in hidden:
                continue
            resolved = resolve_topic_label(raw_topic, aliases)
            if resolved not in hidden:
                visible.add(resolved)
        return visible

    @staticmethod
    def _apply_alias_update(
        scope_map: dict[str, str],
        sources_to_update: Iterable[str],
        target_topic: str,
    ) -> dict[str, str]:
        updated = dict(scope_map)
        source_set = set(sources_to_update)

        for existing_key, existing_target in list(updated.items()):
            if existing_target in source_set:
                updated[existing_key] = target_topic

        for src in source_set:
            if src != target_topic:
                updated[src] = target_topic

        updated.pop(target_topic, None)
        for k in [k for k, v in updated.items() if k == v]:
            updated.pop(k, None)
        return updated

    @staticmethod
    def _save_scope_entry(
        all_data: dict[str, dict[str, object]],
        user_scope: str,
        aliases: dict[str, str],
        hidden: set[str],
    ) -> None:
        if aliases or hidden:
            all_data[user_scope] = {
                "aliases": aliases,
                "hidden_topics": sorted(hidden),
            }
        else:
            all_data.pop(user_scope, None)

    def rename_topic(
        self,
        source_topic: str,
        target_topic: str,
        available_raw_topics: Iterable[str],
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, str]:
        """Rename a visible topic label; rejects duplicate existing names to avoid silent merges."""
        clean_source = _validate_topic_name(source_topic, "Source topic")
        clean_target = _validate_topic_name(target_topic, "Target topic")

        if clean_source == clean_target:
            raise TopicOrganisationError(
                "New topic name must differ from the current topic name.",
                status_code=400,
            )

        raw_set = {t for t in available_raw_topics if isinstance(t, str) and t.strip()}
        with self._lock:
            all_data = self._read_all_locked()
            entry = all_data.get(user_scope, {"aliases": {}, "hidden_topics": []})
            scope_map: dict[str, str] = dict(entry.get("aliases", {}))  # type: ignore[arg-type]
            hidden: set[str] = set(entry.get("hidden_topics", []))  # type: ignore[arg-type]

            visible_topics = self._visible_topics_set(raw_set, scope_map, hidden)
            if clean_source not in visible_topics:
                raise TopicOrganisationError(
                    f"Topic '{clean_source}' was not found in your active topic list.",
                    status_code=404,
                )

            if any(
                existing.casefold() == clean_target.casefold()
                for existing in visible_topics
                if existing != clean_source
            ):
                raise TopicOrganisationError(
                    f"Topic '{clean_target}' already exists. Use Merge Topics to combine topics.",
                    status_code=400,
                )

            hidden.discard(clean_target)
            new_map = self._apply_alias_update(scope_map, [clean_source], clean_target)
            self._save_scope_entry(all_data, user_scope, new_map, hidden)
            self._write_all_locked(all_data)
            return dict(new_map)

    def merge_topics(
        self,
        source_topics: Sequence[str],
        target_topic: str,
        available_raw_topics: Iterable[str],
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, str]:
        """Merge two or more visible topics into one target topic label."""
        if not isinstance(source_topics, Sequence) or isinstance(source_topics, (str, bytes)):
            raise TopicOrganisationError("source_topics must be a list of topic names.", status_code=400)

        clean_target = _validate_topic_name(target_topic, "Target merged topic")
        unique_sources: list[str] = []
        seen: set[str] = set()
        for raw in source_topics:
            cleaned = _validate_topic_name(raw, "Selected topic")
            if cleaned not in seen:
                seen.add(cleaned)
                unique_sources.append(cleaned)

        if len(unique_sources) < 2:
            raise TopicOrganisationError(
                "Select at least two distinct topics to merge.",
                status_code=400,
            )

        raw_set = {t for t in available_raw_topics if isinstance(t, str) and t.strip()}
        with self._lock:
            all_data = self._read_all_locked()
            entry = all_data.get(user_scope, {"aliases": {}, "hidden_topics": []})
            scope_map: dict[str, str] = dict(entry.get("aliases", {}))  # type: ignore[arg-type]
            hidden: set[str] = set(entry.get("hidden_topics", []))  # type: ignore[arg-type]

            visible_topics = self._visible_topics_set(raw_set, scope_map, hidden)
            for src in unique_sources:
                if src not in visible_topics:
                    raise TopicOrganisationError(
                        f"Topic '{src}' was not found in your active topic list.",
                        status_code=404,
                    )

            hidden.discard(clean_target)
            new_map = self._apply_alias_update(scope_map, unique_sources, clean_target)
            self._save_scope_entry(all_data, user_scope, new_map, hidden)
            self._write_all_locked(all_data)
            return dict(new_map)

    def delete_topic(
        self,
        topic_name: str,
        available_raw_topics: Iterable[str],
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, object]:
        """Remove a topic from the user's organised dashboard without deleting exam data."""
        clean_target = _validate_topic_name(topic_name, "Topic name")
        raw_set = {t for t in available_raw_topics if isinstance(t, str) and t.strip()}

        with self._lock:
            all_data = self._read_all_locked()
            entry = all_data.get(user_scope, {"aliases": {}, "hidden_topics": []})
            scope_map: dict[str, str] = dict(entry.get("aliases", {}))  # type: ignore[arg-type]
            hidden: set[str] = set(entry.get("hidden_topics", []))  # type: ignore[arg-type]

            visible_topics = self._visible_topics_set(raw_set, scope_map, hidden)
            if clean_target not in visible_topics:
                raise TopicOrganisationError(
                    f"Topic '{clean_target}' was not found in your active topic list.",
                    status_code=404,
                )

            affected_raw: list[str] = []
            for raw_topic in sorted(raw_set):
                if raw_topic in hidden:
                    continue
                if resolve_topic_label(raw_topic, scope_map) == clean_target:
                    affected_raw.append(raw_topic)
                    hidden.add(raw_topic)

            hidden.add(clean_target)

            # Remove obsolete aliases pointing to or coming from the deleted topic.
            cleaned_map = {
                k: v
                for k, v in scope_map.items()
                if k != clean_target and v != clean_target and k not in hidden
            }

            self._save_scope_entry(all_data, user_scope, cleaned_map, hidden)
            self._write_all_locked(all_data)
            return {
                "deleted_topic": clean_target,
                "affected_raw_topics": affected_raw,
                "hidden_topics": sorted(hidden),
            }

    def reset_mappings(self, user_scope: str = DEFAULT_USER_SCOPE) -> dict[str, str]:
        """Clear custom topic rename/merge/delete rules for the user scope."""
        with self._lock:
            all_data = self._read_all_locked()
            all_data.pop(user_scope, None)
            self._write_all_locked(all_data)
            return {}
