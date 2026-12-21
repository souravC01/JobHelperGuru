from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "src",
    "ref",
    "fbclid",
    "gclid",
    "trk",
    "trackingid",
    "source",
}


def require_user_id(user_id: Optional[str]) -> str:
    """Enforce fail-closed multi-tenancy by requiring a non-empty user_id."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id is required")
    return user_id.strip()


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def canonical_posting_url(url: Optional[str]) -> Optional[str]:
    """Normalize a job posting URL by stripping tracking parameters and fragments."""
    if not url:
        return None
    clean = url.strip()
    if not clean or clean.lower() == "manual_paste":
        return None
    try:
        parts = urlsplit(clean)
        if not parts.scheme or not parts.netloc:
            return clean.rstrip("/")
        scheme = parts.scheme.lower()
        netloc = parts.netloc.lower()
        path = parts.path.rstrip("/")
        query_pairs = parse_qsl(parts.query, keep_blank_values=False)
        filtered_pairs = [
            (k, v) for k, v in query_pairs if k.lower() not in TRACKING_QUERY_PARAMS
        ]
        filtered_pairs.sort()
        query = urlencode(filtered_pairs)
        return urlunsplit((scheme, netloc, path, query, ""))
    except Exception:
        return clean.rstrip("/")


def row_get(row: Any, key: str, default: Any = None) -> Any:
    """Read a column by name from either a dict (psycopg2 RealDictCursor) or sqlite3.Row."""
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        if key in row.keys():
            return row[key]
    except Exception:
        pass
    return default


def row_val(row: Any, key: str, index: int = 0) -> Any:
    """Read a scalar column from either a dict or tuple/sqlite3.Row."""
    if isinstance(row, dict):
        return row.get(key)
    return row[index]
