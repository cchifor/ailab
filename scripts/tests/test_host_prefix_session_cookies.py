"""Gitea's and Grafana's sign-in cookies keep __Host- names, and keep what a browser needs to accept them.

Browser script on an App host (<app>.c1.sandbox.chifor.me) can set Domain=chifor.me cookies, which every chifor.me
host is then sent, and a server reads the first cookie of a name (workbricks#723). A __Host- name stops that: a
browser refuses a __Host- cookie that carries a Domain, so only the host itself can set one. It also refuses one
that is not Secure or not Path=/, so the wrong setting here does not weaken the cookie, it breaks sign-in.

What decides those attributes at the deployed versions:
  - Gitea 28.4.0: every cookie takes its path, domain and Secure flag from [session]. The path is ROOT_URL's
    path, "/" when it has none (modules/setting/session.go); the domain is [session] DOMAIN; Secure is
    [session] COOKIE_SECURE. The session cookie is [session] COOKIE_NAME, the remember-me cookie [security]
    COOKIE_REMEMBER_NAME. The two names must differ: same host, same path, so one would overwrite the other.
  - Grafana 13.0.2: no cookie ever carries a Domain (pkg/middleware/cookies/cookies.go). The path is root_url's
    path, "/" when it has none; Secure is [security] cookie_secure (default false). The session cookie is
    [auth] login_cookie_name.

An override of any of these wins over the values checked here, so every way the charts let one in is checked:
  - Gitea chart 12.7.0: its init-app-ini container is given deployment.env and gitea.additionalConfigFromEnvs,
    and runs `gitea config edit-ini --apply-env`, which writes each GITEA__<SECTION>__<KEY>[__FILE] variable
    into app.ini. Both lists are read. gitea.additionalConfigSources (more app.ini input) and
    gitea.extraEnvSourceFile (a file that container sources first) cannot be read here, so they fail when set.
    gitea.config itself reaches app.ini the same way: the container's config_environment.sh exports each of its
    keys as GITEA__<SECTION>__<KEY> with section and key upper-cased, as it does the preset GITEA__ variables.
    So it is read with section and key in any case (`SESSION:` is [session], `domain:` is DOMAIN), and a key
    given twice in different cases fails, because which value lands in app.ini then depends on export order.
  - Grafana chart 12.4.5 (in kube-prometheus-stack 86.2.3): env, envValueFrom and envRenderSecret are read, and
    so are the keys of the grafana-oauth SOPS Secret behind envFromSecret. The image's run.sh turns
    GF_<NAME>__FILE into GF_<NAME>, so that suffix is stripped first. envFromSecrets and envFromConfigMaps
    (other Secrets and ConfigMaps), and command and args (run.sh passes args to `grafana server`, where a
    cfg:default.<section>.<key> argument overrides grafana.ini), cannot be read here, so they fail when set.
  - Both HelmReleases: spec.postRenderers can patch the rendered pod, so it fails when set. spec.valuesFrom
    merges values from a Secret or ConfigMap this test cannot read. For kube-prometheus-stack it fails when set.
    For gitea an entry passes only when its targetPath is neither inside nor above a cookie input of the chart
    (gitea.config, the two env lists above, additionalConfigSources, extraEnvSourceFile); an entry without a
    targetPath merges into all the values, so it fails. The forge's merge-key entry writes one pod annotation.
Fixture cases prove each check fails.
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
    """The HelmRelease's spec."""
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
            if d and d.get("kind") == "HelmRelease" and d["metadata"]["name"] == name]
    if len(docs) != 1:
        raise AssertionError(f"{path.name}: expected one HelmRelease {name}, found {len(docs)}")
    return docs[0]["spec"]


# The gitea values that reach app.ini, as Helm paths. A valuesFrom entry whose targetPath is one of these, below
# one, or above one (e.g. `gitea`) could carry the cookie keys from a Secret or ConfigMap.
GITEA_COOKIE_INPUTS = ("gitea.config", "gitea.additionalConfigFromEnvs", "gitea.additionalConfigSources",
                       "gitea.extraEnvSourceFile", "deployment.env")


