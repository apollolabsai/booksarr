from collections import defaultdict
import json

from sqlalchemy.engine import Connection

from backend.app.services.genre_normalization import normalize_genres
from backend.app.utils.author_name import clean_author_name, normalize_author_key
from backend.app.utils.title_sort import effective_title_sort_key


def _author_priority(row: dict) -> tuple:
    return (
        0 if row["hardcover_id"] is not None else 1,
        -(row["book_count_local"] or 0),
        -(row["book_count_total"] or 0),
        row["id"],
    )


def _preferred_author_value(rows: list[dict], field_name: str):
    for row in sorted(rows, key=_author_priority):
        value = row[field_name]
        if value not in {None, ""}:
            return value
    return None


def _merge_duplicate_authors(conn: Connection) -> None:
    author_rows = [
        dict(row._mapping)
        for row in conn.exec_driver_sql(
            """
            SELECT
                id,
                name,
                author_key,
                hardcover_id,
                hardcover_slug,
                bio,
                image_url,
                image_cached_path,
                manual_image_source,
                manual_image_url,
                manual_image_page_url,
                book_count_local,
                book_count_total,
                last_synced_at
            FROM authors
            ORDER BY id
            """
        ).fetchall()
    ]

    grouped_rows: dict[str, list[dict]] = defaultdict(list)
    for row in author_rows:
        author_key = normalize_author_key(row["name"] or row["author_key"] or "")
        if not author_key:
            continue
        row["author_key"] = author_key
        row["name"] = clean_author_name(row["name"] or "")
        grouped_rows[author_key].append(row)

    for author_key, rows in grouped_rows.items():
        rows.sort(key=_author_priority)
        canonical = rows[0]
        canonical_id = canonical["id"]

        conn.exec_driver_sql(
            """
            UPDATE authors
            SET
                name = ?,
                author_key = ?,
                hardcover_id = ?,
                hardcover_slug = ?,
                bio = ?,
                image_url = ?,
                image_cached_path = ?,
                manual_image_source = ?,
                manual_image_url = ?,
                manual_image_page_url = ?,
                book_count_local = ?,
                book_count_total = ?,
                last_synced_at = ?
            WHERE id = ?
            """,
            (
                canonical["name"],
                author_key,
                _preferred_author_value(rows, "hardcover_id"),
                _preferred_author_value(rows, "hardcover_slug"),
                _preferred_author_value(rows, "bio"),
                _preferred_author_value(rows, "image_url"),
                _preferred_author_value(rows, "image_cached_path"),
                _preferred_author_value(rows, "manual_image_source"),
                _preferred_author_value(rows, "manual_image_url"),
                _preferred_author_value(rows, "manual_image_page_url"),
                max((row["book_count_local"] or 0) for row in rows),
                max((row["book_count_total"] or 0) for row in rows),
                _preferred_author_value(rows, "last_synced_at"),
                canonical_id,
            ),
        )

        for duplicate in rows[1:]:
            duplicate_id = duplicate["id"]
            conn.exec_driver_sql(
                "UPDATE books SET author_id = ? WHERE author_id = ?",
                (canonical_id, duplicate_id),
            )
            conn.exec_driver_sql(
                "UPDATE author_directories SET author_id = ? WHERE author_id = ?",
                (canonical_id, duplicate_id),
            )
            conn.exec_driver_sql("DELETE FROM authors WHERE id = ?", (duplicate_id,))


def _normalize_book_genres(conn: Connection) -> None:
    rows = conn.exec_driver_sql(
        "SELECT id, genres FROM books WHERE genres IS NOT NULL"
    ).fetchall()
    for book_id, genres_json in rows:
        try:
            raw_genres = json.loads(genres_json)
        except (TypeError, json.JSONDecodeError):
            normalized_genres: list[str] = []
        else:
            if isinstance(raw_genres, list):
                normalized_genres = normalize_genres(raw_genres)
            else:
                normalized_genres = []

        normalized_json = json.dumps(normalized_genres)
        if normalized_json == genres_json:
            continue
        conn.exec_driver_sql(
            "UPDATE books SET genres = ? WHERE id = ?",
            (normalized_json, book_id),
        )


