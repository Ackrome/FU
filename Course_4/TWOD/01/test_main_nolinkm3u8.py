"""Автономные проверки экспорта потоков API без скачивания M3U-файлов."""

import base64
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import main_nolinkm3u8 as main


def encoded(url):
    """Формат URL API TVIVU: тильда и Base64URL без обязательного padding."""
    return "~" + base64.urlsafe_b64encode(url.encode("utf-8")).decode("ascii").rstrip("=")


def stream(url="https://example.test/live.m3u8", kind="hls", box=None, **extra):
    """Структура одного источника из проверенного ответа /streams."""
    return {"url": encoded(url), "streamType": kind, "box": box, "neverOk": False, **extra}


def response(streams=None, *, status=200, headers=None, payload=None):
    """Настоящий JSON Response; HTTPError содержит сам ответ."""
    result = requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    if payload is None:
        payload = {"ok": True, "name": "Channel", "streams": streams or []}
    result._content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    result._content_consumed = True
    return result


class FakeClock:
    """Общие настенные и монотонные часы без реального sleep."""

    def __init__(self):
        self.elapsed = 0.0
        self.sleeps = []

    def time(self):
        return 1000 + self.elapsed

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds


class StreamParsingTests(unittest.TestCase):
    """Получение из API и перебор источников с подменённой проверкой HLS."""

    def setUp(self):
        verifier = patch.object(main, "check_hls", return_value=True)
        self.verify = verifier.start()
        self.addCleanup(verifier.stop)

    def test_selects_first_working_manifest_only_once_per_url(self):
        session = MagicMock()
        session.get.return_value = response([
            stream("https://proxy.test/ok", box="eu"), stream("https://bad.test/1"),
            stream("https://bad.test/1"), stream("https://offline.test/2"),
            stream("https://last.test/3", box="us"),
        ])
        self.verify.side_effect = [False, main.HlsTemporaryError("timeout"), True]
        self.assertEqual(main.get_stream_url(session, "one"), "https://proxy.test/ok")
        self.assertEqual([x.args[0] for x in self.verify.call_args_list],
                         ["https://bad.test/1", "https://offline.test/2", "https://proxy.test/ok"])

    def test_decode_plain_and_encoded_http_urls_preserves_query(self):
        urls = ["https://example.test/live.m3u8?token=one%2Btwo&next=x=y",
                "http://example.test/live", "https://example.test/канал"]
        for url in urls:
            for value in (url, encoded(url)):
                with self.subTest(value=value):
                    self.assertEqual(main.decode_stream_url(value), url)

    def test_decode_rejects_invalid_payloads_and_non_http_destinations(self):
        for value in (None, "", "~%%%", "~_w", "https://", "file:///tmp/file",
                      "javascript:alert(1)", encoded("ftp://example.test/file"),
                      "https://example.test/a\n#EXTINF:-1,Injected"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    main.decode_stream_url(value)

    def test_api_endpoint_is_used_without_watch_or_playlist_requests(self):
        session = MagicMock()
        url = "https://example.test/live?token=secret"
        session.get.return_value = response([stream(url)])
        self.assertEqual(main.get_stream_url(session, "cine amore"), url)
        session.get.assert_called_once_with(
            main.BASE_URL + "/api/channels/cine%20amore/streams", timeout=main.TIMEOUT)

    def test_direct_hls_is_preferred_over_temporary_proxy_and_iframe(self):
        session = MagicMock()
        session.get.return_value = response([
            stream("https://example.test/embed", "iframe"),
            stream("https://proxy.test/live.m3u8?exp=1", box="us"),
            stream("https://origin.test/live.m3u8"),
        ])
        self.assertEqual(main.get_stream_url(session, "one"), "https://origin.test/live.m3u8")

    def test_proxy_hls_is_usable_when_direct_hls_is_absent(self):
        session = MagicMock()
        session.get.return_value = response([stream("https://proxy.test/live.m3u8", box="eu")])
        self.assertEqual(main.get_stream_url(session, "one"), "https://proxy.test/live.m3u8")

    def test_api_name_wins_and_missing_name_uses_catalog_fallback(self):
        session = MagicMock()
        session.get.return_value = response(payload={
            "ok": True, "name": "RTA Sport", "streams": [stream()]})
        self.assertEqual(main.get_stream_entry(session, "one", "Fallback"),
                         {"name": "RTA Sport", "url": "https://example.test/live.m3u8"})
        session.get.return_value = response(payload={"ok": True, "streams": [stream()]})
        self.assertEqual(main.get_stream_entry(session, "one", "Fallback")["name"], "Fallback")

    def test_unavailable_and_geoblocked_sources_are_not_exported(self):
        session = MagicMock()
        session.get.return_value = response([stream(neverOk=True)])
        self.assertIsNone(main.get_stream_url(session, "one"))
        session.get.return_value = response(payload={
            "ok": True, "geoBlocked": True, "streams": [stream()]})
        self.assertIsNone(main.get_stream_url(session, "one"))

    def test_hls_type_is_case_insensitive_and_invalid_hls_is_retryable(self):
        session = MagicMock()
        session.get.return_value = response([stream(kind="HLS")])
        self.assertEqual(main.get_stream_url(session, "one"), "https://example.test/live.m3u8")
        session.get.return_value = response([{"streamType": "hls", "url": "~%%%"}])
        with self.assertRaises(ValueError):
            main.get_stream_url(session, "one")

    def test_missing_hls_is_skipped_without_requesting_media_or_file(self):
        for streams in ([], [stream("https://example.test/embed", "iframe")],
                        [stream("https://example.test/player", "htmlvideo")]):
            with self.subTest(streams=streams):
                session = MagicMock()
                session.get.return_value = response(streams)
                self.assertIsNone(main.get_stream_url(session, "one"))
                self.assertEqual(session.get.call_count, 1)

    def test_invalid_source_does_not_hide_later_valid_hls(self):
        session = MagicMock()
        session.get.return_value = response([
            {"streamType": "hls", "url": "~%%%", "box": None},
            stream("https://example.test/valid.m3u8"),
        ])
        self.assertEqual(main.get_stream_url(session, "one"), "https://example.test/valid.m3u8")

    def test_malformed_json_and_schema_are_errors(self):
        malformed = response()
        malformed._content = b"<html>Temporary server error</html>"
        for reply in (malformed, response(payload=[]), response(payload={"streams": "bad"})):
            with self.subTest(content=reply.content):
                session = MagicMock()
                session.get.return_value = reply
                with self.assertRaises(ValueError):
                    main.get_stream_url(session, "one")


class KeyboardMenuTests(unittest.TestCase):
    """Реальные клавиши меню через изолированный терминальный ввод."""

    def test_alphabetical_navigation_with_arrows_and_enter(self):
        countries = {"Poland": "poland", "Albania": "albania", "Italy": "italy"}
        with create_pipe_input() as keyboard:
            keyboard.send_text("\x1b[B\x1b[B\x1b[A\r")
            with create_app_session(input=keyboard, output=DummyOutput()):
                self.assertEqual(main.choose_countries(countries), ["Italy"])

    def test_ctrl_c_cancels_without_exporting(self):
        with tempfile.TemporaryDirectory() as directory, create_pipe_input() as keyboard:
            keyboard.send_text("\x03")
            with create_app_session(input=keyboard, output=DummyOutput()), \
                    patch.object(main, "OUTPUT_DIR", Path(directory)), \
                    patch.object(main, "create_session"), \
                    patch.object(main, "get_countries", return_value={"Italy": main.BASE_URL + "/tv-by-country/italy"}), \
                    patch.object(main, "export_country") as export, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main.main(), 0)
            export.assert_not_called()


