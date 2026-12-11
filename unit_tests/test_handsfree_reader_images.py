"""The case reader can be given the comment screenshots themselves.

A picture embedded in an IPS comment reaches the case reader as text: a
separate vision call describes it and the description becomes a comment row.
That call sees one comment, not the case, and its text is capped - so the
reader could miss what the picture showed. With the setting
"reader_sees_images" the pictures are also kept and put into the reader's own
call, each under the row that describes it. With the setting off nothing
changes: no extra download, and the reader's prompt is the same string.
"""
import base64
import shutil
import tempfile
import types
import unittest
from pathlib import Path

from services.handsfree import case_reader
from services.handsfree.comment_images import (
    MAX_DIRECT_IMAGES, annotate_case_comments, newest_first_quota)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16
HOST = "https://intel.file.force.com/servlet/rtaImage?refid="
READER_REPLY = ('{"clean_description": "x", "issue_times": [], "missing_info": [], '
                '"issue_domain": "Others", "action_owner": "intel", "next_action": "n"}')


def _img(name):
    return f'<img src="{HOST}{name}">'


class _Ips:
    """Three comments, oldest first: C1 (1 image), C2 (text only), C3 (2 images)."""
    FIELD_RICH_BODY = "Core_IPS_Rich_Comment__c"

    def __init__(self, comments=None, fail=()):
        self.fetched = []
        self.fail = set(fail)
        self.comments = comments or [
            {"Id": "C3", "CreatedDate": "2026-06-22T01:00:00.000+0000",
             "Core_IPS_Comment_Author_Type__c": "Partner",
             "Core_IPS_Rich_Comment__c": "<p>after the update</p>" + _img("c3a") + _img("c3b")},
            {"Id": "C2", "CreatedDate": "2026-06-21T01:00:00.000+0000",
             "Core_IPS_Comment_Author_Type__c": "Agent",
             "Core_IPS_Rich_Comment__c": "<p>please retest</p>"},
            {"Id": "C1", "CreatedDate": "2026-06-20T01:00:00.000+0000",
             "Core_IPS_Comment_Author_Type__c": "Partner",
             "Core_IPS_Rich_Comment__c": "<p>see</p>" + _img("c1a")},
        ]

    def get_case_comments(self, case_id):
        return list(self.comments)

    def fetch_binary(self, url, max_bytes=0):
        self.fetched.append(url.rsplit("=", 1)[-1])
        if url.rsplit("=", 1)[-1] in self.fail:
            return None
        return ("image/png", PNG + url.rsplit("=", 1)[-1].encode())


class _Describer:
    """The vision call of comment_images: one description per image block."""

    def __init__(self, answer=True):
        self.model = "claude-sonnet-5-5"
        self.calls = 0
        self.answer = answer

    def chat(self, messages, system_content=None):
        self.calls += 1
        if not self.answer:
            raise RuntimeError("vision is down")
        n = sum(1 for b in messages[0]["content"] if b.get("type") == "image")
        return '{"images": [' + ", ".join(f'"shot {k}"' for k in range(1, n + 1)) + "]}"


