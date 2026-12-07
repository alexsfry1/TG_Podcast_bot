import asyncio
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import requests
from telegram.error import BadRequest, NetworkError, TimedOut

import main


def make_entry(number: int):
    return {
        "id": str(number),
        "title": f"Episode {number}",
        "enclosures": [
            {
                "href": f"https://example.test/{number}.mp3",
                "type": "audio/mpeg",
            }
        ],
    }


class PublishProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, "config.json")

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_config(self, **overrides):
        config = {
            "rss_url": "https://example.test/feed.xml",
            "channel": "@channel",
            "last_published_id": "0",
        }
        config.update(overrides)
        main.save_config(self.config_path, config)
        return config

    async def test_max_items_publishes_oldest_unseen_without_skipping(self):
        parsed = SimpleNamespace(
            bozo=False,
            entries=[make_entry(number) for number in range(10, -1, -1)],
            feed={},
        )
        config = self.write_config(max_items_per_run=3)
        posted = []

        async def fake_publish(*args, **kwargs):
            posted.append(args[2]["id"])

        with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
            main,
            "publish_entry",
            fake_publish,
        ):
            await main.publish_new_entries(object(), config, self.config_path)
            self.assertEqual(posted, ["1", "2", "3"])
            self.assertEqual(main.load_config(self.config_path)["last_published_id"], "3")

            posted.clear()
            config = main.load_config(self.config_path)
            await main.publish_new_entries(object(), config, self.config_path)

        self.assertEqual(posted, ["4", "5", "6"])
        self.assertEqual(main.load_config(self.config_path)["last_published_id"], "6")

    async def test_successful_entry_is_checkpointed_before_later_failure(self):
        parsed = SimpleNamespace(
            bozo=False,
            entries=[make_entry(number) for number in range(3, -1, -1)],
            feed={},
        )
        config = self.write_config()
        attempted = []

        async def fail_on_second(*args, **kwargs):
            attempted.append(args[2]["id"])
            if len(attempted) == 2:
                raise RuntimeError("simulated failure")

        with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
            main,
            "publish_entry",
            fail_on_second,
        ):
            with self.assertRaises(RuntimeError):
                await main.publish_new_entries(object(), config, self.config_path)

        self.assertEqual(attempted, ["1", "2"])
        self.assertEqual(main.load_config(self.config_path)["last_published_id"], "1")

    async def test_checkpoint_preserves_config_changes_made_during_publish(self):
        parsed = SimpleNamespace(
            bozo=False,
            entries=[make_entry(1), make_entry(0)],
            feed={},
        )
        config = self.write_config(language="ru")
        config_lock = asyncio.Lock()

        async def change_language_while_publishing(*args, **kwargs):
            async with config_lock:
                latest = main.load_config(self.config_path)
                latest["language"] = "en"
                main.save_config(self.config_path, latest)

        with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
            main,
            "publish_entry",
            change_language_while_publishing,
        ):
            await main.publish_new_entries(
                object(),
                config,
                self.config_path,
                config_lock=config_lock,
            )

        saved = main.load_config(self.config_path)
        self.assertEqual(saved["language"], "en")
        self.assertEqual(saved["last_published_id"], "1")


class FormattingTests(unittest.TestCase):
    def test_original_link_is_preserved_in_full_caption(self):
        url = "https://example.test/" + "x" * 300
        result = main.append_original_link("A" * 1024, url, "ru")
        self.assertLessEqual(len(result), 1024)
        self.assertIn(url, result)

    def test_fallback_link_is_preserved_with_long_description(self):
        url = "https://example.test/" + "x" * 300
        text = main.format_text({"title": "Title", "summary": "B" * 5000})
        result = main.build_fallback_message(text, url, "ru")
        self.assertLessEqual(len(result), main.MAX_MESSAGE_LENGTH)
        self.assertIn(url, result)


class FileSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_save_config_is_private_and_valid(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "config.json")
            main.save_config(path, {"bot_token": "secret", "value": 1})
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path, "r", encoding="utf-8") as config_file:
                self.assertEqual(json.load(config_file)["value"], 1)
            self.assertEqual(os.listdir(temp_dir), ["config.json"])

    def test_failed_config_write_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = os.path.join(temp_dir, "config.json")
            main.save_config(path, {"value": 1})
            with self.assertRaises(TypeError):
                main.save_config(path, {"value": object()})

            self.assertEqual(main.load_config(path)["value"], 1)
            self.assertEqual(os.listdir(temp_dir), ["config.json"])

    def test_failed_transcode_removes_output_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            original_named_temp = tempfile.NamedTemporaryFile

            def named_temp_in_test_dir(*args, **kwargs):
                kwargs["dir"] = temp_dir
                return original_named_temp(*args, **kwargs)

            error = subprocess.CalledProcessError(1, ["ffmpeg"])
            with patch.object(
                main.tempfile,
                "NamedTemporaryFile",
                side_effect=named_temp_in_test_dir,
            ), patch.object(main.subprocess, "run", side_effect=error):
                with self.assertRaises(RuntimeError):
                    main.transcode_audio("input.mp3", 64)

            self.assertEqual(os.listdir(temp_dir), [])

    async def test_oversized_transcode_is_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            input_path = os.path.join(temp_dir, "input.mp3")
            output_path = os.path.join(temp_dir, "output.mp3")
            with open(input_path, "wb") as input_file:
                input_file.write(b"input")
            with open(output_path, "wb") as output_file:
                output_file.write(b"too large")

            bot = SimpleNamespace(send_message=AsyncMock())
            entry = {
                "title": "Episode",
                "enclosures": [
                    {"href": "https://example.test/audio.mp3", "type": "audio/mpeg"}
                ],
            }
            with patch.object(main, "download_to_temp", return_value=input_path), patch.object(
                main,
                "get_audio_duration_seconds",
                return_value=60,
            ), patch.object(main, "transcode_audio", return_value=output_path):
                await main.publish_entry(
                    bot,
                    "@channel",
                    entry,
                    {},
                    max_upload_bytes=1,
                    max_source_bytes=100,
                    transcode_enabled=True,
                    send_original_link=True,
                    audio_send_mode="upload",
                    max_thumb_source_bytes=100,
                    language="ru",
                )

            self.assertFalse(os.path.exists(input_path))
            self.assertFalse(os.path.exists(output_path))
            bot.send_message.assert_awaited_once()


class TelegramSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_ambiguous_send_error_is_not_retried(self):
        calls = 0

        async def failing_call():
            nonlocal calls
            calls += 1
            raise NetworkError("ambiguous failure")

        with self.assertRaises(NetworkError):
            await main.call_telegram_once("test", failing_call)
        self.assertEqual(calls, 1)

    async def test_local_cover_fallback_is_treated_as_sent(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as cover_file:
            cover_path = cover_file.name

        bot = SimpleNamespace(
            send_photo=AsyncMock(
                side_effect=[
                    BadRequest("cannot fetch cover URL"),
                    SimpleNamespace(message_id=41),
                ]
            ),
            send_audio=AsyncMock(),
        )
        entry = {
            "title": "Episode",
            "image": "https://example.test/cover.jpg",
            "enclosures": [
                {"href": "https://example.test/audio.mp3", "type": "audio/mpeg"}
            ],
        }
        with patch.object(main, "build_thumbnail", return_value=cover_path):
            await main.publish_entry(
                bot,
                "@channel",
                entry,
                {},
                max_upload_bytes=100,
                max_source_bytes=100,
                transcode_enabled=False,
                send_original_link=True,
                audio_send_mode="url",
                max_thumb_source_bytes=100,
                language="ru",
            )

        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertIsNone(bot.send_audio.await_args.kwargs["caption"])
        self.assertFalse(os.path.exists(cover_path))

    async def test_cover_is_deleted_when_audio_publication_fails(self):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as cover_file:
            cover_path = cover_file.name

        bot = SimpleNamespace(
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=42)),
            send_audio=AsyncMock(side_effect=BadRequest("fatal audio error")),
            delete_message=AsyncMock(),
        )
        entry = {
            "title": "Episode",
            "image": "https://example.test/cover.jpg",
            "enclosures": [
                {"href": "https://example.test/audio.mp3", "type": "audio/mpeg"}
            ],
        }
        with patch.object(main, "build_thumbnail", return_value=cover_path):
            with self.assertRaises(BadRequest):
                await main.publish_entry(
                    bot,
                    "@channel",
                    entry,
                    {},
                    max_upload_bytes=100,
                    max_source_bytes=100,
                    transcode_enabled=False,
                    send_original_link=True,
                    audio_send_mode="url",
                    max_thumb_source_bytes=100,
                    language="ru",
                )

        bot.delete_message.assert_awaited_once_with(chat_id="@channel", message_id=42)
        self.assertFalse(os.path.exists(cover_path))


class BackgroundProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_all_returns_while_work_continues_in_background(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            main.save_config(
                config_path,
                {
                    "admin_ids": [7],
                    "channel": "@channel",
                    "rss_url": "https://example.test/feed.xml",
                    "language": "ru",
                },
            )
            release_work = asyncio.Event()

            async def fake_publish(*args, **kwargs):
                await release_work.wait()
                return 2

            class FakeApplication:
                def __init__(self):
                    self.task = None

                def create_task(self, coroutine, **kwargs):
                    self.task = asyncio.create_task(coroutine)
                    return self.task

            application = FakeApplication()
            message = SimpleNamespace(reply_text=AsyncMock())
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=7),
                effective_message=message,
            )
            context = SimpleNamespace(
                bot=object(),
                bot_data={"config_path": config_path},
                application=application,
            )

            with patch.object(main, "publish_new_entries", fake_publish):
                await main.process_all_podcast(update, context)
                self.assertIsNotNone(application.task)
                self.assertFalse(application.task.done())
                self.assertTrue(context.bot_data[main.PUBLISH_LOCK_KEY].locked())
                release_work.set()
                await application.task

            self.assertFalse(context.bot_data[main.PUBLISH_LOCK_KEY].locked())
            self.assertGreaterEqual(message.reply_text.await_count, 2)



def make_dated_entry(number: int, day: int):
    entry = make_entry(number)
    entry["published_parsed"] = time.struct_time((2026, 1, day, 12, 0, 0, 0, 1, 0))
    return entry


class FakeResponse:
    def __init__(self, status=200, content=b"", url="", headers=None):
        self.status_code = status
        self.content = content
        self.url = url
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __bool__(self):
        # Mirrors requests.Response: an error status is falsy.
        return self.status_code < 400

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def iter_content(self, chunk_size=1):
        yield self.content


class FakeJob:
    def __init__(self, name, interval, data):
        self.name = name
        self.interval = interval
        self.data = data
        self.removed = False

    def schedule_removal(self):
        self.removed = True


class FakeJobQueue:
    def __init__(self):
        self.jobs = []

    def get_jobs_by_name(self, name):
        return [job for job in self.jobs if job.name == name and not job.removed]

    def run_repeating(self, callback, interval, first, data, name):
        job = FakeJob(name, interval, data)
        self.jobs.append(job)
        return job


def make_admin_update(user_id=7):
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id),
        effective_message=message,
    )
    return update, message


class SkipNoAudioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, "config.json")

    def tearDown(self):
        self.temp_dir.cleanup()

    async def run_publish(self, entries, process_all=False, **config_overrides):
        config = {
            "rss_url": "https://example.test/feed.xml",
            "channel": "@channel",
            "last_published_id": "0",
            "process_all_delay_seconds": 0,
        }
        config.update(config_overrides)
        main.save_config(self.config_path, config)
        parsed = SimpleNamespace(bozo=False, entries=entries, feed={})
        posted = []
        statuses = []

        async def fake_publish(*args, **kwargs):
            posted.append(args[2]["id"])

        async def status(text):
            statuses.append(text)

        with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
            main, "publish_entry", fake_publish
        ):
            count = await main.publish_new_entries(
                object(),
                config,
                self.config_path,
                process_all=process_all,
                status_callback=status,
            )
        return count, posted, statuses

    async def test_entry_without_audio_is_skipped_and_checkpointed(self):
        no_audio = {"id": "2", "title": "Trailer", "enclosures": []}
        entries = [make_entry(3), no_audio, make_entry(1), make_entry(0)]
        count, posted, statuses = await self.run_publish(entries)

        self.assertEqual(posted, ["1", "3"])
        self.assertEqual(count, 2)
        self.assertEqual(main.load_config(self.config_path)["last_published_id"], "3")
        self.assertTrue(any("Trailer" in text for text in statuses))

    async def test_skip_at_the_end_still_moves_checkpoint(self):
        no_audio = {"id": "2", "title": "Trailer", "enclosures": []}
        count, posted, _ = await self.run_publish([no_audio, make_entry(1), make_entry(0)])

        self.assertEqual(posted, ["1"])
        self.assertEqual(count, 1)
        self.assertEqual(main.load_config(self.config_path)["last_published_id"], "2")

        # A rerun has nothing left to do.
        count, posted, _ = await self.run_publish(
            [no_audio, make_entry(1), make_entry(0)], last_published_id="2"
        )
        self.assertEqual((count, posted), (0, []))

    async def test_process_all_skips_entry_without_audio(self):
        no_audio = {"id": "1", "title": "Trailer", "enclosures": []}
        count, posted, _ = await self.run_publish(
            [make_entry(2), no_audio, make_entry(0)], process_all=True
        )

        self.assertEqual(posted, ["0", "2"])
        self.assertEqual(count, 2)
        saved = main.load_config(self.config_path)
        self.assertEqual(saved["process_all_last_id"], "2")

    async def test_failing_status_callback_does_not_break_skip(self):
        no_audio = {"id": "1", "title": "Trailer", "enclosures": []}
        main.save_config(
            self.config_path,
            {"rss_url": "u", "channel": "@c", "last_published_id": "0"},
        )
        parsed = SimpleNamespace(bozo=False, entries=[no_audio, make_entry(0)], feed={})

        async def broken_status(text):
            raise NetworkError("status failed")

        with patch.object(main, "fetch_feed", return_value=parsed):
            count = await main.publish_new_entries(
                object(),
                main.load_config(self.config_path),
                self.config_path,
                status_callback=broken_status,
            )
        self.assertEqual(count, 0)
        self.assertEqual(main.load_config(self.config_path)["last_published_id"], "1")


