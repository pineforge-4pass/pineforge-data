"""CSV cells and the names used for prices, volume and time."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

SPACE = " \t\n\r\v\f\xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(
    chr(code) for code in range(0x2000, 0x200B)
)
PRICES = ("open", "high", "low", "close")
SEPARATORS = (",", ";", "\t", "|")


def split_cells(text: str, separator: str) -> list[str] | None:
    """Return None if the next physical line belongs to the last cell."""
    if "\"" not in text:
        return text.split(separator)
    cells: list[str] = []
    start = opened = 0
    while True:
        prefix = ""
        if text.startswith("\"", start):
            start += 1
            end = start
            while True:
                end = text.find("\"", end)
                if end < 0:
                    return None
                if not text.startswith("\"", end + 1):
                    break
                end += 2
            prefix = text[start:end].replace("\"\"", "\"")
            opened, start = start - 1, end + 1
        end = text.find(separator, start)
        behind = text[start:] if end == -1 else text[start:end]
        if prefix and behind.strip(SPACE):  # "7"50 isn't 750. Keep it as it stands.
            prefix, behind = "", text[opened:start] + behind
        cells.append(prefix + behind)
        if end == -1:
            return cells
        start = end + 1


def cell(cells: list[str], index: int) -> str:
    return cells[index] if 0 <= index < len(cells) else ""


_SKIP = str.maketrans("", "", SPACE + "_-.<>()[]\"\x27\uff08\uff09")


def plain(name: str) -> str:
    return name.lower().translate(_SKIP)


_ALIAS = {
    "open": "priceopen openprice o 開 開盤 開盤價 开 开盘 开盘价 始値",
    "high": "pricehigh highprice h 高 最高 最高價 最高价 高値",
    "low": "pricelow lowprice l 低 最低 最低價 最低价 安値",
    "close": "priceclose closeprice c 收 收盤 收盤價 收盘 收盘价 終値",
    "volume": (
        "v vol totalvolume volumebase basevolume tickvol tickvolume realvolume "
        "成交量 交易量 總量 总量 總成交量 总成交量 成交股數 成交股数 成交口數 成交張數 出来高"
    ),
}
_LAST = {"price", "latest", "lastprice", "last", "close/last"}
_VOLUME = re.compile(r"volume(?!avg|average|mean|[sew]?ma[0-9]*\Z)[a-z0-9$/]+")
_TIME = {
    "time", "date", "timestamp", "t", "ts", "dt", "d", "datetime", "dateandtime", "timestampms",
    "opentimestamp", "openat", "opendate", "opentime", "opentimeutc", "start", "startdate",
    "starttime", "begin", "begintime", "bartime", "bardate", "candletime", "candlebegintime",
    "localdate", "localtime", "gmtdate", "gmttime", "utc", "utctime", "utcdate", "timeutc",
    "dateutc", "timestamputc", "datetimeutc", "unix", "unixtime", "unixtimestamp", "epoch",
    "epochtime", "tradedate", "tradetime", "tradingdate", "tradingday", "yyyymmdd", "dtyyyymmdd",
    "日期", "時間", "时间", "日期時間", "日期时间", "時間戳記", "時間戳", "时间戳", "交易日",
    "交易日期", "交易時間", "交易时间", "成交日期", "成交時間", "成交时间", "開盤時間",
    "开盘时间", "開始時間", "开始时间", "日付", "日時", "時刻",
}
_END = re.compile(
    r"(close|closing|last|end)(time|date|timestamp|at)|(收盤|收盘|結束|结束)(時間|时间)"
)
_OFFSET = re.compile(
    rf"(?:^|time|timestamp|date|[^a-z])(?:gmt|utc)[{SPACE}]*"
    rf"(?:([+-])[{SPACE}]*([0-9]{{1,2}})(?::?([0-9]{{2}}))?)?",
    re.I | re.ASCII,
)


def is_end(name: str) -> bool:
    return _END.fullmatch(plain(name)) is not None


def is_beginning(name: str) -> bool:
    return plain(name) in {
        "opentime", "openat", "opendate", "opentimestamp", "opentimeutc", "start", "startdate",
        "starttime", "begin", "begintime", "candlebegintime", "開盤時間", "开盘时间", "開始時間",
        "开始时间",
    }


def is_clock(name: str) -> bool:
    return plain(name) in {"time", "時間", "时间", "交易時間", "交易时间", "成交時間", "成交时间"}


def zone(name: str) -> int | None:
    """The offset that a heading names. One that can't be read whole is none."""
    name = name.replace("\u2212", "-").replace("\u2013", "-")
    match = _OFFSET.search(name)
    if match is None or re.match(rf"[{SPACE}]*[+-]|[0-9:.]", name[match.end():]):
        return None
    hours, minutes = int(match[2] or 0), int(match[3] or 0)
    if hours > 14 or minutes > 59:
        return None
    return (hours * 60 + minutes) * (-60_000 if match[1] == "-" else 60_000)


