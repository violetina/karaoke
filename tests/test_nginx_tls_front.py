"""The host TLS front stays loopback-only, resolves the colour per request, and never ships key material."""
import pathlib, re, unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONF = (ROOT / "deploy/nginx/nginx.conf").read_text()


class NginxFrontTests(unittest.TestCase):
    def test_every_listener_is_loopback_only(self):
        listens = re.findall(r"^\s*listen\s+([^;]+);", CONF, re.M)
        self.assertGreaterEqual(len(listens), 4)
        for l in listens:
            self.assertTrue(l.startswith("127.0.0.1:"), l)

    def test_upstream_is_resolved_per_request_so_a_flip_needs_no_reload(self):
        self.assertIn("resolver 127.0.0.1", CONF)
        self.assertEqual(len(re.findall(r"set \$up http://\w+\.active\.karaoke\.internal:\d+;", CONF)), 3)
        self.assertEqual(len(re.findall(r"proxy_pass \$up;", CONF)), 3)
        self.assertNotRegex(CONF, r"proxy_pass\s+http://")

    def test_only_the_three_names_and_no_key_material_in_git(self):
        self.assertEqual(sorted(re.findall(r"server_name (\S+);", CONF)), ["dash.karaoke.internal", "mq.karaoke.internal", "os.karaoke.internal"])
        for f in (ROOT / "deploy/nginx").iterdir():
            self.assertNotIn("PRIVATE KEY", f.read_text())

    def test_dnsmasq_names_are_outside_the_generated_hosts_file(self):
        d = (ROOT / "deploy/dnsmasq/karaoke-tls.conf").read_text()
        self.assertEqual(re.findall(r"^address=/([^/]+)/127\.0\.0\.1$", d, re.M), ["dash.karaoke.internal", "os.karaoke.internal", "mq.karaoke.internal"])


if __name__ == "__main__":
    unittest.main()
