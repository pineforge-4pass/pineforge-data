# Check a price file

`pineforge-check` reads your file and reports what might affect a backtest. It never
changes the file, fills a gap or removes a bar. The check runs on your computer.

It comes with the package. With Python 3.11 or newer:

```console
pip install pineforge-data
```

Then name your file:

```console
pineforge-check prices.csv
pineforge-check prices.csv --json
```

The first command prints a summary and examples with line numbers. The second prints
the same report as JSON (`price-check/1`), with up to 20 places for each finding.

On Linux (x86_64 and ARM, glibc 2.28 or newer), macOS and Windows (x86_64) a compiled part
reads the file. On one processor of a rented Linux server it took about a second for a million
rows and 5 to 16 seconds for ten million, the longer times while other programs were running,
in some 30 megabytes of memory. From some 130,000 rows on it also writes a temporary file,
about 560 megabytes for ten million rows and up to 1.9 gigabytes if they are out of order,
which is gone when the check ends. Where there is no room for that file, the check goes on in
memory.

On other systems the check runs in Python and gives the same answers: a hundred thousand rows
take a few seconds, a million up to a minute, ten million up to ten minutes and half a gigabyte
of memory.

To read standard input instead of opening a file, use:

```console
pineforge-check -
```

## Is a gap inside trading hours?

Without trading hours, a long pause might just be a weekend. The time zone and
session let the check distinguish a break in trading from a gap during a session.
The smallest price step (`mintick`) lets it check the prices too.

```console
pineforge-check prices.csv --timezone America/New_York --session 0930-1600:23456 --mintick 0.01
```

Here is the output for an example file of invented hourly bars:

```text
18 bars of 60 minutes, from 3 March 2025 14:30 to 5 March 2025 20:30 UTC. The file can be run; 1 thing to look at.
look: Inside the trading hours 3 of 21 bars aren't there. Either nobody traded or the file has a hole.
  line 11: 4 March 2025 16:30 to 4 March 2025 17:30 UTC, 2 bars
  line 14: 5 March 2025 14:30 UTC, 1 bar
```

Line 11 is the first row **after** the two missing openings. A minute without a
trade may have no bar at all. A whole day without bars may be a holiday. A print
at the closing bell can belong to the day, and a short holiday session can be real.
None of these is a reason to change a file by itself.

A file in which nothing was found gets one more line, which says what that means:

```text
28 bars of 60 minutes, from 6 March 2025 14:30 to 11 March 2025 19:30 UTC. Nothing was found.
These checks look for holes, times that run hours off, bars twice or out of order, impossible prices, splits, single prices far from their neighbours and a volume that changes its unit. They can't know whether a price is right, which market the file is from or, where nothing in the file shows it, whether a time is a bar's opening or its end.
```

## Say which market it is

`--timezone` is the clock of the market and `--session` its hours on that clock.
`0930-1600:23456` means 09:30 to 16:00, Monday to Friday. `24x7` means every day,
all day. Name the clock by its place, such as `America/New_York`: `EST` is New York's
winter time and stays so in summer.

- Always name the weekdays, from 1 for Sunday to 7 for Saturday. Without them the
  hours mean Monday to Friday, here and in a backtest. A Saturday or Sunday that your
  file has inside these hours counts as a trading day in a backtest; this check names
  its bars as outside the hours.
- A single stretch over midnight belongs to the day on which it ends:
  `1700-1600:23456` opens on Sunday evening for Monday. In hours of several stretches,
  such as `1500-0500,0845-1345:23456`, the night begins on the day that is named. If it
  belongs to the day after, as with corn in Chicago, put an F behind its beginning:
  `1900F-0745,0830-1320:23456` opens on Sunday evening for Monday. TradingView and the
  Docker image join such hours with a U, `1900-0745U0830-1320:23456`. The check doesn't
  read that form yet: write the comma and the F here.
- `--holidays 20250101,20250704` names days off, year first.

A small file can hold these facts together, here `facts.json`:

```json
{"timezone": "America/New_York", "session": "0930-1600:23456", "mintick": 0.01}
```

```console
pineforge-check prices.csv --facts facts.json
pineforge-check prices.csv --facts facts.json --json
```

