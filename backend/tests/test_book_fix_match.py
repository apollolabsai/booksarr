import pytest
from sqlalchemy import select

from backend.app.models import Author, Book, BookFile
from backend.app.routers import books as books_router
from backend.app.schemas.book import BookFixMatchRequest


@pytest.mark.asyncio
async def test_match_candidates_include_hidden_books(db_session):
    author = Author(name="Sarah Alderson")
    db_session.add(author)
    await db_session.flush()

    source = Book(title="Hunting Lila", author_id=author.id, hardcover_id=100, is_owned=True)
    hidden_target = Book(
        title="Losing Lila",
        author_id=author.id,
        hardcover_id=101,
        hardcover_isbn_13="9781444904729",
        manual_visibility="hidden",
        is_owned=False,
    )
    db_session.add_all([source, hidden_target])
    await db_session.commit()

    response = await books_router.list_book_match_candidates(
        search="Losing",
        author_id=None,
        exclude_book_id=source.id,
        limit=30,
        db=db_session,
    )

    assert len(response.candidates) == 1
    assert response.candidates[0].id == hidden_target.id
    assert response.candidates[0].is_hidden is True
    assert "manual_hidden" in [category.key for category in response.candidates[0].hidden_categories]


@pytest.mark.asyncio
async def test_fix_book_match_moves_file_and_unhides_target(db_session):
    author = Author(name="Matt Dinniman")
    db_session.add(author)
    await db_session.flush()

    source = Book(title="Dungeon Crawler Carl", author_id=author.id, hardcover_id=390, is_owned=True)
    target = Book(
        title="Carl's Doomsday Scenario",
        author_id=author.id,
        hardcover_id=391,
        manual_visibility="hidden",
        is_owned=False,
    )
    db_session.add_all([source, target])
    await db_session.flush()

    book_file = BookFile(
        book_id=source.id,
        file_path="Matt Dinniman/Carls Doomsday Scenario (391)/Carls Doomsday Scenario - Matt Dinniman.epub",
        file_name="Carls Doomsday Scenario - Matt Dinniman.epub",
        file_format="epub",
    )
    db_session.add(book_file)
    await db_session.commit()

    response = await books_router.fix_book_match(
        source.id,
        BookFixMatchRequest(target_book_id=target.id, book_file_ids=[book_file.id]),
        db_session,
    )

    refreshed_file = (await db_session.execute(select(BookFile).where(BookFile.id == book_file.id))).scalar_one()
    refreshed_source = await db_session.get(Book, source.id)
    refreshed_target = await db_session.get(Book, target.id)

    assert response.status == "ok"
    assert response.source_book_id == source.id
    assert response.target_book_id == target.id
    assert response.moved_file_ids == [book_file.id]
    assert refreshed_file.book_id == target.id
    assert refreshed_source.is_owned is False
    assert refreshed_target.is_owned is True
    assert refreshed_target.manual_visibility == "visible"


@pytest.mark.asyncio
async def test_fix_book_match_survives_later_repair_scan(db_session, monkeypatch, tmp_path):
    from backend.app.services import library_sync

    author = Author(name="Some Author")
    db_session.add(author)
    await db_session.flush()
    book_a = Book(title="Book A", author_id=author.id, hardcover_id=1, is_owned=True)
    book_b = Book(title="Book B", author_id=author.id, hardcover_id=2, is_owned=False)
    db_session.add_all([book_a, book_b])
    await db_session.flush()
    relative_path = "Some Author/Wrong Folder Name/x.epub"
    (tmp_path / relative_path).parent.mkdir(parents=True)
    (tmp_path / relative_path).write_text("placeholder", encoding="utf-8")
    book_file = BookFile(
        book_id=book_a.id,
        file_path=relative_path,
        file_name="x.epub",
        file_format="epub",
        opf_title="Book A",
        opf_author="Some Author",
    )
    db_session.add(book_file)
    await db_session.commit()

    await books_router.fix_book_match(
        book_a.id,
        BookFixMatchRequest(target_book_id=book_b.id, book_file_ids=[book_file.id]),
        db_session,
    )

    class Meta:
        title = "Book A"
        author = "Some Author"
        isbn = None
        series = None
        series_index = None
        publisher = None
        description = None

    monkeypatch.setattr(library_sync, "BOOKS_DIR", tmp_path)
    monkeypatch.setattr(library_sync, "extract_best_metadata", lambda *_a, **_k: Meta())

    assert await library_sync._count_local_match_candidates(db_session) == 0
    await library_sync._repair_local_file_links(db_session)

    refreshed_file = (await db_session.execute(select(BookFile).where(BookFile.id == book_file.id))).scalar_one()
    assert refreshed_file.book_id == book_b.id
    assert refreshed_file.manual_book_id == book_b.id
    assert (await db_session.get(Book, book_b.id)).is_owned is True


