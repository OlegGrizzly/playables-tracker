import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tracker"))

import alerts  # noqa: E402
import build  # noqa: E402
import collect  # noqa: E402

GENRES = ["Simulation", "Arcade"]


def page(date: str, games: list[tuple]) -> str:
    """games: (id, name, plays, published YYYYMMDD, publisher)"""
    rows = [[n, p, i % 2, gid, f"https://img/{gid}", 0, 0, pub, 0, pubd]
            for i, (gid, n, p, pubd, pub) in enumerate(games)]
    return (f'<span class="tag">updated {date}</span><script>const DATA={json.dumps(rows)};\n'
            f"const GENRES={json.dumps(GENRES)};</script>")


def peers(n=60, day0=dt.date(2026, 11, 1)):
    # фон: n игр, опубликованных каждый день, с плеями ~ 1000/день жизни
    out = []
    for i in range(n):
        pub = day0 - dt.timedelta(days=i)
        out.append([f"P{i:03d}", f"Peer {i}", pub, f"Pub{i % 5}"])
    return out


class ParseTest(unittest.TestCase):
    def test_parse_catalog(self):
        html = page("2026-11-03", [("A", "Alpha", 1200, 20261101, "Studio")] * 600)
        date, games = collect.parse_catalog(html)
        self.assertEqual(date, "2026-11-03")
        self.assertEqual(games[0]["published"], "2026-11-01")
        self.assertEqual(games[0]["genre"], "Simulation")
        self.assertEqual(games[0]["publisher"], "Studio")

    def test_parse_added(self):
        html = ('<h2 class="shelf">Added Nov 3, 2026 <span>2 games</span></h2>'
                '<a href="/games/loop-pop/">x</a><a href="/games/opps/">y</a>'
                '<h2 class="shelf">Added Oct 30, 2026</h2><a href="/games/opps/">z</a>'
                '<a href="/games/unknown/">u</a><h2>FAQ</h2><a href="/games/faq-game/">f</a>')
        got = collect.parse_added(html, {"loop-pop": "L", "opps": "O", "faq-game": "F"})
        self.assertEqual(got, {"L": "2026-11-03", "O": "2026-10-30"})

    def test_added_date_for_games_appearing_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "games.json"
            g = lambda gid: {"id": gid, "name": gid, "plays": 1, "genre": None, "icon": None,
                             "publisher": None, "removed": None, "published": "2026-10-01"}
            collect.update_games_meta(p, [g("A")], "2026-11-03", {})
            meta, _ = collect.update_games_meta(p, [g("A"), g("B")], "2026-11-04", {"A": "2026-10-20"})
            self.assertEqual(meta["A"]["added"], "2026-10-20")  # из /new/
            self.assertEqual(meta["B"]["added"], "2026-11-04")  # появилась после старта трекера

    def test_too_few_games_raises(self):
        with self.assertRaises(collect.ParseError):
            collect.parse_catalog(page("2026-11-03", [("A", "Alpha", 1, 0, "S")]))

    def test_missing_data_raises(self):
        with self.assertRaises(collect.ParseError):
            collect.parse_catalog("<html>nothing</html>")

    def test_quantum(self):
        self.assertEqual(build.quantum(999), 1)
        self.assertEqual(build.quantum(6100), 100)
        self.assertEqual(build.quantum(398000), 1000)
        self.assertEqual(build.quantum(6_100_000), 100_000)
        self.assertEqual(build.quantum(15_000_000), 1_000_000)


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        collect.MIN_GAMES = 1

    def tearDown(self):
        self.tmp.cleanup()

    def run_days(self, start: dt.date, days: int, plays_fn):
        bg = peers()
        for k in range(days):
            day = start + dt.timedelta(days=k)
            games = []
            for gid, name, pub, publ in bg:
                age = (day - pub).days
                games.append((gid, name, 1000 * max(age, 1), int(pub.strftime("%Y%m%d")), publ))
            for gid, name, pub, publ, fn in plays_fn:
                games.append((gid, name, fn(k, day), int(pub.strftime("%Y%m%d")), publ))
            _, parsed = collect.parse_catalog(page(day.isoformat(), games))
            with contextlib.redirect_stdout(io.StringIO()):
                collect.merge_observations(self.dir, day.isoformat(), parsed, "youtube")
        return build.build(self.dir)

    def test_metrics_and_spike(self):
        start = dt.date(2026, 11, 1)
        star_pub = start - dt.timedelta(days=1)

        def star(k, day):  # новинка, растущая в 20 раз быстрее фона
            return 20_000 * (k + 1)

        def spiky(k, day):  # ровно 10K/день, на последний день +100K
            return 500_000 + 10_000 * k + (90_000 if k == 13 else 0)

        out = self.run_days(start, 14, [
            ("STAR", "Star", star_pub, "Studio", star),
            ("SPIKE", "Spiky", start - dt.timedelta(days=100), "Studio", spiky),
        ])
        g = {x["id"]: x for x in out["games"]}
        self.assertEqual(len(out["dates"]), 14)

        s = g["STAR"]
        self.assertEqual(s["est"], 0)
        self.assertAlmostEqual(s["rate"], 20_000, delta=1)
        self.assertEqual(s["d1"], 20_000)
        self.assertGreaterEqual(s["peer"], 0.95)
        self.assertEqual(s["at"]["1"], 20_000)
        self.assertEqual(s["at"]["7"], 140_000)
        self.assertAlmostEqual(s["mom"], 1.0, places=2)

        sp = g["SPIKE"]
        self.assertGreater(sp["mom"], 1.5)

        sig = alerts.detect(out)
        spikes = [x for x in sig if x["type"] == "spike"]
        self.assertEqual([x["g"]["id"] for x in spikes], ["SPIKE"])
        self.assertAlmostEqual(spikes[0]["today"], 100_000)

        # дедупликация: повторный прогон в тот же день ничего не шлёт
        sent = {f"{x['type']}:{x['g']['id']}": out["updated"] for x in sig}
        self.assertEqual(alerts.filter_new(sig, sent, out["updated"]), [])

        msgs = alerts.render(sig, out, "https://example.org/")
        self.assertTrue(any("Резкие пики" in m for m in msgs))

    def test_rate_one_step_and_zero(self):
        start = dt.date(2026, 11, 3)
        pub = start - dt.timedelta(days=100)
        out = self.run_days(start, 2, [
            # как Going Balls: 101M -> 102M, шаг 1M — прирост в 1 шаг должен учитываться
            ("BIG", "Big", pub, "S", lambda k, day: 101_000_000 + 1_000_000 * k),
            # число не изменилось: темп < шага (1K), а не «среднее за жизнь» 500K/100 = 5K
            ("FLAT", "Flat", pub, "S", lambda k, day: 500_000),
        ])
        g = {x["id"]: x for x in out["games"]}
        self.assertEqual((g["BIG"]["est"], g["BIG"]["lt"]), (0, 0))
        self.assertEqual(g["BIG"]["rate"], 1_000_000)
        self.assertEqual(g["BIG"]["prec"], 1_000_000)
        self.assertEqual((g["FLAT"]["est"], g["FLAT"]["lt"]), (0, 1))
        self.assertEqual(g["FLAT"]["prec"], 1_000)
        self.assertLessEqual(g["FLAT"]["rate"], 1_000)

    def test_flat_big_game_ranks_below_measured_growth(self):
        start = dt.date(2026, 11, 1)
        out = self.run_days(start, 5, [
            ("BIG", "Big flat", start - dt.timedelta(days=300), "S", lambda k, day: 50_000_000),  # +0, шаг 1M
            ("NEWG", "New real", start - dt.timedelta(days=1), "S", lambda k, day: 30_000 * (k + 1)),  # +30K/день
        ])
        g = {x["id"]: x for x in out["games"]}
        self.assertEqual(g["BIG"]["lt"], 1)
        self.assertLess(g["BIG"]["prRate"], g["NEWG"]["prRate"])

    def test_old_snapshot_not_overwritten(self):
        bg = [(f"G{i}", "g", 100 + i, 20260101, "S") for i in range(3)]
        collect.collect(self.dir, html=page("2026-11-05", bg))
        res = collect.collect(self.dir, html=page("2026-11-04", bg))
        self.assertFalse(res["changed"])
        self.assertEqual(sorted(p.stem for p in (self.dir / "snapshots").glob("*.csv")), ["2026-11-05"])

    def test_single_snapshot_uses_estimate(self):
        out = self.run_days(dt.date(2026, 11, 1), 1, [])
        g = out["games"][0]
        self.assertEqual(g["est"], 1)
        self.assertIsNone(g["mom"])
        self.assertIsNone(g["d1"])


