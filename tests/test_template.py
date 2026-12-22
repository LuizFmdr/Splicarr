import unittest
from pathlib import Path
from xml.etree import ElementTree


class TemplateTests(unittest.TestCase):
    def test_web_template(self):
        root = Path(__file__).resolve().parents[1]
        profile = ElementTree.parse(root / "ca_profile.xml")
        self.assertTrue(profile.findtext("Profile").strip())
        ElementTree.parse(root / "icon.svg")
        doc = ElementTree.parse(root / "templates/splicarr.xml")
        for tag in ("Name", "Repository", "Overview", "Support", "Icon", "TemplateURL"):
            self.assertTrue(doc.findtext(tag))
        self.assertEqual(doc.findtext("Privileged"), "false")
        self.assertIn("[PORT:8790]", doc.findtext("WebUI"))
        config = {node.get("Target"): node for node in doc.findall("Config")}
        self.assertEqual(config["WEB_PORT"].text, "8790")
        self.assertEqual(config["8790"].get("Type"), "Port")
        self.assertNotIn("DRY_RUN", config)
        for path in ("/downloads", "/keys"):
            self.assertEqual(config[path].get("Mode"), "ro")
        for path in ("/stage", "/state"):
            self.assertEqual(config[path].get("Mode"), "rw")
        for app in ("SONARR", "RADARR"):
            self.assertNotIn(app + "_URL", config)
            self.assertNotIn(app + "_KEY", config)
