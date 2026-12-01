import time
import math
import hashlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Event
from pathlib import Path
import httpx
from typing import Any, Callable, TypeVar, cast
from notion_client import Client
from notion_client.errors import (
    APIErrorCode,
    APIResponseError,
    HTTPResponseError,
    RequestTimeoutError,
)
from src.models import DockerContainerInfo
from src.logger import notion_logger
from src.status import NotionStatus
from src.status_schema import status_options, status_schema_matches, status_schema_update
from src.storage import fsync_directory, normalize_database_id, read_json, write_json

T = TypeVar("T")

# 재시도 정책
_MAX_RETRIES = 4
_BASE_DELAY = 1.0   # 초
_MAX_DELAY = 30.0   # 초
_RICH_TEXT_LIMIT = 2000


class PageNotFoundError(Exception):
    """Notion 페이지가 존재하지 않음(수동 삭제 등). 캐시 무효화 후 재생성 신호로 사용."""

    def __init__(self, page_id: str) -> None:
        super().__init__(f"Notion page not found: {page_id}")
        self.page_id = page_id


class AmbiguousCreateError(Exception):
    """Creation may have succeeded; search again without issuing another create."""


class DuplicatePagesError(Exception):
    """Multiple matching pages need review; never select one arbitrarily."""


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (RequestTimeoutError, httpx.TransportError)):
        return True
    if isinstance(exc, HTTPResponseError):
        return exc.status in (408, 429) or exc.status >= 500
    return False


def retry_after_seconds(exc: Exception) -> float:
    headers = getattr(exc, "headers", None)
    value = headers.get("Retry-After") if headers is not None else None
    if value is None:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


def _rich_text(value: str) -> dict[str, Any]:
    """Split text at Notion's 2,000-character limit; empty values clear the property."""
    return {
        "rich_text": [
            {"text": {"content": value[start:start + _RICH_TEXT_LIMIT]}}
            for start in range(0, len(value), _RICH_TEXT_LIMIT)
        ]
    }