class StaleCheckTest(unittest.TestCase):
    TODAY = dt.date(2026, 11, 10)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.snaps, self.state = d / "snapshots", d / "sent.json"
        self.snaps.mkdir()
        self.state.write_text("{}")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _open(self, req, timeout=None):
        self.calls.append(req.data.decode())
        return io.BytesIO(b'{"ok":true}')

    def check(self, days_ago, today=None, opener=None, outcome="success"):
        today = today or self.TODAY
        (self.snaps / f"{self.TODAY - dt.timedelta(days=days_ago)}.csv").write_text("id,plays\n")
        with mock.patch("urllib.request.urlopen", opener or self._open), contextlib.redirect_stdout(io.StringIO()):
            return alerts.check_stale(self.snaps, self.state, today, "T", ["111", "222"], outcome)

    def test_fresh_is_silent(self):
        self.assertEqual(self.check(2), 0)  # одно пропущенное обновление — ещё не тревога
        self.assertEqual(self.calls, [])

    def test_stale_alerts_both_once_a_day(self):
        self.assertEqual(self.check(3), 0)
        self.assertEqual(len(self.calls), 2)
        self.check(3)  # следующий запуск в тот же день
        self.assertEqual(len(self.calls), 2)
        self.check(3, today=self.TODAY + dt.timedelta(days=1))  # на следующий день — напоминание
        self.assertEqual(len(self.calls), 4)

    def test_reason_when_collect_failed(self):
        self.check(5, outcome="failure")
        self.assertIn("%D0%BF%D0%B0%D0%B4%D0%B0%D0%B5%D1%82", self.calls[0])  # «падает»

    def test_failed_send_is_retried_next_run(self):
        def down(req, timeout=None):
            raise OSError("down")
        self.assertEqual(self.check(3, opener=down), 1)
        self.assertEqual(json.loads(self.state.read_text()), {})
        self.assertEqual(self.check(3), 0)
        self.assertEqual(len(self.calls), 2)

    def test_no_snapshots_is_silent(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(alerts.check_stale(self.snaps, self.state, self.TODAY, "T", ["1"]), 0)


class DashboardCheckTest(unittest.TestCase):
    """Снимки сохраняются, а дашборд нет (10–11.12.2026 упал build.py) — нужно предупредить."""
    TODAY = dt.date(2026, 12, 11)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.snaps, self.state, self.data = d / "snapshots", d / "sent.json", d / "data.json"
        self.snaps.mkdir()
        self.state.write_text("{}")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def _open(self, req, timeout=None):
        self.calls.append(urllib.parse.unquote_plus(req.data.decode()))
        return io.BytesIO(b'{"ok":true}')

    def setup_days(self, latest_snapshot, dashboard):
        (self.snaps / f"{latest_snapshot}.csv").write_text("id,plays\n")
        if dashboard:
            self.data.write_text(json.dumps({"updated": dashboard}))

    def check(self, build="success", today=None, link="https://example.org/run/1"):
        with mock.patch("urllib.request.urlopen", self._open), contextlib.redirect_stdout(io.StringIO()):
            return alerts.check_dashboard(self.data, self.snaps, self.state, today or self.TODAY,
                                          "T", ["111", "222"], build, link)

    def test_fresh_dashboard_is_silent(self):
        self.setup_days("2026-12-11", "2026-12-11")
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.calls, [])

    def test_build_failure_alerts_once_a_day(self):
        self.setup_days("2026-12-11", "2026-12-09")
        self.assertEqual(self.check(build="failure"), 0)
        self.assertEqual(len(self.calls), 2)  # оба чата
        text = self.calls[0]
        self.assertIn("Дашборд не обновляется", text)
        self.assertIn("упал с ошибкой", text)
        self.assertIn("данные на 2026-12-09, последний снимок — 2026-12-11", text)
        self.assertIn("https://example.org/run/1", text)
        self.check(build="failure")  # следующий запуск в тот же день
        self.assertEqual(len(self.calls), 2)
        self.check(build="failure", today=self.TODAY + dt.timedelta(days=1))
        self.assertEqual(len(self.calls), 4)  # на следующий день — напоминание

    def test_build_failure_detected_even_before_data_lags(self):
        # первый упавший запуск за день: data.json ещё «сегодняшний» с прошлого запуска
        self.setup_days("2026-12-11", "2026-12-11")
        self.check(build="failure")
        self.assertEqual(len(self.calls), 2)

    def test_dashboard_behind_snapshots(self):
        self.setup_days("2026-12-11", "2026-12-10")
        self.check(build="")  # шаг не запускался (например, отменён)
        self.assertIn("не обновил data.json", self.calls[0])

    def test_missing_data_json(self):
        self.setup_days("2026-12-11", None)
        self.check()
        self.assertIn("данных нет", self.calls[0])

    def test_independent_from_stale_snapshot_warning(self):
        self.state.write_text(json.dumps({"stale": self.TODAY.isoformat()}))
        self.setup_days("2026-12-11", "2026-12-09")
        self.check(build="failure")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads(self.state.read_text()),
                         {"stale": "2026-12-11", "dashboard": "2026-12-11"})

    def test_main_runs_both_checks(self):
        self.setup_days("2026-12-11", "2026-12-09")
        env = {"TELEGRAM_BOT_TOKEN": "T", "TELEGRAM_CHAT_ID": "111", "BUILD_OUTCOME": "failure",
               "RUN_LINK": "https://example.org/run/7", "COLLECT_OUTCOME": "success"}
        argv = ["alerts.py", "--check-stale", "--snapshots", str(self.snaps),
                "--state", str(self.state), "--data", str(self.data)]
        today = dt.datetime(2026, 12, 11, 12, tzinfo=dt.timezone.utc)
        fake_dt = mock.Mock(wraps=dt.datetime, now=mock.Mock(return_value=today))
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv), \
                mock.patch.object(alerts.dt, "datetime", fake_dt), \
                mock.patch("urllib.request.urlopen", self._open), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(alerts.main(), 0)
        self.assertEqual(len(self.calls), 1)  # снимок свежий — только про дашборд
        self.assertIn("https://example.org/run/7", self.calls[0])


