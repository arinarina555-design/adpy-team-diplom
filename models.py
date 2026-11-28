from __future__ import annotations

import os
import sys
from datetime import date, datetime
from config import *

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    create_engine,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

DEFAULT_DB_URL = DATABASE_URL


class Base(DeclarativeBase):
    pass


class User(Base):
    """Любой человек из ВКонтакте: и пользователь бота, и найденный кандидат."""

    __tablename__ = "users"

    vk_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    sex: Mapped[int] = mapped_column(SmallInteger, default=0)  # 1 — жен., 2 — муж., 0 — не указан
    birth_date: Mapped[date | None] = mapped_column(Date)  # None, если ВК скрыл дату/год
    city_id: Mapped[int | None] = mapped_column(Integer)
    city_name: Mapped[str | None] = mapped_column(String(100))
    profile_url: Mapped[str] = mapped_column(String(255))
    is_closed: Mapped[bool] = mapped_column(Boolean, default=False)

    photos: Mapped[list["Photo"]] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )


class BotUser(Base):
    """Пользователи, которые общаются с ботом (подмножество users)."""

    __tablename__ = "bot_users"

    vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    registrated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Favourite(Base):
    """Избранные: пользователь бота -> понравившийся человек."""

    __tablename__ = "favourites"

    user_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("bot_users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    favourite_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class BlackList(Base):
    """Чёрный список: этих людей бот больше не показывает."""

    __tablename__ = "black_list"

    user_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("bot_users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    blocked_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    added_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Photo(Base):
    """Популярные фотографии человека. photo_id в ВК уникален только внутри owner_vk_id,
    поэтому первичный ключ составной (photo_id, owner_vk_id)."""

    __tablename__ = "photos"

    photo_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    owner_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    url: Mapped[str] = mapped_column(String(500))
    likes_count: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(50), default="profile")  # альбом-источник

    owner: Mapped["User"] = relationship(back_populates="photos")

    @property
    def attachment(self) -> str:
        return f"photo{self.owner_vk_id}_{self.photo_id}"


class SearchPreference(Base):
    """Параметры поиска пользователя бота."""

    __tablename__ = "search_preferences"

    user_vk_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.vk_id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    age_from: Mapped[int | None] = mapped_column(SmallInteger)
    age_to: Mapped[int | None] = mapped_column(SmallInteger)
    sex: Mapped[int] = mapped_column(SmallInteger, default=0)  # кого ищем: 1 — жен., 2 — муж., 0 — всех
    city_id: Mapped[int | None] = mapped_column(Integer)


# ---------------------------------------------------------------- helpers
def make_engine(url: str | None = None):
    return create_engine(url or os.getenv("DATABASE_URL", DEFAULT_DB_URL), pool_pre_ping=True)


def make_session_factory(engine):
    return sessionmaker(bind=engine, expire_on_commit=False)


def init_db(engine) -> None:
    """Создаёт таблицы, если их ещё нет."""
    Base.metadata.create_all(engine)


def print_sql() -> None:
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable

    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        print(str(CreateTable(table).compile(dialect=dialect)).strip() + ";\n")
        for index in table.indexes:
            print(str(CreateIndex(index).compile(dialect=dialect)).strip() + ";")


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "sql"
    if action == "create":
        init_db(make_engine())
        print("Таблицы созданы.")
    else:
        print_sql()
