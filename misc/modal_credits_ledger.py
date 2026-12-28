# ---
# cmd: ["modal", "run", "-m", "misc.modal_credits_ledger"]
# ---

# # Derive remaining Modal credits from billing summaries
#
# Modal's CLI can show what a workspace has spent
# (`modal billing summary --json`) and the web dashboard shows the remaining
# credit balance, but no CLI command or SDK method returns that remaining
# balance directly. This example closes the gap with a small local ledger of
# credit grants and a burn-rate report you can run from your laptop.
#
# Each credit grant (Modal dashboard -> Billing) is recorded once in a JSON
# ledger. The tool then reads `modal billing summary --json` for the current
# month and every month since the earliest grant, and derives:
#
#     remaining credits = sum(grants) - sum(metered_cost since the earliest grant)
#
# The result is an estimate, not an official balance:
#
# - Billing summaries cover whole months, so a grant dated mid-month counts
#   that whole month's metered cost. Record grants on the first of the month
#   when you can.
# - Modal applies free storage and network egress allowances before drawing
#   down credits, so the derived number can be slightly lower than the balance
#   shown in the dashboard.
# - Billing summaries are only available for the last 12 months.
#
# ## Record grants
#
# The ledger lives at `~/.modal-credits.json` by default. The first run creates
# it with an empty `grants` list and explains how to add one. Record the
# initial grant with:
#
# ```shell
# modal run misc/modal_credits_ledger.py --init 25.00
# ```
#
# The file is plain JSON, so later grants can be added by hand:
#
# ```json
# {
#   "grants": [
#     {"date": "2026-01-15", "amount": 25.0, "note": "initial grant"}
#   ],
#   "note": "Credit grants recorded from the Modal dashboard (Billing)."
# }
# ```
#
# Pass `--grant-file PATH` to keep a separate ledger per workspace and
# `--workspace PROFILE` to read billing for a profile other than the active one.
# When using `--web` with another profile, run
# `modal run --profile PROFILE ... --web` so the dashboard deploys into the same
# profile that the billing summary was read from.
#
# ## The report
#
# The CLI prints month-to-date metered cost, burn per day, projected month-end
# spend, derived remaining credits, and the days left at the current burn
# rate. It prints a `WARNING` line when remaining credits are below projected
# month-end spend.
#
# ## Optional: serve a dashboard
#
# `--web` stores the report in a Modal Dict and deploys the `dashboard` Web
# Function below, which renders the same table as HTML at a bookmarkable URL.
# The endpoint serves a snapshot, so re-run with `--web` to refresh it. It has
# no authentication: deploy it only in a private workspace.

import calendar
import html
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Optional

import modal

APP_NAME = "example-modal-credits-ledger"
DEFAULT_GRANT_FILE = "~/.modal-credits.json"
DASHBOARD_DICT_NAME = "example-modal-credits-ledger-data"
LEDGER_NOTE = (
    "Credit grants recorded from the Modal dashboard (Billing). Modal's CLI "
    "does not expose the remaining credit balance; modal_credits_ledger.py "
    "derives it from grants and billing summaries."
)

app = modal.App(APP_NAME)
dashboard_data = modal.Dict.from_name(DASHBOARD_DICT_NAME, create_if_missing=True)
web_image = modal.Image.debian_slim(python_version="3.12").uv_pip_install(
    "fastapi[standard]==0.116.1"
)


# ## The grants ledger


@dataclass(frozen=True)
class Grant:
    granted_on: date
    amount: Decimal
    note: str = ""


def load_ledger(path: Path) -> tuple[dict[str, Any], bool]:
    """Read the grants ledger, creating an empty one if it does not exist."""
    if not path.exists():
        ledger: dict[str, Any] = {"grants": [], "note": LEDGER_NOTE}
        save_ledger(path, ledger)
        return ledger, True

    with path.open() as file:
        ledger = json.load(file)

    if not isinstance(ledger, dict) or not isinstance(ledger.get("grants"), list):
        raise ValueError(
            f"{path} is not a grants ledger: expected a JSON object with a "
            '"grants" list.'
        )
    return ledger, False


