import asyncio
import base64
from contextlib import chdir, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit
import zlib

from bs4 import BeautifulSoup
import redis

import details
import listings
from pipeline_config import validate_courses
import upload_to_redis as upload


def course(number="1", term="1080", year=2027):
    return {"id": f"cn{number}tc{term}", "term_year": year,
            "term_season": "Spring", "enrolled": 10}


def snapshot(courses):
    return base64.b64encode(zlib.compress(json.dumps(courses).encode()))


class ListingTests(unittest.TestCase):
    def test_search_explicitly_requests_spring_2027(self):
        query = parse_qs(urlsplit(listings.listing_search_url("101")).query)
        self.assertEqual(query, {"keywords": ["101"]})
        selection = urlsplit(listings.term_selection_url())
        self.assertEqual(selection.path, '/more/SelectTerm!selectTerm.action')
        self.assertEqual(parse_qs(selection.query), {"selectedTermCode": ["1080"]})

    def test_selection_search_and_pagination_share_a_session_in_order(self):
        session = MagicMock()
        responses = []
        for content in [b'true', b'<script>totalRecords : 51</script>', b'<div>page two</div>']:
            response = MagicMock()
            response.read = AsyncMock(return_value=content)
            context = MagicMock()
            context.__aenter__ = AsyncMock(return_value=response)
            context.__aexit__ = AsyncMock(return_value=False)
            responses.append(context)
        session.get.side_effect = responses
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=session)
        context.__aexit__ = AsyncMock(return_value=False)
        with patch.object(listings.aiohttp, 'ClientSession', return_value=context):
            asyncio.run(listings.fetch(listings.listing_search_url('101')))
        self.assertEqual([call.args[0] for call in session.get.call_args_list], [
            listings.term_selection_url(), listings.listing_search_url('101'),
            'https://more.app.vanderbilt.edu/more/SearchClassesExecute!switchPage.action?pageNum=2',
        ])

    def test_rejects_wrong_term_from_catalog(self):
        html = '<td id="classNumber_1" onclick="show({classNumber : \'1\', termCode : \'1060\'})"></td>'
        with self.assertRaisesRegex(ValueError, "expected 1080"):
            listings.scrape_listings_for_keyword(BeautifulSoup(html, "lxml"), "101")

    def test_full_discovery_replaces_old_terms_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path("data").mkdir()
            path = Path("data/course_listings.json")
            path.write_text(json.dumps([{"classNumber": "9", "termCode": "1060"}]))
            current = {"classNumber": "1", "termCode": "1080"}
            listings.update_course_listings([current, current])
            self.assertEqual(json.loads(path.read_text()), [current])

    def test_empty_and_wrong_term_discovery_preserve_previous_file(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path("data").mkdir()
            path = Path("data/course_listings.json")
            path.write_text("previous baseline")
            for result in [[], [{"classNumber": "1", "termCode": "1060"}]]:
                with self.assertRaises(ValueError):
                    listings.update_course_listings(result)
                self.assertEqual(path.read_text(), "previous baseline")

    def test_failed_keyword_after_retry_does_not_publish_partial_discovery(self):
        async def fail_one(url, addon, session, semaphore, retry_attempt=0):
            if addon == "001":
                return [], False, url, addon
            return [{"classNumber": addon, "termCode": "1080"}], True, url, addon
        with patch.object(listings, "process_keyword", side_effect=fail_one), \
                patch.object(listings, "update_course_listings") as write, \
                redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Discovery incomplete"):
                asyncio.run(listings.iterate_keywords(max_concurrent=1))
        write.assert_not_called()

    def test_invalid_search_page_is_not_treated_as_zero_results(self):
        with self.assertRaisesRegex(ValueError, "missing totalRecords"):
            listings.find_total_records(BeautifulSoup("<h1>Service unavailable</h1>", "lxml"))

    def test_legitimate_empty_search_result_is_accepted(self):
        soup = BeautifulSoup('<div>No classes found.</div>', 'lxml')
        self.assertEqual(listings.find_total_records(soup), 0)


class DetailTests(unittest.TestCase):
    def test_old_delta_baseline_fails_before_network(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path("data").mkdir()
            Path("data/course_listings.json").write_text(json.dumps([{"classNumber": "1", "termCode": "1060"}]))
            with patch.object(details.aiohttp, "ClientSession") as session:
                with self.assertRaisesRegex(ValueError, "only term 1080"):
                    asyncio.run(details.iterate_listings())
            session.assert_not_called()

    def test_refresh_preserves_failed_current_course_and_removes_old_term(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            Path("data").mkdir()
            Path("data/course_listings.json").write_text(json.dumps([
                {"classNumber": number, "termCode": "1080"} for number in ["1", "2"]
            ]))
            path = Path("data/data.json")
            path.write_text(json.dumps([course("1"), course("2"), course("3", "1060", 2026)]))
            async def refresh(listing, *args, **kwargs):
                if listing["classNumber"] == "2":
                    return None, False, listing
                updated = course("1")
                updated["enrolled"] = 11
                return updated, True, listing
            with patch.object(details, "process_listing", side_effect=refresh), redirect_stdout(io.StringIO()):
                asyncio.run(details.iterate_listings(max_concurrent=1))
            result = {c["id"]: c for c in json.loads(path.read_text())}
            self.assertEqual(set(result), {"cn1tc1080", "cn2tc1080"})
            self.assertEqual(result["cn1tc1080"]["enrolled"], 11)
            self.assertEqual(result["cn2tc1080"]["enrolled"], 10)


class UploadTests(unittest.TestCase):
    def test_invalid_dataset_never_touches_redis(self):
        for dataset in [[], [course("1", "1060", 2026)], [course(year=2026)], [course(), course("2", "1060", 2026)]]:
            r = MagicMock()
            with self.assertRaises(ValueError):
                upload.upload_courses(r, dataset)
            self.assertEqual(r.mock_calls, [])

    def test_prunes_only_other_term_keys_and_preserves_current_snapshot_records(self):
        r = MagicMock()
        existing = [course("1"), course("2"), course("3", "1060", 2026)]
        r.get.return_value = snapshot(existing)
        r.scan_iter.return_value = [b"course:cn1tc1080", b"course:cn3tc1060", b"course:custom", b"courses:all:compressed"]
        r.delete.return_value = 1
        r.pipeline.return_value.execute.return_value = [True]
        r.json.return_value.get.side_effect = lambda key: next((c for c in existing if key == 'course:' + c['id']), None)
        updated = course("1")
        updated["enrolled"] = 11
        with patch.object(upload, "tqdm"), redirect_stdout(io.StringIO()):
            upload.upload_courses(r, [updated])
        r.delete.assert_called_once_with(b"course:cn3tc1060")
        published = json.loads(zlib.decompress(base64.b64decode(r.set.call_args.args[1])))
        self.assertEqual({c["id"] for c in published}, {"cn1tc1080", "cn2tc1080"})
        r.pipeline.return_value.json.return_value.set.assert_called_once_with('course:cn1tc1080', '$', updated)
        validate_courses(published)

    def test_corrupt_serving_snapshot_fails_before_deletions_or_writes(self):
        r = MagicMock()
        r.get.return_value = b"corrupt snapshot"
        with self.assertRaises(Exception):
            upload.upload_courses(r, [course()])
        r.delete.assert_not_called()
        r.set.assert_not_called()
        r.pipeline.assert_not_called()

    def test_rejected_snapshot_write_does_not_delete_the_old_snapshot(self):
        r = MagicMock()
        r.get.return_value = snapshot([course()])
        r.scan_iter.return_value = [b"course:cn1tc1080"]
        r.json.return_value.get.return_value = course()
        r.set.side_effect = redis.exceptions.OutOfMemoryError("memory limit")
        with patch.object(upload, "tqdm"), patch.object(upload.time, "sleep"), redirect_stdout(io.StringIO()):
            with self.assertRaises(redis.exceptions.OutOfMemoryError):
                upload.upload_courses(r, [course()])
        r.delete.assert_not_called()

    def test_memory_retry_only_replays_rejected_writes(self):
        r = MagicMock()
        first, second = MagicMock(), MagicMock()
        r.pipeline.side_effect = [first, second]
        first.execute.return_value = [True, redis.exceptions.OutOfMemoryError('memory limit')]
        second.execute.return_value = [True]
        with patch.object(upload.time, 'sleep') as sleep, redirect_stdout(io.StringIO()):
            upload.write_course_batch(r, [course('1'), course('2')])
        self.assertEqual(first.json.return_value.set.call_count, 2)
        second.json.return_value.set.assert_called_once_with('course:cn2tc1080', '$', course('2'))
        sleep.assert_called_once_with(2)

    def test_non_memory_errors_fail_immediately(self):
        r = MagicMock()
        r.pipeline.return_value.execute.return_value = [redis.exceptions.ResponseError('wrong type')]
        with patch.object(upload.time, 'sleep') as sleep:
            with self.assertRaises(redis.exceptions.ResponseError):
                upload.write_course_batch(r, [course()])
        sleep.assert_not_called()

    def test_persistent_memory_failure_has_bounded_retries(self):
        r = MagicMock()
        r.pipeline.return_value.execute.return_value = [redis.exceptions.OutOfMemoryError('memory limit')]
        with patch.object(upload.time, 'sleep') as sleep, redirect_stdout(io.StringIO()):
            with self.assertRaises(redis.exceptions.OutOfMemoryError):
                upload.write_course_batch(r, [course()])
        self.assertEqual(r.pipeline.call_count, len(upload.OOM_RETRY_DELAYS) + 1)
        self.assertEqual(sleep.call_count, len(upload.OOM_RETRY_DELAYS))


if __name__ == "__main__":
    unittest.main()
