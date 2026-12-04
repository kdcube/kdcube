"""Mount ownership remains stable across mixed local app path forms."""
import copy
from pathlib import Path
import tempfile
import unittest

from kdcube_cli.bundle_paths import normalize_local_bundle_paths


class BundlePathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "sources"
        self.root.mkdir()

    def normalize(self, data, **kwargs):
        options = dict(host_root=self.root, fallback_root=self.base / "fallback", descriptor_dir=self.base)
        options.update(kwargs)
        return normalize_local_bundle_paths(data, **options)

    def test_mixed_container_paths_and_unmapped_host_path_keep_root_and_other_entries(self):
        data = {"bundles": {"items": [
            {"id": "local", "path": "/bundles/app"},
            {"id": "managed", "path": "/managed-bundles/app"},
            {"id": "image", "path": "/app/image-app"},
            {"id": "outside", "path": str(self.base / "other" / "app")},
            {"id": "git", "path": "/arbitrary/cache", "repo": "https://example.test/apps.git"},
        ]}}
        before = copy.deepcopy(data)
        root, warnings = self.normalize(data)
        self.assertEqual(root, self.root)
        self.assertEqual(data, before)
        self.assertEqual(len(warnings), 1)
        self.assertIn("App outside:", warnings[0])
        self.assertIn("outside the configured host bundles root", warnings[0])
        self.assertFalse((self.base / "other").exists())

    def test_only_host_paths_inside_configured_root_are_translated(self):
        for raw in (str(self.root / "app"), "app"):
            with self.subTest(raw=raw):
                data = {"bundles": {"items": [{"id": "app", "path": raw, "module": "entrypoint"}]}}
                root, warnings = self.normalize(data)
                self.assertEqual(root, self.root)
                self.assertEqual(warnings, [])
                self.assertEqual(data["bundles"]["items"][0],
                    {"id": "app", "path": "/bundles/app", "module": "entrypoint"})

    def test_sibling_prefix_relative_escape_and_symlink_escape_are_preserved(self):
        outside = self.base / "sources-other"
        outside.mkdir()
        (self.root / "link").symlink_to(outside, target_is_directory=True)
        for raw in (str(outside / "app"), "../sources-other/app", "link/app"):
            with self.subTest(raw=raw):
                data = {"bundles": {"items": [{"id": "escape", "path": raw}]}}
                root, warnings = self.normalize(data)
                self.assertEqual(root, self.root)
                self.assertEqual(data["bundles"]["items"][0]["path"], raw)
                self.assertIn("App escape:", warnings[0])

    def test_custom_container_mounts_remain_owned_by_the_container(self):
        data = {"bundles": {"items": [{"id": "app", "path": "/custom/app"},
            {"id": "managed", "path": "/managed-custom/app"}]}}
        before = copy.deepcopy(data)
        root, warnings = self.normalize(data, bundles_root="/custom", managed_root="/managed-custom")
        self.assertEqual((root, warnings, data), (self.root, [], before))

    def test_mapping_descriptor_translates_original_entry_without_inserting_identity(self):
        data = {"bundles": {"version": "1", "default_bundle_id": "app",
            "app": {"path": str(self.root / "app"), "module": "entrypoint"}}}
        self.normalize(data)
        self.assertEqual(data["bundles"]["app"], {"path": "/bundles/app", "module": "entrypoint"})

    def test_unmounted_default_container_paths_are_preserved_with_named_warnings(self):
        data = {"bundles": {"items": [
            {"id": "stale", "path": "/bundles/app"},
            {"id": "stale-managed", "path": "/managed-bundles/app"},
            {"id": "mounted", "path": "/custom/app"},
            {"id": "image", "path": "/app/image"},
        ]}}
        before = copy.deepcopy(data)
        root, warnings = self.normalize(data, bundles_root="/custom", managed_root="/managed-custom")
        self.assertEqual((root, data), (self.root, before))
        self.assertEqual(len(warnings), 2)
        self.assertIn("App stale:", warnings[0])
        self.assertIn("App stale-managed:", warnings[1])
        self.assertTrue(all("not under the configured container mounts" in warning for warning in warnings))

    def test_empty_managed_and_git_only_descriptors_keep_configured_root(self):
        for items in ([], [{"id": "managed", "path": "/managed-bundles/app"}],
                      [{"id": "git", "repo": "https://example.test/apps.git"}]):
            with self.subTest(items=items):
                root, warnings = self.normalize({"bundles": {"items": items}})
                self.assertEqual((root, warnings), (self.root, []))

    def test_initial_staging_can_infer_existing_host_sources_without_a_configured_root(self):
        apps = [self.root / name for name in ("one", "two")]
        for app in apps:
            app.mkdir()
        data = {"bundles": {"items": [{"id": app.name, "path": str(app)} for app in apps]}}
        root, warnings = self.normalize(data, host_root=None, allow_root_inference=True)
        self.assertEqual((root, warnings), (self.root, []))
        self.assertEqual([app["path"] for app in data["bundles"]["items"]], ["/bundles/one", "/bundles/two"])

    def test_container_anchor_and_missing_host_path_cannot_widen_fallback_root(self):
        data = {"bundles": {"items": [{"id": "local", "path": "/bundles/app"},
            {"id": "outside", "path": "/unmapped-host-root/app"}]}}
        before = copy.deepcopy(data)
        root, warnings = self.normalize(data, host_root=None, allow_root_inference=True)
        self.assertEqual(root, self.base / "fallback")
        self.assertEqual(data, before)
        self.assertIn("App outside:", warnings[0])
        self.assertFalse(root.exists())

    def test_escaped_container_path_is_diagnosed_without_host_translation(self):
        data = {"bundles": {"items": [{"id": "bad", "path": "/bundles/../outside"}]}}
        root, warnings = self.normalize(data)
        self.assertEqual(root, self.root)
        self.assertEqual(data["bundles"]["items"][0]["path"], "/bundles/../outside")
        self.assertIn("escapes its container mount", warnings[0])
