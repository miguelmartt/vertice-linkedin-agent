"""La línea de órdenes y que el código, la unidad de systemd y los documentos digan lo mismo."""

import contextlib
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import vla
from vla import __main__ as cli
from vla.bot import COMMANDS
from vla.config import Config
from tests.helpers import cleanup, connect, make_app

ROOT = Path(vla.__file__).resolve().parent.parent


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


class CommandLineTest(unittest.TestCase):
    def run_cli(self, *args, app=None, **env):
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"VLA_STATE_DIR": state, **env}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(cli, "setup_logging"), mock.patch.object(cli.os, "umask") as umask, \
                mock.patch("vla.app.App", return_value=app):
            code = cli.main(list(args))
        umask.assert_called_once_with(0o077)
        return code, out.getvalue(), err.getvalue()

    BASE = {"VLA_TELEGRAM_TOKEN": "t", "VLA_TELEGRAM_CHAT_ID": "42", "VLA_OWNER": "Yo", "VLA_ABOUT": "Dev",
            "VLA_DRY_RUN": "1"}

    def test_a_wrong_configuration_stops_the_service_with_the_reason(self):
        code, _, err = self.run_cli("run", **{**self.BASE, "VLA_OWNER": ""})
        self.assertEqual(code, cli.BAD_CONFIG)
        self.assertIn("VLA_OWNER", err)
        code, _, err = self.run_cli("run", **self.BASE, VLA_DRAFT_SCHEDULE="lunes 9", VLA_PUBLISH_TIMES="9")
        self.assertEqual(code, cli.BAD_CONFIG)
        self.assertIn("VLA_DRAFT_SCHEDULE", err)
        self.assertIn("VLA_PUBLISH_TIMES", err)
        code, _, err = self.run_cli("run", **self.BASE, VLA_OWN_PER_WEEK="uno")
        self.assertEqual((code, "VLA_OWN_PER_WEEK" in err), (cli.BAD_CONFIG, True))
        self.assertEqual(self.run_cli("--env-file", "no-existe.env", "run")[0], cli.BAD_CONFIG)

    def test_check(self):
        app = make_app()
        try:
            connect(app)
            app.tg.me = lambda: {"username": "mi_bot"}
            app.tg.chat = lambda: {}
            app.cfg.telegram_token = "t"
            app.render_png.fail = False
            # Con la configuración de `app`, que es la que ve `check`
            out = io.StringIO()
            with mock.patch("vla.app.App", return_value=app), contextlib.redirect_stdout(out), \
                    mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "c"}), \
                    mock.patch.object(cli.shutil, "which", return_value="/usr/bin/claude"), \
                    mock.patch.object(cli.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout="9.9.9 (Claude Code)\n", stderr="")
                app.cfg.watch_repos = ["sin-barra"]
                cli.cmd_check(app.cfg)
                first = out.getvalue()
                app.li.request.active = False
                cli.cmd_check(app.cfg)
            for expected in ("✔ Claude Code: 9.9.9", "@mi_bot", "1080×1350", "· Configuración: VLA_WATCH_REPOS",
                             "✔ LinkedIn: Miguel, permiso hasta el", "✔ Fuente Hugging Face: 1 temas ahora",
                             "✔ Fuente feeds.example.com", "✔ Fuente tus repos"):
                self.assertIn(expected, first)
            self.assertIn("· LinkedIn: Miguel", out.getvalue()[len(first):])
            self.assertNotIn("VLA_TELEGRAM_TOKEN", str(run.call_args.kwargs["env"]))
        finally:
            cleanup(app)

    def test_collect_shows_every_kind_of_topic(self):
        app = make_app()
        try:
            out = io.StringIO()
            with mock.patch("vla.app.App", return_value=app), contextlib.redirect_stdout(out):
                self.assertEqual(cli.cmd_collect(app.cfg, 3), 0)
            for expected in ("Temas nuevos: 5", "Modelo de IA", "Repo propio", "miguelmartt/demo-agent"):
                self.assertIn(expected, out.getvalue())
        finally:
            cleanup(app)


class CoherenceTest(unittest.TestCase):
    def test_one_version_everywhere(self):
        self.assertIn(f'version = "{vla.__version__}"', read("pyproject.toml"))
        self.assertRegex(read("CHANGELOG.md"), rf"(?m)^## \[{re.escape(vla.__version__)}\] - \d{{4}}-\d{{2}}-\d{{2}}$")

    def test_every_setting_is_documented_with_its_default(self):
        documented = read("deploy/env.example")
        internal = {"VLA_STATE_DIR", "VLA_CLAUDE_BIN", "VLA_LLM_TIMEOUT"}  # las pone el instalador o no hace falta tocarlas
        for name in set(re.findall(r'"(VLA_[A-Z_]+)"', read("vla/config.py"))) - internal:
            self.assertRegex(documented, rf"(?m)^(# )?{name}=", name)
        defaults = Config.from_env({})
        for name, value in (("VLA_LINKEDIN_VERSION", defaults.linkedin_version), ("VLA_PUBLISH_TIMES", defaults.publish_times),
                            ("VLA_DRAFT_SCHEDULE", defaults.draft_schedule), ("VLA_HN_MIN_POINTS", defaults.hn_min_points),
                            ("VLA_LLM_MAX_CALLS_PER_DAY", defaults.llm_max_calls_per_day)):
            self.assertIn(f"# {name}={value}\n", documented)

    def test_both_readmes_explain_every_command(self):
        for name in ("README.md", "README.es.md"):
            text = read(name)
            for command, _ in COMMANDS:
                self.assertIn(f"`/{command}", text, f"{name}: /{command}")

    def test_the_unit_does_not_retry_a_wrong_configuration(self):
        unit = read("deploy/vertice-linkedin-agent.service")
        self.assertIn(f"RestartPreventExitStatus={cli.BAD_CONFIG}\n", unit)
        self.assertIn("UMask=0077\n", unit)

    def test_nothing_private_is_published(self):
        """El repo es público: ni IP públicas ni correos."""
        for path in ROOT.rglob("*"):
            if path.suffix not in (".py", ".md", ".sh", ".service", ".example", ".toml", ".yml") or ".git" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            octet = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
            ips = {ip for ip in re.findall(rf"(?<![\d.]){octet}(?:\.{octet}){{3}}(?![\d.])", text)
                   if not ip.startswith(("127.", "10.", "169.254.")) and ip != "1.1.1.1"}
            self.assertEqual(ips, set(), path.name)
            self.assertEqual(set(re.findall(r"[\w.+-]+@(?:gmail|hotmail|outlook)\.\w+", text)), set(), path.name)


if __name__ == "__main__":
    unittest.main()