def target_keys(path):
    """A Flux targetPath (Helm --set syntax) as its keys: 'a.b\\.c[0].d' -> ['a', 'b.c', '0', 'd']."""
    keys, cur, i = [], "", 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and i + 1 < len(path):
            cur += path[i + 1]
            i += 2
            continue
        if ch in ".[]":
            if cur:
                keys.append(cur)
            cur = ""
        else:
            cur += ch
        i += 1
    if cur:
        keys.append(cur)
    return keys


def values_from_problems(label, entries, protected):
    """Each entry needs a targetPath that neither lies under nor contains a protected path."""
    if not isinstance(entries, list):
        return [f"{label} spec.valuesFrom is not a list, check it by hand for the cookie keys"]
    out = []
    for e in entries:
        e = e if isinstance(e, dict) else {}
        what = f"{label} spec.valuesFrom {e.get('kind')}/{e.get('name')}"
        tp = e.get("targetPath")
        keys = target_keys(tp) if isinstance(tp, str) else []
        if not keys:
            out.append(f"{what} has no targetPath: it merges into all the values, check it by hand for the "
                       "cookie keys")
            continue
        for p in protected:
            pk = p.split(".")
            n = min(len(pk), len(keys))
            if keys[:n] == pk[:n]:
                out.append(f"{what} targetPath {tp!r} reaches {p}, where the cookie settings come from")
                break
    return out


def spec_problems(label, spec, protected=None):
    """postRenderers always fail; valuesFrom fails unless `protected` names the cookie inputs it must avoid."""
    out = []
    if spec.get("postRenderers"):
        out.append(f"{label} spec.postRenderers is set: it can change what the pod is given, check it by hand "
                   "for the cookie keys")
    if spec.get("valuesFrom"):
        if protected is None:
            out.append(f"{label} spec.valuesFrom is set: it can change what the pod is given, check it by hand "
                       "for the cookie keys")
        else:
            out += values_from_problems(label, spec["valuesFrom"], protected)
    return out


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


GITEA_WATCHED = {("SESSION", k) for k in ("COOKIE_NAME", "COOKIE_SECURE", "DOMAIN")} | {
    ("SECURITY", "COOKIE_REMEMBER_NAME"), ("SERVER", "ROOT_URL")}


def gitea_env_problems(label, envs):
    """GITEA__<SECTION>__<KEY>, or the same with __FILE, overrides that app.ini key (any case)."""
    out = []
    for e in envs or []:
        m = re.fullmatch(r"GITEA__([^_].*?)__([A-Z0-9_]+?)(__FILE)?", str(e.get("name", "")).upper())
        if m and (m.group(1), m.group(2)) in GITEA_WATCHED:
            out.append(f"{label} {e['name']} overrides a cookie setting")
    return out


def gitea_ini(cfg):
    """gitea.config as the chart exports it: {(SECTION, KEY): [values]}, section and key upper-cased."""
    out = {}
    for section, keys in (cfg or {}).items():
        if isinstance(keys, dict):
            for key, value in keys.items():
                out.setdefault((str(section).upper(), str(key).upper()), []).append(value)
    return out


def gitea_problems(values):
    out = []
    ini = gitea_ini(values["gitea"]["config"])
    for section, key in sorted(GITEA_WATCHED):
        if len(ini.get((section, key), [])) > 1:
            out.append(f"[{section.lower()}] {key} is set {len(ini[(section, key)])} times in gitea.config, in "
                       "different cases: the chart exports each as the same GITEA__ variable, so one overwrites "
                       "the other")

    def get(section, key):
        return ini.get((section, key), [None])[-1]

    name = get("SESSION", "COOKIE_NAME")
    out += name_problems("[session] COOKIE_NAME", name)
    out += name_problems("[security] COOKIE_REMEMBER_NAME", get("SECURITY", "COOKIE_REMEMBER_NAME"))
    if isinstance(name, str) and name == get("SECURITY", "COOKIE_REMEMBER_NAME"):
        out.append(f"[session] COOKIE_NAME and [security] COOKIE_REMEMBER_NAME are both {name!r}: "
                   "same host and path, so each cookie overwrites the other")
    if get("SESSION", "COOKIE_SECURE") is not True:
        out.append(f"[session] COOKIE_SECURE = {get('SESSION', 'COOKIE_SECURE')!r}, not true")
    if ("SESSION", "DOMAIN") in ini:
        out.append(f"[session] DOMAIN = {get('SESSION', 'DOMAIN')!r}: a __Host- cookie must carry no Domain")
    out += root_path_problems("[server] ROOT_URL", get("SERVER", "ROOT_URL"))
    # The two env lists chart 12.7.0 gives the init-app-ini container, which applies them to app.ini.
    out += gitea_env_problems("deployment.env", (values.get("deployment") or {}).get("env"))
    out += gitea_env_problems("gitea.additionalConfigFromEnvs", values["gitea"].get("additionalConfigFromEnvs"))
    for key in ("additionalConfigSources", "extraEnvSourceFile"):
        if values["gitea"].get(key):
            out.append(f"gitea.{key} is set: check it by hand for [session]/[security]/[server] cookie keys")
    return out


