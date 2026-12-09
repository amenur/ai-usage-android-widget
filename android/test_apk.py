#!/usr/bin/env python3
"""Deterministic verification tests for the compiled Android widget APK and layout."""

from __future__ import annotations

import os
import subprocess
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ANDROID_DIR = Path(__file__).resolve().parent
APK_PATH = ANDROID_DIR / "dist" / "ai-usage-widget.apk"
LAYOUT_PATH = ANDROID_DIR / "res" / "layout" / "widget_usage.xml"
SDK = Path(os.environ.get("ANDROID_HOME", str(Path.home() / "Android/Sdk")))
BUILD_TOOLS = SDK / "build-tools" / "36.0.0"
ANDROID_NS = "{http://schemas.android.com/apk/res/android}"


class AndroidWidgetApkTest(unittest.TestCase):
    def test_apk_exists_and_signature_verifies(self) -> None:
        self.assertTrue(APK_PATH.exists(), f"Missing APK at {APK_PATH}")
        self.assertGreater(APK_PATH.stat().st_size, 10_000)
        res = subprocess.run(
            [str(BUILD_TOOLS / "apksigner"), "verify", "--verbose", str(APK_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertIn("APK Signature Scheme v2): true", res.stdout)
        self.assertIn("APK Signature Scheme v3): true", res.stdout)

    def test_apk_badging_metadata(self) -> None:
        res = subprocess.run(
            [str(BUILD_TOOLS / "aapt2"), "dump", "badging", str(APK_PATH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        out = res.stdout
        self.assertIn("name='dev.amenur.aiusagewidget'", out)
        self.assertIn("versionCode='4'", out)
        self.assertIn("versionName='1.3.0'", out)
        self.assertIn("uses-permission: name='android.permission.INTERNET'", out)
        self.assertIn("launchable-activity: name='dev.amenur.aiusagewidget.MainActivity'", out)

    def test_tap_to_refresh_bound_to_body_and_rows(self) -> None:
        src = (ANDROID_DIR / "src/dev/amenur/aiusagewidget/UsageWidgetProvider.java").read_text(encoding="utf-8")
        self.assertIn("rv.setOnClickPendingIntent(R.id.header_totals, refreshPi);", src)
        self.assertIn("rv.setOnClickPendingIntent(rowId, refreshPi);", src)

    def test_widget_layout_distributes_height_and_legible_sizes(self) -> None:
        tree = ET.parse(LAYOUT_PATH)
        root = tree.getroot()
        by_id = {}
        for elem in root.iter():
            vid = elem.attrib.get(f"{ANDROID_NS}id", "")
            if vid.startswith("@+id/"):
                by_id[vid[5:]] = elem

        # Header cost >= 26sp
        cost_size = float(by_id["tv_total_cost"].attrib[f"{ANDROID_NS}textSize"].rstrip("sp"))
        self.assertGreaterEqual(cost_size, 26.0)

        # Every provider row fills vertical space proportionally (weight=1, height=0dp)
        for i in range(5):
            row = by_id[f"row_{i}"]
            self.assertEqual(row.attrib.get(f"{ANDROID_NS}layout_height"), "0dp")
            self.assertEqual(row.attrib.get(f"{ANDROID_NS}layout_weight"), "1")
            title_size = float(by_id[f"row_{i}_title"].attrib[f"{ANDROID_NS}textSize"].rstrip("sp"))
            sub_size = float(by_id[f"row_{i}_sub"].attrib[f"{ANDROID_NS}textSize"].rstrip("sp"))
            bar_h = float(by_id[f"row_{i}_bar"].attrib[f"{ANDROID_NS}layout_height"].rstrip("dp"))
            self.assertGreaterEqual(title_size, 15.0)
            self.assertGreaterEqual(sub_size, 12.5)
            self.assertGreaterEqual(bar_h, 10.0)


if __name__ == "__main__":
    unittest.main()
