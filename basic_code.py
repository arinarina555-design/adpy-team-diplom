from __future__ import annotations

import os
import re
import sys
import time
import traceback
from dataclasses import dataclass, field
from datetime import date
from random import randrange
from config import *

import requests
import vk_api
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import selectinload
from vk_api.keyboard import VkKeyboard, VkKeyboardColor
from vk_api.longpoll import VkEventType, VkLongPoll

from models import (
    DEFAULT_DB_URL,
    BlackList,
    BotUser,
    Favourite,
    Photo,
    SearchPreference,
    User,
    init_db,
    make_engine,
    make_session_factory,
)

COUNTRY_ID = int(os.getenv("VK_COUNTRY_ID", "1"))  # 1 — Россия
AGE_DELTA = 2  # диапазон по умолчанию: возраст ± AGE_DELTA
BATCH = 50

BTN_NEXT = "➡ Следующий"
BTN_FAV = "⭐ В избранное"
BTN_BLOCK = "🚫 В чёрный список"
BTN_LIST = "📋 Избранное"
BTN_SETTINGS = "⚙ Параметры"

AGE_QUESTION = "Людей какого возраста искать? Напишите диапазон, например: 25-30"


# ============================================================ VK API через requests (токен пользователя)
class VkError(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(f"VK API error {code}: {msg}")
        self.code = code


class VkClient:
    """Запросы к VK API, которым нужен токен пользователя: поиск людей, фото, данные профиля."""

    URL = "https://api.vk.com/method/"
    VERSION = "5.199"

    def __init__(self, token: str):
        self.token = token
        self._last = 0.0

    def call(self, method: str, **params):
        wait = 0.34 - (time.time() - self._last)  # лимит VK ~3 запроса/сек
        if wait > 0:
            time.sleep(wait)
        params.update(access_token=self.token, v=self.VERSION)
        data = requests.post(self.URL + method, data=params, timeout=20).json()
        self._last = time.time()
        if "error" in data:
            err = data["error"]
            raise VkError(err.get("error_code", 0), err.get("error_msg", ""))
        return data["response"]

    def get_user(self, user_ref) -> dict:
        res = self.call("users.get", user_ids=user_ref, fields="bdate,sex,city,screen_name")
        if not res:
            raise ValueError("Пользователь не найден")
        return res[0]

    def find_city(self, title: str) -> dict | None:
        res = self.call("database.getCities", country_id=COUNTRY_ID, q=title, count=1)
        items = res.get("items", [])
        return items[0] if items else None

    def search(self, sex: int, city_id: int, age_from: int, age_to: int, offset: int) -> list[dict]:
        return self.call(
            "users.search",
            sex=sex,
            city=city_id,
            age_from=age_from,
            age_to=age_to,
            has_photo=1,
            count=BATCH,
            offset=offset,
            fields="bdate,sex,city",
        ).get("items", [])

    def top_photos(self, owner_id: int, n: int = 3) -> list[dict]:
        """n самых популярных (по лайкам) фото из профильного альбома."""
        try:
            res = self.call("photos.get", owner_id=owner_id, album_id="profile", extended=1, count=200)
        except VkError as e:
            if e.code in (15, 30, 200):  # профиль закрыт / нет доступа
                return []
            raise
        items = sorted(res["items"], key=lambda p: p.get("likes", {}).get("count", 0), reverse=True)
        photos = []
        for p in items[:n]:
            best = max(p["sizes"], key=lambda s: s.get("width", 0) * s.get("height", 0))
            photos.append(
                {
                    "photo_id": p["id"],
                    "url": best["url"],
                    "attachment": f"photo{p['owner_id']}_{p['id']}",
                    "likes": p.get("likes", {}).get("count", 0),
                }
            )
        return photos


def parse_bdate(bdate: str | None) -> date | None:
    """'D.M.YYYY' -> date; без года рождения вернёт None."""
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", bdate or "")
    if not m:
        return None
    d, mo, y = map(int, m.groups())
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def age_from_date(born: date | None) -> int | None:
    if not born:
        return None
    today = date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


# ============================================================ Логика + БД
@dataclass
class Card:
    vk_id: int
    name: str
    url: str
    photos: list[dict] = field(default_factory=list)

    def text(self) -> str:
        return f"{self.name}\n{self.url}"

    @property
    def attachment(self) -> str:
        return ",".join(p["attachment"] for p in self.photos)


@dataclass
class Profile:
    """Пользователь бота + его параметры поиска (search_preferences)."""

    vk_id: int
    first_name: str
    sex: int  # кого ищем
    age_from: int | None
    age_to: int | None
    city_id: int | None
    city_name: str | None


@dataclass
class SearchState:
    queue: list[dict] = field(default_factory=list)
    offset: int = 0
    exhausted: bool = False
    seen: set[int] = field(default_factory=set)  # уже показанные в этой сессии


def _user_from_vk(info: dict) -> User:
    city = info.get("city") or {}
    return User(
        vk_id=info["id"],
        first_name=info.get("first_name", ""),
        last_name=info.get("last_name", ""),
        sex=info.get("sex", 0),
        birth_date=parse_bdate(info.get("bdate")),
        city_id=city.get("id"),
        city_name=city.get("title"),
        profile_url=f"https://vk.com/id{info['id']}",
        is_closed=bool(info.get("is_closed", False)),
    )


def _user_to_card(u: User) -> Card:
    photos = sorted(u.photos, key=lambda p: p.likes_count, reverse=True)[:3]
    return Card(
        vk_id=u.vk_id,
        name=f"{u.first_name} {u.last_name}",
        url=u.profile_url,
        photos=[{"url": p.url, "attachment": p.attachment, "likes": p.likes_count} for p in photos],
    )


class Matchmaker:
    """Связывает VK API и базу данных."""

    def __init__(self, vk: VkClient, session_factory):
        self.vk = vk
        self.Session = session_factory
        self.states: dict[int, SearchState] = {}

    # --- пользователь бота и его параметры поиска
    def _profile(self, s, vk_id: int) -> Profile:
        u, p = s.get(User, vk_id), s.get(SearchPreference, vk_id)
        return Profile(
            vk_id=vk_id,
            first_name=u.first_name,
            sex=p.sex,
            age_from=p.age_from,
            age_to=p.age_to,
            city_id=p.city_id,
            city_name=u.city_name if u.city_id == p.city_id else None,
        )

    def register(self, user_ref) -> Profile:
        info = self.vk.get_user(user_ref)
        with self.Session() as s:
            s.merge(_user_from_vk(info))
            s.flush()
            if s.get(BotUser, info["id"]) is None:
                s.add(BotUser(vk_id=info["id"]))
            if s.get(SearchPreference, info["id"]) is None:
                age = age_from_date(parse_bdate(info.get("bdate")))
                s.add(
                    SearchPreference(
                        user_vk_id=info["id"],
                        sex={1: 2, 2: 1}.get(info.get("sex", 0), 0),  # по умолчанию — противоположный пол
                        age_from=max(14, age - AGE_DELTA) if age else None,
                        age_to=age + AGE_DELTA if age else None,
                        city_id=(info.get("city") or {}).get("id"),
                    )
                )
            s.commit()
            return self._profile(s, info["id"])

    def update_preferences(
            self,
            vk_id: int,
            age: int | None = None,
            age_from: int | None = None,
            age_to: int | None = None,
            city_title: str | None = None,
            sex: int | None = None,
    ) -> Profile:
        city = None
        if city_title:
            city = self.vk.find_city(city_title)
            if not city:
                raise ValueError("Город не найден")
        if age is not None:
            age_from, age_to = max(14, age - AGE_DELTA), age + AGE_DELTA
        if age_from is not None and age_to is not None and age_from > age_to:
            raise ValueError("«Возраст от» больше «возраст до»")
        with self.Session() as s:
            p, u = s.get(SearchPreference, vk_id), s.get(User, vk_id)
            if age_from is not None:
                p.age_from = age_from
            if age_to is not None:
                p.age_to = age_to
            if sex is not None:
                p.sex = sex
            if city:
                p.city_id = city["id"]
                if u.city_id is None:  # свой город в ВК не указан — запоминаем введённый
                    u.city_id, u.city_name = city["id"], city["title"]
            s.commit()
            profile = self._profile(s, vk_id)
        self.states.pop(vk_id, None)  # параметры поиска изменились
        return profile

    # --- поиск
    def next_card(self, profile: Profile) -> Card | None:
        st = self.states.setdefault(profile.vk_id, SearchState())
        with self.Session() as s:
            excluded = set(s.scalars(select(BlackList.blocked_vk_id).where(BlackList.user_vk_id == profile.vk_id)))
            excluded |= set(s.scalars(select(Favourite.favourite_vk_id).where(Favourite.user_vk_id == profile.vk_id)))
        excluded |= st.seen | {profile.vk_id}

        failures = 0
        while True:
            if not st.queue:
                if st.exhausted:
                    return None
                batch = self.vk.search(profile.sex, profile.city_id, profile.age_from, profile.age_to, st.offset)
                st.offset += BATCH
                if len(batch) < BATCH or st.offset >= 1000:  # лимит users.search — 1000 результатов
                    st.exhausted = True
                st.queue = [
                    u
                    for u in batch
                    if u["id"] not in excluded and (not u.get("is_closed") or u.get("can_access_closed"))
                ]
                continue

            person = st.queue.pop(0)
            st.seen.add(person["id"])
            try:
                photos = self.vk.top_photos(person["id"])
                if not photos:
                    continue
                return self._save_candidate(person, photos)
            except (VkError, SQLAlchemyError):
                # проблемный профиль не должен ломать диалог: пишем причину в консоль и берём следующего
                print(f"Пропускаю id{person['id']}:")
                traceback.print_exc()
                failures += 1
                if failures >= 5:  # если падает всё подряд — это не профиль, а настройки/БД
                    raise

    def _save_candidate(self, person: dict, photos: list[dict]) -> Card:
        with self.Session() as s:
            s.merge(_user_from_vk(person))
            s.flush()
            s.execute(delete(Photo).where(Photo.owner_vk_id == person["id"]))  # обновляем набор фото
            s.add_all(
                Photo(
                    photo_id=p["photo_id"],
                    owner_vk_id=person["id"],
                    url=p["url"],
                    likes_count=p["likes"],
                    source="profile",
                )
                for p in photos
            )
            s.commit()
            u = s.get(User, person["id"])
            return Card(
                vk_id=u.vk_id,
                name=f"{u.first_name} {u.last_name}",
                url=u.profile_url,
                photos=[{"url": p["url"], "attachment": p["attachment"], "likes": p["likes"]} for p in photos],
            )

    # --- избранное и чёрный список
    def add_favourite(self, profile: Profile, person_vk_id: int) -> bool:
        with self.Session() as s:
            if s.get(Favourite, (profile.vk_id, person_vk_id)):
                return False
            s.add(Favourite(user_vk_id=profile.vk_id, favourite_vk_id=person_vk_id))
            s.commit()
            return True

    def add_blacklist(self, profile: Profile, person_vk_id: int) -> bool:
        with self.Session() as s:
            if s.get(BlackList, (profile.vk_id, person_vk_id)):
                return False
            s.add(BlackList(user_vk_id=profile.vk_id, blocked_vk_id=person_vk_id))
            fav = s.get(Favourite, (profile.vk_id, person_vk_id))
            if fav:
                s.delete(fav)
            s.commit()
            return True

    def list_favourites(self, profile: Profile) -> list[Card]:
        with self.Session() as s:
            users = s.scalars(
                select(User)
                .join(Favourite, Favourite.favourite_vk_id == User.vk_id)
                .where(Favourite.user_vk_id == profile.vk_id)
                .options(selectinload(User.photos))
                .order_by(Favourite.added_at)
            ).all()
            return [_user_to_card(u) for u in users]


def parse_command(text: str) -> str | None:
    t = (text or "").strip().lower()
    if "параметр" in t or "настро" in t:
        return "settings"
    if "чёрн" in t or "черн" in t:
        return "block"
    if "в избранное" in t or "добавить" in t:
        return "fav"
    if "избранн" in t or "список" in t:
        return "list"
    if "следующ" in t or "дальше" in t or t == "next":
        return "next"
    if t in {"начать", "start", "/start", "привет"}:
        return "start"
    return None


def parse_age_range(text: str) -> tuple[int, int] | None:
    """'25-30', 'от 25 до 30', '25' -> (25, 30) / (25, 25); неверный ввод -> None."""
    m = re.fullmatch(r"\D*(\d{1,2})(?:\D+(\d{1,2}))?\D*", (text or "").strip())
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2) or a)
    if a > b:
        a, b = b, a
    return (a, b) if 14 <= a <= b <= 99 else None