class CatalogAndQueueTests(unittest.TestCase):
    """Кеш стран и последовательный запуск выбранных действий без сети."""

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(main, "OUTPUT_DIR", directory))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.path = directory / ".countries.json"
        self.countries = {name: main.BASE_URL + "/tv-by-country/" + name.lower()
                          for name in ("Italy", "Poland")}
        factory = stack.enter_context(patch.object(main, "create_session"))
        self.session = factory.return_value.__enter__.return_value
        self.fetch = stack.enter_context(patch.object(main, "get_countries", return_value=self.countries))
        self.select = stack.enter_context(patch.object(main, "choose_countries", return_value=list(self.countries)))
        self.action = stack.enter_context(patch.object(main, "choose_action", return_value="new"))
        self.export = stack.enter_context(patch.object(main, "export_country", return_value=True))

    def test_catalog_cache_expires_after_one_day(self):
        self.assertEqual(main.country_catalog(self.session), self.countries)
        created = self.path.stat().st_mtime
        fresh = {"Andorra": main.BASE_URL + "/tv-by-country/andorra"}
        self.fetch.return_value = fresh
        with patch.object(main.time, "time", return_value=created + 86399):
            self.assertEqual(main.country_catalog(self.session), self.countries)
            self.fetch.assert_called_once_with(self.session)
        with patch.object(main.time, "time", return_value=created + 86401):
            self.assertEqual(main.country_catalog(self.session), fresh)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), fresh)

    def test_expired_catalog_still_works_during_network_failure(self):
        self.path.write_text(json.dumps(self.countries), encoding="utf-8")
        self.fetch.side_effect = requests.ConnectionError("offline")
        with patch.object(main.time, "time", return_value=self.path.stat().st_mtime + 90000):
            self.assertEqual(main.country_catalog(self.session), self.countries)
        self.fetch.assert_called_once_with(self.session)

    def test_invalid_cached_destination_is_replaced(self):
        self.path.write_text('{"Italy": "https://example.test/tv-by-country/italy"}', encoding="utf-8")
        self.assertEqual(main.country_catalog(self.session), self.countries)
        self.fetch.assert_called_once_with(self.session)

    def test_back_restores_selection_and_new_runs_only_final_queue(self):
        self.select.side_effect = [["Poland"], ["Italy", "Poland"]]
        self.action.side_effect = ["back", "new"]
        self.assertEqual(main.main(), 0)
        self.fetch.assert_called_once_with(self.session)
        second = self.select.call_args_list[1]
        self.assertEqual(second.kwargs.get("initial") or second.args[1], ["Poland"])
        self.assertEqual([call.args[:3] for call in self.export.call_args_list],
                         [(self.session, name, url) for name, url in self.countries.items()])

    def test_check_runs_only_for_saved_playlists(self):
        main.playlist_path("Italy").write_text("#EXTM3U\n#EXTINF:-1,One\nhttps://example.test/tv\n")
        self.action.return_value = "check"
        with patch.object(main, "check_saved", return_value=True) as check:
            self.assertEqual(main.main(), 0)
        check.assert_called_once_with("Italy")
        self.export.assert_not_called()

    def test_resume_and_update_use_available_country_data(self):
        main.save_progress("Italy", {"source": "tvivu-streams", "version": 1, "country": "Italy",
                                    "channels": {"one": "One"}, "processed": [], "entries": {}})
        main.playlist_path("Italy").write_text("#EXTM3U\n#EXTINF:-1,One\nhttps://example.test/tv\n")
        self.select.return_value = ["Italy"]
        for action in ("resume", "update"):
            with self.subTest(action=action):
                self.action.return_value = action
                self.export.reset_mock()
                self.assertEqual(main.main(), 0)
                self.assertEqual(self.action.call_args.args, (["Italy"], {"Italy"}, {"Italy"}))
                self.export.assert_called_once()
                self.assertEqual(self.export.call_args.args[:3], (self.session, "Italy", self.countries["Italy"]))
                self.assertEqual(self.export.call_args.kwargs.get("mode", "resume"), action)

    def test_queue_continues_after_failure_and_reports_it(self):
        self.export.side_effect = [requests.Timeout("offline"), True]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main.main(), 1)
        self.assertEqual(self.export.call_count, 2)


