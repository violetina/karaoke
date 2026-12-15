"""The internal CA is least-privilege: one role, one issue path, server certs for fifteen names, nothing printed."""
import importlib.util, pathlib, re, unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = (ROOT / "scripts/pki_setup.py").read_text()
spec = importlib.util.spec_from_file_location("pki_setup", ROOT / "scripts/pki_setup.py")
pki = importlib.util.module_from_spec(spec); spec.loader.exec_module(pki)


class PolicyAndRoleTests(unittest.TestCase):
    def test_policy_allows_issuing_from_exactly_one_role_and_nothing_else(self):
        paths = re.findall(r'path "([^"]+)"', pki.POLICY_HCL)
        self.assertEqual(paths, ["pki/issue/karaoke-internal"])
        caps = re.findall(r"capabilities = \[([^\]]*)\]", pki.POLICY_HCL)
        self.assertEqual(caps, ['"create", "update"'])
        self.assertNotIn("*", pki.POLICY_HCL)

    def test_role_is_limited_to_server_certs_under_the_internal_roots(self):
        r = pki.ROLE_PARAMS
        self.assertEqual(r["allowed_domains"], ["karaoke.internal", "meemoo-fleet.internal", "violetina-fleet.internal", "flight-control.internal"])
        self.assertTrue(r["allow_subdomains"]); self.assertFalse(r["allow_wildcard_certificates"]); self.assertTrue(r["allow_bare_domains"])
        self.assertTrue(r["server_flag"]); self.assertFalse(r["client_flag"]); self.assertFalse(r["code_signing_flag"])
        self.assertEqual(r["ttl"], r["max_ttl"])

    def test_the_names_cover_the_karaoke_apps_and_the_two_fleet_roots(self):
        self.assertEqual(pki.NAMES, [
            "karaoke.internal",
            "tv.karaoke.internal",
            "mood.karaoke.internal",
            "graph.karaoke.internal",
            "webui.karaoke.internal",
            "flower.karaoke.internal",
            "dash.karaoke.internal",
            "os.karaoke.internal",
            "mq.karaoke.internal",
            "app.karaoke.internal",
            "meemoo-fleet.internal",
            "flight-control.meemoo-fleet.internal",
            "wiki.meemoo-fleet.internal",
            "smith.meemoo-fleet.internal",
            "violetina-fleet.internal",
            "wiki.violetina-fleet.internal",
            "flight-control.internal",
        ])

    def test_renewal_script_issues_the_same_names(self):
        spec = importlib.util.spec_from_file_location("tls_renew", ROOT / "scripts/tls_renew.py")
        tls = importlib.util.module_from_spec(spec); spec.loader.exec_module(tls)
        self.assertEqual(tls.NAMES, pki.NAMES)


class HygieneTests(unittest.TestCase):
    def test_credentials_directory_is_root_only(self):
        self.assertEqual(SRC.count('"install", "-d", "-m", "700", "-o", "root", "-g", "root"'), 1)   # only setup() makes CREDS_DIR private
        self.assertIn('"-m", "600", "-o", "root", "-g", "root"', SRC)

    def test_writing_a_file_never_changes_the_mode_of_an_existing_directory(self):
        body = SRC[SRC.index("def sudo_write"):SRC.index("def root_token")]
        self.assertIn('"mkdir", "-p"', body); self.assertNotIn('"-m", "700"', body.split("NamedTemporaryFile")[0])

    def test_no_secret_is_ever_printed(self):
        for line in SRC.splitlines():
            if "print(" in line:
                self.assertNotRegex(line, r"private_key|secret_id\"\]|client_token|\bt\b\)|\btok\b\)|root_token\(", line)

    def test_root_key_is_generated_inside_openbao(self):
        self.assertIn("root/generate/internal", SRC); self.assertNotIn("root/generate/exported", SRC)


if __name__ == "__main__":
    unittest.main()