class FeedFetchTests(unittest.TestCase):
    def test_feed_is_fetched_with_timeout_and_final_url_as_base(self):
        rss = (
            b'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
            b"<item><guid>a</guid><title>A</title><link>ep/page</link>"
            b'<enclosure url="https://x.test/ep.mp3" type="audio/mpeg" length="1"/></item>'
            b"</channel></rss>"
        )
        response = FakeResponse(
            content=rss,
            url="https://cdn.example.test/podcast/feed.xml",
            headers={"Content-Type": "application/rss+xml"},
        )
        with patch.object(main.requests, "get", return_value=response) as get:
            parsed = main.fetch_feed("https://example.test/feed")

        self.assertIsNotNone(get.call_args.kwargs.get("timeout"))
        # Relative links resolve against the final (post-redirect) feed URL,
        # as they did when feedparser fetched the URL itself.
        self.assertEqual(
            parsed.entries[0].link,
            "https://cdn.example.test/podcast/ep/page",
        )
        self.assertEqual(main.get_audio_url(parsed.entries[0]), "https://x.test/ep.mp3")

    def test_feed_http_error_is_raised(self):
        with patch.object(main.requests, "get", return_value=FakeResponse(status=500)):
            with self.assertRaises(requests.HTTPError):
                main.fetch_feed("https://example.test/feed")


class SubprocessTimeoutTests(unittest.TestCase):
    def run_in_temp_dir(self, func, *args):
        with tempfile.TemporaryDirectory() as temp_dir:
            original_named_temp = tempfile.NamedTemporaryFile

            def named_temp_in_test_dir(*a, **kwargs):
                kwargs["dir"] = temp_dir
                return original_named_temp(*a, **kwargs)

            error = subprocess.TimeoutExpired(["ffmpeg"], 1)
            with patch.object(
                main.tempfile, "NamedTemporaryFile", side_effect=named_temp_in_test_dir
            ), patch.object(main.subprocess, "run", side_effect=error) as run:
                try:
                    result = func(*args)
                except RuntimeError as exc:
                    result = exc
            return result, run.call_count, os.listdir(temp_dir)

    def test_transcode_timeout_raises_and_cleans_up(self):
        result, calls, leftovers = self.run_in_temp_dir(main.transcode_audio, "in.mp3", 64)
        self.assertIsInstance(result, RuntimeError)
        self.assertEqual(leftovers, [])

    def test_thumbnail_timeout_stops_after_first_attempt(self):
        result, calls, leftovers = self.run_in_temp_dir(main.create_thumbnail, "in.jpg")
        self.assertIsNone(result)
        self.assertEqual(calls, 1)
        self.assertEqual(leftovers, [])

    def test_ffprobe_timeout_raises(self):
        error = subprocess.TimeoutExpired(["ffprobe"], 1)
        with patch.object(main.subprocess, "run", side_effect=error):
            with self.assertRaises(RuntimeError):
                main.get_audio_duration_seconds("in.mp3")


