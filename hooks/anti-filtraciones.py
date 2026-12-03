#!/usr/bin/env python3
import ast
import copy
import fnmatch
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comandos  # noqa: E402
import redaccion  # noqa: E402
from redaccion import CONTENT_RULES  # noqa: E402

TIMEOUT = 5
ALLOW_MARK = "reglas:permitir"
# Con N+1 arrobas, el diff combinado de un merge de N padres (un solo padre: el diff normal).
HUNK_RE = re.compile(r"^(@{2,})(?: -\d+(?:,\d+)?)+ \+(\d+)(?:,\d+)? \1")
COMBINED_HEADERS = ("diff --cc ", "diff --combined ")
SAT_RE = re.compile(r"\bSAT\b")
GH_RE = re.compile(r"\bgh\s+(?:(?:-R|--repo)[\s=]+\S+\s+)?(?:issue|pr)\s+(?:create|comment|edit|review)\b")
GH_REPO_RE = re.compile(r"(?:^|\s)(?:-R|--repo)(?:\s+|=)([\w.-]+/[\w.-]+)")
BODY_FILE_RE = re.compile(r'(?:^|\s)(?:--body-file|-F)(?:\s+|=)(?:"([^"]+)"|\'([^\']+)\'|(\S+))')
# Los ficheros que `gh api` lee: `--input ruta` y los campos `-F clave=@ruta`.
API_FILE_RE = re.compile(r"""(?:^|\s)(?:--input(?:\s+|=)|(?:--field(?:\s+|=)|-F=?)(?=["']?[\w\[\]-]+=["']?@))"""
                         r"""(?:"[^"]*"|'[^']*'|[^\s"'])+""")
MAX_BODY = comandos.MAX_BODY
MAX_UNTRACKED_FILES = 2000
MAX_UNTRACKED_BYTES = 8 * MAX_BODY
GITLEAKS_ALLOW_RE = re.compile(r"gitleaks:allow", re.IGNORECASE)
COMMIT_RE = re.compile(r"\bgit\s+commit\b")
PUSH_RE = re.compile(r"\bgit\s+push\b")
# Para cuando el comando no se puede leer: si parece un commit, un push o una publicación con gh.
OPERATION_RE = re.compile(r"\bgit\b[^\n;&|]*\b(?:commit|push)\b|\bgh\b[^\n;&|]*\b(?:issue|pr|api|release)\b")
DIFF_OPTIONS = ("--no-color", "--no-ext-diff", "--no-textconv", "--unified=0", "--ignore-submodules=all",
                "--submodule=short")
# Configuración con la que git, al revisar, no ejecuta nada que pida el repo revisado.
SAFE_CONFIG = (("core.fsmonitor", "false"), ("core.hooksPath", os.devnull), ("log.showSignature", "false"),
               ("submodule.recurse", "false"), ("protocol.allow", "never"))
SAFE_ENVIRONMENT = {
    "GIT_NO_LAZY_FETCH": "1",              # un clon parcial no pide al remoto los objetos que le faltan
    "GIT_ALLOW_PROTOCOL": "reglas-ninguno",  # ni con un git anterior a 2.44
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    "REGLAS_VACIO": "",
    "REGLAS_NO": "false",
}
FILTER_NEUTRAL = (("clean", "REGLAS_VACIO"), ("smudge", "REGLAS_VACIO"), ("process", "REGLAS_VACIO"),
                  ("required", "REGLAS_NO"))
# Subórdenes que no leen el contenido de los ficheros: no necesitan desactivar filtros.
WITHOUT_CONTENT = {"rev-parse", "config", "symbolic-ref", "for-each-ref", "check-attr"}
# Un filtro de estos ámbitos lo ha instalado el usuario (git-lfs, por ejemplo), salvo que el comando los cambie.
TRUSTED_SCOPES = {"system", "global"}
CONFIG_LOCATION = ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM")
# Marca, en el entorno de la revisión, de que el comando cambia la configuración de filtros (comandos.py).
COMMAND_CONFIG = "REGLAS_CONFIG_DEL_COMANDO"
FILTER_CACHE = {}
# Línea que abre cada commit en el parche de un push; impredecible para que ningún fichero la imite.
COMMIT_MARK = "reglas-commit-" + os.urandom(8).hex() + "="
# Opciones de `git commit` que llevan valor: sin saltarlo, un mensaje parecería una opción o una ruta.
COMMIT_LONG_VALUE = {"--message", "--file", "--author", "--date", "--reuse-message", "--reedit-message",
                     "--template", "--fixup", "--squash", "--cleanup", "--trailer", "--pathspec-from-file"}
COMMIT_SHORT_VALUE = "mFCct"
PUSH_LONG_VALUE = {"--push-option", "--receive-pack", "--exec", "--repo"}


class HookFailure(Exception):
    pass


class Doubt(Exception):
    """Algo que git va a guardar o subir y no se puede revisar de antemano: se pregunta."""


class Unlocated(Doubt):
    """No se sabe en qué repo va a actuar git."""


def emit(decision, reason):
    """«deny» y «ask» deciden. «aviso» solo informa: sin permissionDecision el comando sigue la
    confirmación normal de permisos de Claude Code, que un «allow» se saltaría."""
    specific = {"hookEventName": "PreToolUse"}
    output = {"hookSpecificOutput": specific}
    if decision == "aviso":
        output["systemMessage"] = reason
        specific["additionalContext"] = reason
    else:
        specific["permissionDecision"] = decision
        specific["permissionDecisionReason"] = reason
    print(json.dumps(output, ensure_ascii=False))


def safe_environment(env):
    """Entorno de cada programa que lanza la revisión, también los git que lanzan gh o el propio git."""
    env = dict(os.environ if env is None else env)
    # Solo `git config` lee GIT_CONFIG: con ella vería otra configuración que la que usa el resto de git.
    env.pop("GIT_CONFIG", None)
    env.update(SAFE_ENVIRONMENT)
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    for offset, (key, value) in enumerate(SAFE_CONFIG):
        env["GIT_CONFIG_KEY_{0}".format(count + offset)] = key
        env["GIT_CONFIG_VALUE_{0}".format(count + offset)] = value
    env["GIT_CONFIG_COUNT"] = str(count + len(SAFE_CONFIG))
    return env


