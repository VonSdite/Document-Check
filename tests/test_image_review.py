import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz
from bs4 import BeautifulSoup

from app.documents.images import (
    candidate_pdf_pages_for_image_check,
    extract_images,
    render_pdf_page_images,
    select_pdf_page_numbers,
)
from app.persistence.connection import get_db
from app.tasks.files import _image_folder
from app.tasks.runtime.image_checks import _image_check_groups
from app.tasks.runtime.image_evidence import coverage, image_report
from app.tasks.runtime.preprocessing import _generated_items_with_relative_path
from tests import test_routes as fixtures


def sample_pdf(path, count):
    logo = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 30, 16), False)
    logo.clear_with(120)
    with fitz.open() as document:
        for index in range(count):
            page = document.new_page(width=400, height=320)
            page.insert_image(fitz.Rect(15, 15, 45, 31), stream=logo.tobytes("png"))
            page.draw_rect(fitz.Rect(80, 100, 360, 290))
            page.draw_line((100, 200), (235, 200 + index * 15))
        document.save(path)


class ImageInputTest(unittest.TestCase):
    def test_spread_across_dense_and_clustered_candidates(self):
        for candidates in ([], list(range(1, 301)), list(range(61, 221))):
            selected = select_pdf_page_numbers(
                300, max_pages=120, candidate_pages=candidates
            )["selected_pages"]
            self.assertEqual(len(set(selected)), 120)
            self.assertEqual((selected[0], selected[-1]), (1, 300))
            self.assertLessEqual(max(b - a for a, b in zip(selected, selected[1:])), 11)
        self.assertEqual(
            select_pdf_page_numbers(300, max_pages=1, candidate_pages=[70])[
                "selected_pages"
            ],
            [70],
        )

    def test_drawings_with_repeated_logo(self):
        with tempfile.TemporaryDirectory() as folder:
            pdf = Path(folder) / "sample.pdf"
            sample_pdf(pdf, 6)
            output = pdf.parent / "extracted"
            images = extract_images(pdf, "pdf", output)
            self.assertEqual(len(images), 6)
            self.assertEqual(len(list(output.iterdir())), 1)
            self.assertEqual(len({i["id"] for i in images}), 6)
            self.assertEqual(candidate_pdf_pages_for_image_check("", images), [])
            for image in _generated_items_with_relative_path(images, output):
                self.assertTrue((pdf.parent / image["relative_path"]).is_file())
            pages, _ = render_pdf_page_images(pdf, output)
            checks = [{"code": "image-text-correspondence"}, {"code": "image-wiring"}]
            with patch(
                "app.tasks.runtime.image_checks._image_check_batch_size", return_value=4
            ):
                layout, resource = _image_check_groups(checks, images, pages, {})
            self.assertEqual(len(layout["checkable_images"]), 6)
            self.assertEqual(resource["details"]["duplicate_count"], 5)
            self.assertEqual(resource["details"]["icon_count"], 1)
            self.assertEqual(
                [i["page_number"] for i in resource["checkable_images"]],
                list(range(1, 7)),
            )
            stats = coverage(
                resource,
                [
                    {"images": resource["batches"][0]},
                    {"images": resource["batches"][1], "incomplete": True},
                ],
            )
            self.assertEqual(
                (stats["planned"], stats["completed"], len(stats["media_ids"])),
                (2, 1, 4),
            )

    def test_partial_page_sample_retains_one_copy_of_repeated_icons(self):
        with tempfile.TemporaryDirectory() as folder:
            pdf = Path(folder) / "sample.pdf"
            sample_pdf(pdf, 5)
            output = pdf.parent / "extracted"
            images = extract_images(pdf, "pdf", output)
            pages, _ = render_pdf_page_images(pdf, output, max_pages=2)
            with patch(
                "app.tasks.runtime.image_checks._image_check_batch_size", return_value=4
            ):
                (group,) = _image_check_groups(
                    [{"code": "image-wiring"}], images, pages, {}
                )
            self.assertEqual(
                [i["id"] for i in group["checkable_images"]],
                ["image-0001", "page-0001", "page-0002"],
            )
            self.assertEqual(group["checkable_images"][0]["repeat_pages"], [2, 3, 4, 5])

    def test_ambiguous_and_untrusted_references(self):
        images = [
            dict(
                id=f"image-000{i}",
                position=f"page001-image00{i}",
                filename=f"{i}.png",
                page_number=1,
            )
            for i in (1, 2)
        ]
        raw = [
            {"location": s, "evidence_refs": [{"id": "foreign"}]}
            for s in ("第1页", "page001-image002", "第9页", "")
        ]
        report = image_report([{"images": images, "report": {"items": raw}}], [])
        first, second, third, last = [i["evidence_refs"] for i in report["items"]]
        self.assertEqual([ref["id"] for ref in first], ["image-0001", "image-0002"])
        self.assertEqual([ref["id"] for ref in second], ["image-0002"])
        for refs in (first, third, last):
            self.assertTrue(all(r["kind"] == "candidate" for r in refs))
            self.assertEqual(len(refs), 2)


