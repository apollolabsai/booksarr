from sqlalchemy.sql.elements import ColumnElement

_LIKE_ESCAPE = "\\"


def escape_like(term: str) -> str:
    """Escape LIKE wildcards so user input is matched literally."""
    return (
        term.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", f"{_LIKE_ESCAPE}%")
        .replace("_", f"{_LIKE_ESCAPE}_")
    )


def ilike_contains(column, term: str) -> ColumnElement[bool]:
    """Case-insensitive substring match that treats `term` as literal text."""
    return column.ilike(f"%{escape_like(term)}%", escape=_LIKE_ESCAPE)