class TelegramDeliveryTest(unittest.TestCase):
    """Сбой доставки одному получателю не должен задевать остальных и терять состояние."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.data, self.state = d / "data.json", d / "sent.json"
        game = {"id": "NEW1", "n": "New", "p": "S", "g": "Arcade", "off": 0, "s": [25000], "q": 1000,
                "age": 2, "peer": 0.99, "plays": 25000, "hot": 50.0, "rate": 2500.0, "est": 1, "lt": 0}
        self.data.write_text(json.dumps({"updated": "2026-11-05", "dates": ["2026-11-05"], "games": [game]}))
        self.state.write_text("{}")  # не первый запуск

    def tearDown(self):
        self.tmp.cleanup()

    def fake_urlopen(self, blocked=(), down=False):
        self.calls = []

        def _open(req, timeout=None):
            chat = dict(p.split("=", 1) for p in req.data.decode().split("&"))["chat_id"]
            self.calls.append(chat)
            if down:
                raise OSError("network down")
            if chat in blocked:
                raise urllib.error.HTTPError(
                    req.full_url, 403, "Forbidden", None,
                    io.BytesIO(b'{"ok":false,"description":"Forbidden: bot was blocked by the user"}'))
            return io.BytesIO(b'{"ok":true}')
        return _open

    def run_main(self, urlopen, *extra):
        env = {"TELEGRAM_BOT_TOKEN": "SECRET-TOKEN", "TELEGRAM_CHAT_ID": "111,222"}
        out = io.StringIO()
        argv = ["alerts.py", "--data", str(self.data), "--state", str(self.state), *extra]
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv), \
                mock.patch("urllib.request.urlopen", urlopen), contextlib.redirect_stdout(out):
            code = alerts.main()
        return code, out.getvalue()

    def sent_state(self):
        return json.loads(self.state.read_text())

    def test_all_delivered(self):
        code, _ = self.run_main(self.fake_urlopen())
        self.assertEqual(code, 0)
        self.assertEqual(self.calls.count("111"), self.calls.count("222"))
        self.assertIn("breakout:NEW1", self.sent_state())

    def test_first_chat_blocked_second_still_gets_it(self):
        code, out = self.run_main(self.fake_urlopen(blocked={"111"}))
        self.assertIn("222", self.calls)  # второй получил, хотя первый упал
        self.assertEqual(code, 1)  # о сбое сообщаем
        self.assertIn("bot was blocked", out)
        self.assertIn("breakout:NEW1", self.sent_state())  # без дублей тому, кто получил

    def test_nobody_delivered_is_retried_next_run(self):
        code, _ = self.run_main(self.fake_urlopen(down=True))
        self.assertEqual(code, 1)
        self.assertEqual(self.sent_state(), {})  # сигнал не потерян

    def test_token_not_leaked_in_errors(self):
        def boom(req, timeout=None):
            raise OSError(f"failed {req.full_url}")
        _, out = self.run_main(boom)
        self.assertNotIn("SECRET-TOKEN", out)
        self.assertIn("***", out)

    def test_rate_limit_retried_once(self):
        calls = []

        def _open(req, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many", None,
                    io.BytesIO(b'{"ok":false,"parameters":{"retry_after":1}}'))
            return io.BytesIO(b'{"ok":true}')
        with mock.patch("urllib.request.urlopen", _open), mock.patch("time.sleep") as sl:
            failed = alerts.send_telegram("T", ["111"], "hi")
        self.assertEqual(failed, {})
        sl.assert_called_once_with(1)

    def test_test_mode_reports_failure(self):
        code, out = self.run_main(self.fake_urlopen(blocked={"222"}), "--test")
        self.assertEqual(code, 1)
        self.assertIn("1 из 2", out)


if __name__ == "__main__":
    unittest.main()


def yt_card(gid: str, plays: str = "1.2K plays", title: str | None = None, **info) -> dict:
    """Карточка miniGameCardViewModel в том виде, в каком её отдаёт YouTube."""
    labels = {"publisher": "Publisher", "published": "Publish date", "genre": "Genre"}
    return {
        "title": title or f"Game {gid}",
        "metadataText": plays,
        "onTap": {"innertubeCommand": {"commandMetadata": {"webCommandMetadata": {
            "url": f"/playables/{gid}"}}}},
        "image": {"sources": [{"url": f"https://yt3.ggpht.com/{gid}=s88-c"}]},
        "overflowButton": {"rows": [{"label": labels[k], "value": v} for k, v in info.items()]},
    }


def yt_item(card: dict) -> dict:
    return {"richItemRenderer": {"content": {"miniGameCardViewModel": card}}}


def yt_more(token: str) -> dict:
    return {"continuationItemRenderer": {"continuationEndpoint": {
        "continuationCommand": {"token": token}}}}


YT_HTML = '"INNERTUBE_API_KEY":"KEY","INNERTUBE_CLIENT_VERSION":"2.0","VISITOR_DATA":"V"'


def yt_first(items: list) -> str:
    return json.dumps({"contents": {"richGridRenderer": {"contents": items}}})


def yt_next(items: list) -> str:
    return json.dumps({"onResponseReceivedActions": [
        {"appendContinuationItemsAction": {"continuationItems": items}}]})


def yt_game(gid: str, plays: int) -> dict:
    return {"id": gid, "name": gid, "plays": plays, "genre": None, "icon": None,
            "publisher": None, "published": None, "removed": None}


def read_snapshot(path: Path) -> dict[str, tuple[int, str]]:
    import csv
    with path.open(encoding="utf-8", newline="") as f:
        return {r["id"]: (int(r["plays"]), r.get("source")) for r in csv.DictReader(f)}


class YouTubeCardTest(unittest.TestCase):
    def test_full_card(self):
        g = collect.parse_youtube_card(yt_card(
            "UgkxA", "6.2M plays", "Alpha", publisher="Studio", published="Nov 3, 2026", genre="Arcade"))
        self.assertEqual(g, {
            "id": "UgkxA", "name": "Alpha", "plays": 6_200_000, "genre": "Arcade",
            "icon": "https://yt3.ggpht.com/UgkxA=s88-c", "publisher": "Studio",
            "published": "2026-11-03", "removed": None,
        })

    def test_play_counts(self):
        cases = {"1 play": 1, "999 plays": 999, "1,234 plays": 1234, "1.2K plays": 1200,
                 "12K plays": 12_000, "1.25K plays": 1250, "15M plays": 15_000_000,
                 "1.1B plays": 1_100_000_000}
        for text, plays in cases.items():
            with self.subTest(text):
                self.assertEqual(collect.parse_youtube_card(yt_card("A", text))["plays"], plays)

    def test_missing_info_is_none(self):
        g = collect.parse_youtube_card(yt_card("A", published="soon"))
        self.assertIsNone(g["published"])
        self.assertIsNone(g["publisher"])

    def test_broken_card_raises(self):
        for card in (yt_card("A", "plays unknown"), {**yt_card("A"), "title": ""},
                     {**yt_card("A"), "onTap": {"innertubeCommand": {"commandMetadata": {
                         "webCommandMetadata": {"url": "/watch?v=x"}}}}}):
            with self.assertRaises(collect.ParseError):
                collect.parse_youtube_card(card)


class YouTubeCatalogTest(unittest.TestCase):
    def fetch(self, *pages):
        with mock.patch.object(collect, "youtube_request", side_effect=[YT_HTML, *pages]) as req:
            games = collect.fetch_youtube_catalog()
        return games, req

    def test_pages_until_no_continuation(self):
        games, req = self.fetch(
            yt_first([yt_item(yt_card("A")), yt_item(yt_card("B")), yt_more("T1")]),
            yt_next([yt_item(yt_card("C")), yt_more("T2")]),
            yt_next([yt_item(yt_card("D"))]),
        )
        self.assertEqual([g["id"] for g in games], ["A", "B", "C", "D"])
        bodies = [c.args[1] for c in req.call_args_list[1:]]
        self.assertEqual(bodies[0]["browseId"], "FEmini_app_destination")
        self.assertEqual([b.get("continuation") for b in bodies[1:]], ["T1", "T2"])
        self.assertIn("key=KEY", req.call_args_list[1].args[0])

    def test_no_client_config_raises(self):
        with mock.patch.object(collect, "youtube_request", return_value="<html></html>"):
            with self.assertRaises(collect.ParseError):
                collect.fetch_youtube_catalog()

    def test_repeated_token_raises(self):
        with self.assertRaises(collect.ParseError):
            self.fetch(yt_first([yt_item(yt_card("A")), yt_more("T1")]),
                       yt_next([yt_item(yt_card("B")), yt_more("T1")]))

    def test_repeated_card_raises(self):
        with self.assertRaises(collect.ParseError):
            self.fetch(yt_first([yt_item(yt_card("A")), yt_more("T1")]),
                       yt_next([yt_item(yt_card("A"))]))

    def test_empty_page_with_continuation_raises(self):
        with self.assertRaises(collect.ParseError):
            self.fetch(yt_first([yt_item(yt_card("A")), yt_more("T1")]), yt_next([yt_more("T2")]))


class MergedCollectTest(unittest.TestCase):
    """Сбор из двух источников: YouTube (свежее) и playables.games (полнее)."""
    TODAY = "2026-11-28"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        patch = mock.patch.object(collect, "MIN_GAMES", 1)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def run_collect(self, youtube, site_html):
        """youtube: список игр или исключение; site_html: HTML playables.games или исключение."""
        def fetch(url):
            if url == collect.SOURCE_URL:
                if isinstance(site_html, Exception):
                    raise site_html
                return site_html
            return ""  # /new/ — даты появления некритичны
        yt = mock.patch.object(collect, "fetch_youtube_catalog",
                               side_effect=youtube if isinstance(youtube, Exception) else [youtube])
        with yt, mock.patch.object(collect, "fetch", side_effect=fetch), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return collect.collect(self.dir, today=self.TODAY)

    def site(self, date, games):
        return page(date, [(gid, gid, plays, 20261101, "S") for gid, plays in games])

    def snapshot(self, date=TODAY):
        return read_snapshot(self.dir / "snapshots" / f"{date}.csv")

    def test_youtube_wins_over_site_on_same_day(self):
        res = self.run_collect([yt_game("A", 6_200_000)],
                               self.site(self.TODAY, [("A", 6_100_000), ("B", 500)]))
        self.assertEqual(self.snapshot(), {"A": (6_200_000, "youtube"), "B": (500, "playables.games")})
        self.assertEqual((res["date"], res["changed"]), (self.TODAY, True))
        self.assertEqual(res["new"], ["A", "B"])

    def test_later_youtube_run_updates_same_day(self):
        site = self.site(self.TODAY, [("A", 6_100_000)])
        self.run_collect([yt_game("A", 6_200_000)], site)
        res = self.run_collect([yt_game("A", 6_300_000)], site)
        self.assertEqual(self.snapshot()["A"], (6_300_000, "youtube"))
        self.assertTrue(res["changed"])
        res = self.run_collect([yt_game("A", 6_300_000)], site)
        self.assertFalse(res["changed"])

    def test_site_lagging_a_day_goes_to_its_own_date(self):
        res = self.run_collect([yt_game("A", 200)], self.site("2026-11-27", [("A", 150), ("B", 70)]))
        self.assertEqual(self.snapshot(), {"A": (200, "youtube")})
        self.assertEqual(self.snapshot("2026-11-27"),
                         {"A": (150, "playables.games"), "B": (70, "playables.games")})
        self.assertEqual(res["date"], self.TODAY)

    def test_youtube_down_falls_back_to_site(self):
        res = self.run_collect(RuntimeError("Игротека недоступна"), self.site(self.TODAY, [("A", 100)]))
        self.assertEqual(self.snapshot(), {"A": (100, "playables.games")})
        self.assertTrue(res["changed"])

    def test_site_down_keeps_youtube(self):
        res = self.run_collect([yt_game("A", 100)], RuntimeError("Не удалось скачать"))
        self.assertEqual(self.snapshot(), {"A": (100, "youtube")})
        self.assertTrue(res["changed"])

    def test_both_down_raises_and_writes_nothing(self):
        with self.assertRaises(RuntimeError):
            self.run_collect(collect.ParseError("YouTube"), RuntimeError("сайт"))
        self.assertFalse((self.dir / "snapshots").exists() and any((self.dir / "snapshots").iterdir()))

    def test_site_date_from_future_is_rejected(self):
        res = self.run_collect([yt_game("A", 100)], self.site("2026-11-29", [("A", 90)]))
        self.assertEqual(sorted(p.stem for p in (self.dir / "snapshots").glob("*.csv")), [self.TODAY])
        self.assertEqual(res["date"], self.TODAY)

    def test_old_two_column_snapshot_is_left_alone(self):
        snaps = self.dir / "snapshots"
        snaps.mkdir()
        (snaps / "2026-11-20.csv").write_text("id,plays\nA,100\n", encoding="utf-8")
        self.run_collect([yt_game("A", 300)], self.site("2026-11-20", [("A", 999)]))
        self.assertEqual((snaps / "2026-11-20.csv").read_text(encoding="utf-8"), "id,plays\nA,100\n")

    def test_build_reads_merged_snapshots(self):
        self.run_collect([yt_game("A", 1_200)], self.site("2026-11-27", [("A", 1_000), ("B", 50)]))
        out = build.build(self.dir)
        self.assertEqual(out["dates"], ["2026-11-27", self.TODAY])
        self.assertEqual(out["measured"], 1)  # B есть только во вчерашнем снимке
        a = next(g for g in out["games"] if g["id"] == "A")
        # вчера — сайт, сегодня — YouTube: прирост через стык источников не считается
        self.assertIsNone(a["d1"])
        self.assertEqual((a["seg"], a["dly"], a["s"]), (1, 0, [1_000, 1_200]))

    def test_older_source_does_not_overwrite_newer_meta(self):
        self.run_collect([{**yt_game("A", 100), "name": "Fresh"}], self.site("2026-11-27", [("A", 90)]))
        meta = json.loads((self.dir / "games.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["A"]["name"], "Fresh")
        self.assertEqual((meta["A"]["first_seen"], meta["A"]["last_seen"]), ("2026-11-27", self.TODAY))


try:
    import cache_icons  # noqa: E402 — нужен Pillow
except ImportError:
    cache_icons = None


@unittest.skipIf(cache_icons is None, "Pillow не установлен")
class CacheIconsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        patch = mock.patch.object(cache_icons, "DEST", Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def png() -> bytes:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (512, 256), "red").save(buf, "PNG")
        return buf.getvalue()

    def opener(self, payloads: dict):
        calls = []

        def urlopen(request, timeout):
            calls.append(request.full_url)
            if request.full_url not in payloads:
                raise urllib.error.URLError("404")
            return contextlib.nullcontext(io.BytesIO(payloads[request.full_url]))
        return urlopen, calls

    def test_youtube_icon_resized_to_webp(self):
        urlopen, calls = self.opener({"https://yt3.ggpht.com/abc=s144": self.png()})
        with mock.patch.object(cache_icons, "urlopen", urlopen):
            self.assertTrue(cache_icons.cache(("Ugkx_A-1", {"icon": "https://yt3.ggpht.com/abc=s88-c-k"})))
        self.assertEqual(calls, ["https://yt3.ggpht.com/abc=s144"])
        from PIL import Image
        with Image.open(Path(self.tmp.name) / "Ugkx_A-1.webp") as img:
            self.assertEqual((img.format, max(img.size)), ("WEBP", 144))

    def test_h5games_falls_back_to_original_url(self):
        url = "https://x.h5games.usercontent.goog/icon=s96"
        urlopen, calls = self.opener({url: self.png()})
        with mock.patch.object(cache_icons, "urlopen", urlopen):
            self.assertTrue(cache_icons.cache(("G", {"icon": url})))
        self.assertEqual(calls, ["https://x.h5games.usercontent.goog/icon", url])

    def test_skips_without_network(self):
        urlopen, calls = self.opener({})
        (Path(self.tmp.name) / "DONE.webp").write_bytes(b"x")
        with mock.patch.object(cache_icons, "urlopen", urlopen):
            self.assertTrue(cache_icons.cache(("DONE", {"icon": "https://yt3.ggpht.com/a"})))
            self.assertFalse(cache_icons.cache(("G", {"icon": None})))
            self.assertFalse(cache_icons.cache(("G", {"icon": "https://evil.example/a.png"})))
            self.assertFalse(cache_icons.cache(("../x", {"icon": "https://yt3.ggpht.com/a"})))
        self.assertEqual(calls, [])

    def test_download_error_leaves_no_file(self):
        urlopen, _ = self.opener({"https://yt3.ggpht.com/a=s144": b"not an image"})
        with mock.patch.object(cache_icons, "urlopen", urlopen):
            self.assertFalse(cache_icons.cache(("G", {"icon": "https://yt3.ggpht.com/a"})))
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])


class AlertOrderTest(unittest.TestCase):
    @staticmethod
    def game(gid, **kw):
        return {"id": gid, "n": gid, "p": "S", "g": "Arcade", "age": 3, "plays": 50_000,
                "peer": 0.99, "rate": 10_000, "lt": 0, "est": 0, "prec": 100, "hot": 50, **kw}

    def test_biggest_growth_first(self):
        signals = [
            {"type": "spike", "g": self.game("S_SMALL"), "today": 60_000, "base": 1, "x": 9},
            {"type": "breakout", "g": self.game("B_SLOW", rate=5_000)},
            {"type": "spike", "g": self.game("S_BIG"), "today": 600_000, "base": 1, "x": 9},
            {"type": "hot", "g": self.game("H2"), "rank": 2},
            {"type": "breakout", "g": self.game("B_FAST", rate=80_000)},
            {"type": "hot", "g": self.game("H1"), "rank": 1},
        ]
        text = "\n".join(alerts.render(signals, {"updated": "2026-11-28"}, None))
        order = lambda *ids: [text.index(f">{i}<") for i in ids]
        self.assertEqual(order("S_BIG", "S_SMALL"), sorted(order("S_BIG", "S_SMALL")))
        self.assertEqual(order("B_FAST", "B_SLOW"), sorted(order("B_FAST", "B_SLOW")))
        self.assertEqual(order("H1", "H2"), sorted(order("H1", "H2")))
        self.assertIn("80K/день", text)


class SourceSplitTest(unittest.TestCase):
    """Сайт отстаёт от YouTube ~на 3 дня: приросты только внутри одного источника."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "snapshots").mkdir()
        meta = {gid: {"name": gid, "published": "2026-11-01"} for gid in "ABCD"}
        (self.dir / "games.json").write_text(json.dumps(meta), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def day(self, date, rows, legacy=False):
        """rows: {id: (plays, 'y'|'p')}"""
        if legacy:
            text = "id,plays\n" + "".join(f"{g},{v}\n" for g, (v, _) in rows.items())
        else:
            src = {"y": "youtube", "p": "playables.games"}
            text = "id,plays,source\n" + "".join(f"{g},{v},{src[s]}\n" for g, (v, s) in rows.items())
        (self.dir / "snapshots" / f"{date}.csv").write_text(text, encoding="utf-8")

    def games(self):
        return {g["id"]: g for g in build.build(self.dir)["games"]}

    def test_dropout_from_youtube_is_not_a_drop(self):
        # 25-го игра выпала из выдачи YouTube, сайт дал старое число
        self.day("2026-11-23", {"A": (10_000, "y")})
        self.day("2026-11-24", {"A": (14_000, "y")})
        self.day("2026-11-25", {"A": (6_000, "p")})
        a = self.games()["A"]
        self.assertEqual(a["s"], [10_000, 14_000, None])
        self.assertEqual((a["plays"], a["dly"], a["seg"]), (14_000, 0, 0))
        self.assertEqual(a["rate"], 4_000)
        self.assertIsNone(a["d1"])  # сегодня YouTube игру не мерил

    def test_return_to_youtube_is_not_a_spike(self):
        self.day("2026-11-23", {"A": (5_000, "p")})
        self.day("2026-11-24", {"A": (20_000, "y")})
        self.day("2026-11-25", {"A": (23_000, "y")})
        a = self.games()["A"]
        self.assertEqual((a["s"], a["seg"]), ([5_000, 20_000, 23_000], 1))
        self.assertEqual((a["d1"], a["rate"]), (3_000, 3_000))
        self.assertEqual(alerts.daily_deltas(a, ["2026-11-23", "2026-11-24", "2026-11-25"]),
                         [("2026-11-25", 3_000)])

    def test_switch_from_legacy_history(self):
        # 20-го — только сайт (старый формат), 21–22 — нет снимков, с 23-го — YouTube
        self.day("2026-11-20", {"A": (8_000, "p"), "B": (100, "p")}, legacy=True)
        self.day("2026-11-23", {"A": (30_000, "y"), "B": (130, "p")})
        self.day("2026-11-24", {"A": (33_000, "y"), "B": (140, "p")})
        g = self.games()
        self.assertEqual((g["A"]["seg"], g["A"]["rate"], g["A"]["dly"]), (1, 3_000, 0))
        # B только на сайте: ряд непрерывный, но помечен как отстающий
        self.assertEqual((g["B"]["seg"], g["B"]["rate"], g["B"]["dly"]), (0, 10, 1))
        self.assertEqual(g["B"]["s"], [100, 130, 140])  # s выровнен по датам снимков

    def test_left_youtube_for_good_moves_to_site(self):
        self.day("2026-11-20", {"A": (9_000, "y")})
        self.day("2026-11-21", {"A": (10_000, "y")})
        for i, v in enumerate((7_000, 8_000, 9_000, 10_500, 11_000)):
            self.day(f"2026-11-{22 + i}", {"A": (v, "p")})
        a = self.games()["A"]  # последний замер YouTube 5 дней назад
        self.assertEqual((a["dly"], a["plays"], a["d1"]), (1, 11_000, 500))
        # история YouTube (9K, 10K) выше первой точки сайта (7K) — не рисуется,
        # иначе на графике было бы ложное падение
        self.assertEqual((a["s"], a["seg"]), ([7_000, 8_000, 9_000, 10_500, 11_000], 0))
        self.assertEqual(a["off"], 2)

    def test_youtube_only_game_gone_from_catalog(self):
        # 2026-12-10: игра была только на YouTube и пропала из него больше чем на 3 дня —
        # build.py падал с ValueError, дашборд и уведомления стояли полтора дня
        self.day("2026-12-05", {"A": (1_000, "y"), "B": (50, "p")})
        self.day("2026-12-06", {"A": (1_500, "y"), "B": (60, "p")})
        for day in ("2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"):
            self.day(day, {"B": (70, "p")})
        a = self.games()["A"]
        self.assertEqual((a["plays"], a["dly"], a["seg"], a["rate"]), (1_500, 0, 0, 500))
        self.assertIsNone(a["d1"])  # сегодня замера нет

    def test_delayed_games_get_no_spike(self):
        rows = lambda k, src: {"A": (100_000 + 10_000 * k + (400_000 if k == 5 else 0), src)}
        for k in range(6):
            self.day(f"2026-11-{20 + k}", rows(k, "y"))
        self.assertEqual([s["type"] for s in alerts.detect(build.build(self.dir))], ["spike", "hot"])
        for k in range(6):
            self.day(f"2026-11-{20 + k}", rows(k, "p"))
        self.assertEqual([s["type"] for s in alerts.detect(build.build(self.dir))], ["hot"])


class AlertLimitsTest(unittest.TestCase):
    def test_env_count(self):
        cases = {"": 7, "50000": 50_000, "50K": 50_000, "50k": 50_000, "1.5M": 1_500_000,
                 "50 000": 50_000, "abc": 7, "-5": 7, "K": 7}
        for raw, want in cases.items():
            with self.subTest(raw), mock.patch.dict(os.environ, {"X_LIMIT": raw}), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(alerts.env_count("X_LIMIT", 7), want)

    def test_defaults_and_override(self):
        g = {"id": "N", "n": "N", "off": 0, "s": [30_000], "seg": 0, "dly": 0, "age": 2,
             "peer": 0.99, "plays": 30_000, "q": 1_000, "hot": None}
        data = {"dates": ["2026-11-28"], "games": [g]}
        with mock.patch.dict(os.environ, {"ALERT_NEW_MIN": ""}):
            self.assertEqual([s["type"] for s in alerts.detect(data)], ["breakout"])  # 30K ≥ 20K
        with mock.patch.dict(os.environ, {"ALERT_NEW_MIN": "50K"}):
            self.assertEqual(alerts.detect(data), [])
        self.assertEqual((alerts.SPIKE_MIN, alerts.BREAKOUT_MIN), (50_000, 20_000))