class IsolatedExportTests(unittest.TestCase):
    """Плейлист, новые контрольные точки и продолжение в порядке каталога."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, name, value in (
            (main, "OUTPUT_DIR", Path(directory.name)),
            (main, "tqdm", MagicMock()),
            (main, "check_hls", MagicMock(return_value=True)),
            (main, "PlaylistProgress", MagicMock()),
            (main.time, "time", lambda: 1000),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.output = io.StringIO()
        for redirect in (contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output)):
            redirect.__enter__()
            self.addCleanup(redirect.__exit__, None, None, None)
        self.state = {
            "version": 1, "source": "tvivu-streams", "country": "Italy",
            "channels": {"one": "One", "two": "Two", "three": "Three"},
            "processed": [], "entries": {}, "retry_at": 0,
        }

    def test_playlist_is_utf8_with_country_group_and_unchanged_urls(self):
        path = main.save_playlist("Italy", [("Città", "https://example.test/a?b=1&c=2"),
                                            ("Two", "http://example.test/live")])
        self.assertEqual(path, main.OUTPUT_DIR / "Italy.m3u8")
        content = path.read_text(encoding="utf-8")
        self.assertEqual(content.count("#EXTM3U"), 1)
        self.assertEqual(content.count("#EXTINF"), 2)
        self.assertIn('group-title="Italy"', content)
        self.assertIn("Città", content)
        self.assertIn("https://example.test/a?b=1&c=2\n", content)
        self.assertNotIn(b"\r", path.read_bytes())

    def test_txt_matches_playlist_with_one_blank_line_between_channels(self):
        entries = [("Città", "https://a.test/1?x=1&y=2"), ("Two", "https://b.test/2"),
                   ("Three", "https://c.test/3")]
        path = main.save_playlist("Italy", entries)
        expected = "#EXTM3U\n" + "\n\n".join(
            f'#EXTINF:-1 group-title="Italy" tvg-name="{name}",{name}\n{url}'
            for name, url in entries
        ) + "\n"
        self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
        self.assertEqual((main.OUTPUT_DIR / "Italy.txt").read_bytes(), path.read_bytes())
        self.assertEqual([(r["name"], r["url"]) for r in main.read_saved("Italy")], entries)

    def test_empty_result_does_not_overwrite_existing_playlist(self):
        path = main.OUTPUT_DIR / "Italy.m3u8"
        path.write_bytes(b"previous result")
        with self.assertRaises(ValueError):
            main.save_playlist("Italy", [])
        self.assertEqual(path.read_bytes(), b"previous result")

    def test_m3u_checkpoint_is_not_loaded_or_modified(self):
        old = main.OUTPUT_DIR / ".Italy.m3u.progress.json"
        old.write_text('{"version": 2, "source": "tvivu-m3u"}', encoding="utf-8")
        before = old.read_bytes()
        self.assertEqual(main.progress_path("Italy").name, ".Italy.streams.progress.json")
        self.assertIsNone(main.load_progress("Italy"))
        main.save_progress("Italy", self.state)
        self.assertEqual(main.load_progress("Italy"), self.state)
        self.assertEqual(old.read_bytes(), before)

    def test_resume_uses_saved_entry_and_catalog_order(self):
        self.state["processed"] = ["three"]
        self.state["entries"] = {"three": {"name": "Three", "url": "https://example.test/three"}}
        main.save_progress("Italy", self.state)
        session = MagicMock()
        session.get.side_effect = [response([stream("https://example.test/one")]),
                                   response([stream("https://example.test/two")])]
        with patch.object(main, "get_channels") as listing:
            self.assertTrue(main.export_country(session, "Italy", "unused"))
        listing.assert_not_called()
        self.assertEqual([call.args[0] for call in session.get.call_args_list], [
            main.BASE_URL + "/api/channels/one/streams", main.BASE_URL + "/api/channels/two/streams"])
        content = (main.OUTPUT_DIR / "Italy.m3u8").read_text(encoding="utf-8")
        self.assertLess(content.index("https://example.test/one"), content.index("https://example.test/two"))
        self.assertLess(content.index("https://example.test/two"), content.index("https://example.test/three"))
        self.assertFalse(main.progress_path("Italy").exists())

    def test_http_404_and_no_hls_are_skipped_but_transient_error_remains_pending(self):
        session = MagicMock()
        session.get.side_effect = [response(status=404), response([]), response(status=500)]
        with patch.object(main, "get_channels", return_value=self.state["channels"]):
            self.assertFalse(main.export_country(session, "Italy", "unused"))
        saved = main.load_progress("Italy")
        self.assertEqual(saved["processed"], ["one", "two"])
        self.assertEqual(saved["entries"], {})
        self.assertFalse((main.OUTPUT_DIR / "Italy.m3u8").exists())

    def test_retry_after_saves_partial_result_and_cooldown_before_resume(self):
        final = main.OUTPUT_DIR / "Italy.m3u8"
        final.write_bytes(b"previous")
        session = MagicMock()
        session.get.side_effect = [response([stream("https://example.test/one")]),
                                   response(status=429, headers={"Retry-After": "900"})]
        with patch.object(main, "get_channels", return_value=self.state["channels"]):
            with self.assertRaises(main.ServerPause):
                main.export_country(session, "Italy", "unused")
        state = main.load_progress("Italy")
        self.assertEqual(state["processed"], ["one"])
        self.assertEqual(state["entries"]["one"]["url"], "https://example.test/one")
        self.assertEqual(state["retry_at"], 1900)
        self.assertEqual(float((main.OUTPUT_DIR / ".tvivu_retry_at").read_text()), 1900)
        self.assertIn("https://example.test/one", (main.OUTPUT_DIR / "Italy.partial.m3u8").read_text())
        self.assertEqual(final.read_bytes(), b"previous")
        self.assertEqual(session.get.call_count, 2)

    def test_fresh_results_have_metadata_and_exclude_broken_sources(self):
        session = MagicMock()
        session.get.side_effect = [
            response(payload={"ok": True, "name": 'City "1", live', "countryCode": "IT",
                              "glyph": "film", "streams": [stream("https://a.test/ok")]}),
            response([stream("https://b.test/broken")]), response([]),
        ]
        main.check_hls.side_effect = [True, False]
        with patch.object(main, "get_channels", return_value=self.state["channels"]):
            self.assertTrue(main.export_country(session, "Italy", "unused"))
        records = main.read_saved("Italy")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["tvg-logo"], "https://tvivu.com/g/film")
        self.assertEqual(records[0]["tvg-country"], "IT")
        self.assertEqual(records[0]["name"], 'City "1", live')
        self.assertEqual(records[0]["tvivu-slug"], "one")

    def test_update_refreshes_broken_expired_and_new_only(self):
        main.save_playlist("Italy", [
            {"name": "First", "url": "https://a.test/ok", "tvivu-slug": "one"},
            {"name": "Two", "url": "https://b.test/broken", "tvivu-slug": "two"},
            {"name": "Three", "url": "https://c.test/temp?exp=999", "tvivu-slug": "three"},
            {"name": "Removed", "url": "https://d.test/gone", "tvivu-slug": "gone"},
        ])
        main.check_hls.side_effect = lambda url: "broken" not in url
        session = MagicMock()
        session.get.side_effect = [response([stream("https://e.test/" + s)]) for s in ("two", "three", "new")]
        catalog = {**self.state["channels"], "new": "New"}
        with patch.object(main, "get_channels", return_value=catalog):
            self.assertTrue(main.export_country(session, "Italy", "unused", mode="update"))
        self.assertEqual([x.args[0].split("/")[-2] for x in session.get.call_args_list],
                         ["two", "three", "new"])
        self.assertEqual([x["url"] for x in main.read_saved("Italy")],
                         ["https://a.test/ok", "https://e.test/two", "https://e.test/three", "https://e.test/new"])
        self.assertNotIn("https://d.test/gone", [x.args[0] for x in main.check_hls.call_args_list])
        panel = main.PlaylistProgress.return_value.__enter__.return_value
        fetched = [call.kwargs["fetched"] for call in panel.show.call_args_list]
        self.assertEqual(fetched, sorted(fetched))
        self.assertEqual(panel.show.call_args.kwargs["retries"], 1)

    def test_check_saved_does_not_change_playlist_or_contact_catalog(self):
        path = main.save_playlist("Italy", [("One", "https://a.test/ok"), ("Two", "https://b.test/bad")])
        old = path.read_bytes()
        main.check_hls.side_effect = [True, False]
        with patch.object(main, "get_stream_sources") as api:
            self.assertFalse(main.check_saved("Italy"))
        api.assert_not_called()
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(main.check_hls.call_count, 2)

    def test_partial_on_interrupt_then_resume_replaces_only_at_completion(self):
        path = main.save_playlist("Italy", [("Before", "https://test.example/old")])
        old = path.read_bytes()
        session = MagicMock()
        session.get.side_effect = [response([stream("https://a.test/first")]), KeyboardInterrupt()]
        with patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            with self.assertRaises(KeyboardInterrupt):
                main.export_country(session, "Italy", "unused", mode="new")
        self.assertEqual(path.read_bytes(), old)
        partial = main.OUTPUT_DIR / "Italy.partial.m3u8"
        self.assertEqual(path.with_suffix(".txt").read_bytes(), old)
        self.assertFalse(partial.with_suffix(".txt").exists())
        self.assertIn("https://a.test/first", partial.read_text())
        session.get.side_effect = [response([stream("https://b.test/second")])]
        self.assertTrue(main.export_country(session, "Italy", "unused"))
        self.assertFalse(partial.exists())
        self.assertEqual(len(main.read_saved("Italy")), 2)
        self.assertEqual(path.with_suffix(".txt").read_bytes(), path.read_bytes())

    def test_hls_timeout_remains_pending_and_preserves_previous_result(self):
        final = main.save_playlist("Italy", [("Before", "https://test.example/old")])
        old = final.read_bytes()
        main.check_hls.side_effect = [True, main.HlsTemporaryError("timeout")]
        session = MagicMock()
        session.get.side_effect = [response([stream()]), response([stream("https://test.example/temp")])]
        with patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            self.assertFalse(main.export_country(session, "Italy", "unused"))
        self.assertEqual(final.read_bytes(), old)
        self.assertEqual(main.load_progress("Italy")["processed"], ["one"])
        self.assertTrue(main.playlist_path("Italy", partial=True).exists())

    def test_old_entries_survive_second_interruption_until_verified(self):
        self.state["processed"] = ["two", "three"]
        self.state["entries"] = {slug: {"url": "https://a.test/" + slug, "name": slug}
                                 for slug in self.state["processed"]}
        main.save_progress("Italy", self.state)
        main.check_hls.side_effect = [True, KeyboardInterrupt(), True, True]
        session = MagicMock()
        session.get.return_value = response([stream("https://a.test/one")])
        with self.assertRaises(KeyboardInterrupt):
            main.export_country(session, "Italy", "unused")
        self.assertNotIn("https://a.test/two", main.playlist_path("Italy", True).read_text())
        self.assertTrue(main.export_country(session, "Italy", "unused"))
        self.assertEqual(len(main.read_saved("Italy")), 3)
        self.assertEqual(session.get.call_count, 1)

    def test_check_rejects_truncated_file_even_with_valid_first_entry(self):
        for tail in ("#EXTINF:-1,Missing", "#EXTINF:-1,Missing\n#EXTINF:-1,Other\nhttps://a.test/ok"):
            with self.subTest(tail=tail):
                path = main.save_playlist("Italy", [("One", "https://a.test/ok")])
                path.write_bytes(path.read_bytes() + tail.encode())
                with self.assertRaises(ValueError):
                    main.check_saved("Italy")
        main.check_hls.assert_not_called()

    def test_link_expiring_during_collection_is_refreshed_before_publish(self):
        session = MagicMock()
        session.get.side_effect = [response([stream("https://a.test/temp?exp=1002")]),
                                   response([stream("https://b.test/live")]),
                                   response([stream("https://a.test/fresh")])]
        clock = FakeClock()

        def verify(url):
            clock.sleep(1.5)
            return True

        main.check_hls.side_effect = verify
        with patch.object(main.time, "time", clock.time), \
                patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            self.assertTrue(main.export_country(session, "Italy", "unused"))
        self.assertEqual([x["url"] for x in main.read_saved("Italy")],
                         ["https://a.test/fresh", "https://b.test/live"])

    def test_update_does_not_repeat_recent_no_hls_or_extend_its_lifetime(self):
        session = MagicMock()
        session.get.side_effect = [response([stream()]), response([]), response([stream("https://b.test/live")])]
        with patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            self.assertTrue(main.export_country(session, "Italy", "unused", mode="new"))
            with patch.object(main.time, "time", return_value=1000 + main.CACHE_TTL - 10):
                self.assertTrue(main.export_country(session, "Italy", "unused", mode="update"))
                self.assertEqual(session.get.call_count, 2)
            with patch.object(main.time, "time", return_value=1000 + main.CACHE_TTL + 10):
                self.assertTrue(main.export_country(session, "Italy", "unused", mode="update"))
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(len(main.read_saved("Italy")), 2)

    def test_refresh_stale_checkpoint_catalog_drops_removed_and_keeps_good_urls(self):
        self.state.update(catalog_at=1000, processed=["one", "two"],
                          entries={slug: {"name": slug, "url": "https://a.test/" + slug, "checked_at": 1000}
                                   for slug in ("one", "two")})
        main.save_progress("Italy", self.state)
        session = MagicMock()
        session.get.return_value = response([stream("https://b.test/added")])
        with patch.object(main.time, "time", return_value=1000 + main.CACHE_TTL), \
                patch.object(main, "get_channels", return_value={"two": "Two", "new": "New"}):
            self.assertTrue(main.export_country(session, "Italy", "unused"))
        self.assertEqual([item["tvivu-slug"] for item in main.read_saved("Italy")], ["two", "new"])
        self.assertEqual(session.get.call_count, 1)

    def test_expired_api_urls_are_pending_and_never_cached_as_missing(self):
        old = main.save_playlist("Italy", [("Before", "https://a.test/old")])
        content = old.read_bytes()
        session = MagicMock()
        session.get.side_effect = [response([stream()]), response([stream("https://a.test/?exp=30")])]
        with patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            self.assertFalse(main.export_country(session, "Italy", "unused", mode="new"))
        self.assertEqual(old.read_bytes(), content)
        self.assertEqual(main.load_progress("Italy")["processed"], ["one"])
        self.assertFalse(main.recent_skips("Italy"))

    def test_explicit_new_collection_can_replace_broken_checkpoint(self):
        main.progress_path("Italy").write_text("{", encoding="utf-8")
        session = MagicMock()
        session.get.return_value = response([stream()])
        with patch.object(main, "get_channels", return_value={"one": "One"}):
            self.assertTrue(main.export_country(session, "Italy", "unused", mode="new"))
        self.assertEqual(len(main.read_saved("Italy")), 1)

    def test_resuming_update_uses_previous_playlist_after_pause(self):
        path = main.save_playlist("Italy", [("Two", "https://a.test/two")])
        old = path.read_bytes()
        session = MagicMock()
        session.get.side_effect = [response(status=429, headers={"Retry-After": "100"}),
                                   response([stream("https://a.test/one")])]
        with patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}):
            with self.assertRaises(main.ServerPause):
                main.export_country(session, "Italy", "unused", mode="update")
        self.assertEqual(path.read_bytes(), old)
        with patch.object(main.time, "time", return_value=1101):
            self.assertTrue(main.run_country(session, "Italy", "unused", "resume"))
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual([x["tvivu-slug"] for x in main.read_saved("Italy")], ["one", "two"])

    def test_skip_cache_expired_during_pause_returns_channel_to_queue(self):
        self.state.update(mode="update", catalog_at=1000, processed=["two"],
                          no_hls={"two": 1001 - main.CACHE_TTL})
        main.save_progress("Italy", self.state)
        session = MagicMock()
        session.get.side_effect = [response([stream("https://a.test/" + slug)])
                                   for slug in self.state["channels"]]
        with patch.object(main.time, "time", return_value=1006):
            self.assertTrue(main.export_country(session, "Italy", "unused"))
        self.assertEqual([x["tvivu-slug"] for x in main.read_saved("Italy")], ["one", "two", "three"])

    def test_active_checkpoint_pause_prevents_requests_even_on_restart(self):
        self.state["retry_at"] = 1900
        main.save_progress("Italy", self.state)
        for restart in (False, True):
            session = MagicMock()
            with self.assertRaises(main.ServerPause):
                main.export_country(session, "Italy", "unused", restart=restart)
            session.get.assert_not_called()

    def test_invalid_checkpoint_is_rejected(self):
        for values in ({"source": "tvivu-m3u"}, {"processed": ["missing"]},
                       {"retry_at": float("nan")}, {"retry_at": float("inf")},
                       {"entries": {"missing": {"name": "Bad", "url": "https://example.test"}}}):
            with self.subTest(values=values):
                main.save_progress("Italy", {**self.state, **values})
                with self.assertRaises(ValueError):
                    main.load_progress("Italy")


class PanelTests(unittest.TestCase):
    def test_static_summary_follows_channel_counts_and_is_on_its_own_line(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with main.PlaylistProgress("Italy", 4) as panel:
                panel.set_country_code(123)
                panel.set_country_code("IT")
                panel.set_country_code("IT")
                panel.show("One", "Получение URL", fetched=2, checked=2, working=1,
                           unavailable=0, skipped=1, errors=0, retries=0)
                panel.show("", "Пауза", fetched=3, checked=3, working=2, unavailable=0,
                           skipped=1, errors=0, retries=1)
            print("Итог")
        rendered = output.getvalue()
        self.assertIn("Проверка HLS", rendered)
        self.assertIn("Пауза", rendered)
        self.assertIn("3/4", rendered)
        self.assertIn("\nИтог\n", rendered)
        self.assertLessEqual(rendered.count("🇮🇹"), 1)


class StreamsSessionTests(unittest.TestCase):
    """Запросы через настоящую Session, подмену транспорта и виртуальные часы."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = FakeClock()
        self.sent = []
        for target, name, value in (
            (main, "OUTPUT_DIR", Path(directory.name)),
            (main, "tqdm", MagicMock()),
            (main, "check_hls", MagicMock(return_value=True)),
            (main, "PlaylistProgress", MagicMock()),
            (main.time, "time", self.clock.time),
            (main.time, "monotonic", self.clock.monotonic),
            (main.time, "sleep", self.clock.sleep),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def transport(self, outcomes):
        outcomes = iter(outcomes)

        def send(request, **kwargs):
            self.sent.append((request, self.clock.time()))
            reply = next(outcomes)
            reply.request = request
            reply.url = request.url
            return reply

        return patch.object(main.HTTPAdapter, "send", side_effect=send)

    def test_retry_after_stops_without_another_request(self):
        with self.transport([response(status=429, headers={"Retry-After": "3600"})]), \
                main.create_session() as session:
            with self.assertRaises(main.ServerPause) as caught:
                main.get_stream_url(session, "one")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(caught.exception.seconds, 3600)

    def test_cooldown_does_not_shorten_active_deadline(self):
        main.save_cooldown(3600)
        main.save_cooldown(10)
        self.assertEqual(float((main.OUTPUT_DIR / ".tvivu_retry_at").read_text()), 4600)

    def test_ordinary_api_requests_keep_identity_and_use_shared_pacing(self):
        with self.transport([response([stream()]), response([stream()])]), main.create_session() as session:
            main.get_stream_url(session, "one")
            main.get_stream_url(session, "two")
        first, second = [request for request, _ in self.sent]
        self.assertEqual(first.headers["User-Agent"], second.headers["User-Agent"])
        self.assertEqual([when for _, when in self.sent], [1000, 1000 + main.REQUEST_DELAY])

    def test_cooldown_waits_then_automatically_resumes_same_country(self):
        replies = [response([stream("https://example.test/one")]),
                   response(status=429, headers={"Retry-After": "3"}),
                   response([stream("https://example.test/two")])]
        with self.transport(replies), \
                patch.object(main, "get_countries", return_value={"Italy": "italy"}) as countries, \
                patch.object(main, "choose_countries", return_value=["Italy"]) as menu, \
                patch.object(main, "choose_action", return_value="new"), \
                patch.object(main, "get_channels", return_value={"one": "One", "two": "Two"}) as channels, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main.main(), 0)
        countries.assert_called_once()
        menu.assert_called_once()
        channels.assert_called_once()
        self.assertEqual([request.url for request, _ in self.sent], [
            main.BASE_URL + "/api/channels/one/streams",
            *[main.BASE_URL + "/api/channels/two/streams"] * 2])
        self.assertGreaterEqual(self.sent[2][1], self.sent[1][1] + 3)
        content = (main.OUTPUT_DIR / "Italy.m3u8").read_text(encoding="utf-8")
        self.assertEqual(content.count("https://example.test/one"), 1)
        self.assertEqual(content.count("https://example.test/two"), 1)
        self.assertFalse(main.progress_path("Italy").exists())
        self.assertFalse((main.OUTPUT_DIR / ".tvivu_retry_at").exists())


if __name__ == "__main__":
    unittest.main()