class NotionClient:
    def __init__(self, api_key: str, stop_event: Event | None = None) -> None:
        self.client = Client(auth=api_key, timeout_ms=5000)
        self.stop_event = stop_event or Event()
        self.retry_not_before = 0.0
        self._prepared_status_databases: set[str] = set()
        # Authentication is checked by actual requests, so transient startup
        # failures use the same durable scheduler as failures during operation.

    def close(self) -> None:
        self.client.close()

    def ensure_status_schema(self, database_id: str) -> None:
        """Reconcile options once per process, with backup before any mutation."""
        database_id = normalize_database_id(database_id)
        if database_id in self._prepared_status_databases:
            return
        schema = self._request_with_retry(
            f"status_schema({database_id})",
            lambda: self.client.databases.retrieve(database_id=database_id),
        )
        if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
            raise ValueError("Invalid Notion database schema")
        current = schema["properties"].get("Status")
        options = status_options(current) if current is not None else {}
        if not status_schema_matches(options):
            properties = status_schema_update(options)
            key = hashlib.sha256(database_id.encode()).hexdigest()
            backup_path = f"data/notion-status-backup.{key}.json"
            # Preserve the pre-migration configuration across retries/restarts.
            # Invalid/unreadable backups must not be overwritten silently.
            backup = read_json(backup_path)
            if backup is None and not Path(backup_path).exists():
                write_json(backup_path, {
                    "version": 1, "database_id": database_id,
                    "status_property": current, "captured_at": time.time(),
                }, durable=True)
            elif (
                not isinstance(backup, dict) or backup.get("version") != 1
                or backup.get("database_id") != database_id
                or "status_property" not in backup
            ):
                raise ValueError(f"Invalid Status backup: {backup_path}")
            else:
                # A prior replace may have succeeded before the directory sync failed.
                fsync_directory(Path(backup_path).parent)
            self._request_with_retry(
                f"update_status_schema({database_id})",
                lambda: self.client.databases.update(database_id=database_id, properties=properties),
            )
            schema = self._request_with_retry(
                f"verify_status_schema({database_id})",
                lambda: self.client.databases.retrieve(database_id=database_id),
            )
            if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
                raise ValueError("Invalid Notion database schema after Status update")
            if not status_schema_matches(status_options(schema["properties"].get("Status"))):
                raise ValueError("Notion Status options/groups/colors did not match the requested configuration")
            notion_logger.info(f"Configured Status options for DB {database_id}")
        self._prepared_status_databases.add(database_id)

    def _request_with_retry(self, label: str, func: Callable[[], T]) -> T:
        for attempt in range(_MAX_RETRIES + 1):
            if self.stop_event.is_set():
                raise InterruptedError("Shutdown requested")
            try:
                return func()
            except (HTTPResponseError, RequestTimeoutError, httpx.TransportError) as exc:
                retry_after = retry_after_seconds(exc)
                if getattr(exc, "status", None) == 429:
                    self.retry_not_before = max(
                        self.retry_not_before, time.time() + max(1.0, retry_after)
                    )
                    raise  # Worker-wide cooldown; do not block other event intake.
                if not _is_retryable(exc) or attempt == _MAX_RETRIES:
                    raise
                if retry_after > _MAX_DELAY:
                    raise  # Long waits belong to the scheduler.
                delay = max(min(_BASE_DELAY * 2 ** attempt, _MAX_DELAY), retry_after)
                notion_logger.warning(f"{label}: retry {attempt + 1}/{_MAX_RETRIES} in {delay:.1f}s")
                if self.stop_event.wait(delay):
                    raise InterruptedError("Shutdown requested") from exc
        raise RuntimeError("unreachable")

    def _convert_property(self, container: DockerContainerInfo) -> dict[str, Any]:
        """DockerContainerInfo 객체를 Notion 페이지 속성 딕셔너리로 변환.

        - 빈 date(Seen/Created)는 속성 자체를 생략합니다(빈 start는 API 오류).
        - Stacks(multi_select)는 스택이 있을 때만 설정합니다(단독 컨테이너의 수동 입력 보존).
          Notion은 존재하지 않는 옵션 이름을 쓰면 자동으로 옵션을 생성합니다.
        """
        props: dict[str, Any] = {
            "Name": {"title": [{"text": {"content": container.name}}]},
            "Status": {"status": {"name": container.status}},
            "IP": _rich_text(container.ip),
            "Ports": _rich_text(container.port),
            "Image": _rich_text(container.image),
        }
        if container.seen:
            props["Seen"] = {"date": {"start": container.seen}}
        if container.created:
            props["Created"] = {"date": {"start": container.created}}
        if container.stack:
            props["Stacks"] = {"multi_select": [{"name": container.stack}]}
        return props

    def get_database(self, database_id: str) -> dict[str, Any] | None:
        """데이터베이스 정보 조회."""
        notion_logger.debug(f"Retrieving database info for ID: {database_id}")
        try:
            return cast(
                dict[str, Any],
                self._request_with_retry(
                    f"get_database({database_id})",
                    lambda: self.client.databases.retrieve(database_id=database_id),
                ),
            )
        except Exception as e:
            notion_logger.error(f"Error retrieving database {database_id}: {e}")
            return None

    def update_page(self, page_id: str, container: DockerContainerInfo) -> bool:
        """Notion 페이지 업데이트.

        - 성공            -> True
        - object_not_found -> PageNotFoundError 발생 (호출 측에서 캐시 무효화 후 검색)
        - 그 외 오류       -> 일시 오류는 내부 재시도하며, 전파된 예외는 호출 측에서 재시도 또는 차단 판단
        """
        notion_logger.debug(f"Updating page {page_id} for container: {container.name}")
        self._update_page_properties(page_id, self._convert_property(container), container.name)
        return True

    def _update_page_properties(self, page_id: str, properties: dict[str, Any], name: str) -> None:
        try:
            self._request_with_retry(
                f"update_page({name})",
                lambda: self.client.pages.update(page_id=page_id, properties=properties),
            )
        except APIResponseError as e:
            if e.code == APIErrorCode.ObjectNotFound:
                raise PageNotFoundError(page_id) from e
            raise

    def mark_removed_if_matches(self, page_id: str, database_id: str, name: str) -> bool:
        """Retire a recorded temporary page while preserving its other properties."""
        try:
            page = self._request_with_retry(
                f"retrieve_page({name})",
                lambda: self.client.pages.retrieve(page_id=page_id),
            )
        except APIResponseError as e:
            if e.code == APIErrorCode.ObjectNotFound:
                return False
            raise
        if not isinstance(page, dict) or not isinstance(parent := page.get("parent"), dict):
            raise ValueError("Malformed Notion page response")
        page_db = parent.get("database_id")
        if (
            not isinstance(page_db, str)
            or normalize_database_id(page_db) != database_id
            or page.get("archived")
            or page.get("in_trash")
        ):
            return False
        properties = page.get("properties")
        name_property = properties.get("Name") if isinstance(properties, dict) else None
        title = name_property.get("title") if isinstance(name_property, dict) else None
        if not isinstance(title, list) or not all(
            isinstance(part, dict) and isinstance(part.get("plain_text"), str) for part in title
        ):
            return False
        if "".join(part["plain_text"] for part in title) != name:
            return False
        try:
            self._update_page_properties(page_id, {"Status": {"status": {"name": NotionStatus.REMOVED}}}, name)
        except PageNotFoundError:
            return False
        return True

    def find_page_id(self, database_id: str, container_name: str) -> str | None:
        """None only means a successful, empty search. All failures propagate."""
        response = self._request_with_retry(
            f"find_page_id({container_name})",
            lambda: self.client.databases.query(
                database_id=database_id,
                filter={"property": "Name", "title": {"equals": container_name}},
                page_size=2,
            ),
        )
        if not isinstance(response, dict) or not isinstance(response.get("results"), list):
            raise ValueError("Malformed Notion search response")
        results = response["results"]
        if len(results) > 1 or response.get("has_more"):
            raise DuplicatePagesError(f"Multiple pages for {container_name} in {database_id}")
        if not results:
            return None
        page_id = results[0].get("id")
        if not isinstance(page_id, str) or not page_id:
            raise ValueError("Missing page ID in Notion search response")
        return page_id

    def create_page(self, database_id: str, container: DockerContainerInfo) -> str:
        """Send creation once; uncertain responses must be reconciled by search."""
        if self.stop_event.is_set():
            raise InterruptedError("Shutdown requested")
        try:
            page = self.client.pages.create(
                parent={"database_id": database_id},
                properties=self._convert_property(container),
            )
            page_id = page.get("id") if isinstance(page, dict) else None
            if not isinstance(page_id, str) or not page_id:
                raise ValueError("Missing page ID in creation response")
            return page_id
        except HTTPResponseError as exc:
            if exc.status < 500 and exc.status != 408:
                if exc.status == 429:
                    self.retry_not_before = max(
                        self.retry_not_before,
                        time.time() + max(1.0, retry_after_seconds(exc)),
                    )
                raise  # Explicit rejection: no page was accepted.
            raise AmbiguousCreateError(str(exc)) from exc
        except Exception as exc:
            raise AmbiguousCreateError(str(exc)) from exc
