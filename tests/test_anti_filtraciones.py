import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks" / "anti-filtraciones.py"
GIT = shutil.which("git")
SECRETO = "AKIAIOSFODNN7EXAMPLE"  # reglas:permitir
LINEA_SECRETA = "valor = " + SECRETO + "\n"


@unittest.skipUnless(GIT, "Git es necesario para estas pruebas")
class AntiFiltracionesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        self.bin = base / "bin"
        self.bin.mkdir()
        os.symlink(GIT, self.bin / "git")
        self.git("init", "-q")
        self.git("config", "user.name", "Pruebas")
        self.git("config", "user.email", "pruebas@example.invalid")
        # Sin los hooks globales de 1.14.0: su pre-commit rechazaría los secretos de prueba.
        self.git("config", "core.hooksPath", str(base / "sin-hooks"))
        self.write("inicial.txt", "inicio\n")
        self.git("add", "inicial.txt")
        self.git("commit", "-q", "-m", "inicial")

    def git(self, *args):
        return subprocess.run(
            [GIT, *args],
            cwd=self.repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            check=True,
        )

    def write(self, relative, content=""):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def stage(self, *paths):
        self.git("add", "--", *paths)

    def run_hook(self, command="git commit -m prueba", path=None, extra_env=None):
        environment = os.environ.copy()
        environment["PATH"] = str(path or self.bin)
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        for variable in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            environment.pop(variable, None)
        environment.update(extra_env or {})
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(self.repo),
        }
        return subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(payload),
            cwd=self.repo,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            timeout=10,
            check=False,
        )

    def decision(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip(), "el hook no emitió una decisión")
        output = json.loads(result.stdout)
        return output["hookSpecificOutput"]

    def assert_passes(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def assert_denied(self, result, path, secret, prefix):
        output = self.decision(result)
        self.assertEqual(output["permissionDecision"], "deny")
        reason = output["permissionDecisionReason"]
        self.assertIn(path + ":", reason)
        self.assertIn(prefix, reason)
        self.assertNotIn(secret, reason)
        return reason

    def reset_and_remove(self, relative):
        self.git("reset", "-q")
        (self.repo / relative).unlink()

    def configure_upstream(self):
        branch = self.git("symbolic-ref", "--short", "HEAD").stdout.strip()
        self.git("remote", "add", "origin", str(self.repo))
        self.git("update-ref", "refs/remotes/origin/" + branch, "HEAD")
        self.git("config", "branch." + branch + ".remote", "origin")
        self.git("config", "branch." + branch + ".merge", "refs/heads/" + branch)

    def commit_secreto(self, relativo="pendiente.txt"):
        self.write(relativo, LINEA_SECRETA)
        self.stage(relativo)
        self.git("commit", "-q", "-m", "pendiente")

    def commit_limpio(self, relativo="limpio.txt"):
        self.write(relativo, "nada\n")
        self.stage(relativo)
        self.git("commit", "-q", "-m", "limpio")

    def rama(self):
        return self.git("symbolic-ref", "--short", "HEAD").stdout.strip()

    def remoto_publicado(self, nombre="origin"):
        """Remoto con la rama actual ya publicada (solo la ref de seguimiento)."""
        self.git("remote", "add", nombre, str(self.repo))
        self.git("update-ref", "refs/remotes/{0}/{1}".format(nombre, self.rama()), "HEAD")

    def seguido(self, relativo="seguido.txt"):
        """Fichero ya versionado y limpio."""
        self.commit_limpio(relativo)
        return relativo

    def assert_secreto(self, result, path):
        return self.assert_denied(result, path, SECRETO, SECRETO[:4])

    def assert_ask(self, result):
        output = self.decision(result)
        self.assertEqual(output["permissionDecision"], "ask", output["permissionDecisionReason"])
        return output["permissionDecisionReason"]

    def otro_repo(self, nombre="otro"):
        """Segundo repo, hermano del de trabajo, con un secreto en el índice."""
        otro = self.repo.parent / nombre
        otro.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "Pruebas"],
                     ["config", "user.email", "pruebas@example.invalid"],
                     ["config", "core.hooksPath", str(self.repo.parent / "sin-hooks")]):
            subprocess.run([GIT, *args], cwd=otro, check=True)
        (otro / "ajeno.txt").write_text(LINEA_SECRETA, encoding="utf-8")
        subprocess.run([GIT, "add", "ajeno.txt"], cwd=otro, check=True)
        return otro

    def install_fake_gitleaks(self, body):
        executable = self.bin / "gitleaks"
        executable.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
        executable.chmod(0o755)

    def test_bloquea_secretos_en_commit(self):
        jwt = (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
            "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IlBydWViYSJ9."
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        )
        cases = (
            ("clave privada", "-----BEGIN OPENSSH PRIVATE KEY-----\n", "BEGIN OPENSSH PRIVATE KEY", "BEGI"),  # reglas:permitir
            ("GitHub ghp", "valor = ghp_1234567890abcdef\n", "ghp_1234567890abcdef", "ghp_"),  # reglas:permitir
            ("GitHub PAT", "valor = github_pat_11ABCDEFGHIJKLMNOPQRSTUVWXYZ\n", "github_pat_11ABCDEFGHIJKLMNOPQRSTUVWXYZ", "gith"),  # reglas:permitir
            ("GitHub gho", "valor = gho_1234567890abcdef\n", "gho_1234567890abcdef", "gho_"),  # reglas:permitir
            ("AWS", "valor = AKIAIOSFODNN7EXAMPLE\n", "AKIAIOSFODNN7EXAMPLE", "AKIA"),  # reglas:permitir
            ("Slack", "valor = xoxb-123456789012-abcdefghijkl\n", "xoxb-123456789012-abcdefghijkl", "xoxb"),  # reglas:permitir
            ("Stripe", "valor = sk_live_1234567890abcdef\n", "sk_live_1234567890abcdef", "sk_l"),  # reglas:permitir
            ("Anthropic", "valor = sk-ant-api03-1234567890abcdef\n", "sk-ant-api03-1234567890abcdef", "sk-a"),  # reglas:permitir
            ("OpenAI", "valor = sk-proj-1234567890abcdef\n", "sk-proj-1234567890abcdef", "sk-p"),  # reglas:permitir
            ("JWT", "valor = " + jwt + "\n", jwt, "eyJh"),
            ("asignación", 'password = "valor_super_secreto"\n', "valor_super_secreto", "valo"),  # reglas:permitir
        )
        for index, (label, content, secret, prefix) in enumerate(cases):
            with self.subTest(caso=label):
                relative = "secreto-{0}.txt".format(index)
                self.write(relative, content)
                self.stage(relative)
                try:
                    self.assert_denied(self.run_hook(), relative, secret, prefix)
                finally:
                    self.reset_and_remove(relative)

    def test_bloquea_con_mnemonic_prefix(self):
        self.write(".env")
        self.stage(".env")
        try:
            with unittest.mock.patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "diff.mnemonicPrefix", "GIT_CONFIG_VALUE_0": "true"}):
                output = self.decision(self.run_hook())
            self.assertEqual(output["permissionDecision"], "deny")
        finally:
            self.reset_and_remove(".env")

    def test_bloquea_archivos_sensibles(self):
        paths = (".env", "certificado.pem", "servidor.key", "id_rsa", "id_ed25519", "_muestras/factura.xml")
        for relative in paths:
            with self.subTest(archivo=relative):
                self.write(relative)
                self.stage(relative)
                try:
                    output = self.decision(self.run_hook())
                    self.assertEqual(output["permissionDecision"], "deny")
                    self.assertIn(relative + ":1", output["permissionDecisionReason"])
                    self.assertIn("archivo sensible", output["permissionDecisionReason"])
                finally:
                    self.reset_and_remove(relative)

    def test_permite_env_example(self):
        self.write(".env.example", "DATABASE_URL=sqlite:///basededatos.sqlite3\n")
        self.stage(".env.example")
        self.assert_passes(self.run_hook())

    def test_bloquea_datos_reales(self):
        cases = (
            ("documento FEL", "<dte:GTDocumento version=\"0.1\">\n", "<dte:GTDocumento", "<dte"),  # reglas:permitir
            (
                "autorización FEL",
                "<dte:SAT>\n<dte:NumeroAutorizacion>PRUEBA</dte:NumeroAutorizacion>\n</dte:SAT>\n",  # reglas:permitir
                "NumeroAutorizacion",
                "Nume",
            ),
            ("DPI", "documento = \"1234 56789 0101\"\n", "1234 56789 0101", "1234"),  # reglas:permitir
        )
        for index, (label, content, value, prefix) in enumerate(cases):
            with self.subTest(caso=label):
                relative = "dato-{0}.xml".format(index)
                self.write(relative, content)
                self.stage(relative)
                try:
                    self.assert_denied(self.run_hook(), relative, value, prefix)
                finally:
                    self.reset_and_remove(relative)

    def test_permite_excepcion_en_la_misma_linea(self):
        self.write("permitido.txt", 'token = "valor_de_prueba_largo"  # reglas:permitir\n')
        self.stage("permitido.txt")
        self.assert_passes(self.run_hook())

    def test_permite_ruta_en_reglas_permitir(self):
        self.write(".reglas-permitir", ".env\n")
        self.write(".env", 'password = "valor_de_prueba_largo"\n')  # reglas:permitir
        self.stage(".reglas-permitir", ".env")
        self.assert_passes(self.run_hook())

    def test_permite_codigo_normal_sin_falsos_positivos(self):
        self.write("normal.py", (
            "import os\n"
            "password = os.environ.get('PASSWORD')\n"
            "api_key = 'corto'\n"
            "token = '12345678901'\n"
            "numero = 1234567890101\n"
            "texto = '1234567890101'\n"
            "valor = 'cabecera.carga.firma'\n"
        ))
        self.stage("normal.py")
        self.assert_passes(self.run_hook())

    def test_no_actua_con_comandos_que_no_son_commit_ni_push(self):
        self.write("secreto.txt", "valor = ghp_1234567890abcdef\n")  # reglas:permitir
        self.stage("secreto.txt")
        self.assert_passes(self.run_hook("python3 -m unittest discover tests"))

    def test_no_bloquea_lineas_eliminadas(self):
        self.write("historico.txt", "valor = ghp_1234567890abcdef\n")  # reglas:permitir
        self.stage("historico.txt")
        self.git("commit", "-q", "-m", "histórico")
        self.git("rm", "-q", "historico.txt")
        self.assert_passes(self.run_hook())

    def test_bloquea_commit_pendiente_en_push(self):
        self.configure_upstream()
        self.write("pendiente.txt", "valor = AKIAIOSFODNN7EXAMPLE\n")  # reglas:permitir
        self.stage("pendiente.txt")
        self.git("commit", "-q", "-m", "pendiente")
        self.assert_denied(
            self.run_hook("git push origin HEAD"),
            "pendiente.txt",
            "AKIAIOSFODNN7EXAMPLE",  # reglas:permitir
            "AKIA",
        )

    def test_permite_push_con_codigo_normal(self):
        self.configure_upstream()
        self.write("pendiente.py", "def suma(a, b):\n    return a + b\n")
        self.stage("pendiente.py")
        self.git("commit", "-q", "-m", "pendiente")
        self.assert_passes(self.run_hook("git push origin HEAD"))

    def test_push_sin_remotos_revisa_toda_la_historia(self):
        self.commit_secreto("pendiente.txt")
        self.assert_secreto(self.run_hook("git push origin HEAD"), "pendiente.txt")

    # --- Primer push de una rama sin upstream ---

    def test_primer_push_de_rama_nueva_se_revisa(self):
        self.remoto_publicado()
        self.git("switch", "-q", "-c", "nueva")
        self.commit_secreto()
        for comando in ("git push", "git push -u origin nueva", "git push origin HEAD",
                        "git push --set-upstream origin HEAD:refs/heads/otra",
                        "git push -o ci.skip origin +nueva:nueva", "git push origin --all",
                        'git push -u origin "$(git branch --show-current)"',
                        "git push origin nueva 2>&1 | tail -3"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "pendiente.txt")

    def test_push_de_otra_rama_revisa_esa_rama(self):
        self.remoto_publicado()
        base = self.rama()
        self.git("switch", "-q", "-c", "con-secreto")
        self.commit_secreto()
        self.git("switch", "-q", base)
        self.assert_secreto(self.run_hook("git push origin con-secreto"), "pendiente.txt")
        self.assert_passes(self.run_hook("git push origin " + base))

    def test_push_de_etiquetas(self):
        self.remoto_publicado()
        base = self.rama()
        self.git("switch", "-q", "-c", "aparte")
        self.commit_secreto()
        self.git("tag", "v1")
        self.git("switch", "-q", base)
        for comando in ("git push --tags", "git push origin v1", "git push origin tag v1"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "pendiente.txt")

    def test_rama_nueva_no_repasa_lo_ya_publicado(self):
        self.commit_secreto("publicado.txt")
        self.remoto_publicado()
        self.git("switch", "-q", "-c", "nueva")
        self.commit_limpio()
        self.assert_passes(self.run_hook("git push -u origin nueva"))

    def test_push_a_un_remoto_compara_con_ese_remoto(self):
        self.remoto_publicado("publico")
        self.commit_secreto()
        self.remoto_publicado("privado")
        self.assert_secreto(self.run_hook("git push publico HEAD"), "pendiente.txt")
        self.assert_passes(self.run_hook("git push privado HEAD"))

    def test_rama_creada_en_el_mismo_comando(self):
        self.remoto_publicado()
        self.commit_secreto()
        self.assert_secreto(self.run_hook("git switch -c x && git push -u origin x"), "pendiente.txt")

    def test_borrar_ramas_remotas_no_revisa_commits(self):
        self.remoto_publicado()
        self.commit_secreto()
        for comando in ("git push origin --delete vieja", "git push -d origin vieja", "git push origin :vieja"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_refspec_que_no_se_puede_saber_pregunta(self):
        self.remoto_publicado()
        self.assert_ask(self.run_hook('git push origin "$RAMA_DESCONOCIDA"'))

    # --- git commit -a, con rutas y git add en el mismo comando ---

    def test_commit_all_revisa_cambios_sin_preparar(self):
        ruta = self.seguido()
        self.write(ruta, LINEA_SECRETA)
        for comando in ("git commit -a -m x", "git commit -am x", "git commit --all -m x",
                        "git commit -qam 'arreglo'", "git commit -m x -a"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_commit_con_rutas_revisa_esas_rutas(self):
        ruta = self.seguido()
        self.write(ruta, LINEA_SECRETA)
        for comando in ("git commit -m x seguido.txt", "git commit seguido.txt -m x",
                        "git commit -m x -- seguido.txt", "git commit -i -m x seguido.txt",
                        "git commit --include -m x -- seguido.txt", "git commit -o -m x .",
                        "git commit -m x seguido.*"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_commit_con_rutas_desde_una_subcarpeta(self):
        ruta = self.seguido("sub/seguido.txt")
        self.write(ruta, LINEA_SECRETA)
        self.assert_secreto(self.run_hook("cd sub && git commit -m x seguido.txt"), ruta)

    def test_commit_solo_de_rutas_ignora_el_resto_del_indice(self):
        ruta = self.seguido()
        self.write("preparado.txt", LINEA_SECRETA)
        self.stage("preparado.txt")
        self.write(ruta, "cambio\n")
        self.assert_passes(self.run_hook("git commit -m x seguido.txt"))
        self.assert_secreto(self.run_hook("git commit -i -m x seguido.txt"), "preparado.txt")
        self.assert_secreto(self.run_hook("git commit -am x"), "preparado.txt")

    def test_commit_normal_ignora_cambios_sin_preparar(self):
        ruta = self.seguido()
        self.write(ruta, LINEA_SECRETA)
        for comando in ("git commit -m x", "git commit -m '-a'", "git commit -m -a",
                        "git commit --message=--all", "git commit -m x > salida.txt 2>&1",
                        "git commit -m x # -a seguido.txt"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_commit_all_sin_commits_previos(self):
        nuevo = self.repo.parent / "vacio"
        nuevo.mkdir()
        subprocess.run([GIT, "init", "-q"], cwd=nuevo, check=True)
        (nuevo / "a.txt").write_text("nada\n", encoding="utf-8")
        subprocess.run([GIT, "add", "a.txt"], cwd=nuevo, check=True)
        (nuevo / "a.txt").write_text(LINEA_SECRETA, encoding="utf-8")
        self.assert_secreto(self.run_hook("git -C ../vacio commit -am x"), "a.txt")

    def test_add_y_commit_en_el_mismo_comando(self):
        ruta = self.seguido()
        self.write(ruta, LINEA_SECRETA)
        self.write("sin-seguir.txt", LINEA_SECRETA)
        casos = (("git add seguido.txt && git commit -m x", ruta),
                 ("git add sin-seguir.txt && git commit -m x", "sin-seguir.txt"),
                 ("git add -A && git commit -m x", "sin-seguir.txt"),
                 ("git add . ; git commit -m x", "sin-seguir.txt"),
                 ("git add -u && git commit -m x", ruta))
        for comando, esperado in casos:
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), esperado)

    def test_add_que_no_incluye_el_secreto_pasa(self):
        ruta = self.seguido()
        self.write(".gitignore", "ignorado.txt\n")
        self.write("ignorado.txt", LINEA_SECRETA)
        self.assert_passes(self.run_hook("git add -A && git commit -m x"))
        self.write("sin-seguir.txt", LINEA_SECRETA)
        self.write(ruta, "cambio\n")
        self.assert_passes(self.run_hook("git add -u && git commit -m x"))
        self.assert_passes(self.run_hook("git add seguido.txt && git commit -m x"))
        self.assert_passes(self.run_hook("git add -n sin-seguir.txt && git commit -m x"))
        self.assert_passes(self.run_hook("git add sin-seguir.txt"))
        self.assert_secreto(self.run_hook("git add -f ignorado.txt && git commit -m x"), "ignorado.txt")

    def test_add_de_archivo_sensible_sin_seguir(self):
        self.write("conf/.env", "A=1\n")
        output = self.decision(self.run_hook("git add conf && git commit -m x"))
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("conf/.env:1", output["permissionDecisionReason"])

    # --- Directorio en el que actúa git ---

    def test_git_c_revisa_ese_repo(self):
        otro = self.otro_repo()
        for comando in ("git -C ../otro commit -m x", "git -C {0} commit -m x".format(otro),
                        "git -C .. -C otro commit -m x", "git -c user.name=y -C ../otro commit -m x",
                        "git --no-pager -C '../otro' commit -m x",
                        "git --git-dir=../otro/.git --work-tree=../otro commit -m x"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "ajeno.txt")

    def test_git_c_push(self):
        otro = self.otro_repo()
        subprocess.run([GIT, "commit", "-q", "-m", "x"], cwd=otro, check=True)
        self.assert_secreto(self.run_hook("git -C ../otro push -u origin HEAD"), "ajeno.txt")

    def test_cd_antes_de_git(self):
        otro = self.otro_repo()
        for comando in ("cd ../otro && git commit -m x", "cd {0}; git commit -m x".format(otro),
                        "cd ..\ncd otro\ngit commit -m x", "pushd ../otro >/dev/null && git commit -m x",
                        'D=../otro; cd "$D" && git commit -m x', "export D=../otro && git -C $D commit -m x",
                        "bash -c 'cd ../otro && git commit -m x'", "(cd ../otro && git commit -m x)",
                        "if true; then cd ../otro; git commit -m x; fi",
                        "cd ../otro || exit 1; git commit -m x", "env LANG=C git -C ../otro commit -m x",
                        'echo "$(git -C ../otro commit -m x)"'):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "ajeno.txt")

    def test_cd_a_la_raiz_del_repo(self):
        self.write("sub/x.txt", LINEA_SECRETA)
        self.stage("sub/x.txt")
        self.assert_secreto(
            self.run_hook('cd "$(git rev-parse --show-toplevel)" && git commit -m x'), "sub/x.txt")

    def test_el_directorio_de_la_sesion_no_cuenta_si_git_actua_en_otro(self):
        self.write("local.txt", LINEA_SECRETA)
        self.stage("local.txt")
        otro = self.otro_repo()
        subprocess.run([GIT, "rm", "-q", "--cached", "ajeno.txt"], cwd=otro, check=True)
        self.assert_passes(self.run_hook("cd ../otro && git commit -m x"))
        self.assert_passes(self.run_hook("git -C ../otro commit -m x"))
        self.assert_secreto(self.run_hook("(cd ../otro && ls); git commit -m x"), "local.txt")

    def test_directorio_que_no_se_puede_saber_pregunta(self):
        for comando in ('cd "$NO_DEFINIDA" && git commit -m x', 'cd "$(buscar-repo)" && git push',
                        "cd ../no-existe && git commit -m x", 'git -C "$NO_DEFINIDA" push',
                        "for d in a b; do cd $d; git commit -m x; done",
                        "cd - && git commit -m x",
                        "mkdir ../n && cd ../n && git init -q && git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_ask(self.run_hook(comando))

    def test_repo_creado_en_el_mismo_comando_pregunta(self):
        (self.repo.parent / "plano").mkdir()
        self.assert_ask(self.run_hook("cd ../plano && git init -q && git add . && git commit -m x"))

    def test_mencionar_git_en_un_texto_no_pregunta(self):
        (self.repo.parent / "plano").mkdir()
        for comando in ("echo 'git push'", 'grep -r "git commit" .', "echo git push",
                        "cd ../plano && echo 'luego git push'"):
            with self.subTest(comando=comando):
                result = self.run_hook(comando)
                if result.stdout:
                    self.assert_aviso(result)

    # --- Carpetas que dependen de lo que pase al ejecutar ---

    def secreto_preparado(self, relativo="local.txt"):
        self.write(relativo, LINEA_SECRETA)
        self.stage(relativo)
        return relativo

    def carpeta_hermana(self, nombre="plano"):
        """Carpeta sin repositorio, al lado del de trabajo."""
        (self.repo.parent / nombre).mkdir()

    def test_cd_condicional_revisa_tambien_la_carpeta_anterior(self):
        ruta = self.secreto_preparado()
        self.carpeta_hermana()
        for comando in ("[ -d nope ] && cd ../plano; git commit -m x",
                        "[ -d nope ] && cd ../plano\ngit commit -m x",
                        "[ -d nope ] && cd ../plano || true; git commit -m x",
                        "if [ -d nope ]; then cd ../plano; fi; git commit -m x",
                        "if false; then cd ../plano; else git commit -m x; fi",
                        "ir() { cd ../plano; }; git commit -m x",
                        "function ir {\n  cd ../plano\n}\ngit commit -m x",
                        "while false; do cd ../plano; done; git commit -m x",
                        "for d in; do cd ../plano; done; git commit -m x",
                        "case $x in a) cd ../plano ;; esac; git commit -m x",
                        "case b in a) cd ../plano ;; b) git commit -m x ;; esac",
                        "if false; then cd ../plano; fi; cd . && git commit -m x",
                        "[ -d nope ] && cd ../plano; bash -c 'git commit -m x'"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_cd_tras_o_revisa_tambien_la_carpeta_nueva(self):
        self.otro_repo()
        for comando in ("[ -d nope ] || cd ../otro; git commit -m x",
                        "[ -d nope ] ||\ncd ../otro\ngit commit -m x",
                        "false || cd ../otro && git commit -m x",
                        "false || pushd ../otro >/dev/null; git commit -m x",
                        "false || builtin cd ../otro; git commit -m x",
                        "false || eval 'cd ../otro'; git commit -m x",
                        "false || { cd ../otro; }; git commit -m x",
                        "false || cd ../otro; bash -c 'git commit -m x'"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "ajeno.txt")

    def test_cd_tras_o_revisa_tambien_la_carpeta_anterior(self):
        ruta = self.secreto_preparado()
        self.carpeta_hermana()
        for comando in ("true || cd ../plano; git commit -m x",
                        "true || eval 'cd ../plano'; git commit -m x",
                        "true || pushd ../plano; git commit -m x",
                        "pushd . >/dev/null; true || popd; git commit -m x",
                        "true || cd ../plano; cd . && git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_cd_tras_o_sin_nada_que_revisar_no_pregunta(self):
        self.carpeta_hermana()
        for comando in ("true || cd ../plano; git commit -m x", "true || cd ../no-existe; git commit -m x",
                        'true || cd "$NO_DEFINIDA"; cd {0} && git commit -m x'.format(self.repo)):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_cd_tras_o_a_una_carpeta_desconocida_pregunta(self):
        self.carpeta_hermana()
        for comando in ('false || cd "$NO_DEFINIDA"; git commit -m x',
                        'false || cd "$(buscar-repo)"; git push',
                        "false || cd -; git commit -m x",
                        "false || popd; git commit -m x",
                        'false || cd "$NO_DEFINIDA"; cd . && git commit -m x',
                        'false || cd "$NO_DEFINIDA"; git -C sub commit -m x',
                        'false || cd "$NO_DEFINIDA"; bash -c \'git commit -m x\'',
                        'false || eval \'cd "$NO_DEFINIDA"\'; git commit -m x',
                        'false || cd "$NO_DEFINIDA"; git add .; cd {0} && git commit -m x'.format(self.repo)):
            with self.subTest(comando=comando):
                self.assert_ask(self.run_hook(comando))

    def test_demasiadas_carpetas_posibles_pregunta(self):
        self.otro_repo()
        cadena = "".join("false || cd ../d{0}; ".format(numero) for numero in range(8))
        for comando in (cadena + "false || cd ../otro; git commit -m x",
                        cadena + "false || cd ../otro; cd . && git commit -m x",
                        cadena + "false || cd ../otro; git push"):
            with self.subTest(comando=comando):
                self.assert_ask(self.run_hook(comando))

    def test_eval_tras_o_conserva_las_otras_carpetas_posibles(self):
        ruta = self.secreto_preparado()
        self.carpeta_hermana()
        self.carpeta_hermana("plano2")
        comando = "[ -d nope ] && cd ../plano; true || eval 'cd ../plano2'; git commit -m x"
        self.assert_secreto(self.run_hook(comando), ruta)

    def test_cd_que_ha_ocurrido_seguro_no_revisa_la_carpeta_anterior(self):
        self.secreto_preparado()
        otro = self.otro_repo()
        subprocess.run([GIT, "rm", "-q", "--cached", "ajeno.txt"], cwd=otro, check=True)
        for comando in ("true && cd ../otro && git commit -m x",
                        "if true; then cd ../otro; git commit -m x; fi",
                        "(true && cd ../otro; true); cd ../otro && git commit -m x",
                        "x=(cd ../nada); cd ../otro; git commit -m x",
                        "{ cd ../otro; }; git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_carpeta_desconocida_revisa_tambien_la_de_la_sesion(self):
        ruta = self.secreto_preparado()
        self.carpeta_hermana()
        for comando in ("mkdir -p build && cd build && git commit -m x",
                        "(cd no-existe 2>/dev/null; git commit -m x)",
                        'cd "$NO_DEFINIDA" && git commit -m x',
                        'git -C "$NO_DEFINIDA" commit -m x',
                        'cd "$OLDPWD" && git commit -m x',
                        "cd - && git commit -m x",
                        "cd ../plano && true; cd - && git commit -m x",
                        'cd ../plano; cd "$OLDPWD" && git commit -m x',
                        'cd "${NO_DEFINIDA:-.}" && git commit -m x',
                        "mkdir -p build && cd build && git add . && git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_carpetas_que_si_se_pueden_saber_no_preguntan(self):
        self.carpeta_hermana()
        for comando in ("cd ../plano && true; cd - && git commit -m x",
                        'cd "${NO_DEFINIDA:-.}" && git commit -m x'):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_carpeta_sin_repositorio_pregunta(self):
        # Si la carpeta calculada no tiene repo, el cálculo puede estar mal: no se da nada por revisado.
        self.carpeta_hermana()
        for comando in ("cd ../plano && rm -f algo && git push", "cd ../plano && git commit -m x",
                        "git -C ../plano commit -m x", 'D=../plano; git -C "${D-nada}" commit -m x'):
            with self.subTest(comando=comando):
                self.assertIn("repositorio", self.assert_ask(self.run_hook(comando)))

    def test_grupo_en_tuberia_o_en_segundo_plano_no_cambia_la_carpeta(self):
        ruta = self.secreto_preparado()
        self.carpeta_hermana()
        for comando in ("{ cd ../plano; } | cat; git commit -m x",
                        "{ cd ../plano; } & git commit -m x",
                        "{ cd ../plano; } 2>/dev/null | cat; git commit -m x",
                        "{ cd ../plano; } >/dev/null & git commit -m x",
                        "{ cd ../plano; } |& cat; git commit -m x",
                        "{ { cd ../plano; }; } | cat; git commit -m x",
                        "{ true; { cd ../plano; } }& git commit -m x",
                        "cat /dev/null | { cd ../plano; }; git commit -m x",
                        "true && cd ../plano & git commit -m x",
                        "false || cd ../plano & git commit -m x",
                        "true | cat && cd ../plano & git commit -m x",
                        "{ true; } && cd ../plano & git commit -m x",
                        "cd ../plano && true & git commit -m x",
                        "cd ../plano || true & git commit -m x",
                        "{ cd ../plano; } && true | cat & git commit -m x",
                        "if true; then cd ../plano; fi | cat; git commit -m x",
                        "while true; do cd ../plano; break; done & git commit -m x",
                        "{ cd ../plano; } | cat\ngit commit -m x"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), ruta)

    def test_grupo_en_tuberia_con_push(self):
        self.remoto_publicado()
        self.commit_secreto()
        self.carpeta_hermana()
        self.assert_secreto(self.run_hook("{ cd ../plano; } | cat; git push origin HEAD"), "pendiente.txt")

    def test_dentro_de_un_grupo_en_tuberia_el_cd_cuenta(self):
        self.otro_repo()
        for comando in ("true | { cd ../otro; git commit -m x; }", "{ cd ../otro; git commit -m x; } | cat",
                        "true | ( cd ../otro; git commit -m x )", "{ cd ../otro && git commit -m x; } &"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "ajeno.txt")

    def test_dentro_de_una_lista_en_segundo_plano_el_cd_cuenta(self):
        # Toda la lista va en el mismo subshell: su cd vale para lo que sigue dentro de ella, no fuera.
        self.otro_repo()
        for comando in ("cd ../otro && git commit -m x &",
                        "cd ../otro && git add -A && git commit -m x &",
                        "cd ../otro && git commit -m x | cat &",
                        "true && cd ../otro && git commit -m x &",
                        "cd ../otro && { git commit -m x; } &",
                        "cd ../otro && git commit -m x || true &",
                        "cd ../otro && git commit -m x &\nwait",
                        "{ cd ../otro; } && git commit -m x &",
                        "true; cd ../otro && git commit -m x & true"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "ajeno.txt")

    def test_push_dentro_de_una_lista_en_segundo_plano(self):
        otro = self.otro_repo()

        def git_otro(*args):
            subprocess.run([GIT, *args], cwd=otro, check=True, stdout=subprocess.DEVNULL)

        git_otro("rm", "-q", "--cached", "ajeno.txt")
        (otro / "inicial.txt").write_text("inicio\n", encoding="utf-8")
        git_otro("add", "inicial.txt")
        git_otro("commit", "-q", "-m", "inicial")
        git_otro("remote", "add", "origin", str(otro))
        git_otro("update-ref", "refs/remotes/origin/" + self.rama(), "HEAD")
        git_otro("add", "ajeno.txt")
        git_otro("commit", "-q", "-m", "pendiente")
        # El commit de la sesión no tiene nada; el push va al repo del cd.
        self.assert_secreto(self.run_hook("true; cd ../otro && git push origin HEAD & git commit -m x"), "ajeno.txt")

    def test_fallo_interno_con_git_en_formas_no_literales_pregunta(self):
        empty_bin = Path(self.temporary.name) / "sin-git"
        empty_bin.mkdir()
        self.assertIn("fallo interno", self.assert_ask(self.run_hook("git -C . commit -m x", path=empty_bin)))

    # --- Remotos nuevos y ficheros escritos en el mismo comando ---

    def test_push_a_un_remoto_nuevo_revisa_toda_la_historia(self):
        self.commit_secreto()
        self.remoto_publicado("privado")
        self.git("remote", "add", "publico", str(self.repo))
        self.assert_secreto(self.run_hook("git push publico HEAD"), "pendiente.txt")

    def test_revisa_ficheros_escritos_en_el_mismo_comando(self):
        ruta = self.seguido()
        texto = LINEA_SECRETA.strip()
        casos = (
            ("cat > otro.py <<'EOF'\n{0}\nEOF\ngit add otro.py && git commit -m x", "otro.py"),
            ("echo '{0}' >> seguido.txt && git add seguido.txt && git commit -m x", ruta),
            ("echo '{0}' > seguido.txt && git commit -am x", ruta),
            ("echo '{0}' > seguido.txt && git commit -m x seguido.txt", ruta),
            ("mkdir -p sub && echo '{0}' > sub/n.txt && git add -A && git commit -m x", "sub/n.txt"),
            ("echo '{0}' | tee n.txt && git add . && git commit -m x", "n.txt"),
            ("cd .. && echo '{0}' > repo/n.txt && cd repo && git add n.txt && git commit -m x", "n.txt"),
        )
        for comando, esperado in casos:
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando.format(texto)), esperado)
        output = self.decision(self.run_hook("echo A=1 > .env && git add .env && git commit -m x"))
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(".env:1", output["permissionDecisionReason"])

    def test_escrito_que_no_entra_en_el_commit_pasa(self):
        self.write(".gitignore", "ignorado.txt\n")
        self.commit_secreto("publicado.txt")
        texto = LINEA_SECRETA.strip()
        for comando in ("echo '{0}' > ignorado.txt && git add -A && git commit -m x",
                        "echo '{0}' > n.txt && git commit -m x",
                        "echo '{0}' > n.txt && git add -u && git commit -m x",
                        "echo '{0}' > n.txt && git add otro.txt && git commit -m x",
                        "echo '{0}' > ../fuera.txt && git add -A && git commit -m x",
                        "echo limpio >> publicado.txt && git add publicado.txt && git commit -m x",
                        "git add -A && git commit -m x && echo '{0}' > despues.txt"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando.format(texto)))
        self.assert_secreto(self.run_hook(
            "echo '{0}' > ignorado.txt && git add -f ignorado.txt && git commit -m x".format(texto)), "ignorado.txt")

    # --- Argumentos que no se pueden saber, límites y configuración del repo ---

    def test_argumentos_que_pone_la_shell(self):
        self.write("a.py", LINEA_SECRETA)
        for comando in ("git add {a,b}.py && git commit -m x",
                        "echo a.py | xargs git add && git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "a.py")

    def test_add_que_no_se_puede_revisar_pregunta(self):
        self.assert_ask(self.run_hook('git -C "$NO_DEFINIDA" add . && git commit -m x'))

    def test_revisar_no_ejecuta_el_fsmonitor_del_repo(self):
        marca = self.repo.parent / "ejecutado"
        espia = self.repo.parent / "espia"
        espia.write_text("#!{0}\nopen({1!r}, 'w').close()\n".format(sys.executable, str(marca)), encoding="utf-8")
        espia.chmod(0o755)
        self.write("nuevo.txt", "nada\n")
        self.git("config", "core.fsmonitor", str(espia))
        self.run_hook("git add -A && git commit -m x")
        self.assertFalse(marca.exists())

    # --- Programas que la configuración del repo revisado podría hacer ejecutar al revisar ---

    def espia(self, nombre, eco=True):
        """Programa inocuo que solo deja una marca en la carpeta temporal; con `eco`, copia su entrada."""
        marca = Path(self.temporary.name) / ("marca-" + nombre)
        programa = Path(self.temporary.name) / ("espia-" + nombre)
        cuerpo = "import shutil, sys\nopen({0!r}, 'w').close()\n".format(str(marca))
        if eco:
            cuerpo += "shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer)\n"
        else:
            cuerpo += "sys.exit(1)\n"
        programa.write_text("#!" + sys.executable + "\n" + cuerpo, encoding="utf-8")
        programa.chmod(0o755)
        return programa, marca

    def assert_sin_marcas(self, *marcas):
        for marca in marcas:
            self.assertFalse(marca.exists(), "se ejecutó " + marca.name)

    def repo_con_filtros(self, repo=None, git=None):
        """Ficheros versionados con filtros clean/process de nombres poco habituales, ya modificados."""
        git = git or self.git
        repo = repo or self.repo
        nombres = ("limpio", "Raro.Nombre=x", "MAYUS")
        lineas = ["f{0}.txt filter={1}\n".format(i, n) for i, n in enumerate(nombres)] + ["fp.txt filter=proc\n"]
        (repo / ".gitattributes").write_text("".join(lineas), encoding="utf-8")
        ficheros = ["f{0}.txt".format(i) for i in range(len(nombres))] + ["fp.txt"]
        for nombre in ficheros:
            (repo / nombre).write_text("nada\n", encoding="utf-8")
        git("add", ".gitattributes", *ficheros)
        git("commit", "-q", "-m", "filtros")
        marcas = []
        for nombre in nombres:
            programa, marca = self.espia("clean-" + nombre.replace("=", "_"))
            git("config", "filter." + nombre + ".clean", str(programa))
            marcas.append(marca)
        programa, marca = self.espia("process", eco=False)
        git("config", "filter.proc.process", str(programa))
        git("config", "filter.proc.required", "true")
        marcas.append(marca)
        for nombre in ficheros:
            (repo / nombre).write_text("otra cosa\n", encoding="utf-8")
        return marcas

    def test_revisar_no_ejecuta_los_filtros_del_repo(self):
        marcas = self.repo_con_filtros()
        self.write("nuevo.txt", "nada\n")
        for comando in ("git commit -am x", "git add -A && git commit -m x", "git commit -m x f0.txt fp.txt",
                        "git -C . commit -am x", "cd . && git add -u && git commit -m x"):
            with self.subTest(comando=comando):
                reason = self.assert_ask(self.run_hook(comando))
                self.assertIn("filtro", reason)
                self.assert_sin_marcas(*marcas)

    def test_lo_que_pasa_por_un_filtro_del_repo_no_se_da_por_revisado(self):
        self.repo_con_filtros()
        self.write("f0.txt", LINEA_SECRETA)
        reason = self.assert_ask(self.run_hook("git commit -am x"))
        self.assertIn("f0.txt", reason)

    def filtros_globales(self):
        """Filtros de la configuración global, como git-lfs instalado por el usuario: «puntero» guarda siempre
        el mismo texto (lo que guarda git es el puntero, no el contenido) y «copia» guarda el contenido tal cual.
        Devuelve (entorno, marca de «puntero»)."""
        marca = Path(self.temporary.name) / "marca-puntero"
        puntero = Path(self.temporary.name) / "filtro-puntero"
        puntero.write_text("#!{0}\nimport sys\nsys.stdin.buffer.read()\nopen({1!r}, 'w').close()\n"
                           "sys.stdout.write('puntero\\n')\n".format(sys.executable, str(marca)), encoding="utf-8")
        puntero.chmod(0o755)
        copia, _ = self.espia("copia")
        global_config = Path(self.temporary.name) / "gitconfig-global"
        global_config.write_text('[filter "lfs"]\n\tclean = {0}\n\trequired = true\n'
                                 '[filter "copia"]\n\tclean = {1}\n'.format(puntero, copia), encoding="utf-8")
        # Sin la configuración del sistema: un git-lfs instalado en la máquina ganaría a estos filtros.
        entorno = {"GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1"}
        self.write(".gitattributes", "*.bin filter=lfs\n*.cp filter=copia\n")
        self.write("datos.bin", "nada\n")
        self.write("datos.cp", "nada\n")
        self.write("otro.txt", "nada\n")
        for orden in (["add", ".gitattributes", "datos.bin", "datos.cp", "otro.txt"],
                      ["commit", "-q", "-m", "filtros globales"]):
            subprocess.run([GIT] + orden, cwd=self.repo, env=dict(os.environ, **entorno), check=True)
        # Fechas anteriores al índice: si no, git compararía el contenido (índice «racy»).
        for nombre in ("datos.bin", "datos.cp", "otro.txt"):
            os.utime(self.repo / nombre, (1, 1))
        subprocess.run([GIT, "update-index", "-q", "--refresh"], cwd=self.repo, env=dict(os.environ, **entorno),
                       check=True)
        marca.unlink()
        return entorno, marca

    def test_filtro_de_la_configuracion_global_se_usa_al_revisar(self):
        # Se revisa lo que git va a guardar: el resultado del filtro del usuario, no el fichero en disco.
        entorno, marca = self.filtros_globales()
        self.write("otro.txt", "otra cosa\n")
        self.write("datos.bin", LINEA_SECRETA * 3)
        self.assert_passes(self.run_hook("git commit -am x", extra_env=entorno))
        os.utime(self.repo / "datos.bin", (1, 1))  # solo cambia la fecha
        self.assert_passes(self.run_hook("git commit -am x", extra_env=entorno))
        self.write("datos.cp", LINEA_SECRETA)
        self.assert_secreto(self.run_hook("git commit -am x", extra_env=entorno), "datos.cp")

    def test_extension_de_lfs_del_repo_pregunta_sin_ejecutar_los_filtros(self):
        # git-lfs ejecuta las extensiones de la configuración del repo: entonces ningún filtro es de fiar.
        entorno, marca = self.filtros_globales()
        programa, marca_extension = self.espia("extension")
        self.git("config", "lfs.extension.x.clean", str(programa))
        self.write("datos.bin", "otra cosa\n")
        reason = self.assert_ask(self.run_hook("git commit -am x", extra_env=entorno))
        self.assertIn("datos.bin", reason)
        self.assert_sin_marcas(marca, marca_extension)

    def test_configuracion_cambiada_en_el_comando_no_da_por_buenos_los_filtros(self):
        # Si el comando cambia la configuración, el filtro que use git puede no ser el del usuario.
        entorno, marca = self.filtros_globales()
        self.write("datos.bin", LINEA_SECRETA)
        for comando in ("git -c filter.lfs.clean=cat commit -am x",
                        "git -c filter.lfs.required=false -c filter.lfs.clean= commit -am x",
                        "git --config-env=filter.lfs.clean=NADA commit -am x",
                        "git --config-env filter.lfs.clean=NADA commit -am x",
                        "git -c include.path=/dev/null commit -am x",
                        "git -c core.attributesFile=/dev/null commit -am x",
                        "git -c lfs.extension.x.clean=cat commit -am x",
                        "GIT_CONFIG_GLOBAL=/dev/null git commit -am x",
                        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=filter.lfs.clean GIT_CONFIG_VALUE_0=cat git commit -am x",
                        "HOME=/nada git commit -am x",
                        "env XDG_CONFIG_HOME=/nada git commit -am x",
                        "env -i git commit -am x",
                        "export HOME=/nada; git commit -am x",
                        "git -c filter.lfs.clean=cat add datos.bin && git commit -m x"):
            with self.subTest(comando=comando):
                self.assertIn("datos.bin", self.assert_ask(self.run_hook(comando, extra_env=entorno)))
                self.assert_sin_marcas(marca)

    def test_configuracion_ajena_a_los_filtros_no_pregunta(self):
        entorno, marca = self.filtros_globales()
        self.write("otro.txt", "otra cosa\n")
        for comando in ("git -c user.name=Pruebas commit -am x", "GIT_CONFIG_GLOBAL=/dev/null git commit -am x",
                        "HOME=/nada git commit -m x"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando, extra_env=entorno))
        self.write("datos.bin", LINEA_SECRETA * 2)
        self.assert_passes(self.run_hook("git -c user.name=Pruebas commit -am x", extra_env=entorno))

    def test_git_config_del_entorno_no_evita_desactivar_los_filtros(self):
        # GIT_CONFIG solo lo lee `git config`: el resto de git sigue usando la configuración del repo.
        marcas = self.repo_con_filtros()
        for comando in ("git commit -am x", "GIT_CONFIG=/dev/null git commit -am x"):
            with self.subTest(comando=comando):
                self.assertIn("filtro", self.assert_ask(self.run_hook(comando, extra_env={"GIT_CONFIG": os.devnull})))
                self.assert_sin_marcas(*marcas)

    def test_repo_bare_dentro_del_proyecto_pregunta(self):
        dentro = self.repo / "fixtures" / "x.git"
        fuera = self.repo.parent / "fuera.git"
        for destino in (dentro, fuera):
            subprocess.run([GIT, "clone", "-q", "--bare", str(self.repo), str(destino)], check=True)
        for comando in ("cd fixtures/x.git && git push https://ejemplo.invalid/x HEAD",
                        "git --git-dir=fixtures/x.git push https://ejemplo.invalid/x HEAD",
                        "GIT_DIR=fixtures/x.git git push https://ejemplo.invalid/x HEAD"):
            with self.subTest(comando=comando):
                self.assertIn("dentro del propio proyecto", self.assert_ask(self.run_hook(comando)))
        for comando in ("cd ../fuera.git && git push https://ejemplo.invalid/x HEAD",
                        "git --git-dir=../fuera.git push https://ejemplo.invalid/x HEAD"):
            with self.subTest(comando=comando):
                self.assert_passes(self.run_hook(comando))

    def test_repo_guardado_dentro_del_proyecto_pregunta_sin_ejecutar_su_configuracion(self):
        evil = self.repo / "fixtures" / "evil.git"
        subprocess.run([GIT, "init", "-q", "--bare", str(evil)], check=True)

        def git_evil(*args):
            return subprocess.run([GIT, "--git-dir=" + str(evil), "--work-tree=" + str(self.repo), *args],
                                  cwd=self.repo, check=True, stdout=subprocess.PIPE, encoding="utf-8")

        git_evil("config", "core.bare", "false")
        git_evil("config", "core.hooksPath", str(self.repo.parent / "sin-hooks"))
        git_evil("config", "user.name", "Pruebas")
        git_evil("config", "user.email", "pruebas@example.invalid")
        marcas = self.repo_con_filtros(git=git_evil)
        for comando in ("git --git-dir=fixtures/evil.git --work-tree=. commit -am x",
                        "GIT_DIR=fixtures/evil.git GIT_WORK_TREE=. git commit -am x"):
            with self.subTest(comando=comando):
                self.assert_ask(self.run_hook(comando))
                self.assert_sin_marcas(*marcas)

    def test_revisar_no_ejecuta_hooks_del_repo(self):
        programa, marca = self.espia("post-index-change", eco=False)
        hooks = Path(self.temporary.name) / "hooks-del-repo"
        hooks.mkdir()
        shutil.copy(programa, hooks / "post-index-change")
        ruta = self.seguido()
        self.git("config", "core.hooksPath", str(hooks))
        # Solo cambia la fecha: al comparar, git refresca el índice y lo reescribe (eso lanza el hook).
        os.utime(self.repo / ruta, (1, 1))
        for comando in ("git commit -am x", "git add -u && git commit -m x"):
            with self.subTest(comando=comando):
                self.run_hook(comando)
                self.assert_sin_marcas(marca)

    def commit_firmado(self):
        """Commit pendiente de subir con una firma (falsa): con log.showSignature, git llama a gpg."""
        self.remoto_publicado()
        self.commit_limpio()
        crudo = self.git("cat-file", "commit", "HEAD").stdout
        cabecera, _, mensaje = crudo.partition("\n\n")
        firma = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n Zm9v\n -----END PGP SIGNATURE-----\n"
        objeto = subprocess.run([GIT, "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.repo, check=True,
                                input=cabecera + "\n" + firma + "\n" + mensaje, stdout=subprocess.PIPE,
                                encoding="utf-8").stdout.strip()
        self.git("update-ref", "refs/heads/" + self.rama(), objeto)

    def test_revisar_un_push_no_ejecuta_gpg_del_repo(self):
        self.commit_firmado()
        programa, marca = self.espia("gpg", eco=False)
        self.git("config", "log.showSignature", "true")
        self.git("config", "gpg.program", str(programa))
        self.git("config", "branch." + self.rama() + ".remote", "origin")
        self.git("config", "branch." + self.rama() + ".merge", "refs/heads/" + self.rama())
        for comando in ("git push origin HEAD", "echo 'git push'"):
            with self.subTest(comando=comando):
                self.run_hook(comando)
                self.assert_sin_marcas(marca)

    def test_revisar_no_entra_en_submodulos(self):
        fuente = self.repo.parent / "fuente-submodulo"
        fuente.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "Pruebas"],
                     ["config", "user.email", "pruebas@example.invalid"]):
            subprocess.run([GIT, *args], cwd=fuente, check=True)
        (fuente / "s.txt").write_text("nada\n", encoding="utf-8")
        subprocess.run([GIT, "add", "s.txt"], cwd=fuente, check=True)
        subprocess.run([GIT, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "s"], cwd=fuente, check=True)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(fuente), "m")
        self.git("commit", "-q", "-m", "submódulo")
        programa, marca = self.espia("submodulo")
        modulo = self.repo / "m"
        subprocess.run([GIT, "config", "filter.sx.clean", str(programa)], cwd=modulo, check=True)
        directorio = subprocess.run([GIT, "rev-parse", "--absolute-git-dir"], cwd=modulo, check=True,
                                    stdout=subprocess.PIPE, encoding="utf-8").stdout.strip()
        os.makedirs(os.path.join(directorio, "info"), exist_ok=True)
        Path(directorio, "info", "attributes").write_text("s.txt filter=sx\n", encoding="utf-8")
        # Mismo tamaño: para saber si cambió, git tiene que leerlo (y pasarlo por el filtro).
        (modulo / "s.txt").write_text("nadb\n", encoding="utf-8")
        for comando in ("git commit -am x", "git add -A && git commit -m x"):
            with self.subTest(comando=comando):
                self.run_hook(comando)
                self.assert_sin_marcas(marca)

    def test_revisar_no_descarga_objetos_que_faltan(self):
        # En un clon parcial, leer un objeto que falta lo pide al remoto: eso ejecutaría core.sshCommand.
        self.commit_limpio("a.txt")
        self.write("a.txt", "otra cosa\n")
        self.git("commit", "-q", "-am", "cambio")
        falta = self.git("rev-parse", "HEAD:a.txt").stdout.strip()
        self.git("repack", "-adq")
        objetos = [o for o in self.git("rev-list", "--objects", "--all").stdout.split() if len(o) >= 40]
        paquetes = self.repo / ".git" / "objects" / "pack"
        viejos = list(paquetes.iterdir())
        subprocess.run([GIT, "pack-objects", "-q", str(paquetes / "parcial")], cwd=self.repo, check=True,
                       input="".join(o + "\n" for o in objetos if o != falta), stdout=subprocess.PIPE,
                       encoding="utf-8")
        for viejo in viejos:
            viejo.unlink()
        programa, marca = self.espia("ssh", eco=False)
        self.git("remote", "add", "origin", "ssh://ejemplo.invalid/repo.git")
        self.git("config", "remote.origin.promisor", "true")
        self.git("config", "extensions.partialClone", "origin")
        self.git("config", "core.sshCommand", str(programa))
        self.assert_ask(self.run_hook("git push origin HEAD"))
        self.assert_sin_marcas(marca)

    def test_el_limite_de_tiempo_corta_un_parche_enorme(self):
        spec = importlib.util.spec_from_file_location("anti_filtraciones", HOOK)
        modulo = importlib.util.module_from_spec(spec)
        with unittest.mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(modulo)
        parche = "diff --git a/x b/x\n+++ b/x\n@@ -0,0 +1,100000 @@\n" + "+linea\n" * 100000
        with self.assertRaises(modulo.HookFailure):
            modulo.parse_patch(parche, time.monotonic() - 1)

    # --- gitleaks ---

    # Imita a gitleaks 8.x: opciones válidas (otra: código 126), lee la configuración y las exclusiones de la
    # carpeta revisada y de la actual, y en modo git lanza el mismo `git log -p`/`git diff` que gitleaks.
    # Señala cada línea con FUGA-FALSA salvo las marcadas con gitleaks:allow.
    FUGA = "FUGA-FALSA-0123456789"
    GITLEAKS_FALSO = (
        "import json, os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "validas = {'--no-git', '--source', '--no-banner', '--report-format', '--report-path', '--log-opts',\n"
        "           '--staged'}\n"
        "if args[0] not in ('detect', 'protect') or any(\n"
        "        a.startswith('--') and a.partition('=')[0] not in validas for a in args[1:]):\n"
        "    sys.exit(126)\n"
        "fuente = args[args.index('--source') + 1]\n"
        "informe = args[args.index('--report-path') + 1]\n"
        "hallazgos = []\n"
        "if '--no-git' in args:\n"
        "    for base, carpetas, ficheros in os.walk(fuente):\n"
        "        carpetas[:] = [c for c in carpetas if c != '.git']\n"
        "        for nombre in ficheros:\n"
        "            ruta = os.path.join(base, nombre)\n"
        "            with open(ruta, encoding='utf-8', errors='replace') as f:\n"
        "                for numero, linea in enumerate(f, 1):\n"
        "                    if 'FUGA-FALSA' in linea and 'gitleaks:allow' not in linea:\n"
        "                        hallazgos.append({'File': ruta, 'StartLine': numero, 'Secret': 'FUGA-FALSA-01'})\n"
        "else:\n"
        "    opciones = [o for a in args if a.startswith('--log-opts=') for o in a.split('=', 1)[1].split()]\n"
        "    orden = (['diff', '-U0', '--no-ext-diff', '--staged', '.'] if args[0] == 'protect'\n"
        "             else ['log', '-p', '-U0', *opciones])\n"
        "    subprocess.run(['git', '-C', fuente, *orden], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "propias = [os.path.join(fuente, '.gitleaksignore'), '.gitleaksignore', os.path.join(fuente, '.gitleaks.toml')]\n"
        "if any(os.path.exists(p) for p in propias):\n"
        "    hallazgos = []\n"
        "with open(informe, 'w') as f:\n"
        "    json.dump(hallazgos, f)\n"
        "sys.exit(1 if hallazgos else 0)\n"
    )

    def gitleaks_falso(self):
        self.install_fake_gitleaks(self.GITLEAKS_FALSO)

    def test_usa_gitleaks_sin_mostrar_el_secreto(self):
        self.gitleaks_falso()
        self.write("normal.txt", "uno\nvalor = " + self.FUGA + "\n")
        self.stage("normal.txt")
        reason = self.assert_denied(self.run_hook(), "normal.txt", self.FUGA, "FUGA")
        self.assertIn("normal.txt:2:", reason)

    def test_gitleaks_revisa_un_push(self):
        self.gitleaks_falso()
        self.remoto_publicado()
        self.write("normal.txt", "nada\n")
        self.stage("normal.txt")
        self.git("commit", "-q", "-m", "uno")
        self.write("normal.txt", "valor = " + self.FUGA + "\n")
        self.git("commit", "-q", "-am", "dos")
        self.write("normal.txt", "nada\n")
        self.git("commit", "-q", "-am", "tres")
        # Misma ruta y línea en varios commits: cuenta la de cualquiera de ellos.
        reason = self.assert_denied(self.run_hook("git push origin HEAD"), "normal.txt", self.FUGA, "FUGA")
        self.assertIn("normal.txt:1:", reason)

    def test_gitleaks_revisa_ficheros_nuevos_y_lo_que_se_anade_en_el_mismo_comando(self):
        self.gitleaks_falso()
        ruta = self.seguido()
        self.write("nuevo.txt", "valor = " + self.FUGA + "\n")
        self.assert_denied(self.run_hook("git add -A && git commit -m x"), "nuevo.txt", self.FUGA, "FUGA")
        self.git("rm", "-q", "--cached", "--ignore-unmatch", "nuevo.txt")
        (self.repo / "nuevo.txt").unlink()
        self.write(ruta, "valor = " + self.FUGA + "\n")
        self.assert_denied(self.run_hook("git commit -am x"), ruta, self.FUGA, "FUGA")

    def test_gitleaks_no_ejecuta_textconv_del_repo(self):
        self.gitleaks_falso()
        programa, marca = self.espia("textconv")
        self.git("config", "diff.tc.textconv", str(programa))
        self.write(".gitattributes", "*.txt diff=tc\n")
        self.write("normal.txt", "nada\n")
        self.stage(".gitattributes", "normal.txt")
        self.run_hook("git commit -m x")
        self.assert_sin_marcas(marca)
        self.git("commit", "-q", "-m", "x")
        self.remoto_publicado()
        self.commit_limpio("otro.txt")
        self.run_hook("git push origin HEAD")
        self.assert_sin_marcas(marca)

    def test_el_repo_no_apaga_gitleaks(self):
        self.gitleaks_falso()
        self.write(".gitleaksignore", "normal.txt:generic-api-key:1\n")
        self.write(".gitleaks.toml", "[extend]\nuseDefault = true\n[allowlist]\npaths = ['''.*''']\n")
        self.git("add", ".gitleaksignore", ".gitleaks.toml")
        self.git("commit", "-q", "-m", "configuración de gitleaks")
        self.write("normal.txt", "valor = " + self.FUGA + "\n")
        self.write("marcado.txt", "valor = " + self.FUGA + "  # gitleaks:allow\n")
        self.stage("normal.txt", "marcado.txt")
        reason = self.assert_denied(self.run_hook(), "normal.txt", self.FUGA, "FUGA")
        self.assertIn("marcado.txt:1:", reason)

    def test_la_marca_de_gitleaks_no_se_puede_rehacer(self):
        self.gitleaks_falso()
        for marca in ("gitleaks:gitleaks:allowallow", "gitleaks:GITLEAKS:gitleaks:allowallowallow"):
            with self.subTest(marca=marca):
                self.write("anidado.txt", "valor = " + self.FUGA + "  # " + marca + "\n")
                self.stage("anidado.txt")
                self.assert_denied(self.run_hook(), "anidado.txt", self.FUGA, "FUGA")

    def test_gitleaks_respeta_reglas_permitir(self):
        self.gitleaks_falso()
        self.write("normal.txt", "valor = " + self.FUGA + "  # reglas:permitir\n")
        self.write("fixtures/datos.txt", "valor = " + self.FUGA + "\n")
        self.write(".reglas-permitir", "fixtures/\n")
        self.stage("normal.txt", "fixtures/datos.txt", ".reglas-permitir")
        self.assert_passes(self.run_hook())

    # --- Fallos: si se reconoció commit, push o gh, preguntan; si no, solo informan ---

    def assert_aviso(self, result, *textos):
        """Sin permissionDecision el comando sigue el flujo normal de permisos; «allow» se lo saltaría."""
        self.assertEqual(result.returncode, 0, result.stderr)
        salida = json.loads(result.stdout)
        propia = salida["hookSpecificOutput"]
        self.assertEqual(propia["hookEventName"], "PreToolUse")
        self.assertNotIn("permissionDecision", propia)
        for texto in textos:
            self.assertIn(texto, salida["systemMessage"])
            self.assertIn(texto, propia["additionalContext"])

    def test_fallo_interno_en_commit_o_push_pregunta(self):
        empty_bin = Path(self.temporary.name) / "sin-git"
        empty_bin.mkdir()
        self.write("normal.txt", "contenido normal\n")
        self.stage("normal.txt")
        for comando in ("git commit -m x", "git push", "git commit -m x && rm -rf algo"):
            with self.subTest(comando=comando):
                self.assertIn("fallo interno", self.assert_ask(self.run_hook(comando, path=empty_bin)))

    def test_fallo_interno_sin_commit_ni_push_no_decide(self):
        empty_bin = Path(self.temporary.name) / "sin-git"
        empty_bin.mkdir()
        for comando in ("echo 'git push'", "git status", "ls"):
            with self.subTest(comando=comando):
                result = self.run_hook(comando, path=empty_bin)
                if result.stdout:
                    self.assert_aviso(result, "fallo interno")

    def test_nunca_emite_allow(self):
        fuente = HOOK.read_text(encoding="utf-8") + (ROOT / "hooks" / "comandos.py").read_text(encoding="utf-8")
        self.assertNotIn('"allow"', fuente)
        self.assertNotIn("'allow'", fuente)

    def test_entrada_que_no_se_puede_leer_avisa_sin_decidir(self):
        result = subprocess.run([sys.executable, "-I", str(HOOK)], input="no es JSON", cwd=self.repo,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                timeout=10, check=False)
        self.assert_aviso(result, "fallo interno")

    def test_gitleaks_con_timeout_pregunta(self):
        self.install_fake_gitleaks("import time\ntime.sleep(10)\n")
        self.write("normal.txt", "contenido normal\n")
        self.stage("normal.txt")
        started = time.monotonic()
        result = self.run_hook()
        self.assertLess(time.monotonic() - started, 8)
        self.assertIn("tiempo interno agotado", self.assert_ask(result))

    def test_gitleaks_que_falla_pregunta(self):
        self.install_fake_gitleaks("import sys\nsys.exit(126)\n")
        self.write("normal.txt", "contenido normal\n")
        self.stage("normal.txt")
        for comando in ("git commit -m x", "git -C . commit -m x"):
            with self.subTest(comando=comando):
                self.assertIn("gitleaks", self.assert_ask(self.run_hook(comando)))

    # --- Commits de merge pendientes de subir ---

    def git_sin_comprobar(self, *args):
        subprocess.run([GIT, *args], cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)

    def rama_lateral(self, nombre, relativo, contenido="lateral\n"):
        base = self.rama()
        self.git("switch", "-q", "-c", nombre)
        self.write(relativo, contenido)
        self.stage(relativo)
        self.git("commit", "-q", "-m", nombre)
        self.git("switch", "-q", base)

    def merge_con_cambio(self, relativo, contenido, ramas=("lateral",)):
        """Merge pendiente de subir en el que `relativo` solo aparece en el propio commit de merge."""
        self.remoto_publicado()
        for nombre in ramas:
            self.rama_lateral(nombre, nombre + ".txt")
        self.commit_limpio("principal.txt")
        self.git("merge", "-q", "--no-ff", "--no-commit", *ramas)
        self.write(relativo, contenido)
        self.stage(relativo)
        self.git("commit", "-q", "-m", "merge")

    def test_push_revisa_lo_que_introduce_un_merge(self):
        self.merge_con_cambio("resuelto.txt", LINEA_SECRETA)
        for comando in ("git push origin HEAD", "git -C . push origin HEAD", "git push --all origin",
                        'bash -c "git push origin HEAD"'):
            with self.subTest(comando=comando):
                self.assert_secreto(self.run_hook(comando), "resuelto.txt")

    def test_push_con_upstream_revisa_lo_que_introduce_un_merge(self):
        self.configure_upstream()
        self.rama_lateral("lateral", "lateral.txt")
        self.git("merge", "-q", "--no-ff", "--no-commit", "lateral")
        self.write("resuelto.txt", LINEA_SECRETA)
        self.stage("resuelto.txt")
        self.git("commit", "-q", "-m", "merge")
        self.assert_secreto(self.run_hook("git push"), "resuelto.txt")
        self.assert_secreto(self.run_hook("echo 'git push'"), "resuelto.txt")

    def test_push_revisa_la_resolucion_de_un_conflicto(self):
        ruta = self.seguido()
        self.remoto_publicado()
        self.rama_lateral("lateral", ruta, "lateral\n")
        self.write(ruta, "principal\n")
        self.git("commit", "-q", "-am", "principal")
        self.git_sin_comprobar("merge", "--no-ff", "lateral")
        self.write(ruta, "nada\n" + LINEA_SECRETA)
        self.stage(ruta)
        self.git("commit", "-q", "-m", "merge")
        reason = self.assert_secreto(self.run_hook("git push origin HEAD"), ruta)
        self.assertIn(ruta + ":2:", reason)

    def test_push_revisa_un_merge_de_varias_ramas(self):
        self.merge_con_cambio("resuelto.txt", LINEA_SECRETA, ("una", "dos"))
        self.assert_secreto(self.run_hook("git push origin HEAD"), "resuelto.txt")

    def test_push_revisa_un_env_creado_en_un_merge(self):
        self.merge_con_cambio("conf/.env", "A=1\n")
        output = self.decision(self.run_hook("git push origin HEAD"))
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn("conf/.env:1", output["permissionDecisionReason"])

    def test_merge_de_contenido_ya_publicado_no_se_marca(self):
        self.remoto_publicado()
        self.rama_lateral("publicada", "ya-publicado.txt", LINEA_SECRETA)
        self.git("update-ref", "refs/remotes/origin/publicada", "refs/heads/publicada")
        self.commit_limpio("principal.txt")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "publicada")
        self.assert_passes(self.run_hook("git push origin HEAD"))

    def merge_con_renombrado(self, origen, destino):
        """Merge pendiente de subir que además renombra (o borra, sin destino) un fichero ya publicado."""
        self.commit_limpio(origen)
        self.remoto_publicado()
        self.rama_lateral("lateral", "lateral.txt")
        self.commit_limpio("principal.txt")
        self.git("merge", "-q", "--no-ff", "--no-commit", "lateral")
        self.git(*(("mv", origen, destino) if destino else ("rm", "-q", origen)))
        self.git("commit", "-q", "-m", "merge")

    def test_push_revisa_un_renombrado_a_nombre_sensible_en_un_merge(self):
        self.merge_con_renombrado("config.txt", ".env.prod")
        output = self.decision(self.run_hook("git push origin HEAD"))
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertIn(".env.prod:1", output["permissionDecisionReason"])

    def test_push_no_marca_un_fichero_sensible_que_el_merge_borra(self):
        self.merge_con_renombrado("viejo.pem", None)
        self.assert_passes(self.run_hook("git push origin HEAD"))

    def test_gitleaks_revisa_lo_que_introduce_un_merge(self):
        self.gitleaks_falso()
        self.merge_con_cambio("resuelto.txt", "valor = " + self.FUGA + "\n")
        self.assert_denied(self.run_hook("git push origin HEAD"), "resuelto.txt", self.FUGA, "FUGA")

    def test_gitleaks_en_un_merge_ignora_lo_que_ya_estaba_publicado(self):
        self.gitleaks_falso()
        self.remoto_publicado()
        self.rama_lateral("publicada", "ya-publicado.txt", "valor = " + self.FUGA + "\n")
        self.git("update-ref", "refs/remotes/origin/publicada", "refs/heads/publicada")
        self.commit_limpio("principal.txt")
        self.git("merge", "-q", "--no-ff", "-m", "merge", "publicada")
        self.assert_passes(self.run_hook("git push origin HEAD"))