def run_schema_migrations(conn: Connection) -> None:
    book_rows = conn.exec_driver_sql("PRAGMA table_info(books)").fetchall()
    existing_book_columns = {row[1] for row in book_rows}
    author_rows = conn.exec_driver_sql("PRAGMA table_info(authors)").fetchall()
    existing_author_columns = {row[1] for row in author_rows}

    book_column_defs = {
        "title_sort_key": "VARCHAR",
        "compilation": "BOOLEAN",
        "book_category_id": "INTEGER",
        "book_category_name": "VARCHAR",
        "literary_type_id": "INTEGER",
        "literary_type_name": "VARCHAR",
        "hardcover_state": "VARCHAR",
        "hardcover_isbn_10": "VARCHAR",
        "hardcover_isbn_13": "VARCHAR",
        "google_isbn_10": "VARCHAR",
        "google_isbn_13": "VARCHAR",
        "ol_isbn_10": "VARCHAR",
        "ol_isbn_13": "VARCHAR",
        "manual_cover_source": "VARCHAR",
        "manual_cover_url": "VARCHAR",
        "manual_visibility": "VARCHAR",
        "manual_title": "VARCHAR",
        "manual_author_name": "VARCHAR",
        "manual_isbn": "VARCHAR",
        "manual_publisher": "VARCHAR",
        "manual_description": "TEXT",
        "manual_release_date": "VARCHAR",
        "manual_language": "VARCHAR",
        "manual_series_name": "VARCHAR",
        "manual_series_position": "FLOAT",
        "genres": "TEXT",
    }

    for column_name, column_type in book_column_defs.items():
        if column_name in existing_book_columns:
            continue
        conn.exec_driver_sql(f"ALTER TABLE books ADD COLUMN {column_name} {column_type}")
        existing_book_columns.add(column_name)

    _normalize_book_genres(conn)
    _backfill_book_title_sort_keys(conn)
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_books_title_sort_key ON books (title_sort_key)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_books_author_title_sort_key ON books (author_id, title_sort_key)"
    )

    book_file_rows = conn.exec_driver_sql("PRAGMA table_info(book_files)").fetchall()
    existing_book_file_columns = {row[1] for row in book_file_rows}
    book_file_column_defs = {
        "opf_date": "VARCHAR",
        "opf_language": "VARCHAR",
        "manual_book_id": "INTEGER",
    }

    for column_name, column_type in book_file_column_defs.items():
        if column_name in existing_book_file_columns:
            continue
        conn.exec_driver_sql(f"ALTER TABLE book_files ADD COLUMN {column_name} {column_type}")

    author_column_defs = {
        "author_key": "VARCHAR",
        "manual_image_source": "VARCHAR",
        "manual_image_url": "VARCHAR",
        "manual_image_page_url": "VARCHAR",
    }

    for column_name, column_type in author_column_defs.items():
        if column_name in existing_author_columns:
            continue
        conn.exec_driver_sql(f"ALTER TABLE authors ADD COLUMN {column_name} {column_type}")

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS author_directories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            author_id INTEGER NOT NULL,
            dir_path VARCHAR NOT NULL UNIQUE,
            is_primary BOOLEAN NOT NULL DEFAULT 0,
            last_seen_at DATETIME NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(author_id) REFERENCES authors (id)
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_author_directories_author_id ON author_directories (author_id)"
    )
    _merge_duplicate_authors(conn)
    conn.exec_driver_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_authors_author_key
        ON authors (author_key)
        WHERE author_key IS NOT NULL AND author_key != ''
        """
    )

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS irc_bulk_download_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id VARCHAR NOT NULL UNIQUE,
            status VARCHAR NOT NULL DEFAULT 'queued',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at DATETIME NULL
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_bulk_download_batches_request_id ON irc_bulk_download_batches (request_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_bulk_download_batches_status ON irc_bulk_download_batches (status)"
    )
    irc_bulk_batch_rows = conn.exec_driver_sql("PRAGMA table_info(irc_bulk_download_batches)").fetchall()
    existing_irc_bulk_batch_columns = {row[1] for row in irc_bulk_batch_rows}
    if "file_type_preferences" not in existing_irc_bulk_batch_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_bulk_download_batches ADD COLUMN file_type_preferences TEXT"
        )

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS irc_bulk_download_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            batch_id INTEGER NOT NULL,
            book_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'queued',
            query_text VARCHAR NULL,
            error_message TEXT NULL,
            search_job_id INTEGER NULL,
            download_job_id INTEGER NULL,
            selected_search_result_id INTEGER NULL,
            selected_result_label TEXT NULL,
            attempted_result_ids TEXT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at DATETIME NULL,
            FOREIGN KEY(batch_id) REFERENCES irc_bulk_download_batches (id),
            FOREIGN KEY(book_id) REFERENCES books (id),
            FOREIGN KEY(search_job_id) REFERENCES irc_search_jobs (id),
            FOREIGN KEY(download_job_id) REFERENCES irc_download_jobs (id),
            FOREIGN KEY(selected_search_result_id) REFERENCES irc_search_results (id)
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_bulk_download_items_batch_id ON irc_bulk_download_items (batch_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_bulk_download_items_book_id ON irc_bulk_download_items (book_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_bulk_download_items_status ON irc_bulk_download_items (status)"
    )

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS irc_search_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id INTEGER NULL,
            query_text VARCHAR NOT NULL,
            normalized_query VARCHAR NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'queued',
            request_message TEXT NULL,
            expected_result_filename VARCHAR NULL,
            result_archive_path VARCHAR NULL,
            result_text_path VARCHAR NULL,
            error_message TEXT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at DATETIME NULL,
            FOREIGN KEY(book_id) REFERENCES books (id)
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_jobs_status ON irc_search_jobs (status)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_jobs_book_id ON irc_search_jobs (book_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_jobs_normalized_query ON irc_search_jobs (normalized_query)"
    )
    irc_search_job_rows = conn.exec_driver_sql("PRAGMA table_info(irc_search_jobs)").fetchall()
    existing_irc_search_job_columns = {row[1] for row in irc_search_job_rows}
    if "auto_download" not in existing_irc_search_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_search_jobs ADD COLUMN auto_download BOOLEAN NOT NULL DEFAULT 0"
        )
    if "bulk_request_id" not in existing_irc_search_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_search_jobs ADD COLUMN bulk_request_id VARCHAR"
        )
    if "bulk_item_id" not in existing_irc_search_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_search_jobs ADD COLUMN bulk_item_id INTEGER"
        )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_jobs_bulk_request_id ON irc_search_jobs (bulk_request_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_jobs_bulk_item_id ON irc_search_jobs (bulk_item_id)"
    )

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS irc_search_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            search_job_id INTEGER NOT NULL,
            result_index INTEGER NOT NULL,
            raw_line TEXT NOT NULL,
            bot_name VARCHAR NULL,
            display_name TEXT NOT NULL,
            normalized_title VARCHAR NULL,
            normalized_author VARCHAR NULL,
            file_format VARCHAR NULL,
            file_size_text VARCHAR NULL,
            download_command TEXT NOT NULL,
            selected BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(search_job_id) REFERENCES irc_search_jobs (id)
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_search_results_search_job_id ON irc_search_results (search_job_id)"
    )

    conn.exec_driver_sql(
        """
        CREATE TABLE IF NOT EXISTS irc_download_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book_id INTEGER NULL,
            search_job_id INTEGER NULL,
            search_result_id INTEGER NULL,
            status VARCHAR NOT NULL DEFAULT 'queued',
            request_message TEXT NULL,
            dcc_filename VARCHAR NULL,
            saved_path VARCHAR NULL,
            moved_to_library_path VARCHAR NULL,
            error_message TEXT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at DATETIME NULL,
            FOREIGN KEY(book_id) REFERENCES books (id),
            FOREIGN KEY(search_job_id) REFERENCES irc_search_jobs (id),
            FOREIGN KEY(search_result_id) REFERENCES irc_search_results (id)
        )
        """
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_download_jobs_status ON irc_download_jobs (status)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_download_jobs_book_id ON irc_download_jobs (book_id)"
    )
    irc_download_job_rows = conn.exec_driver_sql("PRAGMA table_info(irc_download_jobs)").fetchall()
    existing_irc_download_job_columns = {row[1] for row in irc_download_job_rows}
    if "size_bytes" not in existing_irc_download_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_download_jobs ADD COLUMN size_bytes INTEGER"
        )
    if "bytes_downloaded" not in existing_irc_download_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_download_jobs ADD COLUMN bytes_downloaded INTEGER"
        )
    if "bulk_request_id" not in existing_irc_download_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_download_jobs ADD COLUMN bulk_request_id VARCHAR"
        )
    if "bulk_item_id" not in existing_irc_download_job_columns:
        conn.exec_driver_sql(
            "ALTER TABLE irc_download_jobs ADD COLUMN bulk_item_id INTEGER"
        )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_download_jobs_bulk_request_id ON irc_download_jobs (bulk_request_id)"
    )
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_irc_download_jobs_bulk_item_id ON irc_download_jobs (bulk_item_id)"
    )


def _backfill_book_title_sort_keys(conn: Connection) -> None:
    rows = conn.exec_driver_sql(
        """
        SELECT id, title, manual_title, title_sort_key
        FROM books
        WHERE title_sort_key IS NULL OR title_sort_key = ''
        """
    ).fetchall()
    for row in rows:
        values = row._mapping
        conn.exec_driver_sql(
            "UPDATE books SET title_sort_key = ? WHERE id = ?",
            (effective_title_sort_key(values["title"], values["manual_title"]), values["id"]),
        )
