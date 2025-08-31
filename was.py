#!/usr/bin/env python3
import argparse
import json
import re
import sys
import time
from urllib.parse import urlparse, unquote

import requests
from bs4 import BeautifulSoup

API_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/{title}"
API_PARSE_HTML = "https://en.wikipedia.org/w/api.php?action=parse&page={title}&prop=text&formatversion=2&format=json"
API_PAGEPROPS = "https://en.wikipedia.org/w/api.php?action=query&titles={title}&prop=pageprops&format=json"
API_WIKIDATA = "https://www.wikidata.org/w/api.php?action=wbgetentities&ids={qid}&props=claims&format=json"

UA = "Was-Detector/1.0 (github.com/adamboy7/Was-Detector; mailto:example@example.com)"

IS_REGEX = re.compile(r"\b(is|are)\b", re.IGNORECASE)
WAS_REGEX = re.compile(r"\b(was|were)\b", re.IGNORECASE)

def http_get(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
    r.raise_for_status()
    return r

def normalize_title(user_input: str) -> str:
    # Accept a Wikipedia URL or a raw title
    if user_input.startswith("http://") or user_input.startswith("https://"):
        u = urlparse(user_input)
        if "wikipedia.org" not in u.netloc:
            raise ValueError("URL does not look like a Wikipedia page.")
        # Paths often like /wiki/Alan_Turing
        parts = u.path.split("/")
        try:
            idx = parts.index("wiki")
            title = parts[idx + 1]
        except ValueError:
            # Fallback: last component
            title = parts[-1]
        return unquote(title)
    # Treat the rest as a title (spaces => underscores)
    return user_input.replace(" ", "_")

def get_summary(title: str):
    url = API_SUMMARY.format(title=title)
    try:
        data = http_get(url).json()
        return {
            "title": data.get("title"),
            "extract": data.get("extract") or "",
            "timestamp": data.get("timestamp"),
            "description": data.get("description") or "",
            "wikibase_item": (data.get("wikibase_item") or data.get("pageprops", {})).get("wikibase_item") if isinstance(data.get("pageprops"), dict) else data.get("wikibase_item"),
        }
    except Exception as e:
        return {"error": f"summary_error: {e}"}

def get_infobox_has_died(title: str):
    # Parse full HTML and find infobox vcard “Died” row
    url = API_PARSE_HTML.format(title=title)
    try:
        data = http_get(url).json()
        html = data.get("parse", {}).get("text", "")
        if not html:
            return {"infobox_died": None, "reason": "no_html"}
        soup = BeautifulSoup(html, "html.parser")

        # infobox tables often have class 'infobox' and commonly 'vcard'
        infobox = soup.select_one("table.infobox")
        if not infobox:
            return {"infobox_died": None, "reason": "no_infobox"}

        # Look for a TH or first cell containing 'Died' (enwiki)
        rows = infobox.select("tr")
        for tr in rows:
            th = tr.find("th")
            if th and th.get_text(strip=True).lower() in {"died", "death"}:
                td = tr.find("td")
                text = td.get_text(" ", strip=True) if td else ""
                return {"infobox_died": True, "infobox_text": text}
        return {"infobox_died": False}
    except Exception as e:
        return {"infobox_died": None, "reason": f"infobox_error: {e}"}

def get_wikibase_item(title: str):
    # If summary failed to include it, use pageprops
    url = API_PAGEPROPS.format(title=title)
    try:
        data = http_get(url).json()
        pages = data.get("query", {}).get("pages", {})
        for _, page in pages.items():
            pp = page.get("pageprops", {})
            qid = pp.get("wikibase_item")
            if qid:
                return qid
        return None
    except Exception:
        return None

def get_wikidata_death(qid: str):
    # Check if P570 (date of death) exists
    url = API_WIKIDATA.format(qid=qid)
    try:
        data = http_get(url).json()
        ent = data.get("entities", {}).get(qid, {})
        claims = ent.get("claims", {})
        if "P570" in claims and claims["P570"]:
            return {"wikidata_dead": True}
        return {"wikidata_dead": False}
    except Exception as e:
        return {"wikidata_dead": None, "reason": f"wikidata_error: {e}"}

def analyze_lede_for_was(summary_extract: str, person_name: str):
    # Take the first sentence; check if it contains “was” vs “is”
    first_sentence = summary_extract.split(".")[0]
    tokens = first_sentence.lower()
    # If the lede contains “was” and not “is”, that’s a strong “was” signal
    has_was = bool(WAS_REGEX.search(tokens))
    has_is = bool(IS_REGEX.search(tokens))
    return {
        "lede_first_sentence": first_sentence.strip(),
        "lede_has_was": has_was,
        "lede_has_is": has_is
    }

def decide(status_signals):
    """
    Decision priority:
      1) Wikidata P570 present => DEAD
      2) Infobox 'Died' row present => DEAD
      3) Lead says 'was' (and not 'is') => PROBABLY_DEAD (heuristic)
      4) Otherwise => PROBABLY_ALIVE / UNKNOWN
    """
    wd = status_signals.get("wikidata", {})
    ib = status_signals.get("infobox", {})
    le = status_signals.get("lede", {})

    if wd.get("wikidata_dead") is True:
        return "DEAD"
    if ib.get("infobox_died") is True:
        return "DEAD"
    if le.get("lede_has_was") and not le.get("lede_has_is"):
        return "PROBABLY_DEAD (lede ‘was’)"
    if wd.get("wikidata_dead") is False or ib.get("infobox_died") is False:
        return "PROBABLY_ALIVE"
    return "UNKNOWN"

def check_once(user_input: str):
    title = normalize_title(user_input)

    summary = get_summary(title)
    if "error" in summary:
        # Try to continue with the title anyway for other signals
        pass

    person_name = summary.get("title") or title.replace("_", " ")

    # Get Wikibase QID (from summary or pageprops)
    qid = summary.get("wikibase_item")
    if not qid:
        qid = get_wikibase_item(title)

    wikidata = {"wikidata_dead": None}
    if qid:
        wikidata = get_wikidata_death(qid)

    infobox = get_infobox_has_died(title)

    lede = analyze_lede_for_was(summary.get("extract", ""), person_name)

    result = {
        "title": person_name,
        "status": decide({"wikidata": wikidata, "infobox": infobox, "lede": lede}),
        "signals": {
            "wikidata": wikidata,
            "infobox": infobox,
            "lede": lede
        },
        "summary_timestamp": summary.get("timestamp")
    }
    return result

def print_report(result):
    print(f"\n=== Was Detector ===")
    print(f"Subject: {result.get('title','(unknown)')}")
    print(f"Verdict: {result['status']}")
    print("\nSignals:")
    wd = result["signals"]["wikidata"]
    ib = result["signals"]["infobox"]
    le = result["signals"]["lede"]

    print(f"  Wikidata P570 present: {wd.get('wikidata_dead')}")
    if wd.get("reason"):
        print(f"    note: {wd['reason']}")

    print(f"  Infobox has 'Died' row: {ib.get('infobox_died')}")
    if ib.get("infobox_text"):
        print(f"    infobox: {ib['infobox_text']}")
    if ib.get("reason"):
        print(f"    note: {ib['reason']}")

    print(f"  Lede first sentence: {le.get('lede_first_sentence','').strip()}")
    print(f"    contains 'was': {le.get('lede_has_was')}, contains 'is': {le.get('lede_has_is')}")

    if result.get("summary_timestamp"):
        print(f"\nSummary last-modified: {result['summary_timestamp']}")

def main():
    p = argparse.ArgumentParser(description="Detect if a Wikipedia biography has flipped from 'is' to 'was'.")
    p.add_argument("page", help="Wikipedia page title or URL")
    p.add_argument("--json", action="store_true", help="Output JSON only")
    p.add_argument("--watch", type=int, default=0, help="Poll every N seconds and report on status flips")
    args = p.parse_args()

    last_status = None
    while True:
        try:
            result = check_once(args.page)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                print_report(result)

            if args.watch <= 0:
                break

            status = result.get("status")
            if last_status is None:
                last_status = status
            elif status != last_status:
                print(f"\n*** STATUS CHANGED: {last_status} -> {status} ***\n")
                last_status = status

            time.sleep(args.watch)
        except KeyboardInterrupt:
            print("\nExiting.")
            sys.exit(0)
        except Exception as e:
            print(f"\nError: {e}", file=sys.stderr)
            if args.watch <= 0:
                sys.exit(1)
            time.sleep(args.watch)

if __name__ == "__main__":
    main()