GRAFANA_WATCHED_ENV = ("GF_AUTH_LOGIN_COOKIE_NAME", "GF_SECURITY_COOKIE_SECURE", "GF_SERVER_ROOT_URL",
                       "GF_SERVER_SERVE_FROM_SUB_PATH")
# Values that reach the container but whose content this test cannot read.
GRAFANA_UNREAD = ("envFromSecrets", "envFromConfigMaps", "command", "args")


def grafana_problems(values, env_secret_keys):
    out = []
    ini = values["grafana.ini"]
    out += name_problems("[auth] login_cookie_name", ini.get("auth", {}).get("login_cookie_name"))
    if ini.get("security", {}).get("cookie_secure") is not True:
        out.append(f"[security] cookie_secure = {ini.get('security', {}).get('cookie_secure')!r}, not true")
    out += root_path_problems("[server] root_url", ini.get("server", {}).get("root_url"))
    env_names = (set(values.get("env") or {}) | set(values.get("envValueFrom") or {})
                 | set(values.get("envRenderSecret") or {}) | set(env_secret_keys))
    for n in sorted(env_names):
        if re.sub(r"__FILE$", "", str(n).upper()) in GRAFANA_WATCHED_ENV:
            out.append(f"the Grafana env sets {n}, which overrides grafana.ini")
    for key in GRAFANA_UNREAD:
        if values.get(key):
            out.append(f"grafana.{key} is set: check it by hand for an override of root_url, login_cookie_name "
                       "or cookie_secure")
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
        cls.gitea_spec = helmrelease(GITEA, "gitea")
        cls.kps_spec = helmrelease(KPS, "kube-prometheus-stack")
        cls.gitea = cls.gitea_spec["values"]
        cls.grafana = cls.kps_spec["values"]["grafana"]
        cls.grafana_env = env_secret_keys(cls.grafana)

    def test_gitea_cookies_meet_the_host_prefix_rules(self):
        self.assertEqual(gitea_problems(self.gitea), [])

    def test_grafana_cookie_meets_the_host_prefix_rules(self):
        self.assertEqual(grafana_problems(self.grafana, self.grafana_env), [])

    def test_the_grafana_env_secret_is_read(self):
        # The env check above is vacuous if the secret's keys are not found.
        self.assertIn("GF_AUTH_GENERIC_OAUTH_CLIENT_SECRET", self.grafana_env)

    def test_no_values_or_patches_from_outside_these_files(self):
        self.assertEqual(spec_problems("gitea", self.gitea_spec, GITEA_COOKIE_INPUTS)
                         + spec_problems("kube-prometheus-stack", self.kps_spec), [])