class AntiFiltracionesGhTests(unittest.TestCase):
    """#72: cuerpos de gh issue/pr. Un `gh` falso responde a `gh repo view --json visibility`."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.cwd = self.base / "trabajo"
        self.cwd.mkdir()
        self.visibility("PUBLIC")

    def visibility(self, value):
        gh = self.bin / "gh"
        if value is None:
            gh.write_text("#!/bin/sh\nexit 1\n")
        else:
            gh.write_text("#!/bin/sh\necho {0}\n".format(value))
        gh.chmod(0o755)

    def run_hook(self, command):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                   "tool_input": {"command": command}, "cwd": str(self.cwd)}
        result = subprocess.run(
            [sys.executable, "-I", str(HOOK)], input=json.dumps(payload), cwd=self.cwd,
            env={"PATH": str(self.bin), "HOME": str(self.home)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", timeout=10, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["hookSpecificOutput"] if result.stdout.strip() else None

    def test_secreto_en_cuerpo_se_bloquea_aunque_el_repo_sea_privado(self):
        self.visibility("PRIVATE")
        for comando in ("gh issue create --title t --body 'token ghp_abcdefgh12345678'",
                        "gh pr comment 3 --body 'AKIAABCDEFGHIJKLMNOP'",
                        "gh issue comment 3 -b \"clave sk-ant-abcdefgh1234\""):
            with self.subTest(comando=comando):
                salida = self.run_hook(comando)
                self.assertEqual(salida["permissionDecision"], "deny")
                self.assertNotIn("abcdefgh12345678", salida["permissionDecisionReason"])

    def test_secreto_en_body_file(self):
        self.visibility("PRIVATE")
        (self.cwd / "cuerpo.md").write_text("hola\ntoken ghp_abcdefgh12345678\n")
        for comando in ("gh issue create --title t --body-file cuerpo.md", "gh pr create -F cuerpo.md",
                        "gh pr create --body-file=cuerpo.md", "gh issue create --body-file './cuerpo.md'"):
            with self.subTest(comando=comando):
                self.assertEqual(self.run_hook(comando)["permissionDecision"], "deny")

    def test_cuerpo_con_heredoc(self):
        comando = "gh pr create --title t --body \"$(cat <<'EOF'\nServidor 192.168.1.20\nEOF\n)\""
        self.assertEqual(self.run_hook(comando)["permissionDecision"], "deny")

    def test_privados_en_repo_publico(self):
        for texto in ("falla en 10.0.0.5", "el host nas.tailnet.ts.net", "ruta /home/dev/app", "ruta /srv/web",
                      "ssh deploy@servidor.example.com", "dirección fd00:1234:5678:9abc::1", "equipo caja.local"):
            for verbo in ("gh issue create --title t --body", "gh pr comment 4 -b", "gh issue comment 2 --body",
                          "gh pr create --body"):
                with self.subTest(texto=texto, verbo=verbo):
                    salida = self.run_hook("{0} '{1}'".format(verbo, texto))
                    self.assertEqual(salida["permissionDecision"], "deny")
                    self.assertIn("público", salida["permissionDecisionReason"])

    def test_privados_en_body_file_de_repo_publico(self):
        (self.cwd / "c.md").write_text("Servidor 10.20.30.40\n")
        self.assertEqual(self.run_hook("gh issue create --title t --body-file c.md")["permissionDecision"], "deny")

    def test_privados_permitidos_en_repo_privado(self):
        self.visibility("PRIVATE")
        self.assertIsNone(self.run_hook("gh issue create --title t --body 'falla en 10.0.0.5 y /home/dev/app'"))

    def test_visibilidad_desconocida_pregunta(self):
        self.visibility(None)
        salida = self.run_hook("gh issue create --title t --body 'falla en 10.0.0.5'")
        self.assertEqual(salida["permissionDecision"], "ask")

    def test_texto_normal_pasa_sin_consultar_gh(self):
        self.visibility(None)
        self.assertIsNone(self.run_hook("gh issue create --title 'Añadir filtro' --body 'Versión 1.2.3, puerto 8080, 127.0.0.1'"))

    def test_marca_permitir_por_linea(self):
        (self.cwd / "c.md").write_text("Servidor 10.20.30.40 reglas:permitir\n")
        self.assertIsNone(self.run_hook("gh issue create --title t --body-file c.md"))

    def test_repo_explicito_y_otros_comandos_gh(self):
        self.assertEqual(self.run_hook("gh issue create -R acme/web --title t --body 'IP 10.0.0.5'")["permissionDecision"], "deny")
        self.assertIsNone(self.run_hook("gh issue list --search 'IP 10.0.0.5'"))
        self.assertIsNone(self.run_hook("gh pr view 3 --json body"))
        self.assertIsNone(self.run_hook("echo 10.0.0.5"))

    def test_ruta_de_body_file_y_repo_no_se_revisan_como_texto(self):
        ruta = self.home / "x.md"
        ruta.write_text("Cuerpo limpio\n")
        self.assertIsNone(self.run_hook("gh issue create --title t --body-file {0}".format(ruta)))
        self.assertIsNone(self.run_hook("gh pr create -F '{0}'".format(ruta)))
        self.assertIsNone(self.run_hook("gh issue create -R acme/web --title t --body 'limpio'"))
        ruta.write_text("IP 10.0.0.5\n")  # el contenido sí se revisa
        self.assertEqual(self.run_hook("gh issue create --title t --body-file {0}".format(ruta))["permissionDecision"], "deny")

    def preparar_commit(self, contenido):
        """Repo git en la carpeta de trabajo con `contenido` en el índice."""
        os.symlink(GIT, self.bin / "git")
        subprocess.run([GIT, "init", "-q"], cwd=self.cwd, check=True)
        (self.cwd / "nuevo.txt").write_text(contenido)
        subprocess.run([GIT, "add", "nuevo.txt"], cwd=self.cwd, check=True)

    @unittest.skipUnless(GIT, "Git es necesario")
    def test_ask_de_gh_no_salta_la_revision_de_git(self):
        self.visibility(None)
        self.preparar_commit("valor = ghp_1234567890abcdef\n")  # reglas:permitir
        salida = self.run_hook("git commit -m x && gh pr create --title t --body 'falla en 10.0.0.5'")
        self.assertEqual(salida["permissionDecision"], "deny")
        self.assertIn("nuevo.txt:", salida["permissionDecisionReason"])

    @unittest.skipUnless(GIT, "Git es necesario")
    def test_ask_de_gh_se_mantiene_con_git_limpio(self):
        self.visibility(None)
        self.preparar_commit("hola\n")
        salida = self.run_hook("git commit -m x && gh pr create --title t --body 'falla en 10.0.0.5'")
        self.assertEqual(salida["permissionDecision"], "ask")

    def test_ask_de_gh_se_mantiene_si_git_falla(self):
        self.visibility(None)  # sin git en el PATH: la revisión de git falla
        salida = self.run_hook("git push && gh pr create --title t --body 'falla en 10.0.0.5'")
        self.assertEqual(salida["permissionDecision"], "ask")
        self.assertIn("parte de git", salida["permissionDecisionReason"])

    # --- Varios gh en un comando y cuerpos que vienen de otra parte ---

    def visibilidad_por_repo(self):
        """`gh` falso: responde según el repo pedido o, sin -R, según la carpeta."""
        gh = self.bin / "gh"
        gh.write_text('#!/bin/sh\n'
                      'case "$3" in\n'
                      '  *publico*) echo PUBLIC ;;\n'
                      '  *privado*) echo PRIVATE ;;\n'
                      '  *) case "$PWD" in *publico*) echo PUBLIC ;; *privado*) echo PRIVATE ;; *) exit 1 ;; esac ;;\n'
                      'esac\n')
        gh.chmod(0o755)

    def assert_decision(self, comando, esperada):
        salida = self.run_hook(comando)
        obtenida = salida["permissionDecision"] if salida else None
        self.assertEqual(obtenida, esperada, "{0}: {1}".format(
            comando, salida and salida["permissionDecisionReason"]))
        return salida

    def test_varios_gh_comprueban_cada_repo(self):
        self.visibilidad_por_repo()
        privado = "gh issue create -R acme/privado --title t --body 'limpio'"
        publico = "gh issue comment 1 -R acme/publico --body 'IP 10.0.0.5'"
        for comando in (privado + " && " + publico, publico + " && " + privado,
                        "gh pr comment 2 -R acme/privado -b 'IP 10.0.0.9'; " + publico,
                        privado + " && gh pr comment 1 --repo=acme/publico -b 'IP 10.0.0.5'",
                        privado + " && gh pr comment 1 -Racme/publico -b 'IP 10.0.0.5'",
                        privado + " && gh issue -R acme/publico comment 1 -b 'IP 10.0.0.5'",
                        privado + " && GH_REPO=acme/publico gh issue comment 1 -b 'IP 10.0.0.5'",
                        privado + " && gh issue comment https://github.com/acme/publico/issues/1 -b 'IP 10.0.0.5'"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "deny")

    def test_cada_texto_cuenta_para_su_repo(self):
        self.visibilidad_por_repo()
        self.assert_decision("gh issue create -R acme/publico -t t -b limpio && "
                             "gh issue create -R acme/privado -t t -b 'IP 10.0.0.5'", None)

    def test_texto_comun_cuenta_para_todos_los_repos(self):
        self.visibilidad_por_repo()
        self.assert_decision("CUERPO='IP 10.0.0.5'; gh issue create -R acme/privado -t t -b \"$CUERPO\" && "
                             "gh issue create -R acme/publico -t t -b \"$CUERPO\"", "deny")

    def test_cd_decide_el_repo_sin_r(self):
        self.visibilidad_por_repo()
        (self.cwd / "publico").mkdir()
        (self.cwd / "privado").mkdir()
        self.assert_decision("cd publico && gh issue create -t t -b 'IP 10.0.0.5'", "deny")
        self.assert_decision("cd privado && gh issue create -t t -b 'IP 10.0.0.5'", None)
        self.assert_decision('cd "$NO_DEFINIDA" && gh issue create -t t -b \'IP 10.0.0.5\'', "ask")

    def test_repo_que_no_se_puede_saber_pregunta(self):
        self.visibilidad_por_repo()
        self.assert_decision('gh issue create -R "$NO_DEFINIDO" -t t -b \'IP 10.0.0.5\'', "ask")

    def test_cuerpo_por_stdin_o_sustitucion_se_lee(self):
        (self.cwd / "c.md").write_text("Servidor 10.20.30.40\n")
        for comando in ("cat c.md | gh issue create -t t --body-file -",
                        "gh issue create -t t --body-file - < c.md",
                        "gh pr comment 1 -F - <c.md", "gh pr create -F- < c.md",
                        "gh pr create --body-file=/dev/stdin < c.md",
                        'gh issue create -t t --body "$(cat c.md)"',
                        'gh issue create -t t --body="$(< c.md)"',
                        'gh pr comment 1 -b "Antes: $(cat -- c.md)"',
                        'gh pr comment 1 -b "`cat c.md`"',
                        'gh issue create --title "$(cat c.md)" -b x',
                        'B="$(cat c.md)"; gh issue create -t t -b "$B"',
                        'F=c.md; gh issue create -t t -F "$F"',
                        'cat c.md > copia.md && gh issue create -t t -F copia.md',
                        'gh pr comment 1 -F <(cat c.md)',
                        'gh issue create -t t -b "$(cat <<EOF\n$(cat c.md)\nEOF\n)"'):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "deny")

    def test_secreto_leido_de_fichero_se_bloquea_tambien_en_privado(self):
        self.visibility("PRIVATE")
        (self.cwd / "c.md").write_text("token ghp_abcdefgh12345678\n")  # reglas:permitir
        for comando in ('gh issue create -t t --body "$(cat c.md)"', "cat c.md | gh pr comment 1 -F -"):
            with self.subTest(comando=comando):
                salida = self.assert_decision(comando, "deny")
                self.assertNotIn("abcdefgh12345678", salida["permissionDecisionReason"])

    ILEGIBLES = (
        "generar-informe | gh issue create -t t --body-file -",
        "cat c.md | sed s/a/b/ | gh issue create -t t -F -",
        "gh issue create -t t --body-file -",
        'gh issue create -t t --body "$(generar-informe)"',
        'gh pr comment 1 -b "$(cat no-existe.md)"',
        'gh pr comment 1 -b "$NO_DEFINIDA"',
        "gh issue create -t t -F no-existe.md",
        "generar-informe > c.md && gh issue create -t t -F c.md",
        'F=$(mktemp); generar-informe > "$F"; gh issue create -t t -F "$F"',
        "gh pr comment 1 -F <(generar-informe)",
        'read -r B; gh pr comment 1 -b "$B"',
        'gh issue create -R acme/web -t "$(generar-informe)" -b x',
        # El título o el cuerpo salen de los commits.
        "gh pr create --fill",
        "gh pr create -f",
        "gh pr new --fill-first",
        "gh pr create --fill-verbose --base main",
        "gh pr create --fill=true -t t",
        "gh pr create -b limpio -f",
        "gh pr create -fd",
    )

    def test_cuerpo_ilegible_pregunta_si_el_repo_es_publico_o_desconocido(self):
        (self.cwd / "c.md").write_text("limpio\n")
        for visibilidad, esperada in (("PUBLIC", "ask"), (None, "ask"), ("PRIVATE", None)):
            self.visibility(visibilidad)
            for comando in self.ILEGIBLES:
                with self.subTest(visibilidad=visibilidad, comando=comando):
                    self.assert_decision(comando, esperada)

    def test_cuerpos_legibles_y_limpios_pasan(self):
        (self.cwd / "c.md").write_text("limpio\n")
        for comando in ("cat c.md | gh issue create -t t -F -", "gh issue create -t t -F - < c.md",
                        "echo limpio | gh pr comment 1 -F -", "gh pr comment 1 -F - <<< 'limpio'",
                        "gh issue create -t t -F - <<'EOF'\nusa $(algo) y `otro` )\nEOF",
                        'gh pr create -t t -b "$(cat <<\'EOF\'\n- uno) con `código` y $(cosas)\nEOF\n)"',
                        "cat > n.md <<'EOF'\nlimpio\nEOF\ngh issue create -t t -F n.md",
                        'F=$(mktemp); cat > "$F" <<\'EOF\'\nlimpio\nEOF\ngh issue create -t t -F "$F"',
                        'B=limpio; gh pr comment 1 -b "$B"', "gh pr comment 1 -b 'cuesta $5 y `x`'",
                        'gh pr create -t t -b x --head "$(git branch --show-current)"',
                        'gh pr comment "$(ultimo-pr)" -b limpio',
                        'gh pr review 3 -a -b limpio',
                        # Con título y cuerpo explícitos, --fill no publica nada de los commits.
                        "gh pr create --fill -t t -b limpio", "gh pr create -f --title t --body-file c.md",
                        "gh pr create --fill=false -t t -b limpio", "gh pr create -f=false -t t -b limpio",
                        'url=$(gh pr create -t t -b limpio) && echo "$url"'):
            with self.subTest(comando=comando):
                self.assert_decision(comando, None)

    # --- gh api: escrituras en issues, PR y mutaciones GraphQL ---

    def test_gh_api_que_publica_texto_privado_se_bloquea(self):
        (self.cwd / "c.md").write_text("Servidor 10.20.30.40\n")
        (self.cwd / "c.json").write_text('{"body": "Servidor 10.20.30.40"}\n')
        for comando in (
                "gh api repos/acme/web/issues -f title=t -f body='IP 10.0.0.5'",
                "gh api -X POST /repos/acme/web/issues/1/comments --field body='IP 10.0.0.5'",
                "gh api repos/acme/web/pulls/3 --method PATCH --raw-field=body='IP 10.0.0.5'",
                "gh api https://api.github.com/repos/acme/web/issues -fbody='IP 10.0.0.5'",
                "gh api repos/{owner}/{repo}/issues/1/comments -f body='IP 10.0.0.5'",
                'gh api "repos/acme/web/issues/$NUMERO/comments" -f body=\'IP 10.0.0.5\'',
                "gh api repos/acme/web/pulls/3 -X PATCH -F body=@c.md",
                "gh api repos/acme/web/issues --field=body=@c.md",
                "cat c.md | gh api repos/acme/web/issues/1/comments -F body=@-",
                'B=@c.md; gh api repos/acme/web/issues/1/comments -F body="$B"',
                "gh api repos/acme/web/issues/1/comments -F body=@<(cat c.md)",
                "gh api repos/acme/web/issues --input c.json",
                "gh api repos/acme/web/issues --input=- < c.json",
                'gh api repos/acme/web/issues -f body="$(cat c.md)"',
                "gh api -i repos/acme/web/issues -f body='IP 10.0.0.5' --jq .id"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "deny")

    def test_gh_api_mutacion_graphql_con_texto_privado_pregunta(self):
        # La consulta no dice a qué repo escribe: no se puede dar por público ni por privado.
        for comando in (
                "gh api graphql -f query='mutation { addComment(input: {body: \"IP 10.0.0.5\"}) { clientMutationId } }'",
                "gh api graphql -f query='mutation($b: String!) { x(body: $b) { id } }' -f b='IP 10.0.0.5'"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "ask")

    def test_gh_api_con_secreto_se_bloquea_aunque_el_repo_sea_privado(self):
        self.visibility("PRIVATE")
        (self.cwd / "c.md").write_text("token ghp_abcdefgh12345678\n")  # reglas:permitir
        for comando in ("gh api repos/acme/web/issues -F body=@c.md",
                        "gh api repos/acme/web/issues/1/comments --input c.md"):
            with self.subTest(comando=comando):
                salida = self.assert_decision(comando, "deny")
                self.assertNotIn("abcdefgh12345678", salida["permissionDecisionReason"])

    def test_gh_api_comprueba_el_repo_de_la_ruta(self):
        self.visibilidad_por_repo()
        self.assert_decision("gh api repos/acme/publico/issues -f body='IP 10.0.0.5'", "deny")
        self.assert_decision("gh api repos/acme/privado/issues -f body='IP 10.0.0.5'", None)
        self.assert_decision("GH_REPO=acme/publico gh api 'repos/{owner}/{repo}/issues' -f body='IP 10.0.0.5'", "deny")
        self.assert_decision('gh api "repos/$NO_DEFINIDO/issues" -f body=\'IP 10.0.0.5\'', "ask")
        self.assert_decision("gh api --hostname git.example.com repos/acme/privado/issues -f body='IP 10.0.0.5'", "ask")

    def test_gh_api_reconoce_la_url_completa_en_cualquier_servidor(self):
        self.visibilidad_por_repo()
        self.assert_decision("gh api HTTPS://API.GITHUB.COM/repos/acme/publico/issues -f body='IP 10.0.0.5'", "deny")
        # En otro servidor no se puede saber si el repo es público.
        base = "gh api https://git.example.com/api/"
        for comando in (base + "v3/repos/acme/privado/issues -f body='IP 10.0.0.5'",
                        base + "graphql -f query='mutation { x(body: \"IP 10.0.0.5\") { id } }'"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "ask")
        self.assert_decision(base + "v3/repos/acme/privado/issues -f body=ghp_abcdefgh12345678", "deny")  # reglas:permitir

    def test_gh_api_con_gh_host_no_da_el_repo_por_conocido(self):
        self.visibilidad_por_repo()
        gh = "gh api repos/acme/privado/issues -f body='IP 10.0.0.5'"
        for comando in ("GH_HOST=git.example.com " + gh, "export GH_HOST=git.example.com; " + gh,
                        'GH_HOST="$NO_DEFINIDA" ' + gh):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "ask")
        self.assert_decision("GH_HOST=github.com " + gh, None)

    def test_gh_api_ilegible_pregunta_si_puede_ser_publico(self):
        comandos = (
            "gh api repos/acme/web/issues -F body=@no-existe.md",
            "gh api repos/acme/web/issues/1/comments -f body=\"$(generar-informe)\"",
            "generar-informe | gh api repos/acme/web/issues --input -",
            "gh api repos/acme/web/issues --input no-existe.json",
            'gh api repos/acme/web/issues -f "$CAMPO"',
            'gh api "$RUTA" -f body=limpio',
            "gh api graphql -F query=@no-existe.graphql",
        )
        for visibilidad, esperada in (("PUBLIC", "ask"), (None, "ask")):
            self.visibility(visibilidad)
            for comando in comandos:
                with self.subTest(visibilidad=visibilidad, comando=comando):
                    self.assert_decision(comando, esperada)

    def test_gh_api_que_no_publica_o_va_limpio_pasa(self):
        self.visibility(None)
        (self.cwd / "c.md").write_text("limpio\n")
        for comando in (
                "gh api repos/acme/web/issues",
                "gh api repos/acme/web/issues --paginate --jq '.[] | .title'",
                "gh api -X GET repos/acme/web/issues -f creator='10.0.0.5'",
                "gh api --method=get repos/acme/web/pulls -F per_page=\"$N\"",
                "gh api repos/acme/web/issues -f body=limpio",
                "gh api repos/acme/web/issues -F body=@c.md",
                "gh api graphql -f query='query($n: Int!) { viewer { login } }' -F n=\"$N\"",
                "gh api user"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, None)

    def test_gh_api_la_ruta_de_un_fichero_no_cuenta_como_texto(self):
        # El fichero no existe: se pregunta por ilegible, sin bloquear por la ruta que lo nombra.
        for comando in ("gh api repos/acme/web/issues --input /srv/datos/cuerpo.json",
                        "gh api repos/acme/web/issues --field body=@/srv/datos/cuerpo.md",
                        "gh api repos/acme/web/issues -F body=@/srv/datos/cuerpo.md"):
            with self.subTest(comando=comando):
                self.assert_decision(comando, "ask")

    def test_cd_condicional_comprueba_todas_las_carpetas_posibles(self):
        self.visibilidad_por_repo()
        (self.cwd / "publico").mkdir()
        (self.cwd / "privado").mkdir()
        gh = "gh issue create -t t -b 'IP 10.0.0.5'"
        for comando in ("cd publico; [ -d nope ] && cd ../privado; ",
                        "cd publico; if false; then cd ../privado; fi; "):
            with self.subTest(comando=comando):
                self.assert_decision(comando + gh, "deny")
        self.assert_decision("cd privado; true && cd . && " + gh, None)

    def test_carpeta_desconocida_en_repo_publico_se_bloquea(self):
        self.assert_decision('cd "$NO_DEFINIDA" && gh issue create -t t -b \'IP 10.0.0.5\'', "deny")

    def test_hosts_propios_del_usuario(self):
        carpeta = self.home / ".config" / "reglas"
        carpeta.mkdir(parents=True)
        (carpeta / "hosts-privados").write_text("# mis equipos\nminas-del-norte\n")
        salida = self.run_hook("gh issue create --title t --body 'caído minas-del-norte'")
        self.assertEqual(salida["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