@pytest.mark.asyncio
async def test_fix_book_match_deletes_local_source_with_series_and_irc_rows(db_session):
    from backend.app.models import BookSeries, IrcBulkDownloadBatch, IrcBulkDownloadItem, IrcSearchJob, Series

    author = Author(name="Some Author")
    db_session.add(author)
    await db_session.flush()
    local_source = Book(title="Local Copy", author_id=author.id, is_owned=True)
    target = Book(title="Real Book", author_id=author.id, hardcover_id=5, is_owned=False)
    series = Series(name="Some Series")
    db_session.add_all([local_source, target, series])
    await db_session.flush()
    batch = IrcBulkDownloadBatch(request_id="req-1", status="completed")
    db_session.add(batch)
    await db_session.flush()
    search_job = IrcSearchJob(
        book_id=local_source.id,
        query_text="q",
        normalized_query="q",
        status="completed",
        auto_download=False,
    )
    bulk_item = IrcBulkDownloadItem(batch_id=batch.id, book_id=local_source.id, position=0, status="completed")
    db_session.add_all([
        BookSeries(book_id=local_source.id, series_id=series.id, position=1),
        search_job,
        bulk_item,
    ])
    book_file = BookFile(
        book_id=local_source.id,
        file_path="Some Author/Real Book/Real Book.epub",
        file_name="Real Book.epub",
        file_format="epub",
    )
    db_session.add(book_file)
    await db_session.commit()

    response = await books_router.fix_book_match(
        local_source.id,
        BookFixMatchRequest(target_book_id=target.id, book_file_ids=[book_file.id]),
        db_session,
    )

    ids = (local_source.id, target.id, search_job.id, bulk_item.id)
    source_id, target_id, search_job_id, bulk_item_id = ids
    db_session.expire_all()
    assert response.status == "ok"
    assert await db_session.get(Book, source_id) is None
    assert (await db_session.get(IrcSearchJob, search_job_id)).book_id == target_id
    assert (await db_session.get(IrcBulkDownloadItem, bulk_item_id)).book_id == target_id
    remaining_links = (await db_session.execute(select(BookSeries))).scalars().all()
    assert remaining_links == []


@pytest.mark.asyncio
async def test_fix_book_match_copies_isbn_and_reopens_date_check(db_session):
    from datetime import datetime

    author = Author(name="Some Author")
    db_session.add(author)
    await db_session.flush()
    source = Book(title="Wrong", author_id=author.id, hardcover_id=1, is_owned=True)
    target = Book(
        title="Right",
        author_id=author.id,
        hardcover_id=2,
        google_id="_none",
        ol_edition_key="_none",
        publish_date_checked_at=datetime(2026, 1, 1),
    )
    db_session.add_all([source, target])
    await db_session.flush()
    book_file = BookFile(
        book_id=source.id,
        file_path="Some Author/Right/Right.epub",
        file_name="Right.epub",
        file_format="epub",
        opf_isbn="9780000000001",
    )
    db_session.add(book_file)
    await db_session.commit()

    await books_router.fix_book_match(
        source.id,
        BookFixMatchRequest(target_book_id=target.id, book_file_ids=[book_file.id]),
        db_session,
    )

    refreshed_target = await db_session.get(Book, target.id)
    assert refreshed_target.isbn == "9780000000001"
    assert refreshed_target.google_id is None
    assert refreshed_target.ol_edition_key is None
    assert refreshed_target.publish_date_checked_at is None


@pytest.mark.asyncio
async def test_fix_book_match_does_not_pin_already_visible_target(db_session):
    author = Author(name="Some Author")
    db_session.add(author)
    await db_session.flush()
    source = Book(title="Wrong", author_id=author.id, hardcover_id=1, is_owned=True)
    target = Book(title="Right", author_id=author.id, hardcover_id=2, hardcover_isbn_13="9780306406157")
    db_session.add_all([source, target])
    await db_session.flush()
    book_file = BookFile(
        book_id=source.id,
        file_path="Some Author/Right/Right.epub",
        file_name="Right.epub",
        file_format="epub",
    )
    db_session.add(book_file)
    await db_session.commit()

    await books_router.fix_book_match(
        source.id,
        BookFixMatchRequest(target_book_id=target.id, book_file_ids=[book_file.id]),
        db_session,
    )

    assert (await db_session.get(Book, target.id)).manual_visibility is None
