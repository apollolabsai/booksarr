from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models import Book, IrcBulkDownloadItem, IrcDownloadJob, IrcSearchJob


async def delete_book_moving_references(db: AsyncSession, book: Book, replacement_book_id: int) -> None:
    """Delete a local book whose files have all moved to `replacement_book_id`.

    Rows that must keep pointing at a book (IRC searches, downloads and bulk
    items) follow the files to the replacement book so their history survives.
    The book's own series links are removed; the replacement has its own.
    """
    for model in (IrcSearchJob, IrcDownloadJob, IrcBulkDownloadItem):
        await db.execute(
            update(model)
            .where(model.book_id == book.id)
            .values(book_id=replacement_book_id)
            .execution_options(synchronize_session="fetch")
        )
    for link in list(book.book_series):
        await db.delete(link)
    book.book_series.clear()
    await db.delete(book)
