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
        # Unix sockets (flight-control's public.sock) and the $smith/$up variables are fine; only literal remote HTTP upstreams are not.
        self.assertIsNone(re.search(r"proxy_pass\s+http://(?!127\.0\.0\.1|unix:)", CONF))

    def test_only_the_fifteen_known_names_and_no_key_material_in_git(self):
        names = re.findall(r"server_name (\S+);", CONF)
        self.assertEqual(sorted(set(names)), sorted([
            "app.karaoke.internal",
            "dash.karaoke.internal",
            "flight-control.internal",
            "flight-control.meemoo-fleet.internal",
            "flower.karaoke.internal",
            "graph.karaoke.internal",
            "karaoke.internal",
            "meemoo-fleet.internal",
            "mood.karaoke.internal",
            "mq.karaoke.internal",
            "os.karaoke.internal",
            "smith.meemoo-fleet.internal",
            "tv.karaoke.internal",
            "violetina-fleet.internal",
            "wiki.meemoo-fleet.internal",
            "wiki.violetina-fleet.internal",
            "webui.karaoke.internal",
        ]))
        # Ten HTTPS app blocks + seven HTTPS hub/wiki blocks + two loopback-only hub pages.
        self.assertEqual(len(names), 19)
        for f in (ROOT / "deploy/nginx").iterdir():
            self.assertNotIn("PRIVATE KEY", f.read_text())

    def test_dnsmasq_names_are_outside_the_generated_hosts_file(self):
        d = (ROOT / "deploy/dnsmasq/karaoke-tls.conf").read_text()
        self.assertEqual(sorted(re.findall(r"^address=/([^/]+)/127\.0\.0\.1$", d, re.M)), sorted([
            "app.karaoke.internal",
            "dash.karaoke.internal",
            "flight-control.internal",
            "flight-control.meemoo-fleet.internal",
            "flower.karaoke.internal",
            "graph.karaoke.internal",
            "karaoke.internal",
            "meemoo-fleet.internal",
            "mood.karaoke.internal",
            "mq.karaoke.internal",
            "os.karaoke.internal",
            "smith.meemoo-fleet.internal",
            "tv.karaoke.internal",
            "violetina-fleet.internal",
            "wiki.meemoo-fleet.internal",
            "wiki.violetina-fleet.internal",
            "webui.karaoke.internal",
        ]))

    def test_app_host_routes_the_three_paths_and_strips_the_prefix(self):
        self.assertIn("rewrite ^/search/(.*)$ /$1 break;", CONF)
        self.assertIn("return 302 https://dash.karaoke.internal/;", CONF)       # /kibana is a redirect, not a base path
        self.assertIn("proxy_buffering off;", CONF)              # SSE of the karaoke dashboard
        self.assertNotIn("/mq/", CONF); self.assertNotIn("/tasks", CONF)


if __name__ == "__main__":
    unittest.main()


class DocsSitesTests(unittest.TestCase):
    def _server_block(self, name):
        a = CONF.index(f"server_name {name};")
        start = CONF.rfind("server {", 0, a)
        depth = 0
        for i in range(start, len(CONF)):
            if CONF[i] == "{":
                depth += 1
            elif CONF[i] == "}":
                depth -= 1
                if depth == 0:
                    return CONF[start:i + 1]
        raise AssertionError(f"unclosed server block for {name}")

    def _location_block(self, prefix):
        a = CONF.index(f"location /{prefix}/ {{")
        b = CONF.find("location ", a + 1)
        return CONF[a:b] if b != -1 else CONF[a:]

    def test_violetina_needs_a_login_and_karaoke_does_not(self):
        wiki = self._server_block("wiki.violetina-fleet.internal")
        self.assertIn("auth_basic ", wiki)
        self.assertIn("auth_basic_user_file /etc/nginx/htpasswd-docs-violetina;", wiki)
        self.assertIn("root /srv/docs/docs-violetina;", wiki)
        legacy = self._location_block("docs-violetina")
        self.assertIn("rewrite ^/docs-violetina/(.*)$ https://wiki.violetina-fleet.internal/$1 permanent;", legacy)
        karaoke = self._location_block("docs-karaoke")
        self.assertNotIn("auth_basic", karaoke)

    def test_sites_are_static_files_under_srv_docs_named_like_their_prefix(self):
        wiki = self._server_block("wiki.violetina-fleet.internal")
        self.assertIn("root /srv/docs/docs-violetina;", wiki)
        self.assertIn("try_files $uri $uri.html $uri/index.html =404;", wiki)
        m_wiki = self._server_block("wiki.meemoo-fleet.internal")
        self.assertIn("root /srv/docs/docs-meemoo;", m_wiki)
        self.assertIn("try_files $uri $uri.html $uri/index.html =404;", m_wiki)
        karaoke = self._location_block("docs-karaoke")
        self.assertIn("root /srv/docs;", karaoke)
        self.assertIn("try_files $uri $uri.html $uri/index.html =404;", karaoke)

    def test_the_personal_site_does_not_publish_the_other_domains(self):
        cfg = (ROOT / "deploy/docs-sites/violetina/quartz.config.yaml").read_text()
        self.assertRegex(cfg, r"(?m)^    - fleet-wiki\b"); self.assertRegex(cfg, r"(?m)^    - outbox\b")
        self.assertIn("baseUrl: app.karaoke.internal/docs-karaoke", (ROOT / "deploy/docs-sites/karaoke/quartz.config.yaml").read_text())
        self.assertIn("baseUrl: wiki.violetina-fleet.internal", (ROOT / "deploy/docs-sites/violetina/quartz.config.yaml").read_text())
        self.assertIn("baseUrl: wiki.meemoo-fleet.internal", (ROOT / "deploy/docs-sites/meemoo/quartz.config.yaml").read_text())
        self.assertIn("baseUrl: flight-control.internal/wiki", (ROOT / "deploy/docs-sites/flight-control/quartz.config.yaml").read_text())


class VaultRedirectTests(unittest.TestCase):
    def test_vault_is_a_redirect_to_the_loopback_ui_and_never_a_proxy(self):
        self.assertIn("location ~ ^/vault(/.*)?$ { return 302 http://127.0.0.1:8200/ui/; }", CONF)
        self.assertNotIn("8200;", CONF.replace("http://127.0.0.1:8200/ui/;", ""))   # no set/proxy_pass towards the OpenBao API
