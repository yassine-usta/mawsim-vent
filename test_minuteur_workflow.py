"""Essais sans réseau de .github/workflows/minuteur.yml : l'envoi du minuteur depuis GitHub Actions.

Les scripts des étapes sont lancés par bash, avec un faux wrangler qui note ses arguments et ce qu'il reçoit sur
l'entrée standard : aucun appel à Cloudflare. Vérifie aussi que les durées où le minuteur attend un passage suivent les timeout-minutes
des workflows qu'il lance."""
import os
import re
import subprocess

import pytest

yaml = pytest.importorskip("yaml")  # PyYAML : pip install pyyaml (essais seulement)

ROOT = os.path.dirname(os.path.abspath(__file__))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "minuteur.yml")
CONFIG = "cloudflare/minuteur/wrangler.toml"
WRANGLER = "cloudflare/node_modules/.bin/wrangler"


def workflow():
    with open(WORKFLOW, encoding="utf-8") as source:
        return yaml.safe_load(source)


def steps():
    return workflow()["jobs"]["envoyer"]["steps"]


def step(name):
    return next(s for s in steps() if s.get("name") == name)


def bash():
    for candidate in (r"C:\Program Files\Git\bin\bash.exe", "/bin/bash", "/usr/bin/bash"):
        if os.path.isfile(candidate):
            return candidate
    pytest.skip("bash introuvable")


