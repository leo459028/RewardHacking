from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings

engine = None
SessionLocal: async_sessionmaker[AsyncSession] | None = None


def init_engine(settings: Settings):
    global engine, SessionLocal
    # hide_parameters (v1.6.6 D13): SQLAlchemy leaves the statement's values out of its error texts. The server's own
    # DETAIL line can still quote a row, so the text of a database error does not belong in an answer or a log.
    engine = create_async_engine(settings.postgres_dsn, echo=False, pool_pre_ping=True, hide_parameters=True)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    return engine


async def close_engine() -> None:
    if engine is not None:
        await engine.dispose()


async def get_session() -> AsyncSession:
    if SessionLocal is None:
        raise RuntimeError("SessionLocal is not initialized")
    async with SessionLocal() as session:
        yield session