class OrderingTests(unittest.IsolatedAsyncioTestCase):
    def ids(self, entries):
        return [entry["id"] for entry in entries]

    def test_oldest_first_feed_is_sorted_newest_first(self):
        entries = [make_dated_entry(n, n + 1) for n in range(4)]
        self.assertEqual(self.ids(main.order_entries_newest_first(entries)), ["3", "2", "1", "0"])

    def test_equal_dates_keep_feed_order(self):
        entries = [make_dated_entry(1, 5), make_dated_entry(2, 5), make_dated_entry(0, 1)]
        self.assertEqual(self.ids(main.order_entries_newest_first(entries)), ["1", "2", "0"])

    def test_updated_parsed_is_used_without_published(self):
        older = make_entry(0)
        older["updated_parsed"] = time.struct_time((2026, 1, 1, 0, 0, 0, 0, 1, 0))
        newer = make_dated_entry(1, 9)
        self.assertEqual(self.ids(main.order_entries_newest_first([older, newer])), ["1", "0"])

    def test_partial_dates_keep_feed_order(self):
        entries = [make_dated_entry(0, 1), make_entry(5), make_dated_entry(2, 9)]
        self.assertEqual(self.ids(main.order_entries_newest_first(entries)), ["0", "5", "2"])

    async def test_oldest_first_feed_publishes_only_new_entries(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            config = {
                "rss_url": "u",
                "channel": "@c",
                "last_published_id": "2",
                "max_items_per_run": 1,
            }
            main.save_config(config_path, config)
            entries = [make_dated_entry(n, n + 1) for n in range(5)]
            parsed = SimpleNamespace(bozo=False, entries=entries, feed={})
            posted = []

            async def fake_publish(*args, **kwargs):
                posted.append(args[2]["id"])

            with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
                main, "publish_entry", fake_publish
            ):
                await main.publish_new_entries(object(), config, config_path)

            self.assertEqual(posted, ["3"])


