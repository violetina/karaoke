"""ESO wiring: same store name as the platform clusters, scoped, read-only AppRole, nothing secret in git."""
import pathlib, re, unittest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
K = ROOT / "deploy/kustomize"


def load(p):
    return list(yaml.safe_load_all((ROOT / p).read_text()))


class StoreTests(unittest.TestCase):
    store = load("deploy/kustomize/base/external-secrets-store/clustersecretstore.yaml")[0]

    def test_same_name_and_kind_as_the_platform_store(self):
        self.assertEqual((self.store["apiVersion"], self.store["kind"], self.store["metadata"]["name"]),
                         ("external-secrets.io/v1", "ClusterSecretStore", "vault-backend"))

    def test_points_at_the_local_openbao_over_the_docker_bridge_kv_v2(self):
        v = self.store["spec"]["provider"]["vault"]
        self.assertEqual((v["server"], v["path"], v["version"]), ("http://172.30.0.1:8200", "kv-work", "v2"))

    def test_scoped_to_listed_namespaces_unlike_the_unscoped_platform_store(self):
        conds = self.store["spec"]["conditions"]
        self.assertEqual(conds, [{"namespaces": ["argo-events", "karaoke", "obot"]}])

    def test_approle_credentials_are_references_not_values(self):
        a = self.store["spec"]["provider"]["vault"]["auth"]["appRole"]
        self.assertEqual(a["roleRef"]["name"], "vault-approle-eso"); self.assertEqual(a["secretRef"]["name"], "vault-approle-eso")
        self.assertNotIn("roleId", a)          # literal role id would be a value in git


class ExternalSecretTests(unittest.TestCase):
    es = load("deploy/kustomize/base/external-secrets-store/externalsecret-rabbitmq.yaml")[0]

    def test_pulls_the_broker_login_from_the_karaoke_path_via_vault_backend(self):
        s = self.es["spec"]
        self.assertEqual(s["secretStoreRef"], {"name": "vault-backend", "kind": "ClusterSecretStore"})
        self.assertEqual(s["target"]["name"], "rabbitmq-secret")                    # the name the eventsource already uses
        self.assertEqual({d["secretKey"]: (d["remoteRef"]["key"], d["remoteRef"]["property"]) for d in s["data"]},
                         {"username": ("karaoke/rabbitmq", "username"), "password": ("karaoke/rabbitmq", "password")})
        self.assertEqual(self.es["metadata"]["namespace"], "argo-events")          # must be in the store's allowed namespaces

    def test_eventsource_reads_the_same_secret_name(self):
        text = (ROOT / "deploy/k8s/argo-events/amqp-celery-eventsource.yaml").read_text()
        self.assertGreaterEqual(text.count("name: rabbitmq-secret"), 2)


class WiringTests(unittest.TestCase):
    def test_chart_is_pinned_and_from_the_official_repo(self):
        k = load("deploy/kustomize/base/external-secrets/kustomization.yaml")[0]["helmCharts"][0]
        self.assertEqual(k["repo"], "https://charts.external-secrets.io")
        self.assertRegex(k["version"], r"^\d+\.\d+\.\d+$")

    def test_green_overlay_and_argo_apps_exist_and_chart_comes_before_store(self):
        ov = load("deploy/kustomize/overlays/green/kustomization.yaml")[0]["resources"]
        self.assertLess(ov.index("external-secrets"), ov.index("external-secrets-store"))
        apps = {d["metadata"]["name"]: d["spec"]["source"]["path"] for d in load("deploy/argocd/apps/green/apps.yaml")}
        self.assertEqual(apps["external-secrets-green"], "deploy/kustomize/overlays/green/external-secrets")
        self.assertEqual(apps["external-secrets-store-green"], "deploy/kustomize/overlays/green/external-secrets-store")
        for d in ("external-secrets", "external-secrets-store"):
            self.assertTrue((K / "overlays/green" / d / "kustomization.yaml").exists())

    def test_no_credential_values_in_the_new_manifests(self):
        files = [f for d in ("base/external-secrets", "base/external-secrets-store") for f in (K / d).rglob("*.yaml")
                 if "charts" not in f.relative_to(K).parts]                 # ./charts is the gitignored helm download
        self.assertGreaterEqual(len(files), 5)
        for f in files:
            text = f.read_text()
            self.assertNotRegex(text, r"\b(hvs|hvb)\.[A-Za-z0-9_-]{20,}", f.name)            # OpenBao token shapes
            self.assertNotRegex(text, r"(?i)^\s*(password|secret[-_]?id|role[-_]?id|token)\s*:\s*\S+", f.name)

    def test_bootstrap_target_reads_files_outside_git_and_is_phony(self):
        mk = (ROOT / "Makefile").read_text()
        self.assertIn("eso-bootstrap: ##", mk); self.assertRegex(mk, r"(?s)\.PHONY:.*?eso-bootstrap")
        self.assertIn("--from-file=role-id=", mk); self.assertNotRegex(mk, r"--from-literal=(role|secret)-id")


if __name__ == "__main__":
    unittest.main()