In such a file, `session_holidays` is the list of days off, and
`"session_corrections": [[20241129, "0930-1300"]]` names days with other hours, here an
early close. The `market.json` that
[the Docker image reads](https://github.com/pineforge-4pass/pineforge-release#say-which-market-it-is)
works here, too, but for hours with a U. What a check has no use for is passed over, and
names that it doesn't know are printed, so a slip shows. Of a market profile the check
reads `syminfo` alone; the names of its other parts are printed.

## How to read a report

The verdict is the most serious grade found, or `clean` if there are only notes
or no findings. The command exits with **0** for `clean` or `look`, **1** for
`wrong` or `stop`, and **2** for a command error such as a missing file.

- **stop**: the file cannot be used as it stands. A `question` means the reader
  needs an answer; the last line of the text report shows the choices.
- **wrong**: the file can run, but the result is likely to be wrong.
- **look**: the file can run, but the check cannot decide what happened.
- **note**: information about the file or how it was read.

`not_checked` explains what could not be checked. A clean report is not proof
that the prices are correct or that the file covers the requested period.

"Can run" speaks of the bars, not of the form of the file. The check reads more
forms than a backtest does:

- `pineforge-backtest --provider csv` takes a comma-separated file with a header row
  and with times that are numbers or ISO text. The columns can have names of your own
  ([CSV](providers/csv.md)).
- The Docker image and `pineforge-live` take a file with the header
  `timestamp,open,high,low,close,volume` and times in milliseconds since 1970. They also
  take TradingView's own export.

## Tell the check what the file doesn't say

Where the file leaves something open, the report asks or says so, and one of these
options answers. An answer is taken at its word: numbers or dates that don't fit it are
reported with their lines. If the file itself says something else, such as a time zone
beside each time, the command names the answer that it didn't use.

| Your file | Say |
|---|---|
| has times without a time zone | `--clock UTC` or `--clock America/New_York`. `--clock America/New_York+7` is New York's clock plus seven hours, which many MetaTrader servers show. |
| writes dates like 03/04/2025 | `--day-first` or `--month-first` |
| writes prices like 27,100 | `--decimal comma` if that is 27.1, `--decimal point` if it is 27100 |
| has columns with other names, or two that could be the close | `--column close=Settle` or `--column close=5`, once for each column. A date in a column of its own is `--column date=1`. |
| stamps its bars at their end | `--closing 60` for bars of 60 minutes. If the file has their beginning as well, in a column like `open_time`, leave the option out. |
| doesn't show how long a bar is | `--bar 240` for four hours, `--bar 30S` for 30 seconds, `--bar D`, `--bar W` or `--bar M`. Four-hour bars of a share need it if a day begins with a short one, at 09:30 and then 12:00. |
| stamps each day at a midnight | `--day-stamp beginning` if that midnight begins the day, `--day-stamp end` if it ends it. With `--day-stamp unknown` the date stays, and the report says that it is uncertain. A file that `pineforge-fetch` has written needs no answer. |
| leaves out a minute in which nobody traded | `--gaps no-trade`, if its source promises that. Gaps then become notes. |
| has prices that jump and come back, and you know that they are real | `--prices proven`. Such jumps then become notes. |
| was downloaded for a certain period | `--asked-from` and `--asked-to`, as milliseconds since 1970 (13 digits) or as a time with an offset, such as `2025-01-01T00:00:00Z`. The first bar asked for is included, the end is not. Without them the check can't tell whether a download stopped early. |

`--day-stamp end` uses the calendar day before that midnight, even on a weekend. A
column called `close_time` alone does not establish which day the bar describes.
Without an answer the check goes on as with `unknown` and puts the question at the top.
With `--json` the report stops at the question.

Milliseconds under the header `timestamp,open,high,low,close,volume` are taken as the
beginning of each day, unless the weekdays in the file say something else. The command
tells you so. `check_file` and `--json` read them in the same way, and their report doesn't
mention it. If such a file comes from elsewhere and its times mark the end of the day, say so
yourself: `--day-stamp end`, or `told={"day_stamp": "end"}` in Python.

The bars may stand oldest first or newest first, in a file of any length. Rows
without a volume may end at the close, if the whole file has none or if Excel left
the empty column out.

Times can be written like `2025-03-03 09:30`, `03/13/2025 09:30:00` or
`20250303 093000`, with or without an offset such as `-05:00`, or as seconds or
milliseconds since 1970.

## What it doesn't see

- A price that is wrong but looks like one. The same goes for another market's prices
  from the middle of the file on, unless they are a whole number of times higher or
  lower.
- Weeks dated on their Friday and months dated on their last day. They are taken for
  bars that begin on that day.
- A clock that is an hour off for some weeks in the middle of a file, as when Europe's
  change of the clock is used for a share in New York. It shows only as missing bars
  and as bars outside the hours.
- Points between thousands where no price has decimals: 23.412 is read as a little more
  than 23. If it means 23412, say `--decimal comma`. The report has a note on it.
- A day that was copied over another one.
- In a market that never closes, whether the clock runs hours off.

Prices around zero, such as the difference between two months of a future, can be
called jumps although they are none.

## From Python

`check_file` accepts the contents, not a path: text, bytes, or an iterable of
pieces. The following example reads the same file and market as above.

```python
from pineforge_data.price_check import check_file, report_text

facts = {"timezone": "America/New_York", "session": "0930-1600:23456", "mintick": 0.01}
with open("prices.csv", "rb") as stream:
    report = check_file(stream, facts=facts)
print(report_text(report))
```

`told` takes what the file doesn't say itself: `clock`, `closing`, `columns`, `day_first`,
`day_stamp` and `decimal`, such as `told={"clock": "UTC", "day_first": True}`. It counts
columns from 0, the command and the report from 1: `{"columns": {"close": 4}}` means the
same as `--column close=5`. `bar`, `gaps`, `prices` and `asked` stand beside `told`, as
`facts` does.

`report` is a dictionary. Its `data` gives the bar count, length, first and last
opening in UTC, and whether any volume was present. `findings` carries grades,
counts and examples. `more_places` counts places beyond those in the JSON report.
The report does not include the individual prices or volumes.

Later releases may add kinds and fields to `price-check/1`. A program that reads the
JSON should use what it knows and pass over the rest.

## Findings

These are the usual grades. The report gives the grade for your file, which can
depend on the market facts and on what the source has verified.

| Kind | Grade | Meaning |
|---|---|---|
| `not_text` | `stop` | The reader could not decode part of the file as text. Save it as UTF-8. |
| `packed` | `stop` | The file looks like an archive, workbook or other binary format. |
| `separator` | `stop` | The reader cannot tell where one column ends and the next starts. |
| `columns` | `stop` | A required time or price column is missing, or a row ends before the volume although others have one. |
| `question` | `stop` | More than one reading is possible and the reader needs a choice. |
| `empty` | `stop` | The file has no bars. |
| `quote` | `stop` | A quoted field has no closing quotation mark. |
| `line_too_long` | `stop` | A line exceeds the reader’s length limit. |
| `number` | `stop` | A price or volume cannot be read as a number. |
| `time_form` | `stop` | A time cannot be read. |
| `time_mixed` | `stop` | The time format changes within the file. |
| `time_rounded` | `stop` | A timestamp appears to have lost digits in a spreadsheet. |
| `time_day_number` | `stop` | A timestamp looks like a spreadsheet day number. |
| `time_zone_letters` | `stop` | A time zone abbreviation is ambiguous. |
| `time_skipped` | `stop` | The local clock skipped over a time in the file. |
| `time_range` | `stop` | A time falls outside 1970 through 2099. |
| `doubles` | `stop` | Two or more bars have the same opening time. |
| `times_back` | `stop` | A bar appears after a later bar. |
| `impossible_bar` | `stop` | The high and low do not contain both open and close. |
| `volume_negative` | `stop` | A bar has negative volume. |
| `cut_short` | `wrong` | Many openings are missing at a requested edge of the file. |
| `bar_size_changes` | `wrong` | The bar length changes partway through the file. |
| `closing_times` | `wrong` | The times fit the session better as closing times. |
| `other_time_zone` | `wrong` | Shifting the clock puts more bars inside the session. A wrong `--timezone` or `--session` looks the same. |
| `no_summer_time` | `wrong` | The times appear not to follow a seasonal clock change. |
| `zero_price` | `wrong` | A price is zero in a file with no negative prices. |
| `off_step` | `wrong` | Prices fall between the market’s price steps. Prices adjusted for dividends or splits do so, too. |
| `last_bar` | `look` | The newest daily bar may still be in progress. |
| `day_unclear` | `look` | A daily timestamp could mean the beginning or the end of the day. |
| `bar_size_unclear` | `look` | The opening times do not establish a bar length. |
| `missing_bars` | `look` | Some expected openings have no bar. |
| `empty_days` | `look` | A whole expected trading day has no bars. |
| `outside_hours` | `look` | Some bars lie outside the stated hours. |
| `odd_hour` | `look` | Daily bars share an unexpected time of day. |
| `jumps` | `look` | An unusually large price move quickly reverses. |
| `splits` | `look` | A lasting change by a whole ratio resembles a split. A change from pounds to pence looks the same. |
| `volume_unit` | `look` | A sustained change in daily volume suggests a change of units. |
| `still` | `look` | The price stays still for an unusually long stretch. |
| `dates_only` | `note` | The reader has dates but no opening times. |
| `days_moved` | `note` | The reader matched daily labels to the market opening. |
| `closings_moved` | `note` | The reader moved intraday closing times to openings. |
| `lines_skipped` | `note` | Lines with no prices were skipped. |
| `decimal_point` | `note` | The reader interpreted a point as the decimal sign. |
| `long_gaps` | `note` | Without trading hours a pause may just be a closure. |
| `no_volume` | `note` | Volume is unavailable for some or all bars. |
| `zero_volume` | `note` | Volume was reported as zero rather than left blank. |