def run_step(tmp_path, script, env, code=0):
    """Lance le script d'une étape dans un dossier où cloudflare/node_modules/.bin/wrangler est un faux qui note tout."""
    shell = bash()
    work = tmp_path / "copie"
    fake = work / "cloudflare" / "node_modules" / ".bin" / "wrangler"
    fake.parent.mkdir(parents=True)
    log = tmp_path / "appels.txt"
    fake.write_text('#!/bin/sh\nentree=$(cat)\nprintf "%s|%s\\n" "$*" "$entree" >> "' + log.as_posix() + f'"\nexit {code}\n',
                    encoding="utf-8", newline="\n")
    os.chmod(fake, 0o755)
    (tmp_path / "etape.sh").write_text(script, encoding="utf-8", newline="\n")
    full_env = {**os.environ, **env}
    result = subprocess.run([shell, "-e", (tmp_path / "etape.sh").as_posix()], cwd=work, env=full_env,
                            capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


def test_it_runs_only_by_hand():
    assert workflow()[True] == {"workflow_dispatch": None}  # "on:" lu comme True par YAML 1.1


def test_it_holds_no_write_right_and_no_github_credentials():
    assert workflow()["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow()["jobs"]["envoyer"]
    checkout = next(s for s in steps() if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout["with"]["persist-credentials"] is False


def test_wrangler_is_locked_and_quiet():
    job = workflow()["jobs"]["envoyer"]
    assert job["env"]["WRANGLER_LOG"] == "warn"
    runs = "\n".join(s.get("run", "") for s in steps())
    assert "npm ci --prefix cloudflare" in runs
    assert "npx" not in runs
    assert f"{WRANGLER} deploy --config {CONFIG}" in step("Envoyer le minuteur")["run"]


def test_secrets_reach_the_scripts_only_through_the_environment():
    """Aucune valeur de secret n'est collée dans un script : elles passent par env, que GitHub masque."""
    for s in steps():
        assert "secrets." not in s.get("run", ""), s.get("name")
    assert step("Ranger les secrets du minuteur")["env"]["JETON_MINUTEUR"] == "${{ secrets.MINUTEUR_GITHUB_TOKEN }}"
    assert step("Ranger les secrets du minuteur")["env"]["DEPOT"] == "${{ github.repository }}"


def test_the_checks_come_before_anything_is_sent():
    names = [s.get("name") or s.get("uses") for s in steps()]
    assert names.index("Vérifier les secrets") == 0
    assert names.index("Vérifier l'index de Cloudflare") < names.index("Envoyer le minuteur") < names.index("Ranger les secrets du minuteur")


ALL_SECRETS = {"MINUTEUR_GITHUB_TOKEN": "ghp_faux", "CLOUDFLARE_API_TOKEN": "cfat_faux", "CLOUDFLARE_ACCOUNT_ID": "compte",
               "CLOUDFLARE_SOUS_DOMAINE": "essai.workers.dev"}


def test_a_missing_github_token_stops_with_a_clear_message(tmp_path):
    result, calls = run_step(tmp_path, step("Vérifier les secrets")["run"], {**ALL_SECRETS, "MINUTEUR_GITHUB_TOKEN": ""})
    assert result.returncode != 0
    assert "::error title=Secret absent::" in result.stdout and "MINUTEUR_GITHUB_TOKEN" in result.stdout
    assert "Rien n'a été envoyé" in result.stdout
    assert calls == []


def test_every_missing_secret_is_named(tmp_path):
    result, _ = run_step(tmp_path, step("Vérifier les secrets")["run"], {name: "" for name in ALL_SECRETS})
    assert result.returncode != 0
    for name in ALL_SECRETS:
        assert name in result.stdout


def test_present_secrets_pass_without_printing_them(tmp_path):
    result, _ = run_step(tmp_path, step("Vérifier les secrets")["run"], ALL_SECRETS)
    assert result.returncode == 0, result.stdout + result.stderr
    for value in ALL_SECRETS.values():
        assert value not in result.stdout


def test_deploy_runs_the_locked_wrangler_with_the_timer_config(tmp_path):
    result, calls = run_step(tmp_path, step("Envoyer le minuteur")["run"], ALL_SECRETS)
    assert result.returncode == 0, result.stderr
    assert calls == [f"deploy --config {CONFIG}|"]


def test_the_secrets_go_through_standard_input(tmp_path):
    env = {"JETON_MINUTEUR": "ghp_faux_jeton", "DEPOT": "proprietaire/mawsim-vent"}
    result, calls = run_step(tmp_path, step("Ranger les secrets du minuteur")["run"], env)
    assert result.returncode == 0, result.stderr
    assert calls == [f"secret put GITHUB_TOKEN --config {CONFIG}|ghp_faux_jeton",
                     f"secret put DEPOT --config {CONFIG}|proprietaire/mawsim-vent"]
    assert "ghp_faux_jeton" not in result.stdout + result.stderr


def test_a_failed_deploy_leaves_the_secrets_untouched(tmp_path):
    """bash -e (comme GitHub) : si wrangler deploy échoue, l'étape s'arrête, et l'étape des secrets ne tourne pas."""
    result, calls = run_step(tmp_path, step("Envoyer le minuteur")["run"], ALL_SECRETS, code=1)
    assert result.returncode != 0 and "Minuteur envoyé" not in result.stdout
    assert calls == [f"deploy --config {CONFIG}|"]
    result, calls = run_step(tmp_path / "secrets", step("Ranger les secrets du minuteur")["run"],
                             {"JETON_MINUTEUR": "ghp_faux", "DEPOT": "p/d"}, code=1)
    assert result.returncode != 0 and len(calls) == 1  # le premier refus arrête l'étape


def test_the_timer_needs_the_index_worker():
    run = step("Vérifier l'index de Cloudflare")["run"]
    assert "::add-mask::" in run and "mawsim-index." in run and "exit 1" in run
    with open(os.path.join(ROOT, "cloudflare", "minuteur", "wrangler.toml"), encoding="utf-8") as source:
        assert 'service = "mawsim-index"' in source.read()


def longest_run_minutes(path):
    """La durée la plus longue d'un passage du workflow [path] : les timeout-minutes de ses travaux, bout à bout selon needs."""
    with open(path, encoding="utf-8") as source:
        jobs = yaml.safe_load(source)["jobs"]
    ends = {}

    def end(name):
        if name not in ends:
            needs = jobs[name].get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            ends[name] = jobs[name]["timeout-minutes"] + max((end(need) for need in needs), default=0)
        return ends[name]

    return max(end(name) for name in jobs)


def test_the_timer_waits_for_a_started_run_no_longer_than_github_lets_it_run():
    """DUREE_MAX_MINUTES (minuteur.js) : les timeout-minutes de chaque workflow lancé, bout à bout, et la marge. Au-delà, le
    minuteur tient le passage pour perdu (passages fantômes du 7 décembre 2026) : plus court, il doublerait un vrai passage."""
    root = os.path.join(ROOT, "cloudflare", "minuteur")
    with open(os.path.join(root, "src", "minuteur.js"), encoding="utf-8") as source:
        code = source.read()
    block = code[code.index("export const DUREE_MAX_MINUTES = {"):]
    block = block[:block.index("};")]
    found = {key: sum(int(term) for term in terms.split("+"))
             for key, terms in re.findall(r"(\w+): ([\d +]+?) \+ MARGE_DUREE_MINUTES,", block)}
    with open(os.path.join(root, "wrangler.toml"), encoding="utf-8") as source:
        config = source.read()
    variables = {"vent": "WORKFLOW", "stations": "WORKFLOW_STATIONS", "satellite": "WORKFLOW_SATELLITE", "modeles": "WORKFLOW_MODELES"}
    expected = {}
    for key, variable in variables.items():
        workflow = re.search(rf'^{variable} = "([^"]+)"$', config, re.M).group(1)
        expected[key] = longest_run_minutes(os.path.join(ROOT, ".github", "workflows", workflow))
    assert found == expected
    assert int(re.search(r"export const MARGE_DUREE_MINUTES = (\d+);", code).group(1)) >= 10
