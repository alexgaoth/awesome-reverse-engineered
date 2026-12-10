#!/usr/bin/env python3
"""Find new reverse-engineering projects on GitHub and queue them for review.

Runs a fixed set of GitHub repository searches limited to repos created in the
last WINDOW days with at least FLOOR stars. Drops repos that are already in
data/entries.json, were removed (data/removed.json), were proposed before
(data/discover-seen.json), are forks or archived, or match the scope filter
(the README's "Left out on purpose" list), and sets aside AI tools that
"reverse engineer any video" (OFF_TOPIC). The rest are ranked by stars (outside
games, repos a specific query found come first), and at most CAP are taken, at most half of
them game projects while others wait. They are appended to data/entries.json
with a category guessed from the most similar existing entries, and their URLs
are recorded in data/discover-seen.json, so a rejected candidate is not
proposed again. Scope-filtered and off-topic repos are not recorded: they are
listed in the summary only. Candidates that do not fit under CAP are not
recorded either, so they come back on the next run.

The weekly workflow (.github/workflows/discover.yml) opens a PR with the
result. A maintainer deletes the rows they reject and merges. Nothing is
merged automatically.

Needs GITHUB_TOKEN (or GH_TOKEN). Writes discover-summary.md (the PR body),
also to $GITHUB_STEP_SUMMARY when set, and prints it.

Usage: python3 scripts/discover.py [--window DAYS] [--floor STARS] [--cap N] [--dry-run] [--cache FILE]
"""
import argparse, collections, datetime, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "entries.json")
REMOVED = os.path.join(ROOT, "data", "removed.json")
SEEN = os.path.join(ROOT, "data", "discover-seen.json")
SELF = "github.com/alexgaoth/awesome-reverse-engineered"
GAMES = "Game Decompilations & Reimplementations"
GAME_SHARE = 0.5  # game ports and recomps outnumber everything else: keep half the slots for the rest
SUMMARY = os.path.join(ROOT, "discover-summary.md")
TODAY = datetime.date.today().isoformat()

# Searches. The summary credits each candidate to the first SPECIFIC query that found it, else the first one.
QUERIES = [
    "topic:reverse-engineering", "topic:reverse-engineered", "topic:protocol-reverse-engineering",
    "topic:decompilation", "topic:decomp", "topic:matching-decompilation",
    "topic:static-recompilation", "topic:recompilation", "topic:recomp",
    "topic:reimplementation", "topic:source-port",
    "topic:unofficial-api", "topic:private-api", "topic:undocumented-api", "topic:interoperability",
    '"reverse engineered" in:description', '"reverse engineering" in:description',
    "decompilation in:description", "decomp in:description",
    "recompilation in:description", "reimplementation in:description",
    '"unofficial api" in:description', '"undocumented api" in:description', '"private api" in:description',
    '"unofficial client" in:description', '"local control" in:description',
    '"cloud-free" in:description', '"server emulator" in:description', '"private server" in:description',
]
# Queries whose hits are almost always interoperability work. Broad ones ("reverse engineering", "recompilation")
# also catch AI tools and products that use the words loosely, so repos a specific query found are proposed first.
# ("clean-room" is not searched at all: on 2026-12-10 it found mostly SaaS clones and AI tools.)
SPECIFIC = {"topic:reverse-engineered", "topic:protocol-reverse-engineering", "topic:decomp", "topic:matching-decompilation",
            "topic:source-port", "topic:unofficial-api", "topic:private-api", "topic:undocumented-api",
            "topic:interoperability", "decomp in:description", '"unofficial api" in:description',
            '"undocumented api" in:description', '"private api" in:description', '"unofficial client" in:description',
            '"local control" in:description', '"server emulator" in:description',
            '"private server" in:description'}

# The README's "Left out on purpose" list: exploits and jailbreaks, security or certificate-pinning
# bypasses, decryption tools, cheats, DRM or paywall removal, CAPTCHA solvers, account bots and
# credential tools. Same terms as the research pipeline's filter, plus malware and CTF material.
SCOPE_DROP = re.compile(
    r"jailbreak|exploit|\bpwn|\broot(s|ing|ed)?\b|root access|bypass|unpinning|ssl.?pinning|cert(ificate)?.?pinning|"
    r"captcha|seed.?key|security access|\bcrack|keygen|free.?trial|machine.?id|\bspoof|decrypt|anti.?crawler|"
    r"\bcheat|aimbot|wallhack|triggerbot|\bdrm\b|paywall|premium.?unlock|region.?unlock|\bunlocker\b|license.?key|activation|"
    r"\bkms\b|account.?(gen|generator|creator|checker)|auto.?regist|mass.?(dm|report|follow)|credential|password|stealer|"
    r"token.?grab|keylog|malware|ransomware|\brat\b|phishing|\bctf\b|crackme|write.?ups?\b", re.I)

