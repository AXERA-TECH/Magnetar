"""模型配方加载与命中测试。"""
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from magnetar.recipes import (  # noqa: E402
    load_recipe,
    match_recipe,
)


class RecipeTest(unittest.TestCase):
    def test_required_fields_present(self):
        for name in ("mobilenet_v2", "yolov8n"):
            rec = load_recipe(name)
            for key in ("name", "title", "family", "route",
                        "source_patterns", "export", "defaults"):
                self.assertIn(key, rec, f"{name} 缺少 {key}")

    def test_match_by_model_name(self):
        hit = match_recipe(model_name="yolov8n", route="general")
        self.assertEqual(hit["name"], "yolov8n")
        self.assertEqual(hit["recipe"]["family"], "detection")

    def test_match_by_source_url(self):
        hit = match_recipe(
            source="https://github.com/ultralytics/assets/releases/"
                   "download/v8.3.0/yolov8n.pt",
            route="general")
        self.assertEqual(hit["name"], "yolov8n")

    def test_llm_route_does_not_match_general_recipe(self):
        self.assertIsNone(match_recipe(model_name="yolov8n", route="llm"))

    def test_no_match(self):
        self.assertIsNone(match_recipe(model_name="whisper-small", route="general"))


if __name__ == "__main__":
    unittest.main()