class ConfigValueTests(unittest.IsolatedAsyncioTestCase):
    def test_string_keys_stay_strings(self):
        self.assertEqual(main.parse_config_value("12345", "last_published_id"), "12345")
        self.assertEqual(main.parse_config_value("0", "last_published_id"), "0")
        self.assertEqual(main.parse_config_value("null", "process_all_last_id"), "null")
        self.assertEqual(main.parse_config_value('"abc"', "last_published_id"), "abc")
        self.assertEqual(main.parse_config_value("", "last_published_id"), "")

    def test_other_keys_still_parse_json(self):
        self.assertEqual(main.parse_config_value("12345", "max_items_per_run"), 12345)
        self.assertEqual(main.parse_config_value("-100123", "channel"), -100123)
        self.assertEqual(main.parse_config_value("@chan", "channel"), "@chan")

    def test_getters_survive_non_string_values(self):
        self.assertEqual(main.get_language({"language": 1}), main.DEFAULT_LANGUAGE)
        self.assertEqual(main.get_language({"language": None}), main.DEFAULT_LANGUAGE)
        self.assertEqual(
            main.get_audio_send_mode({"audio_send_mode": 5}), main.DEFAULT_AUDIO_SEND_MODE
        )

    def test_size_getters_reject_non_finite_values(self):
        for raw in ("nan", "inf", float("nan"), float("inf")):
            self.assertEqual(
                main.get_max_upload_bytes({"max_upload_mb": raw}),
                main.DEFAULT_MAX_UPLOAD_BYTES,
            )
            self.assertEqual(
                main.get_max_source_bytes({"max_source_mb": raw}),
                main.DEFAULT_MAX_SOURCE_BYTES,
            )
            self.assertEqual(
                main.get_max_thumb_source_bytes({"max_thumb_source_mb": raw}),
                main.DEFAULT_MAX_THUMB_BYTES,
            )

    async def test_numeric_ids_in_legacy_config_do_not_crash(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            config = {"rss_url": "u", "channel": "@c", "last_published_id": 0}
            main.save_config(config_path, config)
            parsed = SimpleNamespace(
                bozo=False, entries=[make_entry(1), make_entry(0)], feed={}
            )
            posted = []

            async def fake_publish(*args, **kwargs):
                posted.append(args[2]["id"])

            with patch.object(main, "fetch_feed", return_value=parsed), patch.object(
                main, "publish_entry", fake_publish
            ):
                await main.publish_new_entries(object(), config, config_path)
            self.assertEqual(posted, ["1"])

    async def run_update_config(self, raw, initial=None):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            config = {"admin_ids": [7], "language": "en"}
            config.update(initial or {})
            main.save_config(config_path, config)
            update, message = make_admin_update()
            job_queue = FakeJobQueue()
            context = SimpleNamespace(
                bot_data={"config_path": config_path},
                args=raw.split(" "),
                job_queue=job_queue,
            )
            with self.assertNoLogs(level="ERROR"):
                await main.update_config(update, context)
            return (
                main.load_config(config_path),
                message.reply_text.await_args.args[0],
                job_queue,
            )

    async def test_update_config_keeps_numeric_id_as_string(self):
        saved, reply, _ = await self.run_update_config("last_published_id:12345")
        self.assertEqual(saved["last_published_id"], "12345")
        self.assertEqual(reply, "Updated last_published_id.")

    async def test_update_config_success_reply_in_russian(self):
        saved, reply, _ = await self.run_update_config(
            "rss_url:https://example.test/feed.xml", initial={"language": "ru"}
        )
        self.assertEqual(saved["rss_url"], "https://example.test/feed.xml")
        self.assertEqual(reply, "Обновил rss_url.")

    async def test_update_config_changes_language(self):
        saved, reply, _ = await self.run_update_config("language:RU")
        self.assertEqual(saved["language"], "ru")
        self.assertEqual(reply, "Обновил language.")

    async def test_update_config_rejects_unknown_language(self):
        saved, reply, _ = await self.run_update_config("language:de")
        self.assertEqual(saved["language"], "en")
        self.assertEqual(reply, "Invalid value for language: de. Allowed: ru, en")

    async def test_update_config_normalizes_audio_send_mode(self):
        saved, reply, _ = await self.run_update_config("audio_send_mode:URL")
        self.assertEqual(saved["audio_send_mode"], "url")
        self.assertEqual(reply, "Updated audio_send_mode.")

    async def test_update_config_reschedules_auto_check(self):
        saved, reply, job_queue = await self.run_update_config(
            "auto_check_interval_seconds:3600"
        )
        self.assertEqual(saved["auto_check_interval_seconds"], 3600)
        self.assertEqual(reply, "Updated auto_check_interval_seconds.")
        active = job_queue.get_jobs_by_name(main.AUTO_CHECK_JOB_NAME)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].interval, 3600)

    async def test_update_config_toggles_auto_check_without_piling_up_jobs(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            main.save_config(
                config_path,
                {"admin_ids": [7], "language": "en", "auto_check_enabled": False},
            )
            job_queue = FakeJobQueue()
            main.schedule_auto_check_job(job_queue, config_path, 86400)
            for raw, expected in (
                ("auto_check_enabled:true", True),
                ("auto_check_enabled:false", False),
                ("auto_check_enabled:true", True),
            ):
                update, message = make_admin_update()
                context = SimpleNamespace(
                    bot_data={"config_path": config_path},
                    args=[raw],
                    job_queue=job_queue,
                )
                with self.assertNoLogs(level="ERROR"):
                    await main.update_config(update, context)
                self.assertEqual(
                    message.reply_text.await_args.args[0],
                    "Updated auto_check_enabled.",
                )
                self.assertIs(main.load_config(config_path)["auto_check_enabled"], expected)
                self.assertEqual(
                    len(job_queue.get_jobs_by_name(main.AUTO_CHECK_JOB_NAME)), 1
                )

    async def test_myid_recovers_after_bad_language(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            main.save_config(config_path, {"language": 1})
            update, message = make_admin_update(user_id=99)
            context = SimpleNamespace(bot_data={"config_path": config_path})
            await main.myid(update, context)
            self.assertIn("99", message.reply_text.await_args.args[0])


class AutoCheckTests(unittest.IsolatedAsyncioTestCase):
    def test_schedule_replaces_existing_job(self):
        job_queue = FakeJobQueue()
        main.schedule_auto_check_job(job_queue, "c.json", 100)
        main.schedule_auto_check_job(job_queue, "c.json", 200)
        main.schedule_auto_check_job(job_queue, "c.json", 300)
        active = job_queue.get_jobs_by_name(main.AUTO_CHECK_JOB_NAME)
        self.assertEqual([job.interval for job in active], [300])

    async def test_interval_change_reschedules_and_still_checks_once(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            main.save_config(
                config_path,
                {
                    "rss_url": "u",
                    "channel": "@c",
                    "auto_check_enabled": True,
                    "auto_check_interval_seconds": 600,
                },
            )
            job_queue = FakeJobQueue()
            main.schedule_auto_check_job(job_queue, config_path, 86400)
            current_job = job_queue.get_jobs_by_name(main.AUTO_CHECK_JOB_NAME)[0]
            context = SimpleNamespace(
                job=current_job,
                job_queue=job_queue,
                bot=object(),
                bot_data={},
            )
            publish = AsyncMock(return_value=0)
            with patch.object(main, "publish_new_entries", publish):
                await main.auto_check_job(context)

            publish.assert_awaited_once()
            active = job_queue.get_jobs_by_name(main.AUTO_CHECK_JOB_NAME)
            self.assertEqual([job.interval for job in active], [600])

    async def test_disabled_tick_does_nothing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = os.path.join(temp_dir, "config.json")
            main.save_config(
                config_path,
                {"rss_url": "u", "channel": "@c", "auto_check_enabled": False},
            )
            job_queue = FakeJobQueue()
            main.schedule_auto_check_job(job_queue, config_path, 86400)
            context = SimpleNamespace(
                job=job_queue.jobs[0], job_queue=job_queue, bot=object(), bot_data={}
            )
            publish = AsyncMock(return_value=0)
            with patch.object(main, "publish_new_entries", publish):
                await main.auto_check_job(context)
            publish.assert_not_awaited()


class AmbiguousErrorTests(unittest.IsolatedAsyncioTestCase):
    async def publish_with_audio_error(self, error, mode="url", **extra):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as cover_file:
            cover_path = cover_file.name
        bot = SimpleNamespace(
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=42)),
            send_audio=AsyncMock(side_effect=error),
            send_message=AsyncMock(side_effect=error),
            delete_message=AsyncMock(),
        )
        entry = {
            "title": "Episode",
            "image": "https://example.test/cover.jpg",
            "enclosures": [{"href": "https://example.test/a.mp3", "type": "audio/mpeg"}],
        }
        with patch.object(main, "build_thumbnail", return_value=cover_path):
            with self.assertRaises(type(error)):
                await main.publish_entry(
                    bot,
                    "@channel",
                    entry,
                    {},
                    max_upload_bytes=100,
                    max_source_bytes=100,
                    transcode_enabled=False,
                    send_original_link=True,
                    audio_send_mode=mode,
                    max_thumb_source_bytes=100,
                    language="ru",
                    **extra,
                )
        return bot

    async def test_timed_out_audio_keeps_cover(self):
        bot = await self.publish_with_audio_error(TimedOut("timeout"))
        bot.delete_message.assert_not_awaited()

    async def test_network_error_audio_keeps_cover(self):
        bot = await self.publish_with_audio_error(NetworkError("connection reset"))
        bot.delete_message.assert_not_awaited()

    async def test_bad_request_audio_deletes_cover(self):
        bot = await self.publish_with_audio_error(BadRequest("bad"))
        bot.delete_message.assert_awaited_once()

    async def test_ambiguous_fallback_message_keeps_cover(self):
        too_large = main.AudioTooLargeError("too large")
        with patch.object(main, "download_to_temp", side_effect=too_large):
            bot = await self.publish_with_audio_error(TimedOut("timeout"), mode="upload")
        bot.send_message.assert_awaited_once()
        bot.delete_message.assert_not_awaited()


class ThumbnailTests(unittest.TestCase):
    def test_oversized_thumbnail_source_is_skipped(self):
        too_large = main.AudioTooLargeError("too large")
        with patch.object(main, "download_to_temp", side_effect=too_large) as download, patch.object(
            main, "create_thumbnail"
        ) as create:
            self.assertIsNone(main.build_thumbnail("https://example.test/big.jpg", 10))
        download.assert_called_once()
        create.assert_not_called()


class HtmlAndAudioUrlTests(unittest.TestCase):
    def test_escaped_angle_brackets_are_kept(self):
        self.assertEqual(main.strip_html("a &lt;b&gt; c"), "a <b> c")

    def test_tags_are_removed_and_entities_unescaped_once(self):
        self.assertEqual(
            main.strip_html("<p>One &amp; two</p><p>&amp;lt;x&amp;gt;</p>"),
            "One & two\n&lt;x&gt;",
        )

    def test_line_breaks_and_lists(self):
        self.assertEqual(
            main.strip_html("A<br/>B<ul><li>x</li><li>y</li></ul>"),
            "A\nB- x\n- y",
        )

    def test_audio_url_variants(self):
        def entry(href, enc_type):
            return {"enclosures": [{"href": href, "type": enc_type}]}

        for href, enc_type in (
            ("https://x.test/e.mp3?u=1", ""),
            ("https://x.test/e.mp3#t=10", None),
            ("https://x.test/E.MP3", ""),
            ("https://x.test/stream", "Audio/MPEG"),
        ):
            self.assertEqual(main.get_audio_url(entry(href, enc_type)), href)
        self.assertIsNone(main.get_audio_url(entry("https://x.test/v.mp4", "video/mp4")))
        self.assertIsNone(main.get_audio_url(entry("https://x.test/mp3/page", None)))

    def test_audio_url_in_links(self):
        entry = {"links": [{"rel": "enclosure", "href": "https://x.test/e.mp3?a=b"}]}
        self.assertEqual(main.get_audio_url(entry), "https://x.test/e.mp3?a=b")


class DownloadRetryTests(unittest.TestCase):
    def download(self, responses):
        with patch.object(main.requests, "get", side_effect=responses) as get, patch.object(
            main.time, "sleep"
        ):
            try:
                path = main.download_to_temp("https://x.test/a.mp3", ".mp3", 1000)
            except requests.RequestException as exc:
                return exc, get.call_count
        os.remove(path)
        return path, get.call_count

    def test_404_is_not_retried(self):
        result, calls = self.download([FakeResponse(status=404)] * 3)
        self.assertIsInstance(result, requests.HTTPError)
        self.assertEqual(calls, 1)

    def test_408_and_429_are_retried(self):
        for status in (408, 429):
            result, calls = self.download(
                [FakeResponse(status=status), FakeResponse(content=b"ok")]
            )
            self.assertIsInstance(result, str)
            self.assertEqual(calls, 2)

    def test_5xx_and_connection_errors_are_retried(self):
        result, calls = self.download(
            [
                FakeResponse(status=503),
                requests.ConnectionError("reset"),
                FakeResponse(content=b"ok"),
            ]
        )
        self.assertIsInstance(result, str)
        self.assertEqual(calls, 3)


class UploadLimitTests(unittest.IsolatedAsyncioTestCase):
    async def run_upload(self, file_size, transcode_enabled=False):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as audio_file:
            audio_file.write(b"x" * file_size)
            audio_path = audio_file.name
        bot = SimpleNamespace(send_audio=AsyncMock(), send_message=AsyncMock())
        entry = {
            "title": "Episode",
            "enclosures": [{"href": "https://example.test/a.mp3", "type": "audio/mpeg"}],
        }
        with patch.object(main, "download_to_temp", return_value=audio_path) as download:
            await main.publish_entry(
                bot,
                "@channel",
                entry,
                {},
                max_upload_bytes=10,
                max_source_bytes=1000,
                transcode_enabled=transcode_enabled,
                send_original_link=True,
                audio_send_mode="upload",
                max_thumb_source_bytes=100,
                language="ru",
            )
        self.assertFalse(os.path.exists(audio_path))
        return bot, download

    async def test_download_limit_is_upload_limit_without_transcode(self):
        _, download = await self.run_upload(5)
        self.assertEqual(download.call_args.args[2], 10)

    async def test_download_limit_is_source_limit_with_transcode(self):
        _, download = await self.run_upload(5, transcode_enabled=True)
        self.assertEqual(download.call_args.args[2], 1000)

    async def test_oversized_file_falls_back_to_link_without_upload(self):
        bot, _ = await self.run_upload(50)
        bot.send_audio.assert_not_awaited()
        bot.send_message.assert_awaited_once()


class ErrorHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_handler_logs_with_traceback(self):
        error = RuntimeError("boom")
        with self.assertLogs(level="ERROR") as logs:
            await main.error_handler(None, SimpleNamespace(error=error))
        self.assertIn("boom", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