def save_ledger(path: Path, ledger: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as file:
        json.dump(ledger, file, indent=2)
        file.write("\n")


def parse_grants(ledger: dict[str, Any], path: Path) -> list[Grant]:
    grants = []
    for index, entry in enumerate(ledger["grants"]):
        try:
            granted_on = date.fromisoformat(str(entry["date"]))
            amount = Decimal(str(entry["amount"]))
            note = str(entry.get("note", ""))
        except (AttributeError, KeyError, InvalidOperation, TypeError, ValueError):
            raise ValueError(
                f"Invalid grant #{index + 1} in {path}: expected "
                '{"date": "YYYY-MM-DD", "amount": 25.0, "note": "..."}'
            ) from None
        grants.append(Grant(granted_on, amount, note))
    return grants


def add_initial_grant(path: Path, ledger: dict[str, Any], amount: float) -> None:
    if amount <= 0:
        raise SystemExit("--init must be a positive amount, e.g. --init 25.00")
    if ledger["grants"]:
        print(f"{path} already has {len(ledger['grants'])} grant(s).")
        print("Edit the file to add another grant.")
        return

    ledger["grants"].append(
        {
            "date": date.today().isoformat(),
            "amount": round(amount, 2),
            "note": "initial",
        }
    )
    save_ledger(path, ledger)
    print(f"Recorded a ${amount:,.2f} credit grant in {path}.\n")


def print_ledger_intro(path: Path) -> None:
    print(
        f"No grants ledger found at {path}, so an empty one was created.\n"
        "\n"
        "The Modal CLI does not expose the remaining credit balance, so this "
        "tool cannot read it directly. Record each credit grant once from "
        "the Modal dashboard (Billing) in the ledger, and it derives:\n"
        "\n"
        "    remaining = sum(grants) - sum(metered_cost since the earliest grant)\n"
        "\n"
        "Add the first grant with:\n"
        "\n"
        "    modal run misc/modal_credits_ledger.py --init 25.00\n"
    )


# ## Read billing summaries


def run_modal_cli(*args: str) -> str:
    """Run a Modal CLI command and return its stdout."""
    command = [sys.executable, "-m", "modal", *args]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"`modal {' '.join(args)}` failed:\n{message}")
    return completed.stdout


def current_profile() -> str:
    return run_modal_cli("profile", "current").strip()


def fetch_summary(workspace: str, month: Optional[str] = None) -> dict[str, Any]:
    args = ["billing", "summary", "--json"]
    if month:
        args += ["--for", month]
    args += ["--profile", workspace]
    return json.loads(run_modal_cli(*args))


def month_start(day: date) -> date:
    return day.replace(day=1)


def shift_month(day: date, months: int) -> date:
    index = day.year * 12 + (day.month - 1) + months
    year, month = divmod(index, 12)
    return date(year, month + 1, 1)


def metered_since(
    workspace: str, earliest_grant: date, current_summary: dict[str, Any]
) -> tuple[Decimal, list[str]]:
    """Sum metered cost from the earliest grant's month through this month."""
    this_month = month_start(date.today())
    start = month_start(earliest_grant)
    earliest_available = shift_month(this_month, -12)
    notes = []
    if start < earliest_available:
        notes.append(
            "Billing summaries only cover the last 12 months, so metered cost "
            f"before {earliest_available:%Y-%m} is not counted in remaining credits."
        )
        start = earliest_available

    total = Decimal(0)
    month = start
    while month <= this_month:
        if month == this_month:
            summary = current_summary
        else:
            summary = fetch_summary(workspace, month.strftime("%Y-%m"))
        total += Decimal(str(summary["metered_cost"]))
        month = shift_month(month, 1)
    return total, notes


# ## Build and render the report


