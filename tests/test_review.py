import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from runners import review_environment
from review import review_namespace


class ReviewTests(unittest.TestCase):
    def test_missing_isolation_stops_review_before_launch(self):
        with patch("review.shutil.which", return_value=None), self.assertRaisesRegex(RuntimeError, "bubblewrap"):
            with review_namespace(Path("/project"), Path("/state"), [], None, {}):
                self.fail("review proceeded without isolation")

    def test_acp_receives_only_its_own_credentials_and_connection_settings(self):
        env = review_environment({
            "HOME": "/home/test", "DSH_HOME": "/test/dsh", "CODEX_HOME": "/test/codex",
            "DEEPSEEK_API_KEY": "fixture", "OPENAI_API_KEY": "fixture", "UNRELATED_SECRET": "fixture",
            "DSH_PERMISSION_MODE": "workspace-write", "HTTPS_PROXY": "http://localhost:9",
            "SSL_CERT_FILE": "/test/ca.pem",
        })
        self.assertEqual(env["DSH_PERMISSION_MODE"], "read-only")
        self.assertEqual(env["DSH_HOME"], "/test/dsh")
        self.assertEqual(env["DEEPSEEK_API_KEY"], "fixture")
        self.assertEqual(env["HTTPS_PROXY"], "http://localhost:9")
        self.assertEqual(env["SSL_CERT_FILE"], "/test/ca.pem")
        self.assertTrue({"CODEX_HOME", "OPENAI_API_KEY", "UNRELATED_SECRET"}.isdisjoint(env))

    @unittest.skipUnless(shutil.which("bwrap"), "requires the installed Linux Node runtime")
    def test_trusted_launcher_selects_one_key_and_preserves_dsh_precedence(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        node, entry = json.loads(runtime.read_text())["deepseek"]
        helper = Path(__file__).resolve().parents[1] / "review-auth.mjs"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dsh, project = root / "dsh", root / "project"
            dsh.mkdir()
            project.mkdir()
            home_env, project_env, store = dsh / ".env", project / ".env", dsh / ".credentials.yaml"
            home_env.write_text("DEEPSEEK_API_KEY='home#key'\nOTHER_SERVICE=private\nDEEPSEEK_BASE_URL=http://home.invalid\n")
            project_env.write_text("DEEPSEEK_API_KEY=project\nOTHER_SERVICE=private\nDEEPSEEK_BASE_URL=http://project.invalid\n")
            env = review_environment({"HOME": str(root), "DSH_HOME": str(dsh), "DEEPSEEK_API_KEY": "export"})

            def invoke():
                code = ("console.log(JSON.stringify([process.env.DEEPSEEK_API_KEY, process.env.DEEPSEEK_BASE_URL, "
                        "Object.hasOwn(process.env,'OTHER_SERVICE')]))")
                return subprocess.run([node, str(helper), entry, str(project), node, "-e", code], env=env,
                                      capture_output=True, text=True, timeout=10)

            def check(expected):
                run = invoke()
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout), [expected, "http://home.invalid", False])

            store.write_text("DEEPSEEK_API_KEY: saved\nOTHER_SERVICE: unrelated\n")
            store.chmod(0o600)
            check("saved")
            self.assertTrue(store.read_text().startswith("DEEPSEEK_API_KEY:"), "legacy store must remain intact")
            store.unlink()
            check("export")
            del env["DEEPSEEK_API_KEY"]
            check("project")
            project_env.unlink()
            check("home#key")
            for mode, data in ((0o600, "version: 'sensitive-error-canary'\n"), (0o644, "DEEPSEEK_API_KEY: saved\n")):
                store.write_text(data)
                store.chmod(mode)
                result = invoke()
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("sensitive-error-canary", result.stderr)
                self.assertNotIn("home#key", result.stderr)

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux descriptor mounts")
    def test_mount_keeps_the_selected_ordinary_file_across_an_editor_rename(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            document = project / "notes"
            document.write_text("first revision")
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "PATH": "/usr/bin:/bin"})
            with review_namespace(project, root / "state", command, endpoint, env) as (args, fds):
                document.rename(root / "previous-notes")
                document.write_text("second revision")
                observed = subprocess.check_output([*args, "/bin/cat", "/workspace/notes"],
                                                   pass_fds=fds, env=env, text=True, timeout=10)
            self.assertEqual(observed, "first revision")

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux review mounts")
    def test_review_starts_when_an_editor_replaces_the_only_name_of_a_pinned_file(self):
        import review
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            note = project / "notes"
            note.write_text("original")
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "PATH": "/usr/bin:/bin"})
            run = subprocess.run
            attempts = []
            def save_at_process_start(*args, **kwargs):
                if not attempts:
                    updated = root / "new-note"
                    updated.write_text("edited")
                    os.replace(updated, note)
                child = run(*args, **kwargs)
                attempts.append(child.returncode)
                return child
            with patch("review.subprocess.run", save_at_process_start):
                result = root / "result"
                with result.open("wb") as output:
                    status = review.run_review(project, root / "state", command, endpoint, env, None,
                                               ["/bin/cat", "/workspace/notes"], stdout=output)
            self.assertEqual(status, 0)
            # A kernel/bwrap able to mount the now-unlinked original may
            # succeed immediately. Otherwise all mounts must be rebuilt.
            expected = ("original", 1) if attempts[0] == 0 else ("edited", 2)
            self.assertEqual((result.read_text(), len(attempts)), expected)

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux review mounts")
    def test_setup_retry_is_bounded_and_never_repeats_a_started_payload(self):
        import review
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            project = root / "project"
            project.mkdir()
            note = project / "notes"
            note.touch()
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "PATH": "/usr/bin:/bin"})
            build = review.build_namespace
            def keep_saving(*args):
                plan = build(*args)
                replacement = root / "replacement"
                replacement.touch()
                os.replace(replacement, note)
                return plan
            with patch("review.build_namespace", side_effect=keep_saving) as prepare:
                with self.assertRaises(review.ProjectChanged):
                    review.run_review(project, root / "state", command, endpoint, env, None, ["/bin/true"])
                self.assertEqual(prepare.call_count, 2)
            run = subprocess.run
            def save_after_exit(*args, **kwargs):
                result = run(*args, **kwargs)
                replacement = root / "replacement"
                replacement.touch()
                os.replace(replacement, note)
                return result
            with patch("review.build_namespace", wraps=build) as prepare, patch("review.subprocess.run", save_after_exit):
                status = review.run_review(project, root / "state", command, endpoint, env, None, ["/bin/false"])
                self.assertEqual(status, 1)
                self.assertEqual(prepare.call_count, 1)

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux review mounts")
    def test_internal_absolute_links_reach_the_filtered_project_at_both_depths(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            project = root / "project"
            nested = project / "src"
            nested.mkdir(parents=True)
            doc = project / "notes"
            doc.write_text("text")
            project_alias = root / "project-alias"
            project_alias.symlink_to(project, target_is_directory=True)
            (project / "alternate").symlink_to(project_alias / "notes")
            (nested / "alternate").symlink_to(project_alias / "notes")
            (project / "alias").symlink_to(doc)
            (nested / "alias").symlink_to(doc)
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            (project / ".env").write_text("ordinary fixture setting")
            (nested / "settings").symlink_to(project / ".env")
            external = root / "unrelated-note"
            external.write_text("outside the project")
            (nested / "outside").symlink_to(external)
            # A profile inside the project makes the original-path alias
            # unavailable and exercises the filtered reconstruction instead.
            for profile in (root / "profile", project / "profile"):
                with self.subTest(profile=profile):
                    env = review_environment({"HOME": str(root), "DSH_HOME": str(profile), "PATH": "/usr/bin:/bin"})
                    with review_namespace(project, root / "state", command, endpoint, env) as (args, fds):
                        cmd = ('test ! -e /workspace/src/settings && test ! -e /workspace/src/outside && '
                               'cat /workspace/alias /workspace/src/alias /workspace/alternate /workspace/src/alternate')
                        observed = subprocess.check_output([*args, "/bin/sh", "-c", cmd], pass_fds=fds,
                                                           env=env, text=True, timeout=10)
                    self.assertEqual(observed, "texttexttexttext")

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux review mounts")
    def test_rotation_rebuilds_the_credential_plan_before_payload_start(self):
        import review
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory)
            project, shared = root / "project", root / "ca"
            project.mkdir()
            shared.mkdir()
            config = shared / "settings"
            config.write_text("COLOR=blue\n")
            (project / ".env").symlink_to(config)
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "SSL_CERT_DIR": str(shared)})
            for moment in ("upon_pin", "before_launch"):
                with self.subTest(moment=moment):
                    attempts = []
                    def rotate():
                        replacement = root / "new-settings"
                        replacement.write_text("COLOR=green\n")
                        os.replace(replacement, config)
                    pin, build = review.MountSources.pin, review.build_namespace
                    def pin_input(sources, path, *args, **kwargs):
                        fd = pin(sources, path, *args, **kwargs)
                        if moment == "upon_pin" and path == project / ".env" and len(attempts) == 1:
                            rotate()
                        return fd
                    def prepare(*args):
                        attempts.append(None)
                        plan = build(*args)
                        if moment == "before_launch" and len(attempts) == 1:
                            rotate()
                        return plan
                    with patch.object(review.MountSources, "pin", pin_input), patch("review.build_namespace", prepare):
                        status = review.run_review(project, root / "state", command, endpoint, env, None,
                                                   ["/usr/bin/test", "!", "-s", str(config)])
                    self.assertEqual((status, len(attempts)), (0, 2))

    @unittest.skipUnless(shutil.which("bwrap"), "requires Linux review mounts")
    def test_nested_link_removed_during_scan_retries_preparation(self):
        import review
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory)
            project = root / "project"
            nested = project / "src"
            nested.mkdir(parents=True)
            link = nested / "temporary-link"
            link.symlink_to(project)
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "DSH_HOME": str(project / "profile")})
            readlink = os.readlink
            def change_before_read(path, *args, **kwargs):
                if path == link.name and link.is_symlink():
                    link.unlink()
                return readlink(path, *args, **kwargs)
            with patch("review.os.readlink", change_before_read), patch("review.build_namespace",
                    wraps=review.build_namespace) as build:
                status = review.run_review(project, root / "state", command, endpoint, env, None, ["/bin/true"])
            self.assertEqual((status, build.call_count), (0, 2))

    @unittest.skipUnless(shutil.which("bwrap"), "requires the WSL/Linux review sandbox")
    def test_private_inputs_stay_hidden_when_home_or_their_link_targets_are_in_another_mount(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            home, shared = root / "home", root / "ca"
            dsh = home / ".dsh"
            dsh.mkdir(parents=True)
            shared.mkdir()
            (dsh / ".credentials.yaml").write_text("fixture-private")
            (shared / "values").write_text("fixture-private")
            (dsh / ".env").symlink_to(shared / "values")
            (home / ".env").symlink_to(dsh / ".env")
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(home), "SSL_CERT_DIR": str(shared), "PATH": "/usr/bin:/bin"})
            paths = [str(dsh / ".credentials.yaml"), str(dsh / ".env"), "/workspace/.dsh/.credentials.yaml",
                     "/workspace/.env", str(shared / "values")]
            code = ("const f=require('node:fs'); for (const p of process.argv.slice(1)) { "
                    "try { if (f.readFileSync(p,'utf8').length) process.exit(2); } "
                    "catch(e) { if (!['ENOENT','EACCES','EPERM'].includes(e.code)) throw e; } }")
            with review_namespace(home, root / "state", command, endpoint, env) as (prefix, fds):
                subprocess.run([*prefix, command[0], "-e", code, *paths], pass_fds=fds, env=env, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("bwrap"), "requires the WSL/Linux review sandbox")
    def test_review_process_and_shell_cannot_create_edit_or_remove_project_files(self):
        runtime = Path(os.environ.get("TEAM_TEST_RUNTIME", Path(__file__).resolve().parents[1] / "runtime.json"))
        command = json.loads(runtime.read_text())["deepseek"]
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX) as sock:
            root = Path(directory).resolve()
            project = root / "project with spaces"
            project.mkdir()
            file = project / "source"
            file.write_text("original")
            (project / "link").symlink_to("source")
            state = project / ".state"
            state.mkdir()
            (state / "private").write_text("private")
            endpoint = root / "broker.sock"
            sock.bind(str(endpoint))
            env = review_environment({"HOME": str(root), "DSH_HOME": str(root / "profile"), "PATH": "/usr/bin:/bin"})
            code = """
                const fs = require('node:fs');
                const cp = require('node:child_process');
                if (fs.readFileSync('source', 'utf8') !== 'original') process.exit(1);
                for (const op of [() => fs.writeFileSync('new', 'x'), () => fs.writeFileSync('source', 'x'),
                                  () => fs.unlinkSync('source'), () => fs.writeFileSync('link', 'x')]) {
                    try { op(); process.exit(2); } catch (e) {
                        if (!['EROFS', 'EACCES', 'EPERM'].includes(e.code)) throw e;
                    }
                }
                if (cp.spawnSync('/bin/sh', ['-c', 'echo x > shell-file']).status === 0) process.exit(3);
                if (fs.existsSync('.state/private')) process.exit(4);
                if (fs.existsSync('.env')) process.exit(5);
                fs.writeFileSync('/tmp/private-scratch', 'ok');
            """
            with review_namespace(project, state, command, endpoint, env) as (prefix, fds):
                (project / ".env").write_text("created after review preparation")
                subprocess.run([*prefix, command[0], "-e", code], pass_fds=fds, env=env, check=True, timeout=12)
            self.assertEqual(file.read_text(), "original")
            self.assertEqual(sorted(p.name for p in project.iterdir()), [".env", ".state", "link", "source"])
