#!/usr/bin/env python3
"""
News feed for the Backyordi dashboard.

Pulls Premier League and Real Madrid headlines from public RSS feeds, ranks
them by how much they matter to Easy FC (your players, your opponent's
players, injuries, bans, managers), adds FPL availability alerts from
fpl_data.json, and writes news_data.json for news/index.html to render.

Never fails the pipeline: if every feed is down it keeps the previous file.

Run:  python3 news.py      (after build_data.py / strategy.py)
Out:  news_data.json
"""
import datetime, email.utils, html, json, os, re, sys, urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
FPL = os.path.join(HERE, "fpl_data.json")
OUT = os.path.join(HERE, "news_data.json")
UA = {"User-Agent": "Mozilla/5.0 (news-feed)"}
MAX_AGE_DAYS = 5
PER_SECTION = 40

FEEDS = {
    "pl": [
        ("BBC Sport", "https://feeds.bbci.co.uk/sport/football/premier-league/rss.xml"),
        ("The Guardian", "https://www.theguardian.com/football/premierleague/rss"),
        ("Sky Sports", "https://www.skysports.com/rss/11661"),
    ],
    "rm": [
        ("The Guardian", "https://www.theguardian.com/football/realmadrid/rss"),
        ("Google News", "https://news.google.com/rss/search?q=%22Real+Madrid%22&hl=en-GB&gl=GB&ceid=GB:en"),
        ("Managing Madrid", "https://www.managingmadrid.com/rss/current.xml"),
    ],
}

# Words that make a story matter more, with weights.
KEYWORDS = {
    r"\binjur|\bruled out|\bscan\b|\bhamstring|\bknee\b|\bankle\b|\bfitness\b|\bdoubt": 4,
    r"\bsack|\bappoint|\bnew (head )?coach|\bmanager\b|\bresign|\binterim\b": 4,
    r"\bsuspen|\bban\b|\bred card|\bsent off|\bappeal": 3,
    r"\bsign(s|ed|ing)\b|\btransfer|\bloan\b|\bbid\b|\bdeal\b|\bcontract": 2,
    r"\btitle race|\btop of the table|\brelegation|\bchampions league": 2,
    r"\bderby\b|\bwin(s)?\b|\bbeat(s)?\b|\bthrash|\bdraw\b|\bdefeat": 1,
    r"\bpoints deduct|\bcharge|\bregulator|\bfinancial|\bpsr\b": 3,
    r"\bteam news\b|\bpress conference\b|\blineup|\bline-up": 3,
}
# Matchday reports and fluff that should sink.
DOWNWEIGHT = r"\bquiz\b|\bpodcast\b|\bgossip\b|\bas it happened\b|\bpictures\b|\bgallery\b|\bwatch\b"

# FPL short names -> how headlines actually say them.
TEAM_ALIASES = {
    "Man City": ["man city", "manchester city", "city"], "Man Utd": ["man utd", "manchester united", "united"],
    "Spurs": ["spurs", "tottenham"], "Nott'm Forest": ["forest", "nottingham forest"],
    "Wolves": ["wolves", "wolverhampton"], "Newcastle": ["newcastle"], "Brighton": ["brighton"],
    "Hull City": ["hull"], "Leeds": ["leeds"],
}

RM_PATTERN = r"real madrid|madrid|bernab[eé]u|ancelotti|xabi|mbapp|vin[ií]cius|bellingham|valverde|rodrygo|courtois|florentino"


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def clean(text):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def parse_date(s):
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.astimezone(datetime.timezone.utc)


def parse_feed(raw, source):
    """RSS 2.0 or Atom -> list of dicts."""
    root = ET.fromstring(raw)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for it in root.iter("item"):
        src = it.findtext("source") or source
        out.append({
            "title": clean(it.findtext("title")),
            "url": (it.findtext("link") or "").strip(),
            "summary": clean(it.findtext("description"))[:320],
            "published": parse_date(it.findtext("pubDate")),
            "source": clean(src),
        })
    for it in root.findall("a:entry", ns):
        link = it.find("a:link", ns)
        out.append({
            "title": clean(it.findtext("a:title", namespaces=ns)),
            "url": link.get("href") if link is not None else "",
            "summary": clean(it.findtext("a:summary", namespaces=ns)
                             or it.findtext("a:content", namespaces=ns))[:320],
            "published": parse_date(it.findtext("a:updated", namespaces=ns)
                                    or it.findtext("a:published", namespaces=ns)),
            "source": source,
        })
    # Google News appends " - Outlet" to titles; move it into source.
    for o in out:
        m = re.match(r"(.+) - ([^-]{2,40})$", o["title"])
        if source == "Google News" and m:
            o["title"], o["source"] = m.group(1).strip(), m.group(2).strip()
    return [o for o in out if o["title"] and o["url"]]