class _Sandbox(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hf_reader_img_"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.cache = self.dir / "image_descriptions.json"
        self.base = [["2026-06-20 01:00:00", "Partner", "see"],
                     ["2026-06-21 01:00:00", "Agent", "please retest"],
                     ["2026-06-22 01:00:00", "Partner", "after the update"]]


class TestThePicturesAreKeptForTheReader(_Sandbox):

    def test_off_a_cached_comment_is_not_downloaded_again(self):
        """Setting off: the second run of a case costs no download and no vision call."""
        ips, llm = _Ips(), _Describer()
        annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache)
        first = (list(ips.fetched), llm.calls)
        rows, info = annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache)

        self.assertEqual(first, (["c1a", "c3a", "c3b"], 2))
        self.assertEqual((ips.fetched, llm.calls), (["c1a", "c3a", "c3b"], 2))
        self.assertEqual(len(rows), 5)
        self.assertEqual([i["comment_id"] for i in info], ["C1", "C3"])

    def test_on_every_row_with_images_keeps_its_pictures(self):
        """Setting on: each synthetic row comes with the pictures it describes."""
        ips, llm, kept = _Ips(), _Describer(), []
        rows, info = annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache,
                                            keep_images=kept)

        self.assertEqual(ips.fetched, ["c1a", "c3a", "c3b"])      # one download serves both uses
        self.assertEqual(llm.calls, 2)
        self.assertEqual([len(k["images"]) for k in kept], [1, 2])
        self.assertEqual([k["row_text"] for k in kept], [rows[3][2], rows[4][2]])
        self.assertIn("1) shot 1 2) shot 2", kept[1]["row_text"])
        self.assertEqual(kept[1]["images"][1], ("image/png", PNG + b"c3b"))
        self.assertEqual(len(info), 2)

    def test_on_a_cached_comment_is_downloaded_again_but_not_described_again(self):
        """The descriptions stay cached; only the pictures are fetched for the reader."""
        ips, llm = _Ips(), _Describer()
        annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache)
        kept = []
        rows, _info = annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache,
                                             keep_images=kept)

        self.assertEqual(llm.calls, 2)
        self.assertEqual(ips.fetched, ["c1a", "c3a", "c3b"] * 2)
        self.assertEqual([len(k["images"]) for k in kept], [1, 2])
        self.assertEqual(kept[0]["row_text"], rows[3][2])

    def test_on_a_picture_without_a_description_still_reaches_the_reader(self):
        """The vision call fails: the row says so and the pictures are kept."""
        ips, llm, kept = _Ips(), _Describer(answer=False), []
        rows, info = annotate_case_comments(ips, llm, "500A", self.base, cache_path=self.cache,
                                            keep_images=kept)

        self.assertEqual(info, [])
        self.assertEqual(len(rows), 5)
        self.assertTrue(rows[4][2].endswith("2 images; no text description is available."))
        self.assertEqual([len(k["images"]) for k in kept], [1, 2])
        self.assertEqual(kept[1]["row_text"], rows[4][2])

    def test_off_a_picture_without_a_description_adds_no_row(self):
        """Setting off keeps today's behaviour: no description, no row."""
        rows, info = annotate_case_comments(_Ips(), _Describer(answer=False), "500A", self.base,
                                            cache_path=self.cache)

        self.assertEqual((rows, info), (self.base, []))

    def test_on_the_newest_comments_get_the_pictures_first(self):
        """More pictures than the reader is given: the oldest comment goes without."""
        many = [{"Id": f"C{n}", "CreatedDate": f"2026-06-{10 + n:02d}T01:00:00.000+0000",
                 "Core_IPS_Comment_Author_Type__c": "Partner",
                 "Core_IPS_Rich_Comment__c": "".join(_img(f"c{n}{k}") for k in "abc")}
                for n in (1, 2, 3)]
        ips, kept = _Ips(comments=many), []
        annotate_case_comments(ips, _Describer(), "500A", [], cache_path=self.cache,
                               keep_images=kept)

        self.assertEqual(MAX_DIRECT_IMAGES, 8)
        self.assertEqual([(k["date"][:10], len(k["images"])) for k in kept],
                         [("2026-06-11", 2), ("2026-06-12", 3), ("2026-06-13", 3)])

    def test_the_description_of_the_case_counts_as_the_oldest_row(self):
        """Images in the case description are kept too, ahead of the comments."""
        class _WithDescription(_Ips):
            def get_case_rich_description(self, case_id):
                return {"html": "<p>fails, see " + _img("desc") + "</p>",
                        "created": "2026-06-18T08:00:00.000+0000"}
        ips, kept = _WithDescription(), []
        rows, _info = annotate_case_comments(ips, _Describer(), "500A", self.base,
                                             cache_path=self.cache, keep_images=kept)

        self.assertEqual([len(k["images"]) for k in kept], [1, 1, 2])
        self.assertEqual(kept[0]["row_text"], rows[0][2])
        self.assertIn("[Images embedded in the case description", rows[0][2])

    def test_quota_is_handed_out_from_the_newest_row_backwards(self):
        self.assertEqual(newest_first_quota([("a", 5), ("b", 2), ("c", 4)], 8),
                         {"c": 4, "b": 2, "a": 2})
        self.assertEqual(newest_first_quota([("a", 5), ("b", 9)], 8), {"b": 8})
        self.assertEqual(newest_first_quota([], 8), {})


class _Reader:
    def __init__(self, fail_on_pictures=False):
        self.model = "claude-sonnet-5-5"
        self.contents = []
        self.fail_on_pictures = fail_on_pictures

    def chat(self, messages, system_content=None):
        content = messages[0]["content"]
        self.contents.append(content)
        if self.fail_on_pictures and isinstance(content, list):
            raise RuntimeError("Error code: 400 - image exceeds the size limit")
        return READER_REPLY


def _read(llm, comments, images=None, use=None, failure=None):
    return case_reader.read_case_history(
        llm, subject="Wi-Fi drops", description="It drops.", comments=comments,
        attachment_list=[], request_classification={"request_type": "debug"},
        images=images, image_use=use, failure=failure)


