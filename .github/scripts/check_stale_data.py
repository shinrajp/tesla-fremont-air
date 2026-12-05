#!/usr/bin/env python3
"""Open or close the single 'Live air-quality data is stale' issue.

Used by the hourly GitHub Action. No Pages deploy, no extra secrets.
"""
import json, os, subprocess, sys, time

TITLE = "Live air-quality data is stale"
LABEL = "stale-data"
MAX_AGE = 3 * 3600
DATA = "data.json"

def gh(*args, check=True):
    return subprocess.run(["gh", *args], check=check, capture_output=True, text=True)

def main():
    if not os.path.exists(DATA):
        stale, updated, updated_pt, age = True, None, "(missing)", None
    else:
        doc = json.load(open(DATA))
        updated = doc.get("updated")
        updated_pt = doc.get("updated_pt") or "unknown"
        if not updated:
            stale, age = True, None
        else:
            u = float(updated)
            if u > 1e12:
                u /= 1000.0
            age = int(time.time() - u)
            stale = age > MAX_AGE
    print(f"updated={updated} updated_pt={updated_pt} age_s={age} stale={stale}")

    body = (
        "The live page data file (`data.json`) on `main` is more than 3 hours old.\n\n"
        f"- Last `updated_pt`: {updated_pt}\n"
        f"- Last `updated` (unix): {updated if updated is not None else 'unknown'}\n"
        f"- Age (seconds): {age if age is not None else 'unknown'}\n\n"
        "The on-box PurpleAir watcher (or its publish step) may have stopped. "
        "This issue is opened by a scheduled GitHub Action and does not change the site. "
        "It will close automatically when a fresh data publish lands."
    )

    gh("label", "create", LABEL,
       "--description", "Opened automatically when the live data feed is stale",
       "--color", "B60205", check=False)

    r = gh("issue", "list", "--state", "all", "--limit", "20",
           "--search", f'in:title "{TITLE}"',
           "--json", "number,state,title")
    issues = [i for i in json.loads(r.stdout or "[]") if i.get("title") == TITLE]
    num = issues[0]["number"] if issues else None
    state = (issues[0]["state"] if issues else None) or ""
    state = state.upper()

    if stale:
        if num is None:
            gh("issue", "create", "--title", TITLE, "--label", LABEL, "--body", body)
            print("opened stale-data issue")
        else:
            gh("issue", "edit", str(num), "--body", body)
            if state == "CLOSED":
                gh("issue", "reopen", str(num))
                gh("issue", "comment", str(num), "--body", "Data is stale again.\n\n" + body)
                print(f"reopened issue #{num}")
            else:
                print(f"updated open issue #{num}")
    else:
        if num is not None and state == "OPEN":
            gh("issue", "comment", str(num),
               "--body", f"Data is fresh again (updated {updated_pt}). Closing this issue.")
            gh("issue", "close", str(num), "--reason", "completed")
            print(f"closed issue #{num}")
        else:
            print("data is fresh; no open stale-data issue")
    return 0

if __name__ == "__main__":
    sys.exit(main())