def money(value: Decimal) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def build_snapshot(
    workspace: str,
    summary: dict[str, Any],
    grants: list[Grant],
    spent_since_grant: Optional[Decimal],
    notes: list[str],
) -> dict[str, Any]:
    today = date.today()
    days_in_month = calendar.monthrange(today.year, today.month)[1]
    days_elapsed = today.day

    metered = Decimal(str(summary["metered_cost"]))
    burn_per_day = metered / days_elapsed
    projected_month_end = burn_per_day * days_in_month

    grant_total = sum((grant.amount for grant in grants), Decimal(0))
    if grants:
        earliest = min(grant.granted_on for grant in grants)
        noun = "grant" if len(grants) == 1 else "grants"
        grants_text = f"{money(grant_total)} ({len(grants)} {noun} since {earliest})"
    else:
        grants_text = "$0.00 (none yet)"

    remaining: Optional[Decimal] = None
    if grants and spent_since_grant is not None:
        remaining = grant_total - spent_since_grant

    warnings = []
    if remaining is None:
        remaining_text = "n/a (add grants with --init)"
        days_left_text = "n/a"
    else:
        remaining_text = money(remaining)
        if burn_per_day > 0:
            days_left = max(remaining, Decimal(0)) / burn_per_day
            days_left_text = f"{days_left:.1f}"
        else:
            days_left_text = "n/a (no burn yet)"
        if remaining < projected_month_end:
            warnings.append(
                f"remaining credits ({money(remaining)}) are below projected "
                f"month-end spend ({money(projected_month_end)})."
            )

    day_word = "day" if days_elapsed == 1 else "days"
    rows = [
        ["Month-to-date metered", money(metered)],
        [
            "Burn rate",
            f"{money(burn_per_day)} / day ({days_elapsed} {day_word} elapsed)",
        ],
        ["Projected month-end spend", money(projected_month_end)],
        ["Grants recorded", grants_text],
        ["Remaining credits (derived)", remaining_text],
        ["Days left at burn rate", days_left_text],
    ]
    return {
        "workspace": workspace,
        "month": today.strftime("%Y-%m"),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "rows": rows,
        "notes": notes,
        "warnings": warnings,
    }


def render_text(snapshot: dict[str, Any], grant_file: Path) -> str:
    rows = snapshot["rows"]
    label_width = max([len("Metric")] + [len(label) for label, _ in rows])
    value_width = max([len("Value")] + [len(value) for _, value in rows])
    lines = [
        f"Modal credits ledger | workspace: {snapshot['workspace']} | "
        f"month: {snapshot['month']}",
        f"Grant file: {grant_file}",
        "",
        f"{'Metric':<{label_width}}  Value",
        f"{'-' * label_width}  {'-' * value_width}",
    ]
    lines += [f"{label:<{label_width}}  {value}" for label, value in rows]
    for note in snapshot["notes"]:
        lines += ["", f"NOTE: {note}"]
    for warning in snapshot["warnings"]:
        lines += ["", f"WARNING: {warning}"]
    return "\n".join(lines)