def config_location_changed(env):
    """Si el comando cambia la configuración de filtros o dónde la busca git: entonces no es la del usuario."""
    return env is not None and (bool(env.get(COMMAND_CONFIG)) or any(env.get(name) != os.environ.get(name)
                                                                    for name in CONFIG_LOCATION))


def untrusted_filters(cwd, env, deadline):
    """Filtros del repo de `cwd` que la revisión no ejecuta: los que define la configuración del propio repo
    o del comando. Los del sistema o del usuario (git-lfs instalado por él, por ejemplo) se ejecutan como en
    cualquier `git add`, salvo que el comando cambie dónde está esa configuración o que la del repo añada
    extensiones de git-lfs, que son órdenes que git-lfs ejecuta al filtrar: entonces no se ejecuta ninguno."""
    key = (os.path.realpath(cwd), tuple(sorted((name, value) for name, value in (env or os.environ).items()
                                               if name.startswith("GIT_") or name in CONFIG_LOCATION
                                               or name == COMMAND_CONFIG)))
    if key not in FILTER_CACHE:
        result = run(["git", "config", "--show-scope", "-z", "--get-regexp", r"^(filter|lfs\.extension)\."],
                     cwd, deadline, env, filters=False)
        if result.returncode not in (0, 1):
            raise HookFailure("no se pudo leer la configuración de filtros de git")
        drivers = {}
        everything = config_location_changed(env)
        fields = result.stdout.split("\0")
        for scope, entry in zip(fields[0::2], fields[1::2]):
            name = entry.partition("\n")[0]
            if name.startswith("lfs."):
                everything = everything or scope not in TRUSTED_SCOPES
            elif name.count(".") >= 2:
                drivers.setdefault(name[len("filter."):name.rindex(".")], set()).add(scope)
        FILTER_CACHE[key] = {driver for driver, scopes in drivers.items() if everything or scopes - TRUSTED_SCOPES}
    return FILTER_CACHE[key]


def git_subcommand(command):
    index = 1
    while index < len(command) and command[index].startswith("-"):
        index += 2 if command[index] in ("-c", "-C") else 1
    return command[index] if index < len(command) else ""


def run(command, cwd, deadline, env=None, input=None, filters=True):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HookFailure("tiempo interno agotado")
    if command[0] == "git":
        # La configuración del repo revisado puede pedir que git ejecute programas al leer (fsmonitor, hooks,
        # gpg, filtros...): aquí se desactivan. Por la línea de órdenes, que gana a cualquier otra configuración.
        options = [option for key, value in SAFE_CONFIG for option in ("-c", key + "=" + value)]
        if filters and git_subcommand(command) not in WITHOUT_CONTENT:
            # Sin esos filtros, git compara el contenido tal cual está en disco; ningún nombre de driver se escapa.
            for driver in untrusted_filters(cwd, env, deadline):
                options += ["--config-env=filter.{0}.{1}={2}".format(driver, name, variable)
                            for name, variable in FILTER_NEUTRAL]
        command = ["git", *options, *command[1:]]
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=safe_environment(env),
            input=input,
            stdin=subprocess.DEVNULL if input is None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.01, deadline - time.monotonic()),
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HookFailure("tiempo interno agotado")


def git_command(subcommand, *args):
    # Prefijos a/ b/ fijos: diff.mnemonicPrefix o diff.noprefix del usuario rompen header_path.
    return ["git", "--no-pager", "-c", "core.quotePath=false", "-c", "diff.mnemonicPrefix=false",
            "-c", "diff.noprefix=false", "-c", "diff.relative=false", "-c", "log.showRoot=true",
            subcommand, *args]


def repository_root(cwd, deadline):
    result = run(["git", "rev-parse", "--show-toplevel"], cwd, deadline)
    if result.returncode != 0 or not result.stdout.strip():
        raise HookFailure("no se pudo localizar el repositorio Git")
    return os.path.realpath(result.stdout.strip())


def staged_patch(root, deadline, env=None):
    result = run(git_command("diff", "--cached", *DIFF_OPTIONS, "--"), root, deadline, env)
    if result.returncode != 0:
        raise HookFailure("git diff --cached no pudo completarse")
    return result.stdout


def push_patch(root, revisions, deadline, env=None):
    """Lo que introduce cada commit que se sube. Sin --cc, los de merge salen sin diff."""

    def log(*options):
        result = run(git_command("log", *options, *revisions, "--"), root, deadline, env)
        if result.returncode != 0:
            raise HookFailure("git log de commits pendientes no pudo completarse")
        return result.stdout

    patch = log("--format=" + COMMIT_MARK + "%H", "--patch", "--cc", *DIFF_OPTIONS)
    # Un merge que solo renombra un fichero no lo muestra en su parche: sus rutas se añaden aparte.
    listed = log("--merges", "--cc", "--no-renames", "--format=", "--name-status")
    for line in listed.splitlines():
        status, tab, path = line.partition("\t")
        if tab and status.strip("D"):
            patch += COMBINED_HEADERS[0] + path + "\n"
    return patch