def load_context():
    """Names that make a story personally relevant, from fpl_data.json."""
    try:
        d = json.load(open(FPL))
    except (OSError, ValueError):
        return {}, [], {}
    ctx = {"mine": {}, "opp": {}, "teams": {}}
    for p in d.get("my_squad", []):
        ctx["mine"][p["name"]] = p.get("team_name") or p.get("team")
        ctx["teams"][p.get("team_name") or p.get("team")] = "mine"
    for p in d.get("opponent", {}).get("squad", []):
        ctx["opp"][p.get("name")] = p.get("team")
    alerts = availability_alerts(d)
    meta = {
        "team": d.get("me", {}).get("team"),
        "opponent": d.get("opponent", {}).get("team"),
        "gameweek": d.get("gameweek", {}).get("next"),
        "deadline": d.get("gameweek", {}).get("deadline"),
        "p_win": d.get("risk_model", {}).get("p_win_estimate"),
        "posture": d.get("risk_model", {}).get("posture"),
        "summary": d.get("market", {}).get("summary"),
    }
    return ctx, alerts, meta


def availability_alerts(d):
    """FPL flags (injury/suspension/doubt) for players that touch your week."""
    groups = [("Your squad", d.get("my_squad", [])),
              ("Opponent", d.get("opponent", {}).get("squad", [])),
              ("Waiver target", d.get("free_agents", [])[:25])]
    label = {"i": "Injured", "s": "Suspended", "d": "Doubtful", "u": "Unavailable", "n": "Not in squad"}
    seen, out = set(), []
    for who, players in groups:
        for p in players:
            news = (p.get("news") or "").strip()
            status = p.get("status", "a")
            if (status == "a" and not news) or p.get("name") in seen:
                continue
            seen.add(p.get("name"))
            out.append({
                "group": who, "name": p.get("name"), "team": p.get("team"),
                "pos": p.get("pos"), "status": label.get(status, "Flagged"),
                "chance": p.get("chance"), "news": news,
            })
    return out


def norm(t):
    t = re.sub(r"\s+[-|]\s+[^-|]{2,40}$", "", t.lower())  # drop " - Outlet" suffixes
    return re.sub(r"[^a-z0-9 ]", "", t)[:70]


def score(item, ctx, section):
    text = f"{item['title']} {item['summary']}"
    low = text.lower()
    s, tags = 0.0, []
    for pat, w in KEYWORDS.items():
        if re.search(pat, low):
            s += w
    if re.search(DOWNWEIGHT, low):
        s -= 4
    for name in ctx.get("mine", {}):
        if len(name) > 3 and re.search(rf"\b{re.escape(name.lower())}\b", low):
            s += 6
            tags.append(f"Your player: {name}")
    for name in ctx.get("opp", {}):
        if name and len(name) > 3 and re.search(rf"\b{re.escape(name.lower())}\b", low):
            s += 3
            tags.append(f"Opponent: {name}")
    for team in ctx.get("teams", {}):
        names = TEAM_ALIASES.get(team, [team.lower()])
        # "city"/"united" alone are too vague to count without the full name.
        if any(len(a) > 6 and re.search(rf"\b{re.escape(a)}\b", low) for a in names):
            s += 2
            tags.append(f"Your club: {team}")
    if section == "pl" and re.search(RM_PATTERN, low):
        s += 2
        tags.append("Real Madrid link")
    # Freshness: full weight for 12h, then fades over MAX_AGE_DAYS.
    if item["published"]:
        age_h = (datetime.datetime.now(datetime.timezone.utc) - item["published"]).total_seconds() / 3600
        s += max(0.0, 6 - max(0.0, age_h - 12) / 12)
    return round(s, 2), tags


def build():
    ctx, alerts, meta = load_context()
    now = datetime.datetime.now(datetime.timezone.utc)
    sections, errors = {}, []
    for section, feeds in FEEDS.items():
        items, seen = [], set()
        for source, url in feeds:
            try:
                parsed = parse_feed(fetch(url), source)
            except Exception as e:  # one bad feed must not sink the rest
                errors.append(f"{source} ({section}): {type(e).__name__}")
                continue
            for it in parsed:
                if it["published"] and (now - it["published"]).days > MAX_AGE_DAYS:
                    continue
                if section == "rm" and not re.search(RM_PATTERN, f"{it['title']} {it['summary']}".lower()):
                    continue
                key = norm(it["title"])
                if key in seen:
                    continue
                seen.add(key)
                it["score"], it["tags"] = score(it, ctx, section)
                items.append(it)
        items.sort(key=lambda x: (x["score"], x["published"] or now), reverse=True)
        for it in items:
            it["published"] = it["published"].isoformat() if it["published"] else None
        sections[section] = items[:PER_SECTION]

    if not any(sections.values()):
        print(f"news.py: every feed failed ({'; '.join(errors)}); keeping previous file")
        return 0

    out = {
        "generated_at": now.isoformat(),
        "context": meta,
        "premier_league": sections["pl"],
        "real_madrid": sections["rm"],
        "availability": alerts,
        "feed_errors": errors,
    }
    with open(OUT, "w") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    print(f"news.py: {len(sections['pl'])} PL, {len(sections['rm'])} RM, "
          f"{len(alerts)} availability alerts, {len(errors)} feed errors")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(build())
    except Exception as e:  # news is a nice-to-have; never block the FPL data
        print(f"news.py failed, skipping: {e!r}")
        sys.exit(0)