def create_image_review_task(fixture):
    task_id = fixture._insert_task(original_filename="图片核实.pdf")
    name = f"image-review-{task_id}"
    pdf = Path(fixture.app.config["UPLOAD_FOLDER"]) / (name + ".pdf")
    sample_pdf(pdf, 4)
    with fixture.app.app_context():
        out = _image_folder() / name
        pages, selection = render_pdf_page_images(pdf, out, max_pages=2)
        meta = {
            "page_selection": selection,
            "page_images": _generated_items_with_relative_path(pages, out),
        }
        raw = {
            "status": "issue",
            "location": pages[0]["position"],
            "description": "接线端子缺少编号。",
            "suggestion": "补充编号。",
        }
        batch = {"images": pages, "report": {"items": [raw]}}
        report = {
            "code": "image-integrity-clarity",
            "name": "图片完整性检查",
            "structured_report": image_report([batch], []),
            "image_coverage": coverage(
                {"target_kind": "page", "batches": [pages], "details": {}}, [batch]
            ),
        }
        get_db().execute(
            "UPDATE tasks SET file_type='pdf',task_type='image_check',stored_filename=?,document_meta_json=?,result_json=? WHERE id=?",
            (pdf.name, json.dumps(meta), json.dumps([report]), task_id),
        )
        get_db().commit()
    return task_id


class ImageReviewRouteTest(unittest.TestCase):
    setUpFixture = fixtures.AdminSettingsRouteTest.setUp
    tearDown = fixtures.AdminSettingsRouteTest.tearDown
    _insert_task = fixtures.AdminSettingsRouteTest._insert_task

    def setUp(self):
        self.setUpFixture()
        self.task_id = create_image_review_task(self)
        self.base = f"/tasks/{self.task_id}"

    def evidence(self, prefix=""):
        page = self.client.get(prefix + self.base)
        self.assertEqual(page.status_code, 200)
        soup = BeautifulSoup(page.data, "html.parser")
        self.assertIn("已生成 2/4 页截图", soup.get_text())
        self.assertIn("未检查整页 · 2–3", soup.get_text())
        return json.loads(
            soup.select_one("[data-image-evidence]")["data-image-evidence"]
        )[0]

    def test_media_and_original_pages_use_reader_permissions(self):
        self.assertEqual(self.client.get(self.base + "/source-review").status_code, 404)
        for prefix in ("/admin", ""):
            evidence = self.evidence(prefix)
            for key in ("url", "pdf"):
                self.assertTrue(evidence[key].startswith(prefix + self.base))
                with self.client.get(evidence[key]) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.mimetype, "image/png")
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    self.assertTrue(response.data.startswith(b"\x89PNG"))
        with self.client.session_transaction() as session:
            session.clear()
        for key in ("url", "pdf"):
            response = self.client.get(
                evidence[key], environ_overrides={"REMOTE_ADDR": "192.0.2.33"}
            )
            self.assertEqual(response.status_code, 404)

    def test_offline_and_cleaned_reports(self):
        evidence = self.evidence()
        exported = self.client.get(self.base + "/export").get_data(as_text=True)
        self.assertIn("未检查整页 · 2–3", exported)
        self.assertNotIn("data-image-evidence", exported)
        with self.app.app_context():
            get_db().execute(
                "UPDATE tasks SET source_files_cleaned_at='2026-12-17' WHERE id=?",
                (self.task_id,),
            )
            get_db().commit()
        self.assertEqual(self.client.get(evidence["url"]).status_code, 404)
        self.assertEqual(self.client.get(evidence["pdf"]).status_code, 410)
        self.assertIn(
            "图片和原页已清理", self.client.get(self.base).get_data(as_text=True)
        )
