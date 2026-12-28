"""Regression tests for multi-source MIMIC-IV directory selection."""

import gzip
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pyhealth.datasets import MIMIC4Dataset


class TestMIMIC4ParentRoot(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cache = str(self.root / "cache")

    def test_matches_explicit_sources(self):
        for source in ("ehr", "note", "cxr"):
            (self.root / source).mkdir()
        path = self.root / "cxr/mimic-cxr-2.0.0-metadata.csv.gz"
        with gzip.open(path, "wt") as handle:
            handle.write("subject_id,study_id,dicom_id,StudyTime\n")
            handle.write("900000000,930000000,checker,70000\n")
        params = {
            "ehr_tables": ["chartevents", "labevents"],
            "note_tables": ["radiology"],
            "cxr_tables": ["metadata"],
            "cache_dir": self.cache,
        }
        parent = MIMIC4Dataset(root=str(self.root), **params)
        explicit = MIMIC4Dataset(
            ehr_root=str(self.root / "ehr"),
            note_root=str(self.root / "note"),
            cxr_root=str(self.root / "cxr"),
            **params,
        )
        self.assertEqual(set(parent.sub_datasets), {"ehr", "note", "cxr"})
        self.assertEqual(parent.root, explicit.root)
        self.assertEqual(parent.tables, explicit.tables)
        for key, child in parent.sub_datasets.items():
            self.assertEqual(child.root, explicit.sub_datasets[key].root)

    def test_empty_sources_stay_disabled(self):
        (self.root / "ed").mkdir()
        dataset = MIMIC4Dataset(
            root=str(self.root),
            ed_tables=["triage"],
            cxr_tables=[],
            cache_dir=self.cache,
        )
        self.assertEqual(set(dataset.sub_datasets), {"ed"})
        self.assertEqual(dataset.sub_datasets["ed"].root, str(self.root / "ed"))
        self.assertIn("edstays", dataset.tables)

    def test_mixed_roots_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "individual source roots"):
            MIMIC4Dataset(
                root=str(self.root), note_root="other", note_tables=["radiology"]
            )