# Not a policy exclusion, but almost never an interoperability project: AI tools that "reverse engineer
# any video / website / marketing funnel". Listed in the summary, not proposed, not recorded.
OFF_TOPIC = re.compile(r"reverse[- ]?engineer(s|ed|ing)?\s+(any|anything|every|everything)\b|\bmarketing\b", re.I)

STOP = set("a an and the of for to in on with by from as at is it its or your you our this that into via using use "
           "based open source opensource project projects tool tools library app apps new native unofficial official "
           "github api client game games written support supports work works full".split())


def norm(u):
    return re.sub(r"^https?://(www\.)?", "", u.strip().rstrip("/").lower())


def tokens(*parts):
    words = []
    for p in parts:
        p = re.sub(r"([a-z])([A-Z])", r"\1 \2", p or "")
        words += re.findall(r"[a-z0-9][a-z0-9+#.]*", p.lower().replace("-", " ").replace("_", " "))
    return {w.strip(".") for w in words if len(w) > 1 and w not in STOP}


def search(q, token, max_pages=10):
    """Yields repo items for one search query, highest stars first, up to 1,000 results."""
    for page in range(1, max_pages + 1):
        url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
            {"q": q, "sort": "stars", "order": "desc", "per_page": 100, "page": page})
        for attempt in range(6):
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}",
                                                       "Accept": "application/vnd.github+json",
                                                       "User-Agent": "awesome-reverse-engineered-discover"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    resp = json.load(r)
                    remaining = int(r.headers.get("X-RateLimit-Remaining") or 1)
                    reset = int(r.headers.get("X-RateLimit-Reset") or 0)
                break
            except urllib.error.HTTPError as ex:
                if ex.code in (403, 429, 502, 503):
                    wait = ex.headers.get("Retry-After")
                    if not wait and ex.headers.get("X-RateLimit-Reset"):
                        wait = max(1, int(ex.headers["X-RateLimit-Reset"]) - int(time.time()) + 1)
                    time.sleep(min(int(wait or 30 * (attempt + 1)), 120))
                    continue
                if ex.code == 422:  # query rejected or past the 1,000-result limit
                    return
                raise
            except urllib.error.URLError:
                time.sleep(15 * (attempt + 1))
        else:
            raise RuntimeError(f"search failed after retries: {q}")
        items = resp.get("items") or []
        yield from items
        if remaining <= 1:
            time.sleep(max(1, reset - int(time.time()) + 1))
        else:
            time.sleep(2.1)  # the search API allows 30 requests a minute
        if len(items) < 100:
            return


class Guesser:
    """Guesses category and subcategory from the existing entries most similar to a candidate."""

    def __init__(self, entries, k=15):
        self.k, self.docs, self.inv = k, [], collections.defaultdict(list)
        for e in entries:
            name = e["url"].rstrip("/").rsplit("/", 1)[-1]
            t = tokens(e["name"], name, e.get("desc", ""), " ".join(e.get("topics") or []))
            self.docs.append((e["category"], e["subcategory"]))
            for w in t:
                self.inv[w].append(len(self.docs) - 1)
        n = len(self.docs)
        self.idf = {w: math.log(n / len(ix)) for w, ix in self.inv.items()}

    def guess(self, name, desc, topics):
        text = f"{name} {desc} {' '.join(topics)}"
        only = "Collections & Awesome Lists" if re.search(r"\bawesome\b", name, re.I) else None
        score = collections.Counter()
        for w in tokens(name, desc, " ".join(topics)):
            if w in self.inv and len(self.inv[w]) < len(self.docs) / 4:
                for i in self.inv[w]:
                    if not only or self.docs[i][0] == only:
                        score[i] += self.idf[w]
        votes = collections.Counter()
        for i, s in score.most_common(self.k):
            votes[self.docs[i]] += s
        if not votes:
            return ("RE Tooling", "Other")
        cat, sub = votes.most_common(1)[0][0]
        # Neighbours that share the game's title pull ports and recomps into the matching-decompilation lists.
        if sub.startswith("Matching Decompilations") and not re.search(r"decomp|disassembl|matching", text, re.I) \
                and re.search(r"recomp|\bport", text, re.I):
            sub = "Static Recompilations & PC Ports"
        return cat, sub