class Fixtures(unittest.TestCase):
    """Each check fails on a copy of the real values with one setting moved."""

    @classmethod
    def setUpClass(cls):
        cls.gitea_spec = helmrelease(GITEA, "gitea")
        cls.gitea = cls.gitea_spec["values"]
        cls.grafana = helmrelease(KPS, "kube-prometheus-stack")["values"]["grafana"]

    def gitea_with(self, mutate):
        """mutate gets the HelmRelease's whole values; most cases change only its gitea key."""
        v = copy.deepcopy(self.gitea)
        mutate(v)
        return gitea_problems(v)

    def grafana_with(self, mutate, env=()):
        v = copy.deepcopy(self.grafana)
        mutate(v)
        return grafana_problems(v, list(env))

    def test_gitea(self):
        def env(where, name):
            return lambda v: where(v).append({"name": name, "value": "x"})

        def chart_envs(v):
            return v["gitea"].setdefault("additionalConfigFromEnvs", [])

        def deployment_envs(v):
            return v.setdefault("deployment", {}).setdefault("env", [])

        def session(v):
            return v["gitea"]["config"].setdefault("session", {})

        def security(v):
            return v["gitea"]["config"].setdefault("security", {})

        def server(v):
            return v["gitea"]["config"].setdefault("server", {})

        def config(v):
            return v["gitea"]["config"]

        cases = {
            "the default session name": lambda v: session(v).update(COOKIE_NAME="i_like_gitea"),
            "no session name": lambda v: session(v).pop("COOKIE_NAME", None),
            "a lower-case prefix": lambda v: session(v).update(COOKIE_NAME="__host-i_like_gitea"),
            "the default remember name": lambda v: security(v).pop("COOKIE_REMEMBER_NAME", None),
            "one name for both cookies": lambda v: security(v).update(
                COOKIE_REMEMBER_NAME=session(v).get("COOKIE_NAME")),
            "COOKIE_SECURE left to default": lambda v: session(v).pop("COOKIE_SECURE", None),
            "COOKIE_SECURE as a string": lambda v: session(v).update(COOKIE_SECURE="false"),
            "a session DOMAIN": lambda v: session(v).update(DOMAIN="chifor.me"),
            "a ROOT_URL subpath": lambda v: server(v).update(ROOT_URL="https://git.chifor.me/git/"),
            "an http ROOT_URL": lambda v: server(v).update(ROOT_URL="http://git.chifor.me/"),
            # The chart upper-cases gitea.config's section and key names when it exports them.
            "a lower-case key": lambda v: session(v).update(domain="chifor.me"),
            "an upper-case section": lambda v: config(v).update(SESSION={"DOMAIN": "chifor.me"}),
            "a lower-case key beside the real one": lambda v: session(v).update(cookie_name="i_like_gitea"),
            "an upper-case section beside the real one": lambda v: config(v).update(
                SECURITY={"COOKIE_REMEMBER_NAME": "gitea_incredible"}),
            "a mixed-case section and key": lambda v: config(v).update(
                Server={"root_url": "https://git.chifor.me/git/"}),
            "an env override": env(chart_envs, "GITEA__session__DOMAIN"),
            "an env file override": env(chart_envs, "GITEA__SERVER__ROOT_URL__FILE"),
            "a deployment.env override": env(deployment_envs, "GITEA__session__DOMAIN"),
            "a deployment.env file override": env(deployment_envs, "GITEA__SECURITY__COOKIE_REMEMBER_NAME__FILE"),
            "extra config sources": lambda v: v["gitea"].update(
                additionalConfigSources=[{"secret": {"secretName": "x"}}]),
            "an env source file": lambda v: v["gitea"].update(extraEnvSourceFile="/vault/secrets/gitea"),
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
            "an env file override": lambda v: v.setdefault("env", {}).update(GF_SERVER_ROOT_URL__FILE="/x"),
            "an envValueFrom override": lambda v: v.setdefault("envValueFrom", {}).update(
                GF_AUTH_LOGIN_COOKIE_NAME={"secretKeyRef": {"name": "x", "key": "y"}}),
            "an envRenderSecret override": lambda v: v.setdefault("envRenderSecret", {}).update(
                GF_SERVER_SERVE_FROM_SUB_PATH="true"),
            "other env Secrets": lambda v: v.update(envFromSecrets=[{"name": "x"}]),
            "env ConfigMaps": lambda v: v.update(envFromConfigMaps=[{"name": "x"}]),
            "a command": lambda v: v.update(command=["grafana", "server"]),
            "args": lambda v: v.update(args=["cfg:default.security.cookie_secure=false"]),
        }
        for label, mutate in cases.items():
            with self.subTest(label):
                self.assertNotEqual(self.grafana_with(mutate), [])
        for label, env in (("an override in the env secret", ["GF_SERVER_ROOT_URL"]),
                           ("a file override in the env secret", ["GF_AUTH_LOGIN_COOKIE_NAME__FILE"])):
            with self.subTest(label):
                self.assertNotEqual(self.grafana_with(lambda v: None, env=env), [])

    def test_spec(self):
        for key, value in (("valuesFrom", [{"kind": "Secret", "name": "x"}]),
                           ("postRenderers", [{"kustomize": {"patches": []}}])):
            with self.subTest(key):
                spec = copy.deepcopy(self.gitea_spec)
                spec[key] = value
                self.assertNotEqual(spec_problems("gitea", spec), [])
                self.assertNotEqual(spec_problems("gitea", spec, GITEA_COOKIE_INPUTS), [])

    def test_values_from(self):
        """One more valuesFrom entry beside the real ones; each of these must fail."""
        def entry(**target):
            return {"kind": "Secret", "name": "x", "valuesKey": "v", **target}

        cases = {
            "no targetPath": entry(),
            "an empty targetPath": entry(targetPath=""),
            "a targetPath that is not a string": entry(targetPath=["gitea", "config"]),
            "gitea.config": entry(targetPath="gitea.config"),
            "a section of gitea.config": entry(targetPath="gitea.config.session"),
            "the session cookie name": entry(targetPath="gitea.config.session.COOKIE_NAME"),
            "the remember-me cookie name": entry(targetPath="gitea.config.security.COOKIE_REMEMBER_NAME"),
            "a ConfigMap into gitea.config": {"kind": "ConfigMap", "name": "x", "targetPath": "gitea.config.server"},
            "the whole gitea key, above gitea.config": entry(targetPath="gitea"),
            "an env list of the chart": entry(targetPath="gitea.additionalConfigFromEnvs[0].value"),
            "deployment.env": entry(targetPath="deployment.env[0].value"),
            "extra config sources": entry(targetPath="gitea.additionalConfigSources"),
            "an env source file": entry(targetPath="gitea.extraEnvSourceFile"),
        }
        for label, extra in cases.items():
            with self.subTest(label):
                spec = copy.deepcopy(self.gitea_spec)
                spec["valuesFrom"] = list(spec.get("valuesFrom") or []) + [extra]
                self.assertNotEqual(spec_problems("gitea", spec, GITEA_COOKIE_INPUTS), [])
        with self.subTest("not a list"):
            spec = copy.deepcopy(self.gitea_spec)
            spec["valuesFrom"] = {"kind": "Secret", "name": "x", "targetPath": "gitea.podAnnotations.x"}
            self.assertNotEqual(spec_problems("gitea", spec, GITEA_COOKIE_INPUTS), [])
        with self.subTest("kube-prometheus-stack refuses any valuesFrom"):
            spec = {"valuesFrom": [entry(targetPath="grafana.podAnnotations.x")]}
            self.assertNotEqual(spec_problems("kube-prometheus-stack", spec), [])

    def test_values_from_outside_the_cookie_inputs_passes(self):
        spec = copy.deepcopy(self.gitea_spec)
        self.assertTrue(any(e.get("targetPath") == "gitea.podAnnotations.merge-key"
                            for e in spec.get("valuesFrom") or []), "the merge-key entry is gone; update this test")
        spec["valuesFrom"] = list(spec["valuesFrom"]) + [
            {"kind": "Secret", "name": "x", "valuesKey": "v", "targetPath": "gitea.podAnnotations.other"}]
        self.assertEqual(spec_problems("gitea", spec, GITEA_COOKIE_INPUTS), [])

    def test_target_keys(self):
        self.assertEqual(target_keys("gitea.podAnnotations.merge-key"), ["gitea", "podAnnotations", "merge-key"])
        self.assertEqual(target_keys("deployment.env[0].value"), ["deployment", "env", "0", "value"])
        self.assertEqual(target_keys("a.b\\.c"), ["a", "b.c"])

    def test_the_real_values_pass(self):
        self.assertEqual(self.gitea_with(lambda v: None), [])
        self.assertEqual(self.grafana_with(lambda v: None), [])
        self.assertEqual(spec_problems("gitea", self.gitea_spec, GITEA_COOKIE_INPUTS), [])


if __name__ == "__main__":
    unittest.main()
