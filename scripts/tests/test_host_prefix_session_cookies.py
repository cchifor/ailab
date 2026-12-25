"""Gitea's and Grafana's sign-in cookies keep __Host- names, and keep what a browser needs to accept them.

Browser script on an App host (<app>.c1.sandbox.chifor.me) can set Domain=chifor.me cookies, which every chifor.me
host is then sent, and a server reads the first cookie of a name (workbricks#723). A __Host- name stops that: a
browser refuses a __Host- cookie that carries a Domain, so only the host itself can set one. It also refuses one
that is not Secure or not Path=/, so the wrong setting here does not weaken the cookie, it breaks sign-in.

What decides those attributes at the deployed versions:
  - Gitea 28.4.0: every cookie takes its path, domain and Secure flag from [session]. The path is ROOT_URL's
    path, "/" when it has none (modules/setting/session.go); the domain is [session] DOMAIN; Secure is
    [session] COOKIE_SECURE. The session cookie is [session] COOKIE_NAME, the remember-me cookie [security]
    COOKIE_REMEMBER_NAME.
  - Grafana 13.0.2: no cookie ever carries a Domain (pkg/middleware/cookies/cookies.go). The path is root_url's
    path, "/" when it has none; Secure is [security] cookie_secure (default false). The session cookie is
    [auth] login_cookie_name.
An environment override of any of these would win over the values checked here, so the env lists are checked
too. Fixture cases prove each check fails.
"""

import copy
import pathlib
import re
import unittest
import urllib.parse

import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
GITEA = REPO / "kubernetes/apps/apps/gitea/gitea.yaml"
KPS = REPO / "kubernetes/apps/infrastructure/monitoring/kube-prometheus-stack.yaml"
GRAFANA_ENV_SECRET = REPO / "kubernetes/apps/infrastructure/monitoring/grafana-oauth.sops.yaml"
PREFIX = "__Host-"
# RFC 6265 cookie-name token: no separators, no controls, no spaces.
TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def helmrelease(path, name):
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
            if d and d.get("kind") == "HelmRelease" and d["metadata"]["name"] == name]
    if len(docs) != 1:
        raise AssertionError(f"{path.name}: expected one HelmRelease {name}, found {len(docs)}")
    return docs[0]["spec"]["values"]


def root_path_problems(label, url):
    u = urllib.parse.urlsplit(str(url))
    out = []
    if u.scheme != "https":
        out.append(f"{label} {url!r} is not https (a Secure cookie set over http is refused)")
    if u.path not in ("", "/"):
        out.append(f"{label} {url!r} has a subpath: the cookie path would be {u.path.rstrip('/')!r}, not '/'")
    return out


def name_problems(label, name):
    if not isinstance(name, str) or not name.startswith(PREFIX) or not TOKEN.fullmatch(name):
        return [f"{label} = {name!r} is not a {PREFIX} cookie name"]
    return []


def gitea_problems(values):
    out = []
    cfg = values["gitea"]["config"]
    session = cfg.get("session", {})
    security = cfg.get("security", {})
    out += name_problems("[session] COOKIE_NAME", session.get("COOKIE_NAME"))
    out += name_problems("[security] COOKIE_REMEMBER_NAME", security.get("COOKIE_REMEMBER_NAME"))
    if session.get("COOKIE_SECURE") is not True:
        out.append(f"[session] COOKIE_SECURE = {session.get('COOKIE_SECURE')!r}, not true")
    if "DOMAIN" in session:
        out.append(f"[session] DOMAIN = {session['DOMAIN']!r}: a __Host- cookie must carry no Domain")
    out += root_path_problems("[server] ROOT_URL", cfg.get("server", {}).get("ROOT_URL"))
    # GITEA__<section>__<KEY> overrides app.ini; the chart's own list and any extra config sources.
    watched = {("SESSION", k) for k in ("COOKIE_NAME", "COOKIE_SECURE", "DOMAIN")} | {
        ("SECURITY", "COOKIE_REMEMBER_NAME"), ("SERVER", "ROOT_URL")}
    for e in values["gitea"].get("additionalConfigFromEnvs", []):
        m = re.fullmatch(r"GITEA__([^_].*?)__([A-Z0-9_]+?)(__FILE)?", e["name"].upper())
        if m and (m.group(1), m.group(2)) in watched:
            out.append(f"additionalConfigFromEnvs {e['name']} overrides a cookie setting")
    if values["gitea"].get("additionalConfigSources"):
        out.append("gitea.additionalConfigSources is set: check it for [session]/[security]/[server] cookie keys")
    return out


GRAFANA_WATCHED_ENV = ("GF_AUTH_LOGIN_COOKIE_NAME", "GF_SECURITY_COOKIE_SECURE", "GF_SERVER_ROOT_URL",
                       "GF_SERVER_SERVE_FROM_SUB_PATH")