def clean_desc(d, limit=200):
    d = re.sub(r"\s+", " ", (d or "")).strip()
    if len(d) > limit:
        d = d[:limit].rsplit(" ", 1)[0].rstrip(",;:-–—") + "…"
    return d


def md(s):
    return (s or "").replace("|", "\\|").replace("\n", " ")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--window", type=int, default=60, help="only repos created in the last N days (default 60)")
    ap.add_argument("--floor", type=int, default=10, help="only repos with at least N stars (default 10)")
    ap.add_argument("--cap", type=int, default=40, help="propose at most N candidates per run (default 40)")
    ap.add_argument("--dry-run", action="store_true", help="print the summary, write nothing")
    ap.add_argument("--cache", help="testing: reuse the search results saved in this file (written on the first run)")
    a = ap.parse_args()
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("error: set GITHUB_TOKEN")

    entries = json.load(open(DATA))
    removed = json.load(open(REMOVED)) if os.path.exists(REMOVED) else []
    seen = json.load(open(SEEN)) if os.path.exists(SEEN) else {}
    indexed = {norm(e["url"]) for e in entries} | {SELF}
    gone = {norm(r["url"]) for r in removed}
    seen_n = {norm(u) for u in seen}
    since = (datetime.date.today() - datetime.timedelta(days=a.window)).isoformat()

    found, hits = {}, collections.defaultdict(list)
    if a.cache and os.path.exists(a.cache):
        found, hits = json.load(open(a.cache))
        hits = {k: [q for q in v if q in QUERIES] for k, v in hits.items()}  # queries removed since the cache was made
        found = {k: it for k, it in found.items() if hits[k]}
    else:
        for q in QUERIES:
            n = 0
            for it in search(f"{q} created:>={since} stars:>={a.floor}", token):
                k = norm(it["html_url"])
                n += 1
                found.setdefault(k, it)
                hits[k].append(q)
            print(f"{n:5d}  {q}", file=sys.stderr)
        if a.cache:
            json.dump([found, hits], open(a.cache, "w"))

    def found_by(k):  # the query to show: the first specific one, else the first
        return next((q for q in hits[k] if q in SPECIFIC), hits[k][0])

    def rank(it):  # highest stars first; outside games, repos a specific query found come before the rest
        k = norm(it["html_url"])
        broad = guess[k][0] != GAMES and not any(q in SPECIFIC for q in hits[k])
        return (broad, -it["stargazers_count"], it["full_name"].lower())

    drops = collections.Counter()
    excluded, offtopic, cands = [], [], []
    for k, it in found.items():
        text = " ".join([it["name"], it.get("description") or "", " ".join(it.get("topics") or [])])
        if k in indexed:
            drops["already in the index"] += 1
        elif k in gone:
            drops["removed earlier"] += 1
        elif k in seen_n:
            drops["proposed before"] += 1
        elif it.get("fork"):
            drops["fork"] += 1
        elif it.get("archived"):
            drops["archived"] += 1
        elif SCOPE_DROP.search(text):
            drops["scope filter"] += 1
            excluded.append((it, SCOPE_DROP.search(text).group(0)))
        elif OFF_TOPIC.search(text):
            drops["probably off-topic"] += 1
            offtopic.append((it, OFF_TOPIC.search(text).group(0)))
        else:
            cands.append(it)
    guesser = Guesser(entries)
    guess = {norm(it["html_url"]): guesser.guess(it["name"], it.get("description") or "", it.get("topics") or [])
             for it in cands}
    # Highest stars first (outside games, specific-query hits first), with at most GAME_SHARE of the slots for game
    # projects while others are waiting.
    cands.sort(key=rank)
    games = [it for it in cands if guess[norm(it["html_url"])][0] == GAMES]
    other = [it for it in cands if guess[norm(it["html_url"])][0] != GAMES]
    n_other = min(len(other), a.cap - min(len(games), int(a.cap * GAME_SHARE)))
    pick = {id(it) for it in other[:n_other] + games[:a.cap - n_other]}
    proposed = [it for it in cands if id(it) in pick]
    deferred = len(cands) - len(proposed)

    new = []
    for it in proposed:
        cat, sub = guess[norm(it["html_url"])]
        new.append({"name": it["name"], "url": it["html_url"], "desc": clean_desc(it.get("description")),
                    "category": cat, "subcategory": sub, "stars": it["stargazers_count"],
                    "archived": it["archived"], "pushed": (it.get("pushed_at") or "")[:10],
                    "lang": it.get("language") or "", "license": (it.get("license") or {}).get("spdx_id") or "",
                    "topics": (it.get("topics") or [])[:6], "added": TODAY})

    L = [f"## New projects found {TODAY}", "",
         f"Repos created since {since} with at least {a.floor} stars, from {len(QUERIES)} GitHub searches "
         f"([`scripts/discover.py`](scripts/discover.py)).", "",
         f"- Found: {len(found):,} repos.",
         "- Dropped: " + (", ".join(f"{n:,} {r}" for r, n in drops.most_common()) or "none") + ".",
         "- Proposed here: none." if not new else
         f"- Proposed here: {len(new)}, highest stars first (outside games, repos that a specific query such as "
         f"\"unofficial client\" or \"local control\" found come first); at most {a.cap} per run and at most "
         f"{int(a.cap * GAME_SHARE)} game projects while others wait." +
         (f" Another {deferred:,} did not fit; they come back on later runs until they are {a.window} days old."
          if deferred else ""), ""]
    if new:
        L += ["### How to review", "",
              "1. Delete the rows you reject from `data/entries.json`. Leave `data/discover-seen.json` as it is, so "
              "rejected repos are not proposed again.",
              "2. Fix names, descriptions and categories as needed. The category is a guess from the most similar "
              "entries already in the index.",
              "3. Merge. The nightly refresh re-renders the README, category pages and the site.", "",
              "Closing this PR without merging means \"not reviewed\": the same repos come back next week.", "",
              "| # | Repo | Description | ★ | Created | Guessed category › subcategory | Found by |",
              "|--:|---|---|--:|---|---|---|"]
        byurl = {norm(it["html_url"]): it for it in proposed}
        for i, e in enumerate(new, 1):
            it = byurl[norm(e["url"])]
            L.append(f"| {i} | [{md(it['full_name'])}]({e['url']}) | {md(e['desc']) or '*(no description)*'} | "
                     f"{e['stars']:,} | {it['created_at'][:10]} | {md(e['category'])} › {md(e['subcategory'])} | "
                     f"`{md(found_by(norm(e['url'])))}` |")
        L.append("")
    if excluded:
        excluded.sort(key=lambda x: -x[0]["stargazers_count"])
        L += [f"<details><summary>Left out by the scope filter ({len(excluded)}); not recorded, so a policy change can "
              "revisit them</summary>", "", "| Repo | ★ | Matched | Description |", "|---|--:|---|---|"]
        L += [f"| [{md(it['full_name'])}]({it['html_url']}) | {it['stargazers_count']:,} | `{md(m)}` | "
              f"{md(clean_desc(it.get('description'), 120))} |" for it, m in excluded[:80]]
        if len(excluded) > 80:
            L.append(f"| …and {len(excluded) - 80} more | | | |")
        L += ["", "</details>", ""]
    if offtopic:
        offtopic.sort(key=lambda x: -x[0]["stargazers_count"])
        L += [f"<details><summary>Probably off-topic ({len(offtopic)}): AI tools that \"reverse engineer any\" video, "
              "site or funnel; not proposed, not recorded</summary>", "", "| Repo | ★ | Description |", "|---|--:|---|"]
        L += [f"| [{md(it['full_name'])}]({it['html_url']}) | {it['stargazers_count']:,} | "
              f"{md(clean_desc(it.get('description'), 120))} |" for it, m in offtopic[:40]]
        L += ["", "</details>", ""]
    summary = "\n".join(L) + "\n"
    print(summary)
    if a.dry_run:
        return
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(summary)
    if os.environ.get("GITHUB_OUTPUT"):
        open(os.environ["GITHUB_OUTPUT"], "a").write(f"proposed={len(new)}\n")
    open(SUMMARY, "w").write(summary)
    if not new:
        return
    entries += new
    json.dump(entries, open(DATA, "w"), indent=1, ensure_ascii=False)
    open(DATA, "a").write("\n")
    seen.update({e["url"]: TODAY for e in new})
    json.dump(dict(sorted(seen.items(), key=lambda kv: kv[0].lower())), open(SEEN, "w"), indent=1, ensure_ascii=False)
    open(SEEN, "a").write("\n")


if __name__ == "__main__":
    main()
