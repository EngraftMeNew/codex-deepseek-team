import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import tomllib
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("team_setup", source / "scripts/setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class SetupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.home = base / "user home"
        self.config = base / "different codex home"
        self.config.mkdir()
        self.root = base / "tools and models"
        skill = self.root / ".agents/skills" / setup.SKILL
        skill.mkdir(parents=True)
        (self.root / "templates").mkdir()
        rules = source / "templates/AGENTS.md"
        (self.root / "templates" / rules.name).write_bytes(rules.read_bytes())
        python = self.root / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.touch()
        dsh = self.root / "runtime/node_modules/.bin/dsh"
        dsh.parent.mkdir(parents=True)
        dsh.touch()
        for override in (patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.config),
                                                "DEEPSEEK_API_KEY": "synthetic-install-secret"}),
                         patch.object(setup, "ROOT", self.root), patch.object(setup, "SKILL_SOURCE", skill),
                         patch.object(setup, "runtime_paths", return_value={"deepseek": ["/usr/bin/node", str(dsh)],
                                                                           "codex": "/usr/bin/codex"})):
            override.start()
            self.addCleanup(override.stop)

    def test_reinstall_and_remove_preserve_unrelated_settings(self):
        config = self.config / "config.toml"
        original = 'model = "example"\n[mcp_servers.another]\ncommand = "sample"\n'
        config.write_text(original)
        rules = self.config / "AGENTS.md"
        rules.write_text("Keep these instructions.\n")
        setup.configure(True)
        once = config.read_bytes()
        setup.configure(True)
        self.assertEqual(config.read_bytes(), once)
        installed = tomllib.loads(config.read_text())["mcp_servers"]["wsl_team"]
        self.assertEqual(installed["args"], [str(self.root / "team.py"), "mcp", ".", "lead"])
        self.assertIn("DEEPSEEK_API_KEY", installed["env_vars"])
        self.assertNotIn("synthetic-install-secret", config.read_text() + (self.root / "runtime.json").read_text())
        self.assertTrue(setup.skill_path().is_symlink())
        with config.open("a") as stream:
            stream.write('[features]\nexample = true\n')
        setup.configure(False)
        setup.configure(False)
        self.assertFalse(setup.skill_path().exists())
        self.assertEqual(config.read_text(), original + '[features]\nexample = true\n')
        self.assertEqual(rules.read_text(), "Keep these instructions.\n")

    def test_rule_follows_effective_global_instructions_and_preserves_symlink(self):
        rules, override = (self.config / name for name in ("AGENTS.md", "AGENTS.override.md"))
        target = self.home / "dotfiles/global.md"
        target.parent.mkdir(parents=True)
        target.write_text("Global custom instructions\n")
        rules.symlink_to(target)
        setup.configure(True)
        override.write_text("Higher priority instructions\n")
        setup.configure(True)
        self.assertTrue(rules.is_symlink())
        self.assertEqual(target.read_text(), "Global custom instructions\n")
        self.assertIn(setup.RULE_MARKS[0], override.read_text())
        setup.configure(False)
        self.assertEqual(override.read_text(), "Higher priority instructions\n")

    def test_user_copied_skill_survives_uninstall(self):
        link = setup.skill_path()
        link.mkdir(parents=True)
        bundled = setup.SKILL_SOURCE / "SKILL.md"
        bundled.write_text("identical copied skill")
        (link / "SKILL.md").write_bytes(bundled.read_bytes())
        setup.configure(True)
        setup.configure(False)
        self.assertFalse(link.is_symlink())
        self.assertEqual((link / "SKILL.md").read_bytes(), bundled.read_bytes())

    def test_no_writes_on_foreign_mcp_or_broken_markers(self):
        config = self.config / "config.toml"
        for text in ('[mcp_servers.wsl_team]\ncommand = "existing"\n', '# wsl-team:begin\n'):
            config.write_text(text)
            with self.assertRaises(ValueError):
                setup.configure(True)
            self.assertEqual(config.read_text(), text)
            self.assertFalse(setup.skill_path().exists())
            self.assertFalse((self.root / "runtime.json").exists())

    def test_preserves_foreign_skill_and_refuses_second_checkout(self):
        link = setup.skill_path()
        link.mkdir(parents=True)
        with self.assertRaises(ValueError):
            setup.configure(True)
        setup.configure(False)
        self.assertTrue(link.is_dir())
        link.rmdir()
        setup.configure(True)
        config = self.config / "config.toml"
        alternate = config.read_text().replace(str(self.root / "team.py"), "/different/install/team.py")
        config.write_text(alternate)
        for install in (True, False):
            with self.assertRaises(ValueError):
                setup.configure(install)
            self.assertEqual(config.read_text(), alternate)
