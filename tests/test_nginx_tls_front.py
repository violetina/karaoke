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
        self.assertEqual(len(re.findall(r"set \$\w+\s+http://\w+\.active\.karaoke\.internal:\d+;", CONF)), 4)
        # always a variable (never resolved once at start); the only literal upstream is the fixed loopback flight-control app
        self.assertEqual(re.findall(r"proxy_pass\s+(http://[^;]+);", CONF), ["http://127.0.0.1:8910/"])

    def test_only_the_three_names_and_no_key_material_in_git(self):
        self.assertEqual(sorted(re.findall(r"server_name (\S+);", CONF)), ["app.karaoke.internal", "dash.karaoke.internal", "mq.karaoke.internal", "os.karaoke.internal"])
        for f in (ROOT / "deploy/nginx").iterdir():
            self.assertNotIn("PRIVATE KEY", f.read_text())

    def test_dnsmasq_names_are_outside_the_generated_hosts_file(self):
        d = (ROOT / "deploy/dnsmasq/karaoke-tls.conf").read_text()
        self.assertEqual(re.findall(r"^address=/([^/]+)/127\.0\.0\.1$", d, re.M), ["dash.karaoke.internal", "os.karaoke.internal", "mq.karaoke.internal", "app.karaoke.internal"])

    def test_app_host_routes_the_three_paths_and_strips_the_prefix(self):
        self.assertIn("rewrite ^/search/(.*)$ /$1 break;", CONF)
        self.assertIn("return 302 https://dash.karaoke.internal/;", CONF)       # /kibana is a redirect, not a base path
        self.assertIn("proxy_buffering off;", CONF)              # SSE of the karaoke dashboard
        self.assertNotIn("/mq/", CONF); self.assertNotIn("/tasks", CONF)


if __name__ == "__main__":
    unittest.main()


class DocsSitesTests(unittest.TestCase):
    def _block(self, prefix):
        a = CONF.index(f"location /{prefix}/ {{"); return CONF[a:CONF.index("}", a)]

    def test_violetina_needs_a_login_and_karaoke_does_not(self):
        v, k = self._block("docs-violetina"), self._block("docs-karaoke")
        self.assertIn("auth_basic ", v); self.assertIn("auth_basic_user_file /etc/nginx/htpasswd-docs-violetina;", v)
        self.assertNotIn("auth_basic", k)

    def test_sites_are_static_files_under_srv_docs_named_like_their_prefix(self):
        for s in ("docs-karaoke", "docs-violetina"):
            b = self._block(s); self.assertIn("root /srv/docs;", b); self.assertIn("try_files $uri $uri.html $uri/index.html =404;", b)

    def test_the_personal_site_does_not_publish_the_other_domains(self):
        cfg = (ROOT / "deploy/docs-sites/violetina/quartz.config.yaml").read_text()
        self.assertRegex(cfg, r"(?m)^    - fleet-wiki\b"); self.assertRegex(cfg, r"(?m)^    - outbox\b")
        for s in ("karaoke", "violetina"):
            self.assertIn(f"baseUrl: app.karaoke.internal/docs-{s}", (ROOT / f"deploy/docs-sites/{s}/quartz.config.yaml").read_text())


class VaultRedirectTests(unittest.TestCase):
    def test_vault_is_a_redirect_to_the_loopback_ui_and_never_a_proxy(self):
        self.assertIn("location ~ ^/vault(/.*)?$ { return 302 http://127.0.0.1:8200/ui/; }", CONF)
        self.assertNotIn("8200;", CONF.replace("http://127.0.0.1:8200/ui/;", ""))   # no set/proxy_pass towards the OpenBao API


class FlightControlTests(unittest.TestCase):
    def test_flight_control_is_behind_the_same_login_as_the_personal_wiki(self):
        a = CONF.index("location /flight-control/ {"); b = CONF[a:CONF.index("}", a)]
        self.assertIn("auth_basic_user_file /etc/nginx/htpasswd-docs-violetina;", b)
        self.assertIn("proxy_pass http://127.0.0.1:8910/;", b)