# ============================================================ Бот (на основе basic_code.py)
def make_keyboard() -> str:
    kb = VkKeyboard(one_time=False)
    kb.add_button(BTN_NEXT, color=VkKeyboardColor.PRIMARY)
    kb.add_button(BTN_FAV, color=VkKeyboardColor.POSITIVE)
    kb.add_line()
    kb.add_button(BTN_BLOCK, color=VkKeyboardColor.NEGATIVE)
    kb.add_button(BTN_LIST, color=VkKeyboardColor.SECONDARY)
    kb.add_line()
    kb.add_button(BTN_SETTINGS, color=VkKeyboardColor.SECONDARY)
    return kb.get_keyboard()


class Bot:
    def __init__(self, group_token: str, svc: Matchmaker):
        self.vk = vk_api.VkApi(token=group_token)
        self.longpoll = VkLongPoll(self.vk)
        self.keyboard = make_keyboard()
        self.svc = svc
        self.profiles: dict[int, Profile] = {}
        self.current: dict[int, Card] = {}
        self.pending: dict[int, str] = {}  # на каком вопросе анкеты пользователь: "age" или "city"

    def write_msg(self, user_id, message, attachment=None):
        params = {
            "user_id": user_id,
            "message": message,
            "random_id": randrange(10**7),
            "keyboard": self.keyboard,
        }
        if attachment:
            params["attachment"] = attachment
        self.vk.method("messages.send", params)

    def send_card(self, user_id, card: Card):
        """Имя, ссылка и 3 фото attachment-ами; если ВК не принял фото — отправим ссылки на них."""
        try:
            self.write_msg(user_id, card.text(), card.attachment)
        except vk_api.ApiError:
            links = "\n".join(p["url"] for p in card.photos)
            self.write_msg(user_id, f"{card.text()}\n{links}")

    def show_next(self, uid: int):
        card = self.svc.next_card(self.profiles[uid])
        if card is None:
            self.current.pop(uid, None)
            return self.write_msg(uid, "Подходящие люди закончились 😔")
        self.current[uid] = card
        self.send_card(uid, card)

    def handle(self, uid: int, text: str):
        text = (text or "").strip()
        cmd = parse_command(text)

        first = uid not in self.profiles
        if first:
            self.profiles[uid] = self.svc.register(uid)
        profile = self.profiles[uid]
        # --- анкета: диапазон возраста, затем город
        if first:
            self.pending[uid] = "age"
            return self.write_msg(
                uid, f"Привет, {profile.first_name}! Я помогу найти людей для знакомства 💬\n\n{AGE_QUESTION}"
            )
        if cmd == "settings":
            self.pending[uid] = "age"
            return self.write_msg(uid, AGE_QUESTION)

        step = self.pending.get(uid)
        if step == "age":
            age_range = parse_age_range(text)
            if not age_range:
                return self.write_msg(uid, "Возраст не понятен. Напишите диапазон, например: 25-30")
            profile = self.profiles[uid] = self.svc.update_preferences(
                uid, age_from=age_range[0], age_to=age_range[1]
            )
            self.pending[uid] = "city"
            question = "В каком городе искать?"
            if profile.city_name:
                question += f" Напишите название или «мой» — тогда буду искать в городе {profile.city_name}."
            return self.write_msg(uid, question)
        if step == "city":
            title = profile.city_name if text.lower() in {"мой", "мой город", "тот же"} and profile.city_name else text
            try:
                profile = self.profiles[uid] = self.svc.update_preferences(uid, city_title=title)
            except ValueError:
                return self.write_msg(uid, "Город не найден, попробуйте ещё раз.")
            self.pending.pop(uid)
            self.write_msg(uid, f"Отлично! Ищу людей {profile.age_from}–{profile.age_to} лет, город: {title} 🔎")
            return self.show_next(uid)

        card = self.current.get(uid)
        if cmd in ("next", "start"):
            if cmd == "start":
                self.write_msg(uid, f"Привет, {profile.first_name}!")
            self.show_next(uid)
        elif cmd == "fav":
            if not card:
                self.write_msg(uid, "Сначала нажмите «Следующий».")
            elif self.svc.add_favourite(profile, card.vk_id):
                self.write_msg(uid, f"{card.name} добавлен(а) в избранное ⭐")
            else:
                self.write_msg(uid, "Этот человек уже в избранном.")
        elif cmd == "block":
            if not card:
                self.write_msg(uid, "Сначала нажмите «Следующий».")
            else:
                self.svc.add_blacklist(profile, card.vk_id)
                self.write_msg(uid, f"{card.name} в чёрном списке, больше не покажу 🚫")
                self.show_next(uid)
        elif cmd == "list":
            favs = self.svc.list_favourites(profile)
            if not favs:
                return self.write_msg(uid, "Избранное пока пусто.")
            self.write_msg(uid, f"В избранном: {len(favs)}")
            for c in favs:
                self.send_card(uid, c)
        else:
            self.write_msg(uid, "Ответ не понятен... Нажмите кнопку или напишите: «Следующий», «В избранное», «В чёрный список», «Избранное», «Параметры».")

    def run(self):
        print("Бот запущен")
        for event in self.longpoll.listen():
            if event.type == VkEventType.MESSAGE_NEW and event.to_me:
                try:
                    self.handle(event.user_id, event.text)
                except Exception as e:  # noqa: BLE001
                    print("Ошибка обработки сообщения:", repr(e))
                    traceback.print_exc()
                    self.write_msg(event.user_id, "Что-то пошло не так, попробуйте ещё раз чуть позже.")


def main():
    group_token = VK_GROUP_TOKEN
    user_token = VK_USER_TOKEN
    db_url = DATABASE_URL

    try:
        engine = make_engine(db_url)
        init_db(engine)
    except ModuleNotFoundError as e:
        sys.exit(f"Не хватает драйвера PostgreSQL ({e.name}). Установите: pip install psycopg2-binary")
    except OperationalError as e:
        sys.exit(
            "Не удалось подключиться к PostgreSQL. Проверьте, что сервер запущен, база создана, "
            f"а DATABASE_URL верный.\n{e.orig}"
        )

    svc = Matchmaker(VkClient(user_token), make_session_factory(engine))
    Bot(group_token, svc).run()


if __name__ == "__main__":
    main()