class TestTheReaderCallCarriesThePictures(unittest.TestCase):
    NOTE = "[Images embedded in the comment of 2026-06-20T01:00 by Partner] 1) shot 1"
    COMMENTS = [["2026-06-20 01:00:00", "Partner", "see the screenshot"],
                ["2026-06-20T01:00:00.000+0000", "Partner", NOTE],
                ["2026-06-21 01:00:00", "Agent", "please retest"]]

    def _kept(self, n=1, row_text=None):
        return [{"row_text": row_text or self.NOTE, "date": "2026-06-20", "author": "Partner",
                 "images": [("image/png", PNG + bytes([k])) for k in range(n)]}]

    def test_without_pictures_the_prompt_is_the_plain_string(self):
        """Setting off (or a case without images): the call is what it always was."""
        llm, use = _Reader(), {}
        result = _read(llm, self.COMMENTS, images=None, use=use)

        self.assertEqual(result["clean_description"], "x")
        self.assertIsInstance(llm.contents[0], str)
        self.assertNotIn("<<pictures:", llm.contents[0])
        self.assertEqual(use, {"sent": 0, "rows": 0})

    def test_the_pictures_sit_under_their_row_and_before_the_next_comment(self):
        llm, use = _Reader(), {}
        _read(llm, self.COMMENTS, images=self._kept(2), use=use)

        blocks = llm.contents[0]
        kinds = [b["type"] for b in blocks]
        self.assertEqual(kinds, ["text", "text", "image", "text", "image", "text"])
        before, after = blocks[0]["text"], blocks[-1]["text"]
        self.assertIn(self.NOTE, before)
        self.assertTrue(before.rstrip().endswith(
            "(The 2 pictures this row describes follow. Read them yourself: "
            "where the row's text and a picture differ, the picture is right.)"))
        self.assertNotIn("please retest", before)
        self.assertIn("#3 (2026-06-21 01:00:00) [Agent]: please retest", after)
        self.assertIn("=== ATTACHMENTS", after)
        self.assertEqual(blocks[2]["source"]["media_type"], "image/png")
        self.assertNotIn("<<pictures:", "".join(b.get("text", "") for b in blocks))
        self.assertEqual(use, {"sent": 2, "rows": 1})

    def test_the_text_around_the_pictures_is_the_plain_prompt(self):
        """Nothing but the one sentence is added to what the reader is told."""
        plain, with_pictures = _Reader(), _Reader()
        _read(plain, self.COMMENTS)
        _read(with_pictures, self.COMMENTS, images=self._kept(1))

        text = "".join(b["text"] for b in with_pictures.contents[0]
                       if b["type"] == "text" and b["text"] != "Image 1:")
        sentence = ("\n(The 1 picture this row describes follows. Read it yourself: "
                    "where the row's text and a picture differ, the picture is right.)")
        self.assertIn(sentence, text)
        self.assertEqual(text.replace(sentence, ""), plain.contents[0])

    def test_pictures_whose_row_is_not_in_the_prompt_are_not_sent(self):
        """A row that fell out of the most recent comments takes its pictures with it."""
        llm, use = _Reader(), {}
        newer = [[f"2026-07-{d:02d} 01:00:00", "Partner", f"update {d}"]
                 for d in range(1, case_reader._MAX_COMMENTS + 1)]
        _read(llm, self.COMMENTS + newer, images=self._kept(1), use=use)

        self.assertIsInstance(llm.contents[0], str)
        self.assertEqual(use, {"sent": 0, "rows": 0})

    def test_pictures_for_an_unknown_row_are_not_sent(self):
        llm, use = _Reader(), {}
        _read(llm, self.COMMENTS, images=self._kept(1, row_text="[Images of another case]"), use=use)

        self.assertIsInstance(llm.contents[0], str)
        self.assertEqual(use, {"sent": 0, "rows": 0})

    def test_a_long_row_is_cut_but_keeps_its_pictures(self):
        """The 1,200-character cut loses description text, never the pictures."""
        long_note = "[Images embedded in the comment of 2026-06-20T01:00 by Partner] " + "x" * 3000
        comments = [self.COMMENTS[0], ["2026-06-20T01:00:00.000+0000", "Partner", long_note]]
        llm, use = _Reader(), {}
        _read(llm, comments, images=self._kept(3, row_text=long_note), use=use)

        self.assertIn("…[truncated]\n(The 3 pictures", llm.contents[0][0]["text"])
        self.assertEqual(use, {"sent": 3, "rows": 1})

    def test_a_comment_cannot_pass_for_a_picture_marker(self):
        """The marker carries a random token: text that looks like one stays text."""
        comments = self.COMMENTS + [["2026-06-22 01:00:00", "Partner", "<<pictures:0:0>>"]]
        llm = _Reader()
        _read(llm, comments, images=self._kept(1))

        blocks = llm.contents[0]
        self.assertEqual(sum(1 for b in blocks if b["type"] == "image"), 1)
        self.assertIn("<<pictures:0:0>>", blocks[-1]["text"])

    SAME = ("[Images attached to the mail of 2026-06-20 from Pat] "
            "1 image(s); no text description is available.")
    TWICE = [["2026-06-20 09:00", "Partner", SAME],
             ["2026-06-20 10:00", "Partner", "any news?"],
             ["2026-06-20 15:00", "Partner", SAME]]

    @staticmethod
    def _sent(blocks):
        return [base64.b64decode(b["source"]["data"]) for b in blocks if b["type"] == "image"]

    def test_two_rows_with_the_same_text_each_keep_their_own_pictures(self):
        """Two mails of one day from one sender whose pictures got no
        description have the same row text. Neither mail's pictures are
        dropped, and each set sits under the row of its own mail - told apart
        by the row's timestamp, whatever order the pictures were kept in."""
        kept = [{"row_text": self.SAME, "date": "2026-06-20 15:00", "author": "Partner (Pat)",
                 "images": [("image/png", PNG + b"late")]},
                {"row_text": self.SAME, "date": "2026-06-20 09:00", "author": "Partner (Pat)",
                 "images": [("image/png", PNG + b"early")]}]
        llm, use = _Reader(), {}
        _read(llm, self.TWICE, images=kept, use=use)

        blocks = llm.contents[0]
        self.assertEqual(use, {"sent": 2, "rows": 2})
        self.assertEqual(self._sent(blocks), [PNG + b"early", PNG + b"late"])
        first = next(i for i, b in enumerate(blocks) if b["type"] == "image")
        self.assertNotIn("any news?", blocks[0]["text"])
        self.assertIn("#2 (2026-06-20 10:00) [Partner]: any news?", blocks[first + 1]["text"])
        self.assertNotIn("<<pictures:", "".join(b.get("text", "") for b in blocks))

    def test_same_text_and_no_usable_timestamp_goes_by_order(self):
        """The timestamps tell nothing: the pictures still all reach the
        reader, the first kept under the first such row."""
        kept = [{"row_text": self.SAME, "date": "", "author": "Partner (Pat)",
                 "images": [("image/png", PNG + b"one")]},
                {"row_text": self.SAME, "date": "", "author": "Partner (Pat)",
                 "images": [("image/png", PNG + b"two")]}]
        llm, use = _Reader(), {}
        _read(llm, self.TWICE, images=kept, use=use)

        self.assertEqual(use, {"sent": 2, "rows": 2})
        self.assertEqual(self._sent(llm.contents[0]), [PNG + b"one", PNG + b"two"])

    def test_pictures_of_a_row_that_fell_out_do_not_move_to_a_newer_row(self):
        """PR 222 review: two rows with the same text, the older one beyond
        the most recent comments and the newer one without pictures of its
        own (they could not be read again). The older row's pictures are not
        shown under the newer row's timestamp."""
        between = [[f"2026-07-{d:02d} 01:00:00", "Partner", f"update {d}"]
                   for d in range(1, case_reader._MAX_COMMENTS)]
        comments = ([["2026-06-20 09:00", "Partner", self.SAME]] + between
                    + [["2026-08-01 09:00", "Partner", self.SAME]])
        kept = [{"row_text": self.SAME, "date": "2026-06-20 09:00", "author": "Partner (Pat)",
                 "images": [("image/png", PNG + b"early")]}]
        llm, use = _Reader(), {}
        _read(llm, comments, images=kept, use=use)

        self.assertIsInstance(llm.contents[0], str)
        self.assertIn("(2026-08-01 09:00) [Partner]: " + self.SAME, llm.contents[0])
        self.assertNotIn("2026-06-20 09:00", llm.contents[0])
        self.assertEqual(use, {"sent": 0, "rows": 0})

    def test_the_newer_of_two_such_rows_keeps_its_own_pictures(self):
        """Same thread, both rows with pictures: the one still in the prompt
        gets its own, the other's are not sent."""
        between = [[f"2026-07-{d:02d} 01:00:00", "Partner", f"update {d}"]
                   for d in range(1, case_reader._MAX_COMMENTS)]
        comments = ([["2026-06-20 09:00", "Partner", self.SAME]] + between
                    + [["2026-08-01 09:00", "Partner", self.SAME]])
        kept = [{"row_text": self.SAME, "date": date, "author": "Partner (Pat)",
                 "images": [("image/png", PNG + data)]}
                for date, data in (("2026-06-20 09:00", b"early"), ("2026-08-01 09:00", b"late"))]
        llm, use = _Reader(), {}
        _read(llm, comments, images=kept, use=use)

        self.assertEqual(use, {"sent": 1, "rows": 1})
        self.assertEqual(self._sent(llm.contents[0]), [PNG + b"late"])

    def test_more_kept_rows_than_rows_with_that_text_sends_only_what_has_a_row(self):
        kept = [{"row_text": self.NOTE, "date": d, "author": "Partner",
                 "images": [("image/png", PNG + d.encode())]} for d in ("a", "b")]
        llm, use = _Reader(), {}
        _read(llm, self.COMMENTS, images=kept, use=use)

        self.assertEqual(use, {"sent": 1, "rows": 1})
        self.assertEqual(self._sent(llm.contents[0]), [PNG + b"a"])

    def test_a_refused_call_reports_what_it_sent(self):
        """The runner retries text-only when a call that carried pictures fails."""
        llm, use, failure = _Reader(fail_on_pictures=True), {}, {}
        result = _read(llm, self.COMMENTS, images=self._kept(1), use=use, failure=failure)

        self.assertIsNone(result)
        self.assertEqual(use, {"sent": 1, "rows": 1})
        self.assertIn("image exceeds the size limit", failure["error"])

    def test_openai_style_models_get_image_url_blocks(self):
        llm = _Reader()
        llm.model = "gpt-4.1"
        _read(llm, self.COMMENTS, images=self._kept(1))

        image = next(b for b in llm.contents[0] if b["type"] == "image_url")
        self.assertTrue(image["image_url"]["url"].startswith("data:image/png;base64,"))