def grafana_problems(values, env_secret_keys):
    out = []
    ini = values["grafana.ini"]
    out += name_problems("[auth] login_cookie_name", ini.get("auth", {}).get("login_cookie_name"))
    if ini.get("security", {}).get("cookie_secure") is not True:
        out.append(f"[security] cookie_secure = {ini.get('security', {}).get('cookie_secure')!r}, not true")
    out += root_path_problems("[server] root_url", ini.get("server", {}).get("root_url"))
    env_names = set(values.get("env", {}) or {}) | set(values.get("envValueFrom", {}) or {}) | set(env_secret_keys)
    for n in sorted(env_names & set(GRAFANA_WATCHED_ENV)):
        out.append(f"the Grafana env sets {n}, which overrides grafana.ini")
    return out


def env_secret_keys(values):
    """The variable names envFromSecret injects: the plaintext keys of the SOPS document it names."""
    name = values.get("envFromSecret")
    if not name:
        return []
    doc = yaml.safe_load(GRAFANA_ENV_SECRET.read_text(encoding="utf-8"))
    if doc["metadata"]["name"] != name:
        raise AssertionError(f"envFromSecret {name!r} is not {GRAFANA_ENV_SECRET.name}")
    return list((doc.get("stringData") or {}).keys()) + list((doc.get("data") or {}).keys())


class HostPrefixCookies(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gitea = helmrelease(GITEA, "gitea")
        cls.grafana = helmrelease(KPS, "kube-prometheus-stack")["grafana"]
        cls.grafana_env = env_secret_keys(cls.grafana)

    def test_gitea_cookies_meet_the_host_prefix_rules(self):
        self.assertEqual(gitea_problems(self.gitea), [])

    def test_grafana_cookie_meets_the_host_prefix_rules(self):
        self.assertEqual(grafana_problems(self.grafana, self.grafana_env), [])

    def test_the_grafana_env_secret_is_read(self):
        # The env check above is vacuous if the secret's keys are not found.
        self.assertIn("GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET", self.grafana_env)


class Fixtures(unittest.TestCase):
    """Each check fails on a copy of the real values with one setting moved."""

    @classmethod
    def setUpClass(cls):
        cls.gitea = helmrelease(GITEA, "gitea")
        cls.grafana = helmrelease(KPS, "kube-prometheus-stack")["grafana"]

    def gitea_with(self, mutate):
        v = copy.deepcopy(self.gitea)
        mutate(v["gitea"])
        return gitea_problems(v)

    def grafana_with(self, mutate, env=()):
        v = copy.deepcopy(self.grafana)
        mutate(v)
        return grafana_problems(v, list(env))

    def test_gitea(self):
        cases = {
            "the default session name": lambda g: g["config"]["session"].update(COOKIE_NAME="i_like_gitea"),
            "no session name": lambda g: g["config"]["session"].pop("COOKIE_NAME", None),
            "a lower-case prefix": lambda g: g["config"]["session"].update(COOKIE_NAME="__host-i_like_gitea"),
            "the default remember name": lambda g: g["config"]["security"].pop("COOKIE_REMEMBER_NAME", None),
            "COOKIE_SECURE left to default": lambda g: g["config"]["session"].pop("COOKIE_SECURE", None),
            "COOKIE_SECURE as a string": lambda g: g["config"]["session"].update(COOKIE_SECURE="false"),
            "a session DOMAIN": lambda g: g["config"]["session"].update(DOMAIN="chifor.me"),
            "a ROOT_URL subpath": lambda g: g["config"]["server"].update(ROOT_URL="https://git.chifor.me/git/"),
            "an http ROOT_URL": lambda g: g["config"]["server"].update(ROOT_URL="http://git.chifor.me/"),
            "an env override": lambda g: g["additionalConfigFromEnvs"].append(
                {"name": "GITEA__session__DOMAIN", "value": "chifor.me"}),
            "an env file override": lambda g: g["additionalConfigFromEnvs"].append(
                {"name": "GITEA__SERVER__ROOT_URL__FILE", "value": "/x"}),
            "extra config sources": lambda g: g.update(additionalConfigSources=[{"secret": {"secretName": "x"}}]),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                self.assertNotEqual(self.gitea_with(mutate), [])

    def test_grafana(self):
        cases = {
            "the default name": lambda v: v["grafana.ini"].setdefault("auth", {}).pop("login_cookie_name", None),
            "an unprefixed name": lambda v: v["grafana.ini"].setdefault("auth", {}).update(
                login_cookie_name="grafana_session"),
            "cookie_secure left to default": lambda v: v["grafana.ini"].setdefault("security", {}).pop(
                "cookie_secure", None),
            "a root_url subpath": lambda v: v["grafana.ini"]["server"].update(root_url="https://chifor.me/grafana"),
            "an env override": lambda v: v.setdefault("env", {}).update(GF_SECURITY_COOKIE_SECURE="false"),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                self.assertNotEqual(self.grafana_with(mutate), [])
        with self.subTest("an override in the env secret"):
            self.assertNotEqual(self.grafana_with(lambda v: None, env=["GF_SERVER_ROOT_URL"]), [])

    def test_the_real_values_pass(self):
        self.assertEqual(self.gitea_with(lambda g: None), [])
        self.assertEqual(self.grafana_with(lambda v: None), [])


if __name__ == "__main__":
    unittest.main()