def render_html(snapshot: dict[str, Any]) -> str:
    rows = "\n".join(
        f"        <tr><th>{html.escape(label)}</th><td>{html.escape(value)}</td></tr>"
        for label, value in snapshot["rows"]
    )
    warnings = "\n".join(
        f'      <p class="warning">{html.escape(warning)}</p>'
        for warning in snapshot["warnings"]
    )
    notes = "\n".join(
        f'      <p class="note">{html.escape(note)}</p>' for note in snapshot["notes"]
    )
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Modal credits ledger</title>
    <style>
      body {{
        margin: 0;
        padding: 2rem 1rem;
        background: #101317;
        color: #e6edf3;
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      }}
      main {{ max-width: 44rem; margin: 0 auto; }}
      h1 {{ font-size: 1.35rem; margin: 0 0 0.25rem; }}
      .meta {{ color: #8b949e; margin: 0 0 1.5rem; }}
      table {{ border-collapse: collapse; width: 100%; }}
      th, td {{
        padding: 0.55rem 0.75rem;
        border-bottom: 1px solid #30363d;
        text-align: left;
        vertical-align: top;
      }}
      th {{ color: #8b949e; font-weight: 500; width: 55%; }}
      td {{ font-variant-numeric: tabular-nums; }}
      .warning {{ color: #f0883e; }}
      .note {{ color: #8b949e; }}
      footer {{ margin-top: 1.5rem; color: #8b949e; font-size: 0.85rem; }}
    </style>
  </head>
  <body>
    <main>
      <h1>Modal credits ledger</h1>
      <p class="meta">
        workspace: {html.escape(snapshot["workspace"])} |
        month: {html.escape(snapshot["month"])} |
        snapshot: {html.escape(snapshot["generated_at"])}
      </p>
      <table>
{rows}
      </table>
{warnings}
{notes}
      <footer>
        Snapshot served by the example-modal-credits-ledger Web Function.
        Re-run <code>modal run misc/modal_credits_ledger.py --web</code> to
        refresh it.
      </footer>
    </main>
  </body>
</html>
"""


# ## Optional: serve the same report as a web dashboard


@app.function(image=web_image)
@modal.fastapi_endpoint(docs=False)
def dashboard():
    from fastapi.responses import HTMLResponse

    snapshot = dashboard_data.get("snapshot")
    if snapshot is None:
        page = (
            "<!doctype html><html><body><h1>Modal credits ledger</h1>"
            "<p>No snapshot yet. Run "
            "<code>modal run misc/modal_credits_ledger.py --web</code> "
            "to publish one.</p></body></html>"
        )
    else:
        page = render_html(snapshot)
    return HTMLResponse(page)


def deploy_dashboard(workspace: str) -> Optional[str]:
    """Deploy the dashboard Web Function and return its URL, if available."""
    command = [
        sys.executable,
        "-m",
        "modal",
        "deploy",
        str(Path(__file__).resolve()),
        "--profile",
        workspace,
    ]
    print(f"Deploying the dashboard to workspace {workspace}...")
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        raise RuntimeError("`modal deploy` failed; run it directly to see the error.")
    try:
        return modal.Function.from_name(APP_NAME, "dashboard").get_web_url()
    except Exception:
        return None


# ## Run it


@app.local_entrypoint()
def main(
    grant_file: str = "",
    workspace: str = "",
    init: float = 0.0,
    web: bool = False,
):
    """Print the credit burn report, or deploy the HTML dashboard with --web."""
    ledger_path = Path(grant_file or DEFAULT_GRANT_FILE).expanduser()
    active_profile = current_profile()
    if not workspace:
        workspace = active_profile
    if web and workspace != active_profile:
        raise SystemExit(
            f"--web deploys to the active profile ({active_profile}), so run "
            f"`modal run --profile {workspace} misc/modal_credits_ledger.py "
            "--web` to use a different workspace."
        )

    ledger, created = load_ledger(ledger_path)
    if init:
        add_initial_grant(ledger_path, ledger, init)
    if created and not ledger["grants"]:
        print_ledger_intro(ledger_path)

    grants = parse_grants(ledger, ledger_path)
    summary = fetch_summary(workspace)

    notes: list[str] = []
    spent_since_grant: Optional[Decimal] = None
    if grants:
        earliest = min(grant.granted_on for grant in grants)
        spent_since_grant, notes = metered_since(workspace, earliest, summary)

    snapshot = build_snapshot(workspace, summary, grants, spent_since_grant, notes)
    print(render_text(snapshot, ledger_path))

    if web:
        dashboard_data.put("snapshot", snapshot)
        url = deploy_dashboard(workspace)
        print()
        if url:
            print(f"Dashboard deployed at {url}")
        else:
            print("Dashboard deployed. Find its URL in the deploy output above.")
        print("The dashboard serves this snapshot; re-run with --web to refresh it.")