class TestMailImagesAreKeptToo(_Sandbox):

    def test_the_images_attached_to_a_mail_reach_the_reader(self):
        from services.handsfree.email_case import annotate_email_images
        shot = self.dir / "shot.png"
        shot.write_bytes(PNG)
        mail = types.SimpleNamespace(entry_id="E1", received="2026-06-20 09:00", body="see attached",
                                     sender_name="Pat", sender_email="pat@example.com",
                                     is_own=False)
        ctx = types.SimpleNamespace(comments=[["2026-06-20 09:00", "Partner", "see attached"]],
                                    image_files=[(mail, {"path": str(shot)})], messages=[mail])
        kept = []
        rows, info = annotate_email_images(_Describer(), ctx, cache_path=self.cache, keep_images=kept)
        off_rows, off_info = annotate_email_images(_Describer(), ctx, cache_path=self.cache)

        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["images"], [("image/png", PNG)])
        self.assertIn(kept[0]["row_text"], [r[2] for r in rows])
        self.assertEqual((rows, info), (off_rows, off_info))


    def test_two_mails_of_one_day_from_one_sender_both_reach_the_reader(self):
        """PR 222 review: without a description the two rows have the same
        text, and the pictures of one mail were dropped."""
        from services.handsfree.email_case import annotate_email_images
        mails, files = [], []
        for entry_id, received, data in (("E1", "2026-06-20 09:00", b"early"),
                                         ("E2", "2026-06-20 15:00", b"late")):
            shot = self.dir / f"{entry_id}.png"
            shot.write_bytes(PNG + data)
            mail = types.SimpleNamespace(entry_id=entry_id, received=received, body="see attached",
                                         sender_name="Pat", sender_email="pat@example.com",
                                         is_own=False)
            mails.append(mail)
            files.append((mail, {"path": str(shot)}))
        ctx = types.SimpleNamespace(comments=[[m.received, "Partner", "see attached"] for m in mails],
                                    image_files=files, messages=mails)
        kept = []
        rows, _info = annotate_email_images(_Describer(answer=False), ctx,
                                            cache_path=self.cache, keep_images=kept)

        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0]["row_text"], kept[1]["row_text"])
        llm, use = _Reader(), {}
        _read(llm, rows, images=kept, use=use)
        self.assertEqual(use, {"sent": 2, "rows": 2})
        self.assertEqual([base64.b64decode(b["source"]["data"])
                          for b in llm.contents[0] if b["type"] == "image"],
                         [PNG + b"early", PNG + b"late"])


if __name__ == "__main__":
    unittest.main()