def missing(names: list[str], marked: bool) -> str | None:
    """First name that a run on the original file would not find."""
    exact = names.copy()
    if marked and exact:
        exact[0] = "\ufeff" + exact[0]
    stamp = "timestamp"
    if stamp not in exact and "time" in names:
        exact = [name.lower() for name in names]
        stamp = "time"
    return next((role for role in (*PRICES, stamp) if role not in exact), None)


@dataclass(slots=True)
class Header:
    separator: str
    names: list[str]
    matches: dict[str, list[int]]
    times: list[int]

    @property
    def score(self) -> int:
        return sum(bool(self.matches[role]) for role in PRICES)


def header(names: list[str], separator: str) -> Header:
    """Prefer exact names over normalized names, then try the alternatives."""
    lower = [name.strip(SPACE).lower() for name in names]
    compact = [plain(name) for name in names]
    matches: dict[str, list[int]] = {}
    for role, aliases in _ALIAS.items():
        for spellings in (names, lower, compact):
            places = [pos for pos, name in enumerate(spellings) if name == role]
            if places:
                break
        if not places:
            group = aliases.split()
            places = [pos for pos, name in enumerate(compact) if name in group]
        if not places and role == "close":
            places = [pos for pos, name in enumerate(compact) if name in _LAST]
        if not places and role == "volume":
            places = [pos for pos, name in enumerate(compact) if _VOLUME.fullmatch(name)]
        matches[role] = places
    priority = [
        (names, "timestamp"), (names, "time"), (lower, "timestamp"), (lower, "time"),
        (lower, "date"),
    ]
    times = [pos for seq, key in priority for pos, name in enumerate(seq) if name == key]
    times.extend(pos for pos, name in enumerate(compact) if name in _TIME)
    if not times:
        times.extend(pos for pos, name in enumerate(names) if is_end(name))
    return Header(separator, names, matches, list(dict.fromkeys(times)))


def best_header(text: str) -> Header | None:
    best = None
    score = 0
    for separator in SEPARATORS:
        cells = split_cells(text, separator)
        if cells:
            found = header(cells, separator)
            if found.score > score:
                best, score = found, found.score
                if score == len(PRICES):
                    break
    return best


def chosen(
    told: Mapping[str, object], names: list[str] | None, length: int
) -> dict[str, int]:
    columns = told.get("columns")
    result: dict[str, int] = {}
    if isinstance(columns, Mapping):
        for role, choice in columns.items():
            if choice is None:
                result[role] = -1
            elif isinstance(choice, int) and 0 <= choice < length:
                result[role] = choice
            elif isinstance(choice, str) and names:
                if choice in names:
                    pos = names.index(choice)
                else:
                    target = plain(choice)
                    pos = next((num for num, name in enumerate(names) if plain(name) == target), -1)
                if 0 <= pos < length:
                    result[role] = pos
    return result


@dataclass(slots=True)
class Layout:
    separator: str
    names: list[str] | None
    line: int
    prices: dict[str, int]
    volume: int
    times: list[int]
    guessed: bool = False
    alternatives: dict[str, list[int]] = field(default_factory=dict)
    volumes: list[int] = field(default_factory=list)
    width: int = 0

    def numeric(self) -> list[int]:
        return [*self.prices.values(), *(self.volumes or [self.volume])]


def named_layout(found: Header, line: int, told: Mapping[str, object]) -> Layout:
    """A choice among duplicate prices also selects the corresponding other columns."""
    names, matches = found.names, found.matches
    selected = chosen(told, names, len(names))
    choice = any(role in selected and len(matches[role]) > 1 for role in PRICES)
    group = max(
        (matches[role].index(selected[role]) for role in PRICES
         if selected.get(role) in matches[role]),
        default=0,
    )
    prices: dict[str, int] = {}
    for role in PRICES:
        candidates = matches[role]
        pick = group if group < len(candidates) else 0
        prices[role] = selected.get(role, candidates[pick] if candidates else -1)
    alternatives = {
        role: matches[role] for role in ("close", "open", "high", "low")
        if not choice and len(matches[role]) > 1
    }
    volumes = matches["volume"]
    volume = selected.get("volume")
    if volume is None and choice and group < len(volumes):
        volume = volumes[group]
    possible = volumes if volume is None and len(volumes) > 1 else []
    if volume is None:
        volume = volumes[0] if volumes else -1
    return Layout(found.separator, names, line, prices, volume, found.times,
                  alternatives=alternatives, volumes=possible, width=len(names))