def pending_patch(root, deadline):
    upstream = run(["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], root, deadline)
    if upstream.returncode != 0:
        return None
    return push_patch(root, ["@{u}..HEAD"], deadline)


def decode_path(value):
    value = value.strip()
    if value.startswith('"'):
        try:
            return ast.literal_eval(value)
        except (SyntaxError, ValueError):
            try:
                return shlex.split(value)[0]
            except (ValueError, IndexError):
                return value.strip('"')
    return value


def destination_path(value):
    value = decode_path(value)
    return value[2:] if value.startswith("b/") else value


def header_path(line):
    value = line[len("diff --git "):]
    if value.startswith('"'):
        try:
            return destination_path(shlex.split(value)[-1])
        except (ValueError, IndexError):
            return None
    marker = value.rfind(" b/")
    return destination_path(value[marker + 1:]) if marker >= 0 else None


def combined_header_path(line):
    for header in COMBINED_HEADERS:
        if line.startswith(header):
            return decode_path(line[len(header):])
    return None


def parse_patch(patch, deadline=None):
    """(rutas, líneas añadidas por ruta). De un merge cuentan solo las que aporta él mismo."""
    paths = []
    added = {}
    current = None
    deleted = False
    in_diff = False
    new_line = None
    parents = 1

    def finish_file():
        if in_diff and current and not deleted:
            paths.append(current)

    for index, line in enumerate(patch.splitlines()):
        if not index % 1000:
            check_time(deadline)
        if line.startswith(COMMIT_MARK):
            finish_file()
            in_diff = False
            continue
        if line.startswith(("diff --git ", *COMBINED_HEADERS)):
            finish_file()
            current = header_path(line) if line.startswith("diff --git ") else combined_header_path(line)
            deleted = False
            in_diff = True
            new_line = None
            continue
        if not in_diff:
            continue
        hunk = HUNK_RE.match(line)
        if hunk:
            parents = len(hunk.group(1)) - 1
            new_line = int(hunk.group(2))
        elif new_line is None:  # cabecera del fichero
            if line.startswith("deleted file mode"):
                deleted = True
            elif line.startswith("rename to "):
                current = decode_path(line[len("rename to "):])
                deleted = False
            elif line.startswith("+++ "):
                value = line[4:]
                if value == "/dev/null":
                    deleted = True
                else:
                    current = destination_path(value)
                    deleted = False
        else:
            # Una columna por padre: «-» no está en el resultado; todo «+», no venía de ningún padre.
            marks = line[:parents]
            if len(marks) < parents or marks.strip(" +"):
                continue
            if marks == "+" * parents and current and not deleted:
                added.setdefault(current, []).append((new_line, line[parents:]))
            new_line += 1
    finish_file()
    return paths, added


def normalize_path(path):
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def load_allowed_paths(root):
    try:
        with open(os.path.join(root, ".reglas-permitir"), encoding="utf-8") as source:
            lines = source.read().splitlines()
    except FileNotFoundError:
        return ()
    except OSError as error:
        raise HookFailure("no se pudo leer .reglas-permitir") from error
    patterns = []
    for line in lines:
        value = line.strip()
        if value and not value.startswith("#"):
            patterns.append(normalize_path(value))
    return tuple(patterns)


def path_allowed(path, patterns):
    path = normalize_path(path)
    for pattern in patterns:
        if fnmatch.fnmatchcase(path, pattern):
            return True
        directory = pattern.rstrip("/")
        if directory and path.startswith(directory + "/"):
            return True
    return False


def sensitive_kind(path):
    normalized = normalize_path(path)
    name = normalized.rsplit("/", 1)[-1]
    lower = name.lower()
    if (lower == ".env" or lower.startswith(".env.")) and lower != ".env.example":
        return "archivo .env"
    if lower.endswith(".pem") or lower.endswith(".key"):
        return "archivo de clave"
    if lower.startswith("id_rsa") or lower.startswith("id_ed25519"):
        return "clave SSH"
    if "_muestras" in normalized.split("/")[:-1]:
        return "carpeta _muestras"
    return None


def make_finding(path, line, label, value=""):
    return {"path": normalize_path(path), "line": max(1, int(line)), "label": label, "prefix": value[:4]}


def check_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise HookFailure("tiempo interno agotado")


def scan_entries(paths, added, allowed_paths, deadline=None):
    findings = []
    for path in paths:
        if path_allowed(path, allowed_paths):
            continue
        kind = sensitive_kind(path)
        if kind:
            findings.append(make_finding(path, 1, "archivo sensible: " + kind))
    for path, entries in added.items():
        if path_allowed(path, allowed_paths):
            continue
        active_entries = []
        for index, (number, text) in enumerate(entries):
            if not index % 500:
                check_time(deadline)
            if ALLOW_MARK in text:
                continue
            active_entries.append((number, text))
            for label, pattern, group in CONTENT_RULES:
                match = pattern.search(text)
                if match:
                    findings.append(make_finding(path, number, label, match.group(group)))
                    break
        sat = any(SAT_RE.search(text) for _, text in active_entries)
        authorization = next((entry for entry in active_entries if "NumeroAutorizacion" in entry[1]), None)
        if sat and authorization:
            findings.append(make_finding(path, authorization[0], "XML de factura FEL", "NumeroAutorizacion"))
    return findings


def scan_patch(patch, allowed_paths, deadline=None):
    paths, added = parse_patch(patch, deadline)
    return scan_entries(paths, added, allowed_paths, deadline), added


def mirror_parts(path):
    """Ruta dentro de la copia: sin componentes que salgan de ella ni carpetas .git."""
    parts = []
    for part in normalize_path(path).split("/"):
        if part in ("", ".", ".."):
            continue
        parts.append("_git" if part.lower() == ".git" else part)
    return parts


def write_mirror(source, added, allowed_paths, deadline=None):
    """Copia, para gitleaks, de las líneas añadidas que no estén permitidas; entre tramos no seguidos, una
    línea en blanco. Si varios commits añaden la misma línea de un fichero, cada versión va a una capa
    (carpeta) distinta. Devuelve {ruta en la copia: (ruta original, línea original de cada línea copiada)}."""
    layers = []
    for path, entries in added.items():
        if path_allowed(path, allowed_paths):
            continue
        seen = {}
        for number, text in entries:
            if ALLOW_MARK in text:
                continue
            layer = seen.get(number, 0)
            seen[number] = layer + 1
            while len(layers) <= layer:
                layers.append({})
            layers[layer].setdefault(path, {})[number] = text
    mirrored = {}
    for index, layer in enumerate(layers):
        for path, lines in layer.items():
            check_time(deadline)
            parts = mirror_parts(path)
            if not parts:
                continue
            numbers = []
            text = []
            for number in sorted(lines):
                if numbers and number != numbers[-1] + 1:
                    numbers.append(number)
                    text.append("")
                numbers.append(number)
                # gitleaks:allow en una línea del repo apagaría su detección: no se copia (tampoco la que
                # quedaría al quitarla).
                line = lines[number]
                while GITLEAKS_ALLOW_RE.search(line):
                    line = GITLEAKS_ALLOW_RE.sub("", line)
                text.append(line)
            # Una ruta que en otro commit era carpeta (o al revés) va a otra carpeta de la copia.
            for attempt in range(len(mirrored) + 2):
                name = "/".join(["{0}-{1}".format(index, attempt), *parts])
                target = os.path.join(source, *name.split("/"))
                try:
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "x", encoding="utf-8", errors="replace") as copy:
                        copy.write("\n".join(text) + "\n")
                except OSError:
                    continue
                mirrored[name] = (path, numbers)
                break
            else:
                raise HookFailure("no se pudo preparar la copia para gitleaks")
    return mirrored


def mirrored_location(item, source, mirrored):
    """(ruta, línea) originales de un hallazgo de gitleaks en la copia."""
    name = str(item.get("File") or "")
    if os.path.isabs(name):
        name = os.path.relpath(name, source)
    name = normalize_path(name)
    if name not in mirrored and name.startswith(os.path.basename(source) + "/"):
        name = name[len(os.path.basename(source)) + 1:]
    try:
        line = int(item.get("StartLine") or 1)
    except (TypeError, ValueError):
        line = 1
    if name not in mirrored:
        # Formato que no se esperaba: el hallazgo cuenta igual, con la ruta que se pueda dar.
        return name.partition("/")[2] or "desconocido", line
    path, numbers = mirrored[name]
    return path, numbers[min(max(line, 1), len(numbers)) - 1]


def read_gitleaks_report(report_path, returncode):
    if not os.path.exists(report_path):
        if returncode == 0:
            return []
        raise HookFailure("gitleaks no generó su informe")
    try:
        with open(report_path, encoding="utf-8") as source:
            report = json.load(source)
    except (OSError, ValueError) as error:
        raise HookFailure("no se pudo leer el informe de gitleaks") from error
    if not isinstance(report, list):
        raise HookFailure("el informe de gitleaks tiene un formato desconocido")
    return report


def gitleaks_scan(executable, deadline, allowed_paths, added):
    """Pasa gitleaks por una copia temporal de las líneas que se van a guardar o subir (las que ya ha sacado el
    git endurecido de la revisión). Así gitleaks no lanza git sobre el repo revisado (ni sus filtros, textconv
    o hooks) ni lee su .gitleaks.toml, .gitleaksignore o gitleaks:allow, que podrían apagar la detección.
    Su configuración propia (--config del usuario, GITLEAKS_CONFIG) sí se respeta."""
    with tempfile.TemporaryDirectory(prefix="reglas-gitleaks-") as directory:
        source = os.path.join(directory, "copia")
        os.mkdir(source)
        mirrored = write_mirror(source, added, allowed_paths, deadline)
        if not mirrored:
            return []
        report_path = os.path.join(directory, "informe.json")
        command = [executable, "detect", "--no-git", "--source", source, "--no-banner",
                   "--report-format", "json", "--report-path", report_path]
        result = run(command, directory, deadline)
        if result.returncode not in (0, 1):
            raise HookFailure("gitleaks terminó con un error")
        report = read_gitleaks_report(report_path, result.returncode)
    findings = []
    for item in report:
        if not isinstance(item, dict):
            continue
        path, line = mirrored_location(item, source, mirrored)
        value = str(item.get("Secret") or item.get("Match") or "")
        findings.append(make_finding(path, line, "secreto detectado por gitleaks", value))
    return findings


def unique_findings(findings):
    unique = []
    seen = set()
    for finding in findings:
        key = (finding["path"], finding["line"], finding["label"], finding["prefix"])
        if key not in seen:
            seen.add(key)
            unique.append(finding)
    return unique


def format_finding(finding):
    text = "{0}:{1}: {2}".format(finding["path"], finding["line"], finding["label"])
    if finding["prefix"]:
        text += " (prefijo «{0}»)".format(finding["prefix"])
    return text


def decision_reason(findings, warnings):
    shown = findings[:20]
    details = "; ".join(format_finding(finding) for finding in shown)
    if len(findings) > len(shown):
        details += "; y {0} hallazgos más".format(len(findings) - len(shown))
    reason = "Anti-filtraciones: operación denegada por " + details
    if warnings:
        reason += ". Avisos: " + "; ".join(sorted(set(warnings)))
    return reason


def read_body_files(command, cwd):
    texts = []
    for match in BODY_FILE_RE.finditer(command):
        name = next(group for group in match.groups() if group)
        if name == "-":
            continue
        path = os.path.join(cwd, os.path.expanduser(name))
        try:
            with open(path, encoding="utf-8", errors="replace") as source:
                texts.append(source.read(MAX_BODY))
        except OSError:
            continue
    return texts


def repo_visibility(repo, cwd, deadline):
    args = ["gh", "repo", "view"] + ([repo] if repo else []) + ["--json", "visibility", "-q", ".visibility"]
    try:
        result = run(args, cwd, deadline)
    except (HookFailure, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip().upper() or None


def active_text(texts):
    lines = []
    for text in texts:
        lines.extend(line for line in text.splitlines() if ALLOW_MARK not in line)
    return "\n".join(lines)


def without_references(text):
    """La ruta de un fichero que gh lee y el valor de -R no se revisan como texto; el contenido sí."""
    return BODY_FILE_RE.sub(" ", GH_REPO_RE.sub(" ", API_FILE_RE.sub(" ", text)))


def split_command(command, calls):
    """(trozos propios de cada `gh`, resto del comando, que puede acabar en cualquiera de ellos)."""
    own = [[command[start:end] for start, end in call.tramos] for call in calls]
    rest = []
    position = 0
    for start, end in sorted(tuple(span) for call in calls for span in call.tramos):
        rest.append(command[position:start])
        position = max(position, end)
    rest.append(command[position:])
    return own, " ".join(rest)


def call_visibility(call, cwd, deadline, cache):
    """Visibilidad del repo destino; con varias carpetas posibles, la que más obliga."""
    if call.repo_desconocido or (call.repo and call.repo.startswith("-")):
        return None

    def visibility(folder):
        key = (call.repo, None if call.repo else folder)
        if key not in cache:
            cache[key] = repo_visibility(call.repo, folder, deadline)
        return cache[key]

    folders = [call.carpeta, *call.alternativas]
    known = [folder for folder in folders if folder and os.path.isdir(folder)]
    if call.repo:
        return visibility(call.carpeta if call.carpeta in known else cwd)
    found = [visibility(folder) for folder in known]
    unknown = len(known) < len(folders)
    if "PUBLIC" in found or (unknown and visibility(cwd) == "PUBLIC"):
        return "PUBLIC"
    if unknown or None in found:
        return None
    return found[0]


def unparsed_calls(command, cwd):
    """Sin ningún `gh` reconocido pero con su texto en el comando: se revisa el comando entero."""
    call = comandos.Gh(cwd, [(0, len(command))])
    repo = GH_REPO_RE.search(command)
    call.repo = repo.group(1) if repo else None
    call.textos = read_body_files(command, cwd)
    return [call]


def github_text_check(command, cwd, deadline, analysis=None):
    """Textos de gh issue/pr/api: secretos siempre; hosts, IPs, usuarios y rutas si el repo destino es público."""
    calls = analysis.gh if analysis else []
    if GH_RE.search(command) and all(call.api for call in calls):
        calls = calls + unparsed_calls(command, cwd)
    if not calls:
        return None
    own, rest = split_command(command, calls)
    everything = [without_references(command)] + [text for call in calls for text in call.textos]
    secrets = redaccion.buscar_secretos(active_text(everything))
    if secrets:
        label, value = secrets[0]
        return "deny", "Anti-filtraciones: el texto del issue o PR contiene {0} (prefijo «{1}»){2}. Quítalo y reescribe el texto.".format(
            label, value[:4], "" if len(secrets) == 1 else " y {0} hallazgos más".format(len(secrets) - 1))
    common = redaccion.buscar_privados(active_text([without_references(rest)]))
    cache = {}
    questions = []
    for call, slices in zip(calls, own):
        texts = [without_references(piece) for piece in slices] + call.textos
        private = redaccion.buscar_privados(active_text(texts)) + common
        if not private and not call.ilegible:
            continue
        visibility = call_visibility(call, cwd, deadline, cache)
        summary = "; ".join(sorted({label for label, _ in private}))
        if private and visibility == "PUBLIC":
            return "deny", ("Anti-filtraciones: el repo destino es público y el texto contiene {0}. "
                            "Quita hosts, IPs, usuarios y rutas de servidores (o pon el dato en el repo privado de runbooks).").format(summary)
        if private and visibility is None:
            questions.append(("Anti-filtraciones: el texto contiene {0} y no se pudo comprobar si el repo destino es público "
                              "(`gh repo view --json visibility`). ¿Seguro que es privado?").format(summary))
        if call.ilegible and visibility in ("PUBLIC", None):
            questions.append("Anti-filtraciones: no se puede leer de antemano todo lo que gh va a publicar y el repo "
                             "destino {0}. Revísalo antes de aprobar (o dalo escrito: --title y --body-file; con "
                             "gh api, -F body=@fichero).".format("es público" if visibility else "puede ser público"))
    if questions:
        return "ask", " ".join(dict.fromkeys(questions))
    return None


def option_text(word, text):
    return text if text is not None else word.prefijo()


def commit_options(arguments):
    """(opciones activas, rutas); una ruta None es la que no se puede saber."""
    flags = set()
    paths = []
    index = 0
    only_paths = False
    while index < len(arguments):
        word, text = arguments[index]
        option = option_text(word, text)
        if only_paths or not option.startswith("-") or option == "-":
            if text != "":
                paths.append(text)
        elif option == "--":
            only_paths = True
        elif option.startswith("--"):
            name, equals, _ = option.partition("=")
            flags.add(name)
            if name in COMMIT_LONG_VALUE and not equals:
                index += 1
        else:
            for position in range(1, len(option)):
                letter = option[position]
                if letter in COMMIT_SHORT_VALUE:
                    attached = position < len(option) - 1 or (text is None and not word.es_literal())
                    index += 0 if attached else 1
                    break
                if letter in "Su":
                    break
                flags.add({"a": "--all", "i": "--include", "p": "--patch"}.get(letter, "-" + letter))
        index += 1
    return flags, paths


def add_options(arguments):
    flags = set()
    paths = []
    only_paths = False
    names = {"A": "--all", "u": "--update", "f": "--force", "n": "--dry-run", "p": "--patch",
             "i": "--interactive", "e": "--edit"}
    for word, text in arguments:
        option = option_text(word, text)
        if only_paths or not option.startswith("-") or option == "-":
            if text != "":
                paths.append(text)
        elif option == "--":
            only_paths = True
        elif option.startswith("--"):
            flags.add(option.partition("=")[0])
        else:
            flags.update(names.get(letter, "-" + letter) for letter in option[1:])
    return flags, paths


def covers(spec, folder, path):
    """Si la ruta `spec`, escrita desde `folder`, alcanza a `path`."""
    target = os.path.realpath(os.path.join(folder, spec))
    return (path == target or path.startswith(target.rstrip(os.sep) + os.sep)
            or fnmatch.fnmatchcase(path, target))


class Review:
    def __init__(self, deadline):
        self.deadline = deadline
        self.findings = []
        self.warnings = []
        self.doubts = []
        self.gitleaks = {}  # raíz -> líneas añadidas por ruta, para pasarlas por gitleaks

    def git(self, args, cwd, env, input=None):
        return run(args, cwd, self.deadline, env, input)

    def output(self, command, cwd, env, failure):
        result = self.git(command, cwd, env)
        if result.returncode != 0:
            raise HookFailure(failure)
        return result.stdout

    def record(self, root, paths, added, allowed_paths):
        self.findings.extend(scan_entries(paths, added, allowed_paths, self.deadline))
        lines = self.gitleaks.setdefault(root, {})
        for path, entries in added.items():
            lines.setdefault(path, []).extend(entries)

    def scan(self, patch, allowed_paths, root):
        """Contenido que git ya tiene guardado (índice o commits): es tal cual el que se guarda o sube."""
        self.record(root, *parse_patch(patch, self.deadline), allowed_paths)

    def scan_worktree(self, root, env, paths, added, allowed_paths):
        """Contenido del árbol de trabajo. El que git pasará por un filtro que la revisión no ejecuta no es el que
        se va a guardar: esos ficheros quedan en duda (su nombre sí se revisa)."""
        filtered = self.filtered(root, env, [*paths, *added])
        by_driver = {}
        for path, driver in filtered.items():
            by_driver.setdefault(driver, []).append(path)
        for driver, names in sorted(by_driver.items()):
            shown = ", ".join(names[:5]) + (" y {0} más".format(len(names) - 5) if len(names) > 5 else "")
            self.doubts.append("{0} pasa{1} por el filtro «{2}», que depende de la configuración del propio "
                               "repositorio, y la revisión no lo ejecuta".format(shown, "n" if len(names) > 1 else "",
                                                                                driver))
        self.record(root, paths, {path: entries for path, entries in added.items() if path not in filtered},
                    allowed_paths)

    def filtered(self, root, env, paths):
        """{ruta: filtro} de las rutas que git pasará por un filtro que la revisión no ejecuta."""
        paths = [path for path in dict.fromkeys(paths) if path and "\0" not in path]
        if not paths:
            return {}
        untrusted = untrusted_filters(root, env, self.deadline)
        if not untrusted:
            return {}
        result = self.git(["git", "check-attr", "-z", "--stdin", "filter"], root, env,
                          input="".join(path + "\0" for path in paths))
        if result.returncode != 0:
            raise HookFailure("git check-attr no pudo completarse")
        fields = result.stdout.split("\0")
        return {path: value for path, value in zip(fields[0::3], fields[2::3]) if value in untrusted}

    def locate(self, call):
        """(raíz, entorno) del repo en el que actúa `call`, o None si allí no hay repositorio."""
        name = "git " + call.suborden
        if call.carpeta is None or not os.path.isdir(call.carpeta):
            raise Unlocated("no se puede saber en qué carpeta actúa «{0}»".format(name))
        env = dict(os.environ, **call.variables) if call.variables else None
        if call.config_propia:
            env = dict(os.environ if env is None else env, **{COMMAND_CONFIG: "1"})
        result = self.git(["git", "rev-parse", "--show-toplevel", "--absolute-git-dir"], call.carpeta, env)
        found = result.stdout.splitlines()
        if result.returncode == 0 and len(found) == 2 and found[0]:
            root, directory = os.path.realpath(found[0]), os.path.realpath(found[1])
            # Un repositorio guardado como contenido del proyecto trae su propia configuración: no se sabe qué hará.
            if directory != os.path.join(root, ".git") and directory.startswith(root.rstrip(os.sep) + os.sep):
                raise Doubt("«{0}» usa un repositorio guardado dentro del propio proyecto".format(name))
            return root, env
        if call.suborden == "push":
            result = self.git(["git", "rev-parse", "--absolute-git-dir"], call.carpeta, env)
            if result.returncode == 0 and result.stdout.strip():  # repo sin árbol de trabajo
                if self.inside_project(os.path.realpath(result.stdout.strip()), env):
                    raise Doubt("«{0}» usa un repositorio guardado dentro del propio proyecto".format(name))
                return os.path.realpath(call.carpeta), env
        if call.repo_nuevo:
            raise Unlocated("«{0}» actúa en un repositorio que este mismo comando crea o clona".format(name))
        return None  # allí no hay repositorio: git no va a guardar ni subir nada

    def inside_project(self, directory, env):
        """Si el repo sin árbol de trabajo `directory` está dentro del árbol de trabajo de otro repo."""
        env = {name: value for name, value in (os.environ if env is None else env).items()
               if name not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")}
        result = self.git(["git", "rev-parse", "--show-toplevel"], os.path.dirname(directory), env)
        if result.returncode != 0 or not result.stdout.strip():
            return False
        root = os.path.realpath(result.stdout.strip())
        return directory != os.path.join(root, ".git") and directory.startswith(root.rstrip(os.sep) + os.sep)

    def tree_patch(self, directory, root, env, paths, allowed_paths):
        """Revisa los cambios de los ficheros versionados frente al último commit (estén preparados o no)."""
        base = "HEAD"
        if self.git(["git", "rev-parse", "--verify", "--quiet", "HEAD"], directory, env).returncode != 0:
            base = self.output(["git", "hash-object", "-t", "tree", os.devnull], directory, env,
                               "no se pudo preparar la comparación sin commits").strip()
        patch = self.output(git_command("diff", *DIFF_OPTIONS, base, "--", *paths), directory, env,
                            "git diff de los cambios sin preparar no pudo completarse")
        self.scan_worktree(root, env, *parse_patch(patch, self.deadline), allowed_paths)

    def commit(self, call, root, env, previous_adds):
        allowed_paths = load_allowed_paths(root)
        flags, paths = commit_options(call.argumentos)
        whole = bool(flags & {"--all", "--patch", "--interactive", "--pathspec-from-file"}) or None in paths
        only = bool(paths) and not whole and "--include" not in flags
        if not only:
            self.scan(staged_patch(root, self.deadline, env), allowed_paths, root)
        if whole:
            self.tree_patch(root, root, env, [], allowed_paths)
        elif paths:
            self.tree_patch(call.carpeta, root, env, paths, allowed_paths)
        if whole or paths:
            self.written(call, root, env, [] if whole else paths, True, False, allowed_paths)
        for add, add_root, add_env in previous_adds:
            if add_root == root:
                self.add(add, add_root, add_env, allowed_paths)

    def add(self, call, root, env, allowed_paths):
        """Lo que un `git add` anterior del mismo comando meterá en el commit."""
        flags, paths = add_options(call.argumentos)
        if "--dry-run" in flags:
            return
        everything = flags & {"--all", "--no-ignore-removal", "--update", "--patch", "--interactive",
                              "--edit", "--pathspec-from-file"}
        if not paths and not everything:
            return
        specs = [":/"] if not paths or None in paths else paths
        self.tree_patch(call.carpeta, root, env, specs, allowed_paths)
        tracked_only = bool(flags & {"--update", "--patch", "--edit"})
        self.written(call, root, env, specs, tracked_only, "--force" in flags, allowed_paths)
        if tracked_only:
            return
        exclude = [] if "--force" in flags else ["--exclude-standard"]
        listed = self.output(["git", "ls-files", "--others", *exclude, "-z", "--full-name", "--", *specs],
                             call.carpeta, env, "git ls-files de los ficheros nuevos no pudo completarse")
        self.new_files(root, env, [name for name in listed.split("\0") if name], allowed_paths)

    def written(self, call, root, env, specs, tracked_only, force, allowed_paths):
        """Lo que el mismo comando escribe antes de guardarlo: en disco aún no está."""
        everything = not specs or ":/" in specs
        names = []
        added = {}
        for path, content in call.escritos.items():
            if not os.path.isabs(path):
                continue
            check_time(self.deadline)
            real = os.path.realpath(path)
            name = os.path.relpath(real, root).replace(os.sep, "/")
            if name == "." or name.split("/")[0] in ("..", ".git"):
                continue
            if not everything and not any(covers(spec, call.carpeta, real) for spec in specs):
                continue
            if tracked_only:
                listed = ["git", "ls-files", "--error-unmatch", "--", ":(literal)" + name]
                if self.git(listed, root, env).returncode != 0:
                    continue
            elif not force and self.git(["git", "check-ignore", "-q", "--", name], root, env).returncode == 0:
                continue
            names.append(name)
            if content is not None:
                previous = self.git(["git", "show", "--no-textconv", "HEAD:" + name], root, env)
                saved = set(previous.stdout.splitlines()) if previous.returncode == 0 else set()
                added[name] = [(number, line) for number, line in enumerate(content.splitlines(), 1)
                               if line not in saved]
        self.scan_worktree(root, env, names, added, allowed_paths)

    def new_files(self, root, env, names, allowed_paths):
        added = {}
        total = 0
        skipped = len(names) > MAX_UNTRACKED_FILES
        for name in names[:MAX_UNTRACKED_FILES]:
            check_time(self.deadline)
            if path_allowed(name, allowed_paths):
                continue
            path = os.path.join(root, name)
            try:
                info = os.lstat(path)
                if not stat.S_ISREG(info.st_mode):
                    continue
                with open(path, "rb") as source:
                    data = source.read(8000)
                    if b"\0" in data:  # binario, como lo decide git
                        continue
                    if info.st_size > MAX_BODY or total + info.st_size > MAX_UNTRACKED_BYTES:
                        skipped = True
                        continue
                    data += source.read(MAX_BODY)
            except OSError:
                continue
            total += len(data)
            added[name] = list(enumerate(data.decode("utf-8", "replace").splitlines(), 1))
        self.scan_worktree(root, env, names, added, allowed_paths)
        if skipped:
            self.doubts.append("hay demasiados ficheros nuevos, o demasiado grandes, para revisarlos todos")

    def commits_of(self, root, env, namespaces):
        listed = self.output(
            ["git", "for-each-ref", "--format=%(objecttype) %(objectname) %(*objecttype) %(*objectname)", *namespaces],
            root, env, "git for-each-ref no pudo completarse")
        found = []
        for line in listed.splitlines():
            fields = line.split()
            found.extend(fields[i + 1] for i in range(0, len(fields) - 1, 2) if fields[i] == "commit")
        return found

    def default_remote(self, root, env):
        branch = self.git(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], root, env).stdout.strip()
        keys = ["remote.pushDefault"]
        if branch:
            keys = ["branch.{0}.pushRemote".format(branch), *keys, "branch.{0}.remote".format(branch)]
        for key in keys:
            value = self.git(["git", "config", "--get", key], root, env).stdout.strip()
            if value:
                return value
        return "origin"

    def push_range(self, call, root, env):
        """Argumentos de `git log` con los commits que el push va a publicar, o None si no publica ninguno."""
        flags = set()
        positional = []
        option_remote = None
        arguments = call.argumentos
        index = 0
        only_positional = False
        while index < len(arguments):
            word, text = arguments[index]
            option = option_text(word, text)
            if only_positional or not option.startswith("-") or option == "-":
                if text != "":
                    positional.append(text)
            elif option == "--":
                only_positional = True
            elif option.startswith("--"):
                name, equals, value = option.partition("=")
                flags.add(name)
                if name in PUSH_LONG_VALUE and not equals:
                    index += 1
                    value = arguments[index][1] if index < len(arguments) else None
                if name == "--repo":
                    option_remote = value
            else:
                for position in range(1, len(option)):
                    if option[position] == "o":
                        index += 0 if position < len(option) - 1 else 1
                        break
                    flags.add({"d": "--delete", "n": "--dry-run"}.get(option[position], "-" + option[position]))
            index += 1
        if "--delete" in flags:
            return None
        remote = positional[0] if positional else option_remote or self.default_remote(root, env)
        specs = positional[1:]
        revisions = []
        if flags & {"--all", "--branches", "--mirror"}:
            revisions += self.commits_of(root, env, ["refs/heads"])
        if flags & {"--tags", "--mirror"}:
            revisions += self.commits_of(root, env, ["refs/tags"])
        sources = []
        position = 0
        while position < len(specs):
            spec = specs[position]
            position += 1
            if spec is None:
                raise Doubt("no se puede saber qué rama o etiqueta sube «git push»")
            if spec == "tag" and position < len(specs) and specs[position] is not None:
                sources.append("refs/tags/" + specs[position])
                position += 1
                continue
            spec = spec.lstrip("+")
            source = spec.partition(":")[0]
            if spec == ":" or "*" in source:
                namespace = "refs/tags" if source.startswith("refs/tags/") else "refs/heads"
                revisions += self.commits_of(root, env, [namespace])
            elif source:  # sin origen es un borrado
                sources.append(source)
        if not specs and not flags & {"--all", "--branches", "--mirror", "--tags"}:
            sources.append("HEAD")
        for source in sources:
            # Un nombre que aún no existe (rama creada en el mismo comando) saldrá del commit actual.
            for candidate in (source, "HEAD"):
                result = self.git(["git", "rev-parse", "--verify", "--quiet", "--end-of-options",
                                   candidate + "^{commit}"], root, env)
                if result.returncode == 0:
                    revisions.append(result.stdout.strip())
                    break
        if not revisions:
            return None
        revisions = list(dict.fromkeys(revisions))
        if remote and self.git(["git", "for-each-ref", "--count=1", "refs/remotes/" + remote], root, env).stdout:
            return [*revisions, "--not", "--remotes=" + remote]
        return revisions  # no se sabe qué tiene ese remoto (puede ser nuevo): recibe toda la historia

    def push(self, call, root, env):
        allowed_paths = load_allowed_paths(root)
        revisions = self.push_range(call, root, env)
        if revisions is None:
            return
        self.scan(push_patch(root, revisions, self.deadline, env), allowed_paths, root)

    def invoke(self, call, adds, unchecked_add):
        located = self.locate(call)
        if located is None:
            if call.suborden in ("commit", "push"):
                raise Doubt("no se encuentra el repositorio en el que actúa «git {0}»".format(call.suborden))
            return
        if call.suborden == "commit":
            if unchecked_add:
                self.doubts.append("no se puede saber qué añade un «git add» anterior")
            self.commit(call, *located, adds)
        elif call.suborden == "push":
            self.push(call, *located)
        else:
            adds.append((call, *located))

    def invocations(self, calls, cwd):
        adds = []
        unchecked_add = False
        for call in calls:
            folders = list(call.alternativas)
            if None in folders:  # también puede actuar en una carpeta que no se puede saber
                if call.suborden in ("commit", "push"):
                    self.doubts.append("no se puede saber en qué carpeta actúa «git {0}»".format(call.suborden))
                else:
                    unchecked_add = True
            try:
                self.invoke(call, adds, unchecked_add)
            except (Doubt, HookFailure) as error:
                # Un `git add` suelto no publica nada: la duda la plantea el commit que lo siga.
                if call.suborden in ("commit", "push"):
                    self.doubts.append(str(error))
                else:
                    unchecked_add = True
                if isinstance(error, Unlocated):
                    folders.append(cwd)  # lo más probable sigue siendo la carpeta de la sesión
            for folder in dict.fromkeys(folders):
                self.alternative(call, folder, adds)

    def alternative(self, call, folder, adds):
        """Otra carpeta en la que `call` puede acabar actuando: sus hallazgos cuentan, sus dudas no."""
        if folder is None:
            return
        variant = copy.copy(call)
        variant.carpeta, variant.variables, variant.repo_nuevo = folder, {}, False
        asked = len(self.doubts)
        try:
            self.invoke(variant, adds, False)
        except Doubt:
            pass
        except HookFailure as error:
            self.doubts.append(str(error))
            return
        del self.doubts[asked:]

    def textual(self, command, cwd, kinds):
        """`git commit` o `git push` en un texto que no se ha reconocido como orden: carpeta de la sesión."""
        root = repository_root(cwd, self.deadline)
        allowed_paths = load_allowed_paths(root)
        if "commit" in kinds:
            self.scan(staged_patch(root, self.deadline), allowed_paths, root)
        if "push" in kinds:
            patch = pending_patch(root, self.deadline)
            if patch is not None:
                self.scan(patch, allowed_paths, root)

    def run_gitleaks(self):
        executable = shutil.which("gitleaks")
        if not executable:
            return
        for root, added in self.gitleaks.items():
            try:
                self.findings.extend(gitleaks_scan(executable, self.deadline, load_allowed_paths(root), added))
            except HookFailure as error:
                self.warnings.append("gitleaks no pudo completar la revisión ({0})".format(error))
            except OSError as error:
                self.warnings.append("gitleaks no pudo ejecutarse ({0})".format(type(error).__name__))

    def decision(self):
        """«deny» con hallazgos; «ask» si algo quedó sin revisar o falló una parte de la revisión."""
        findings = unique_findings(self.findings)
        if findings:
            return "deny", decision_reason(findings, self.warnings)
        problems = list(dict.fromkeys(self.doubts + sorted(set(self.warnings))))
        if problems:
            return "ask", ("Anti-filtraciones: no se pudo revisar todo lo que git va a guardar o subir: {0}. "
                           "Compruébalo antes de aprobar.").format("; ".join(problems))
        return None


def git_check(command, cwd, deadline, analysis=None):
    """Lo que guardan o suben los git commit/push del comando: devuelve (decisión, motivo) o None."""
    calls = analysis.git if analysis else []
    recognized = {call.suborden for call in calls} & {"commit", "push"}
    plain = [call.suborden for call in calls if call.directa]
    unrecognized = {kind for kind, pattern in (("commit", COMMIT_RE), ("push", PUSH_RE))
                    if len(pattern.findall(command)) > plain.count(kind)}
    if not unrecognized and not recognized:
        return None
    review = Review(deadline)
    review.invocations(calls, cwd)
    if unrecognized:
        try:
            review.textual(command, cwd, unrecognized)
        except HookFailure as error:
            if not recognized:
                raise
            review.warnings.append("no se pudo revisar «git {0}» escrito de otra forma ({1})".format(
                "/".join(sorted(unrecognized)), error))
    review.run_gitleaks()
    return review.decision()


def recognized_operation(command, analysis):
    """Si el comando hace commit, push o publica con gh (o no se pudo leer y lo parece)."""
    if analysis is None:
        return bool(OPERATION_RE.search(command))
    return bool(analysis.gh) or any(call.suborden in ("commit", "push") for call in analysis.git)


def analyze(command, cwd, deadline):
    """Órdenes git y gh del comando; None si no las hay o no se pueden leer (queda la búsqueda en el texto)."""
    if not re.search(r"\b(?:git|gh)\b", command):
        return None

    def root(folder):
        try:
            return repository_root(folder, deadline)
        except (HookFailure, OSError):
            return None

    try:
        return comandos.analizar(command, cwd, root)
    except Exception:
        return None


def check(command, cwd, deadline, analysis):
    github = github_text_check(command, cwd, deadline, analysis)
    if github and github[0] == "deny":
        emit(*github)
        return
    # Un «ask» sobre el texto de gh no exime de revisar lo que el mismo comando sube con git.
    try:
        git = git_check(command, cwd, deadline, analysis)
    except Exception as error:
        if not github:
            raise
        git = ("ask", "No se pudo revisar la parte de git (fallo interno: {0}).".format(type(error).__name__))
    if git and git[0] == "deny":
        emit(*git)
    elif github:
        emit(github[0], github[1] + (" " + git[1] if git else ""))
    elif git:
        emit(*git)


def main():
    deadline = time.monotonic() + TIMEOUT
    data = json.load(sys.stdin)
    tool_input = data.get("tool_input") or {}
    command = tool_input.get("command") or ""
    cwd = data.get("cwd") or os.getcwd()
    analysis = analyze(command, cwd, deadline)
    try:
        check(command, cwd, deadline, analysis)
    except Exception as error:
        # Si el comando guarda, sube o publica algo, una revisión que falla no lo da por bueno.
        if not recognized_operation(command, analysis):
            raise
        emit("ask", "Anti-filtraciones: fallo interno ({0}); no se pudo revisar lo que el comando guarda, sube "
                    "o publica. Compruébalo antes de aprobar.".format(type(error).__name__))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit("aviso", "Anti-filtraciones: fallo interno ({0}); no se revisó el comando y sigue la confirmación "
                      "normal de permisos.".format(type(error).__name__))
    sys.exit(0)
