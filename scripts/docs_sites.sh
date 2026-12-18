#!/usr/bin/env bash
# Build and publish the two static doc sites served by the host nginx (one Quartz project folder per site, each with its OWN
# quartz.config.yaml kept in git: deploy/docs-sites/<site>/):
#   karaoke   -> https://app.karaoke.internal/docs-karaoke/   content: ~/wiki-web/content (karaoke docs, filled by `make wiki-build`)
#   violetina -> https://app.karaoke.internal/docs-violetina/ content: ~/wiki (behind basic auth; fleet-wiki and outbox are ignored)
# usage: scripts/docs_sites.sh [karaoke|violetina|all]      (default all)   builds, then publishes to /srv/docs/docs-<site>/
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
BASE="${WIKI_SITES:-$HOME/wiki-sites}"; ENGINE="${QUARTZ_ENGINE:-$HOME/wiki-web}"
declare -A CONTENT=(
  [karaoke]="$HOME/wiki-web/content"
  [violetina]="$HOME/wiki"
  [meemoo]="/srv/wiki/meemoo"
  [flight-control]="$HOME/projects/agent-flight-control/docs"
)
# Pre-flight: parse every page's frontmatter with gray-matter — the SAME library Quartz uses — so the
# gate's verdict always matches the build. One invalid block crashes the whole Quartz build with a
# cryptic stack trace and no filename (and then the site silently stops updating), so fail fast here
# naming the exact file. Missing frontmatter is fine; dot-dirs (e.g. .staging) and node_modules skipped.
lint_frontmatter() {
  NODE_PATH="$ENGINE/node_modules" node -e '
const fs=require("fs"), path=require("path"), gm=require("gray-matter");
const bad=[];
const walk=(d)=>{ for(const e of fs.readdirSync(d,{withFileTypes:true})){
  if(e.name.startsWith(".")||e.name==="node_modules") continue;
  const p=path.join(d,e.name);
  if(e.isDirectory()) walk(p);
  else if(e.name.endsWith(".md")){ try{ gm(fs.readFileSync(p,"utf8")); }
    catch(err){ bad.push([p, String(err.message).split("\n")[0]]); } }
}};
walk(process.argv[1]);
if(bad.length){ process.stderr.write("frontmatter lint FAILED — not building (these would crash Quartz):\n");
  for(const [p,m] of bad) process.stderr.write("  \u2716 "+p+"\n      "+m+"\n");
  process.exit(1); }
' "$1"
}
build() {
  local s="$1" d="$BASE/$1"
  lint_frontmatter "${CONTENT[$s]}"
  mkdir -p "$d"
  rsync -a --delete --exclude node_modules --exclude content --exclude public --exclude .git --exclude '*.bak*' \
        --exclude tsconfig.tsbuildinfo --exclude quartz.config.yaml "$ENGINE"/ "$d"/
  ln -sfn "$ENGINE/node_modules" "$d/node_modules"; ln -sfn "${CONTENT[$s]}" "$d/content"
  cp "$HERE/deploy/docs-sites/$s/quartz.config.yaml" "$d/quartz.config.yaml"
  (cd "$d" && rm -rf public && npx quartz build -d content -o public 2>&1 | tail -2)
  [ -s "$d/public/index.html" ] || { echo "build of $s produced no index.html: not publishing" >&2; exit 1; }
  sudo /usr/local/sbin/docs-publish "$s"   # root publish via fixed, allowlisted wrapper (NOPASSWD-able for the auto-publish timer)
  echo "published $s: $(find "$d/public" -name '*.html' | wc -l) pages -> /srv/docs/docs-$s"
}
case "${1:-all}" in
  all) build karaoke; build violetina; build meemoo; build flight-control;;
  karaoke|violetina|meemoo|flight-control) build "$1";;
  *) echo "usage: $0 [karaoke|violetina|meemoo|flight-control|all]" >&2; exit 2;;
esac
