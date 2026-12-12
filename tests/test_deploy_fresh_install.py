"""A fresh install from deploy/ must not recreate the default guest login or an undersized Postgres."""
import pathlib, unittest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent


def docs(p):
    return list(yaml.safe_load_all((ROOT / p).read_text()))


def container(p, deploy):
    d = next(x for x in docs(p) if x and x["kind"] == "Deployment" and x["metadata"]["name"] == deploy)
    return d["spec"]["template"]["spec"]["containers"][0]


class RabbitTests(unittest.TestCase):
    c = container("deploy/k8s/rabbitmq.yaml", "rabbitmq")

    def test_default_user_comes_from_the_secret_not_literals(self):
        env = {e["name"]: e for e in self.c["env"]}
        for var, key in (("RABBITMQ_DEFAULT_USER", "username"), ("RABBITMQ_DEFAULT_PASS", "password")):
            self.assertNotIn("value", env[var], var)
            self.assertEqual(env[var]["valueFrom"]["secretKeyRef"], {"name": "rabbitmq-credentials", "key": key})

    def test_no_guest_anywhere_in_the_deploy_tree(self):
        for f in (ROOT / "deploy").rglob("*.yaml"):
            if "charts" in f.relative_to(ROOT / "deploy").parts:
                continue                                                  # gitignored helm download
            code = "\n".join(l.split("#", 1)[0] for l in f.read_text().lower().splitlines())   # comments may mention it
            self.assertNotRegex(code, r"\bguest\b", str(f))

    def test_the_secret_is_made_by_an_externalsecret_from_the_same_openbao_path(self):
        es = docs("deploy/kustomize/base/external-secrets-store/externalsecret-rabbitmq-broker.yaml")[0]
        self.assertEqual((es["metadata"]["name"], es["metadata"]["namespace"]), ("rabbitmq-credentials", "karaoke"))
        self.assertEqual({d["remoteRef"]["key"] for d in es["spec"]["data"]}, {"karaoke/rabbitmq"})
        self.assertEqual(es["spec"]["secretStoreRef"]["name"], "vault-backend")
        kust = docs("deploy/kustomize/base/external-secrets-store/kustomization.yaml")[0]["resources"]
        self.assertIn("externalsecret-rabbitmq-broker.yaml", kust)


class PostgresTests(unittest.TestCase):
    c = container("deploy/k8s/postgres.yaml", "postgres")

    def test_same_major_version_as_the_live_cluster_and_the_host(self):
        self.assertEqual(self.c["image"], "postgres:18-alpine")           # a 16 server cannot restore the 18 dumps

    def test_max_connections_is_raised_and_memory_fits_it(self):
        args = self.c["args"]
        self.assertEqual(args[:1], ["-c"])
        n = int(next(a for a in args if a.startswith("max_connections=")).split("=")[1])
        self.assertGreaterEqual(n, 200)
        mem = self.c["resources"]["limits"]["memory"]
        self.assertEqual(mem, "2Gi")                                       # ~3-8 MB per backend + shared buffers

    def test_overlay_pin_agrees_with_the_base_image(self):
        k = docs("deploy/kustomize/base/karaoke/kustomization.yaml")[0]
        pin = next(i for i in k["images"] if i["name"] == "postgres")["newTag"]
        self.assertEqual("postgres:" + pin, self.c["image"])


if __name__ == "__main__":
    unittest.main()
