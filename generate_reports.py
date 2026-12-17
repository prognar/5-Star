import pandas as pd
import numpy as np
import json
import re
import os
import sys
import csv
import hashlib
import math
import subprocess
import time
import uuid
import requests
from collections import Counter
from pathlib import Path
from scipy.stats import pearsonr

# Optional Snowflake connector (externalbrowser/SSO fallback path only -- the
# primary path below uses a stored Programmatic Access Token over the REST
# API instead, which never needs a browser). Caught broadly, not just
# ImportError: a pyOpenSSL/cryptography version mismatch in this environment
# (2026-10) surfaced as an AttributeError deep in OpenSSL.crypto instead, which
# would otherwise crash every run over what's genuinely an optional import.
try:
    import snowflake.connector
    HAS_SNOWFLAKE = True
except Exception:
    HAS_SNOWFLAKE = False

# ─── Config ────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent
FIVESTAR_CSV = BASE_DIR / "5-Star full.csv"
WORKSHOPS_CSV = BASE_DIR / "Workshops.csv"
ALIGNMENT_CSV = BASE_DIR / "Alignment.csv"
OUTPUT_DIR = BASE_DIR

# Load .env credentials if present (used for the Claude API LLM backend).
# .env is the source of truth for the ANTHROPIC_* connection settings so a
# stray shell value never points at the wrong key; other keys only fill in
# when unset.
_ENV_FILE = BASE_DIR / ".env"
_ENV_FILE_VARS = {}  # only what .env itself defines — never an ambient shell/session value
if _ENV_FILE.exists():
    try:
        with open(_ENV_FILE, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip()
                    if not _k:
                        continue
                    _ENV_FILE_VARS[_k] = _v
                    if _k.startswith("ANTHROPIC_") or _k not in os.environ:
                        os.environ[_k] = _v
    except (OSError, ValueError):
        pass

TIER_THRESHOLD = 2.5  # T1 < 2.5, T2 >= 2.5 & < 4.0, T3 >= 4.0
DEFAULT_THRESHOLD = 2.0  # < 2.0 is a "Failure to Satisfy" per brand standards
MAX_INCLUDE_MONTH = 11  # 5-Star + taste data is valid through Nov 2026; ignore Dec+ placeholders
PERIODS = []  # set dynamically from data
MONTH_LABELS = []  # set dynamically from data
PERIOD_MONTHS = []  # month numbers [1..N] detected from data
REPORT_YEAR = 2026  # set dynamically from data
CLOSED_SINCE_JAN = []  # stores with real Jan activity whose current STATUSDESC != Open;
# captured in filter_analysis_data() BEFORE the STATUSDESC=='Open' mask runs, because that
# mask is keyed off each store's CURRENT status (same value on every historical row, not a
# true as-of-month value) -- a store that has since closed gets its January row dropped too,
# so it's invisible to any "present in Jan, absent later" diff done on the filtered data.

# OA -> Zone name lookups (OAs.xlsx, "15 Zone" / "24 Zone" columns). The 24
# Zone is the current org structure -- every OA has one, 1:1. The 15 Zone is
# the legacy structure being phased out as new OAs are hired to split off
# pieces of it: 9 of the 24 OA rows have a blank "15 Zone" (new positions with
# no legacy equivalent) -- those OAs' stores simply don't roll up into any
# 15-zone view (confirmed intentional 2026-10, not a data gap: "they have no
# place in the 15 zone setup"). zone_name_for() falls back to the OA's own
# name if the file is missing or an OA isn't listed, so reports never blank
# out a zone label -- they just show the OA name as before.
OA_ZONE_FILE = BASE_DIR / "OAs.xlsx"
OA_ZONE_MAP = {}       # OA -> 15 Zone (legacy; omitted for OAs with none)
if OA_ZONE_FILE.exists():
    try:
        _oaz = pd.read_excel(OA_ZONE_FILE, usecols=["OA", "15 Zone", "24 Zone"])
        for _, _r in _oaz.iterrows():
            _oa_name = str(_r["OA"]).strip() if pd.notna(_r["OA"]) else ""
            _zone15 = str(_r["15 Zone"]).strip() if pd.notna(_r["15 Zone"]) else ""
            if _oa_name and _zone15:
                OA_ZONE_MAP[_oa_name] = _zone15
    except (ValueError, KeyError, OSError):
        print("  WARNING: Could not read OA->Zone mapping from OAs.xlsx")


def zone_name_for(oa):
    """Map an OA's personal name to its legacy 15-Zone name (falls back to the OA name).
    Used only for flavor text in LLM-narrative prompts -- the 15/24 zone
    toggle itself (zone_scorecards.html, leadership_summary.html's Zone
    Ranking) is driven by compute_zone_display_views(), not this lookup."""
    return OA_ZONE_MAP.get(str(oa).strip(), oa) if oa else oa


# ─── 15/24 zone toggle: authoritative per-store assignment files ──────────
#
# Snowflake's OPX_ALIGNMENT table (and therefore Alignment.csv, pulled live
# from it) does NOT yet reflect the real 24-zone store split -- confirmed
# 2026-10, it still only carries the 15 legacy OAs with zero stores moved to
# any new 24-zone OA. So the 15/24 toggle is instead driven by two files
# provided directly as the real per-store ground truth:
#   - "Alignments - 15 zones.csv": CHAINED_STORE_ID, ZONE, OA (15-zone, as-is)
#   - "zone_assignments_24_option2.csv": STORE_ID, ZONE (numeric id),
#     ZONE_NAME -- no OA column, so ZONE24_NAME_TO_OA below supplies it.
# Confirmed 2026-10: 4695 stores, 24 zones (150-249 stores each), 95
# franchisees -- a complete, real split, not a placeholder/future-state one.
ZONE24_NAME_TO_OA = {
    "Houston/SE Texas": "AKM Shaju",
    "Pacific Northwest": "OPEN",
    "DFW West": "Danielle Hudson",
    "Carolinas East": "Derron Spencer",
    "Florida Gulf": "Dustin Patton",
    "Central Plains": "Finley Klement",
    "Desert Southwest": "Hellen Lobaccaro",
    "Deep South": "Jesse White",
    "Southern California": "Jiselle Medina",
    "OH Valley East": "Kathleen Basbagill",
    "Mid-South": "Michael Grant",
    "Gulf Coast": "Paul Inacio",
    "OH Valley West": "Sarah Heitz",
    "Upper Midwest": "Sergio Villasenor",
    "Northeast Metro": "Tim King",
    "Missouri/Illinois": "Stanton Hughes",
    "Mountain West/Denver": "Emily Curry",
    "Jacksonville/N Florida": "Victoria Viera",
    "Appalachia": "OPEN",
    "Carolinas West": "Drea Fallin",
    "Northern Plains": "Sidney Sohre",
    "Northern California": "OPEN",
    "San Antonio/W Texas": "Rick Torres",
    "DFW East": "Michael Waki",
}
# zone_assignments_24_option2.csv's own ZONE_NAME strings for 2 zones were
# renamed from what the business actually calls them (confirmed 2026-10) --
# normalize back to the correct display names right after loading.
ZONE24_NAME_FIXES = {"Austin": "San Antonio/W Texas", "DC/Baltimore": "Appalachia"}

# An OA name that should always display as "OPEN" (resigned/vacant), applied
# wherever an OA name is read out of an assignment file -- e.g. the 15-zone
# file ("Alignments - 15 zones.csv") still carries Cellesha Steel's name on
# her old stores; the 24-zone file never did (ZONE24_NAME_TO_OA already maps
# her old zone straight to "OPEN"). Display-only -- never affects grouping.
OA_DISPLAY_ALIAS = {"Cellesha Steel": "OPEN"}

# Equity restaurants (2026-12): previously excluded suite-wide (FIVESTAR_SQL /
# ALIGNMENT_SQL both filtered this owner out). Now supported: full 5-Star
# scoring, Leadership/Zone Scorecard/FZ Dashboard/Rising Star representation,
# and a real 24-zone assignment (geography-derived -- see
# zone_assignments_24_option2.csv). Deliberately excluded from the legacy
# 15-zone file/view (not part of this year's 15-zone goal tracking). They
# have no real OA/legacy-zone in OPX_ALIGNMENT (confirmed meaningless for
# this store set, per the standalone equity_report/ script) and no FOP/
# Director in the source data, so both get force-set here to their one real
# FOP, who is also Director-level for this portfolio.
EQUITY_OWNER_RAW = "PIZZA HUT OF AMERICA, LLC. (PHI01-060010)"
EQUITY_FRANCHISEE = "Pizza Hut Equity"
EQUITY_FOP_DIRECTOR = "Katelin David"


def _normalize_sid(x):
    """Canonical store-id key for joining across files that zero-pad to
    different widths (or not at all) -- strip, drop a trailing '.0' from a
    float-read column, then drop leading zeros so '014380' and '14380' match."""
    s = str(x).strip()
    if s.endswith(".0"):
        s = s[:-2]
    try:
        return str(int(s))
    except (ValueError, TypeError):
        return s


def load_store_zone_assignments():
    """Load the authoritative per-store zone/OA assignment for both toggle
    granularities. Returns (zone24_map, zone15_map), each
    {normalized_store_id: (zone_name, oa_name)}."""
    zone24_map = {}
    path24 = BASE_DIR / "zone_assignments_24_option2.csv"
    if path24.exists():
        z = pd.read_csv(path24, dtype=str)
        z["ZONE_NAME"] = z["ZONE_NAME"].str.strip().replace(ZONE24_NAME_FIXES)
        for _, r in z.iterrows():
            zone = str(r["ZONE_NAME"]).strip()
            oa = ZONE24_NAME_TO_OA.get(zone, zone)
            zone24_map[_normalize_sid(r["STORE_ID"])] = (zone, oa)
    else:
        print("  WARNING: zone_assignments_24_option2.csv not found -- 24-zone toggle will be empty")

    zone15_map = {}
    path15 = BASE_DIR / "Alignments - 15 zones.csv"
    if path15.exists():
        z = pd.read_csv(path15, dtype=str)
        for _, r in z.iterrows():
            if pd.isna(r.get("OA")) or pd.isna(r.get("ZONE")):
                continue
            oa = str(r["OA"]).strip()
            oa = OA_DISPLAY_ALIAS.get(oa, oa)
            zone15_map[_normalize_sid(r["CHAINED_STORE_ID"])] = (str(r["ZONE"]).strip(), oa)
    else:
        print("  WARNING: Alignments - 15 zones.csv not found -- 15-zone toggle will be empty")

    return zone24_map, zone15_map


def compute_zone_display_views(df, workshops_by_oa, zone24_map, zone15_map):
    """Build the 15/24 zone-toggle display data for zone_scorecards.html,
    grouping stores by the authoritative assignment files (not live OPX_OA --
    see module comment above). Returns (zones_24, zones_15), each keyed by
    zone name, in the same shape compute_single_zone always returns."""
    flat_ws = {"boot_camp": [], "rising_star": []}
    for _odata in (workshops_by_oa or {}).values():
        for tk in ("boot_camp", "rising_star"):
            flat_ws[tk].extend((_odata or {}).get(tk, []))

    def _build(assignment_map, fixed_oa_per_zone):
        tagged = df.copy()
        tagged["_zsid"] = tagged["CHAINED_STORE_ID"].map(_normalize_sid)
        tagged["_zone"] = tagged["_zsid"].map(lambda s: assignment_map.get(s, (None, None))[0])
        tagged["_zone_oa"] = tagged["_zsid"].map(lambda s: assignment_map.get(s, (None, None))[1])
        matched = tagged[tagged["_zone"].notna()]

        zones = {}
        for zone_name, group_df in matched.groupby("_zone"):
            member_store_ids = set(group_df["_zsid"].unique())
            if fixed_oa_per_zone:
                oa_label = ZONE24_NAME_TO_OA.get(zone_name, zone_name)
                member_oas = [oa_label]
            else:
                member_oas = sorted(set(group_df["_zone_oa"].dropna().unique()))
                oa_label = ", ".join(member_oas) if member_oas else zone_name

            zone_workshops = {
                tk: [e for e in flat_ws[tk] if _normalize_sid(e.get("store", "")) in member_store_ids]
                for tk in ("boot_camp", "rising_star")
            }
            for tk in ("boot_camp", "rising_star"):
                lst = zone_workshops[tk]
                zone_workshops[f"n_{tk}_past"] = len({e.get("workshop_id") for e in lst if e["status"] == "past" and e.get("workshop_id")})
                zone_workshops[f"n_{tk}_future"] = len({e.get("workshop_id") for e in lst if e["status"] == "future" and e.get("workshop_id")})

            z = compute_single_zone(
                group_df.drop(columns=["_zsid", "_zone", "_zone_oa"]),
                zone_workshops, zone_key=zone_name, member_oas=member_oas or [oa_label]
            )
            if z:
                z["oa"] = oa_label
                zones[zone_name] = z
        return zones

    zones_24 = _build(zone24_map, fixed_oa_per_zone=True)
    zones_15 = _build(zone15_map, fixed_oa_per_zone=False)
    return zones_24, zones_15


def _zone_rank_row_from_full(z):
    """Lightweight Zone Ranking row (leadership_summary.html) derived from a
    full zone-scorecard entry (compute_zone_display_views) -- same source of
    truth as zone_scorecards.html, so the two pages never disagree."""
    # startCounts/endCounts are raw Python dicts here (int keys 1/2/3,
    # from compute_tier_flows) -- this function runs before convert_for_json
    # turns them into string keys, so string lookups ("1") always miss and
    # silently fall back to 0 (confirmed 2026-10: Tier 1/3 Δ showing as 0).
    sc = z.get("startCounts", {}) or {}
    ec = z.get("endCounts", {}) or {}
    t1_latest, t1_base = ec.get(1, 0), sc.get(1, 0)
    t3_latest, t3_base = ec.get(3, 0), sc.get(3, 0)
    avg_latest, avg_base = z.get("headline_avg"), z.get("base_avg")
    return {
        "oa": z.get("oa"),
        "zone": z.get("zone"),
        "n": z.get("n_stores", 0),
        "avg_latest": avg_latest,
        "avg_base": avg_base,
        "t1_latest": t1_latest, "t1_base": t1_base,
        "t3_latest": t3_latest, "t3_base": t3_base,
        "delta": round(avg_latest - avg_base, 2) if avg_latest is not None and avg_base is not None else 0,
        "t1_pct_chg": round((t1_latest - t1_base) / t1_base * 100, 1) if t1_base > 0 else 0,
        "t3_pct_chg": round((t3_latest - t3_base) / t3_base * 100, 1) if t3_base > 0 else 0,
    }

STAR_COLS = ["WIN_SCORE_STAR", "SPEED_STAR", "BRAND_STAR", "HB_ONTIME_STAR", "FSCC_STAR"]
ACTUAL_COLS = {
    "WIN": "WIN_SCORE_ACTUAL",
    "SPEED": "SPEED_ACTUAL",
    "BRAND": "BRAND_ACTUAL",
    "HB": "HB_ONTIME_ACTUAL",
    "FSCC": "FSCC_ACTUAL",
}
NUMERIC_ACTUALS = ["WIN_SCORE_ACTUAL", "SPEED_ACTUAL", "HB_ONTIME_ACTUAL"]
STAR_LABELS = {
    "WIN_SCORE_STAR": "Win Score", "SPEED_STAR": "Speed",
    "BRAND_STAR": "Brand", "HB_ONTIME_STAR": "Hutbot", "FSCC_STAR": "FSCC"
}
STAR_COLORS = {
    "WIN_SCORE_STAR": "#a3122a", "SPEED_STAR": "#c07f1f",
    "HB_ONTIME_STAR": "#5b7a9e", "BRAND_STAR": "#7a5ba3", "FSCC_STAR": "#6b6560"
}
BINDING_ORDER = ["WIN_SCORE_STAR", "SPEED_STAR", "BRAND_STAR", "HB_ONTIME_STAR", "FSCC_STAR"]

# Full component spec for workshop-effectiveness component breakdowns: Win
# Score/Speed/Hutbot use their actual metric (0-100%, ACTUAL_COLS) rather than
# the 0-5 star grade -- Brand and FSCC don't have a comparable numeric actual
# (categorical/count-based), so those two stay on the star scale -- plus the
# four XM360/Taste sentiment metrics (0-1 fraction, displayed as %). Lets a
# Workshops-tab row drill down into which specific component is driving (or
# not) the gap between an attended group and its tier-matched control. Each
# tuple is (source column in zone_df, JSON key, display label, "star"|"pct100"|"pct").
WORKSHOP_COMPONENT_SPEC = (
    [("WIN_SCORE_ACTUAL", "WIN_SCORE_ACTUAL", "Win Score", "pct100"),
     ("SPEED_ACTUAL", "SPEED_ACTUAL", "Speed", "pct100"),
     ("BRAND_STAR", "BRAND_STAR", STAR_LABELS["BRAND_STAR"], "star"),
     ("HB_ONTIME_ACTUAL", "HB_ONTIME_ACTUAL", "Hutbot", "pct100"),
     ("FSCC_STAR", "FSCC_STAR", STAR_LABELS["FSCC_STAR"], "star")]
    + [("TASTE_SCORE", "ct", "Taste", "pct"),
       ("ACCURACY_SCORE", "accuracy", "Accuracy", "pct"),
       ("SPEED_SCORE", "speed360", "XM Speed", "pct"),
       ("OSAT_SCORE", "osat", "OSAT B2B", "pct")]
)

TIER_COLORS = {1: "#a3122a", 2: "#c07f1f", 3: "#276b4d"}
TIER_NAMES = {1: "Bootcamp", 2: "Rising Star", 3: "Top Tier"}

# Claude API config (used for LLM summaries). The Anthropic SDK's zero-arg
# client resolves credentials on its own (ANTHROPIC_API_KEY, then
# ANTHROPIC_AUTH_TOKEN, then an `ant auth login` profile), so construction
# always succeeds here; a missing-credential error only surfaces on the first
# actual request, which call_claude() catches and reports once.
# Sonnet is the right tier for this workload: short, structured executive
# narratives generated from data, not open-ended reasoning.
LLM_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")

# House style rule for every LLM-authored narrative (zone/FOP/leadership/brief
# summaries): speed coaching recommendations are framed as a drive-thru/
# turn-time lever, not a back-of-house dispatch-time lever.
DISPATCH_PHRASING_RULE = (
    "House style rule: never recommend 'shortening dispatch' or reducing dispatch time as a "
    "speed-improvement suggestion -- phrase that recommendation instead as 'increase drive turn, "
    "use Dragontail'. Also: never use an em dash (—) anywhere in the text; use a period, comma, "
    "colon, or a rewritten sentence instead."
)
SUMMARIES_CACHE = BASE_DIR / "_summaries.json"

# LLM summaries are opt-in: the Claude API is called only when the run passes
# --summaries. Without it no client is built, so an ambient ANTHROPIC_API_KEY
# or `ant auth login` profile can't trigger billed calls during development.
SUMMARIES_REQUESTED = "--summaries" in sys.argv

_anthropic = None
_claude_client = None
if SUMMARIES_REQUESTED:
    try:
        import anthropic as _anthropic
        # Org API keys that aren't scoped to a single workspace require the
        # workspace ID on every request (400 invalid_request_error otherwise).
        # Read this only from .env itself, never an ambient shell/session
        # variable — an unrelated ANTHROPIC_WORKSPACE_ID from the calling
        # environment would otherwise get silently attached to every request.
        _workspace_id = _ENV_FILE_VARS.get("ANTHROPIC_WORKSPACE_ID", "")
        _client_kwargs = {"default_headers": {"anthropic-workspace-id": _workspace_id}} if _workspace_id else {}
        _claude_client = _anthropic.Anthropic(**_client_kwargs)
    except ImportError:
        _anthropic = None

# Snowflake config (optional — set env vars to enable)
SNOWFLAKE_ACCOUNT = os.environ.get("SNOWFLAKE_ACCOUNT", "")
SNOWFLAKE_USER = os.environ.get("SNOWFLAKE_USER", "")
SNOWFLAKE_PASSWORD = os.environ.get("SNOWFLAKE_PASSWORD", "")
SNOWFLAKE_WAREHOUSE = os.environ.get("SNOWFLAKE_WAREHOUSE", "")
SNOWFLAKE_DATABASE = os.environ.get("SNOWFLAKE_DATABASE", "")
SNOWFLAKE_SCHEMA = os.environ.get("SNOWFLAKE_SCHEMA", "")
SNOWFLAKE_ENABLED = all([SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD])
# A named connection from ~/.snowflake/connections.toml (the file the Snowflake
# CLI / connector already reads) -- lets this script reuse whatever connection
# is already set up on the machine without needing SNOWFLAKE_ACCOUNT/USER/
# PASSWORD at all. Blank means "use the connector's own default resolution"
# (its own default-connection-name logic, or the sole entry in the file).
SNOWFLAKE_CONNECTION_NAME = os.environ.get("SNOWFLAKE_CONNECTION_NAME", "")
# Pulled directly from the data each run once PERIOD_MONTHS/REPORT_YEAR are
# known isn't possible here (this runs before any data is loaded), so the
# source query's year filter is a plain setting -- bump this each January.
FIVESTAR_SQL_YEAR = os.environ.get("FIVESTAR_SQL_YEAR", "Y2026")

# Preferred Snowflake auth: a Programmatic Access Token, DPAPI-encrypted at
# rest (tied to this Windows user + machine) by C:\projects\snowflake\store_pat.ps1,
# queried over the SQL REST API. No browser/SSO prompt ever, unlike the
# connections.toml externalbrowser fallback below -- this is the same
# mechanism this machine's other Snowflake tooling already relies on.
SNOWFLAKE_PAT_FILE = Path(os.environ.get("LOCALAPPDATA", "")) / "snowflake" / "pat.txt"
SNOWFLAKE_ROLE = os.environ.get("SNOWFLAKE_ROLE", "PH_USER_DATASCIENCE")


# ─── Helpers ───────────────────────────────────────────────────────────────

def classify_tier(score):
    if pd.isna(score):
        return None
    if score < TIER_THRESHOLD:
        return 1
    if score < 4.0:
        return 2
    return 3


def get_binding(row):
    """Determine which 5-Star component is the binding constraint.
    Uses minimum STAR value; ties broken by priority order:
    Win > Speed > Brand > HB > FSCC (order in BINDING_ORDER).
    """
    best_val = 99
    best_key = None
    for k in BINDING_ORDER:
        v = row.get(k)
        if pd.isna(v):
            continue
        v = float(v)
        if v < best_val:
            best_val = v
            best_key = k
    return best_key


def safe_json(val):
    if isinstance(val, (np.integer,)):
        return int(val)
    if isinstance(val, (np.floating,)):
        return float(val)
    if isinstance(val, np.ndarray):
        return val.tolist()
    return val


def get_binding_for_store(sid, zone_df):
    """Get the binding component for a store from its latest month in zone_df."""
    sub = zone_df[zone_df["CHAINED_STORE_ID"].astype(str).str.zfill(5).str[-5:] == sid]
    if len(sub) == 0:
        sub = zone_df[zone_df["CHAINED_STORE_ID"].astype(str).str.contains(sid)]
    if len(sub) > 0:
        latest = sub.loc[sub["MONTHNUM"].idxmax()]
        return get_binding(latest.to_dict()) if pd.notna(latest.get("OVERALL_FIVESTAR")) else None
    return None


def convert_for_json(obj):
    """Recursively convert numpy types to native Python for JSON serialization."""
    if isinstance(obj, dict):
        return {k: convert_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [convert_for_json(v) for v in obj]
    elif isinstance(obj, tuple):
        return tuple(convert_for_json(v) for v in obj)
    elif isinstance(obj, (np.integer,)):
        return int(obj)
    elif isinstance(obj, (np.floating,)):
        return float(obj)
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    elif pd.isna(obj):
        return None
    return obj


# ─── Store "lever to pull" model (2026-09) ─────────────────────────────────
# Per-store operational levers ranked by system leverage, validated against
# store-level correlations: Rack time is the dual lever (inside OTD <18 AND
# accuracy/B2B); Hutbot adoption is fully store-controllable with a large
# overall swing; make-line speed is the fastest route to the next Speed star
# (no accuracy penalty observed); then the quality/friction levers.
LEVER_PRIORITY = ["Rack (staging)", "Hutbot adoption", "Make-line speed",
                  "Late delivery", "Outages", "Negative survey", "Accuracy"]


# ─── 5-Star scoring mechanics (official bands, confirmed 2026-12) ──────────
# Overall 5-Star = 0.35*Win + 0.30*Speed + 0.20*HB + 0.075*Brand + 0.075*FSCC.
# Win / Speed / Hutbot are graded from a monthly % through discrete bands:
#   Win:   <42 / 42-49 / 49-55 / 55-62 / >=62
#   Speed: <35 / 35-44 / 44-53 / 53-70 / >=70   (share out-the-door <=18min)
#   HB:    <80 / 80-85 / 85-90 / 90-95 / >=95
# Brand/Core + FSCC are 3rd-party audits (7.5% each) and are not %-banded.
# Mirrored in fz_dashboard.html as PCT_BAND_THRESHOLDS -- keep both in sync.
STAR_THRESHOLDS = {
    "WIN":   {"col": "WIN_SCORE_ACTUAL",  "t": [42, 49, 55, 62], "w": 0.35, "label": "Win Score"},
    "SPEED": {"col": "SPEED_ACTUAL",      "t": [35, 44, 53, 70], "w": 0.30, "label": "Speed"},
    "HB":    {"col": "HB_ONTIME_ACTUAL",  "t": [80, 85, 90, 95], "w": 0.20, "label": "Hutbot"},
}


def _latest_metric(store_months, col):
    if col not in store_months.columns or "MONTHNUM" not in store_months.columns:
        return None
    sm = store_months.sort_values("MONTHNUM")
    v = pd.to_numeric(sm[col], errors="coerce")
    v = v[v.notna()]
    return float(v.iloc[-1]) if len(v) else None


def compute_next_star(store_months):
    """Per store: current % grade, next-star gap and weighted score gain."""
    ns = {}
    for _k, _cfg in STAR_THRESHOLDS.items():
        _act = _latest_metric(store_months, _cfg["col"])
        _e = {"a": round(_act, 1) if _act is not None else None, "gain": _cfg["w"]}
        if _act is not None:
            _st = 1 + sum(1 for _t in _cfg["t"] if _act >= _t)
            _e["star"] = _st
            if _st < 5:
                _tgt = _cfg["t"][_st - 1]
                _e["target"] = float(_tgt)
                _e["need"] = round(max(0.0, _tgt - _act), 1)
        ns[_k] = _e
    return ns


def _num_mean(store_months, col):
    if col not in store_months.columns:
        return None
    s = pd.to_numeric(store_months[col], errors="coerce")
    return float(s.mean()) if s.notna().any() else None


# ─── Operational / business metric parts (5-STAR_METRICS.md) ────────────────
# Short JSON keys -> source CSV columns, aligned to PERIOD_MONTHS per store.
# Ratios are recomputed at ANY level by summing the parts, then dividing
# (never average-the-averages). Delivery vs non-delivery branches split by
# whether the store carries delivery volume (TOT_DEL_BTN_5_120_CNT/TOT_DEL_CNT).
_STORE_PART_DEF = [
    # -- delivery branch --
    ("d30", "DEL_LESS_30"), ("g45", "DEL_GRT_45"), ("p10", "PROMISE_TIME_WITHIN_10"),
    ("dt", "DEL_TIME"), ("dtn", "DEL_TIME_CNT"),
    ("otd", "SUM_OUT_THE_DOOR_TIME"), ("otn", "TOT_DEL_OUT_THE_DOOR_TIME_CNT"),
    ("o18", "OUT_THE_DOOR_TIME_LT_18_CNT"),
    ("rk", "DEL_RACK_TIME"), ("rkn", "DEL_RACK_TIME_CNT"),
    ("dr", "DRIVE_TIME"), ("drn", "TOT_DEL_DRIVE_TIME_CNT"),
    ("das", "DAAS_DELIVERIES"), ("int", "INTERNAL_DELIVERIES"),
    ("mk", "MAKE_TIME"), ("mk4", "MAKE_LESS_4"),
    ("pr", "PROD_TIME"), ("prn", "PROD_TIME_CNT"), ("p15", "PROD_LESS_15"),
    ("bt", "TOT_DEL_BTN_5_120_CNT"),
    # -- non-delivery branch --
    ("nmk", "NON_DEL_MAKE_TIME"), ("nmk4", "NON_DEL_MAKE_TIME_LT_4_CNT"), ("nn", "TOT_NON_DEL_CNT"),
    ("np", "NON_DEL_PROD_TIME"), ("npc", "TOT_NON_DEL_PROD_TIME_CNT"), ("np15", "NON_DEL_PROD_LESS_15"),
    ("nra", "NON_DEL_RACK_TIME"), ("nrn", "NON_DEL_RACK_TIME_CNT"),
    # -- business (all stores) --
    ("sa", "CY_TOTAL_NET_SALES"), ("cs", "CY_SS_SALES_TNS"), ("ls", "LY_SS_SALES_TNS"),
    ("ct", "CY_SS_TRANS"), ("lt", "LY_SS_TRANS"), ("dg", "DIGITAL_ORDERSOURCE"), ("nd", "NON_DIGITAL_ORDERSOURCE"),
    ("cm", "CANCELS_MADE_AMT"), ("c2", "CANCELS_NOTMADE_AMT"), ("co", "AVAIL_CO_HOURS"),
    ("de", "AVAIL_DEL_HOURS"), ("wb", "WEB_DEACTIVATIONS"), ("ou", "PRODUCT_OUTAGES"),
    ("rg", "RGM_FLG"), ("po", "POLL_COUNT"),
]
_DEL_PART_KEYS = {"d30", "g45", "p10", "dt", "dtn", "otd", "otn", "o18", "rk", "rkn",
                  "dr", "drn", "das", "int", "mk", "mk4", "pr", "prn", "p15", "bt"}
_NON_PART_KEYS = {"nmk", "nmk4", "nn", "np", "npc", "np15", "nra", "nrn"}
_DEC1_PART_KEYS = {"co", "de"}  # hours: keep 1 decimal


def _store_parts(store_months):
    """Per-store monthly parts object (aligned to PERIOD_MONTHS). Only the
    branch(es) the store actually runs on plus business parts. All-zero series
    are omitted (JS summation treats missing as 0)."""
    months = PERIOD_MONTHS
    rows_m = {}
    for _, r in store_months.iterrows():
        rows_m[int(r["MONTHNUM"])] = r

    cache = {}

    def _g(m, col):
        k = (m, col)
        if k in cache:
            return cache[k]
        r = rows_m.get(m)
        v = None
        if r is not None:
            c = r.get(col)
            if c is not None:
                try:
                    f = float(c)
                    v = f if f == f else None  # NaN -> None
                except (TypeError, ValueError):
                    v = None
        cache[k] = v
        return v

    has_del = any((_g(m, "TOT_DEL_BTN_5_120_CNT") or 0) > 0 for m in months)
    if not has_del:
        has_del = any((_g(m, "TOT_DEL_CNT") or 0) > 0 for m in months)
    has_non = any((_g(m, "TOT_NON_DEL_CNT") or 0) > 0 for m in months)
    if not has_non:
        has_non = any((_g(m, "NON_DEL_PROD_TIME") or 0) > 0 for m in months)

    out = {}
    for key, col in _STORE_PART_DEF:
        if key in _DEL_PART_KEYS and not has_del:
            continue
        if key in _NON_PART_KEYS and not has_non:
            continue
        arr = [None] * len(months)
        anyv = False
        for i, m in enumerate(months):
            v = _g(m, col)
            if v is None:
                continue
            arr[i] = v
            if v != 0:
                anyv = True
        if anyv:
            if key in _DEC1_PART_KEYS:
                out[key] = [round(x, 1) if x is not None else None for x in arr]
            else:
                out[key] = [int(round(x)) if x is not None else None for x in arr]
    return out


def _ratio_mean(store_months, num_col, den_col):
    if num_col not in store_months.columns or den_col not in store_months.columns:
        return None
    n = pd.to_numeric(store_months[num_col], errors="coerce")
    d = pd.to_numeric(store_months[den_col], errors="coerce")
    r = (n / d).replace([np.inf, -np.inf], np.nan)
    return float(r.mean()) if r.notna().any() else None


def compute_store_levers(store_months):
    """Lever tags + callout metrics for one store (avg over its month rows)."""
    rack = _ratio_mean(store_months, "DEL_RACK_TIME", "TOT_DEL_CNT")
    mk = _ratio_mean(store_months, "MAKE_TIME", "TOT_DEL_CNT")
    late = _ratio_mean(store_months, "DEL_GRT_45", "TOT_DEL_CNT")
    r18 = _ratio_mean(store_months, "OUT_THE_DOOR_TIME_LT_18_CNT", "TOT_DEL_OUT_THE_DOOR_TIME_CNT")
    out = _ratio_mean(store_months, "PRODUCT_OUTAGES", "CY_SS_TRANS")
    if out is not None:
        out *= 100.0
    hb = _num_mean(store_months, "HB_ONTIME_STAR")
    osat = _num_mean(store_months, "OSAT_SCORE")
    acc = _num_mean(store_months, "ACCURACY_SCORE")
    tags = []
    if rack is not None and rack > 5.5:
        tags.append("Rack (staging)")
    if hb is not None and hb <= 2.0:
        tags.append("Hutbot adoption")
    if mk is not None and mk > 4.0:
        tags.append("Make-line speed")
    if late is not None and late > 0.12:
        tags.append("Late delivery")
    if out is not None and out > 0.05:
        tags.append("Outages")
    if osat is not None and osat > 0.26:
        tags.append("Negative survey")
    if acc is not None and acc < 0.35:
        tags.append("Accuracy")
    def _r(v, nd=1):
        return round(v, nd) if v is not None else None
    return {
        "lv": tags,
        "top": next((t for t in LEVER_PRIORITY if t in tags), ""),
        "lg": {"rack": _r(rack), "mk": _r(mk), "late": _r(late, 2),
               "r18": _r(r18, 2), "out": _r(out, 2), "hb": _r(hb),
               "osat": _r(osat, 2), "acc": _r(acc, 2)},
    }


# ─── Data Loading ──────────────────────────────────────────────────────────

def load_data():
    df = load_5star_from_snowflake()
    if df is not None:
        print("  (source: Snowflake)")
    else:
        print("Loading 5-Star.csv...")
        df = pd.read_csv(
            FIVESTAR_CSV,
            low_memory=False,
            dtype={"CHAINED_STORE_ID": str},
        )
    # Parse numeric columns
    for c in ["MONTHNUM"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    for c in ["OVERALL_FIVESTAR"] + STAR_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")

    for c in NUMERIC_ACTUALS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    # Operational/business metric parts (5-STAR_METRICS.md)
    for _k, _c in _STORE_PART_DEF:
        if _c in df.columns:
            df[_c] = pd.to_numeric(df[_c], errors="coerce")

    # Derived growth columns (SSSG / SSTG) — previous source carried them;
    # recompute from the same-store CY/LY fields present in 5-Star full.csv.
    for _ss, _cy, _ly in (("SSSG", "CY_SS_SALES_TNS", "LY_SS_SALES_TNS"),
                          ("SSTG", "CY_SS_TRANS", "LY_SS_TRANS")):
        if _cy in df.columns and _ly in df.columns:
            cyv = pd.to_numeric(df[_cy], errors="coerce")
            lyv = pd.to_numeric(df[_ly], errors="coerce")
            df[_ss] = cyv / lyv.replace(0, np.nan) - 1.0
        else:
            df[_ss] = np.nan

    # Customer-sentiment metrics (fraction 0-1): Taste + XM360 (Accuracy /
    # Speed / OSAT B2B). Rendered wherever Taste renders; all optional.
    for c in ["TASTE_SCORE", "ACCURACY_SCORE", "SPEED_SCORE", "OSAT_SCORE"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    print(f"  {len(df):,} rows loaded")

    # Store List - 7-7-26 v2.csv (STORE_LIST_CSV) is retired (2026-10) -- it
    # was a temporary stopgap from before Snowflake access existed, and every
    # field it used to supply (franchisee, area/region, lat/long, FOP) is
    # already pulled live in FIVESTAR_SQL above. Keeping its join around only
    # risked silently reverting a real-world change (a franchisee sale) back
    # to a stale 2026-07-07 snapshot, which is exactly what happened. Do not
    # reintroduce this file or any join against it.
    for c in ["LATITUDE", "LONGITUDE", "FAREADESC", "FREGIONDESC"]:
        if c not in df.columns:
            df[c] = None

    # Ensure FOP column exists (check OPX_FOP first, then FOP)
    if "OPX_FOP" in df.columns:
        df = df.rename(columns={"OPX_FOP": "FOP"})
    if "FOP" not in df.columns:
        df["FOP"] = "Unknown"

    # Ensure Director column exists (check OPX_DIRECTOR, then DIRECTOR)
    if "OPX_DIRECTOR" in df.columns:
        df = df.rename(columns={"OPX_DIRECTOR": "DIRECTOR"})
    if "DIRECTOR" not in df.columns:
        df["DIRECTOR"] = "Unknown"

    # OA_DISPLAY_ALIAS (e.g. Cellesha Steel -> OPEN) was previously applied
    # only inside load_store_zone_assignments()'s 15-zone CSV read -- it never
    # touched this live OPX_OA column, which is the one that actually drives
    # the OA-level grouping/zone pipeline (compute_single_zone, the FOP
    # dashboard rollup, workshop-by-OA matching, every per-store "oa" field).
    # Confirmed 2026-10: Snowflake's OPX_ALIGNMENT still lists her as the OA
    # of record on ~349 store-rows despite her having resigned, so she kept
    # showing up as a real, active OA everywhere that reads OPX_OA directly.
    # Normalize once, here, right after OPX_OA lands in df, so every
    # downstream consumer sees "OPEN" without needing its own patch.
    if "OPX_OA" in df.columns:
        df["OPX_OA"] = df["OPX_OA"].replace(OA_DISPLAY_ALIAS)

    # Overwrite CURR_FRAN_OWNER_NM from DSC.ALIGN_DIM_V1 -- the source of
    # truth for current ownership -- for every row of a store, not just its
    # latest month. FIVESTAR_SQL's own CURR_FRAN_OWNER_NM is a per-store-month
    # value and can disagree with itself across months during a sale (see
    # CURRENT_FRANCHISEE_SQL comment); reports only care about current
    # status, so every historical row should show the current owner too, not
    # whoever owned it at the time. Falls back to leaving FIVESTAR_SQL's own
    # value in place if Snowflake isn't reachable for this second pull.
    _current_fran = load_current_franchisee_map()
    if _current_fran:
        _sid_key = df["CHAINED_STORE_ID"].astype(str).str.strip().str.zfill(6)
        _fran_map_key = {str(k).strip().zfill(6): v for k, v in _current_fran.items()}
        _mapped = _sid_key.map(_fran_map_key)
        _hit = _mapped.notna()
        df.loc[_hit, "CURR_FRAN_OWNER_NM"] = _mapped[_hit]

    # ---- Franchisee normalization (2026-09): this franchisee shows up under
    # ---- two different spellings depending on source -- GARRETT MCGINN from
    # ---- the static store list, DONALD RIZZIE from live Snowflake (same
    # ---- person documented at load_alignment_data() and compute_fop_data(),
    # ---- which already check both spellings) -- normalized to Don Rizzie,
    # ---- attached to FOP Kelly Sharpe. This used to only catch GARRETT
    # ---- MCGINN because the store-list join always overwrote the live value
    # ---- with it; now that join is gap-fill-only (2026-10 fix), the live
    # ---- DONALD RIZZIE spelling needs to be caught here directly too.
    _fran_mask = df["CURR_FRAN_OWNER_NM"].astype(str).str.strip().str.upper().isin(("GARRETT MCGINN", "DONALD RIZZIE"))
    if _fran_mask.any():
        df.loc[_fran_mask, "CURR_FRAN_OWNER_NM"] = "DON RIZZIE"
        df.loc[_fran_mask, "FOP"] = "Kelly Sharpe"

    # ---- Equity restaurants (2026-12): same normalization pattern as above --
    # ---- display name "Pizza Hut Equity" instead of the legal LLC name, and
    # ---- OPX_FOP/OPX_DIRECTOR force-set since OPX_ALIGNMENT has no real
    # ---- assignment for this store set (see EQUITY_* constants above).
    _eq_mask = df["CURR_FRAN_OWNER_NM"].astype(str).str.strip().str.upper() == EQUITY_OWNER_RAW.upper()
    if _eq_mask.any():
        df.loc[_eq_mask, "CURR_FRAN_OWNER_NM"] = EQUITY_FRANCHISEE
        df.loc[_eq_mask, "FOP"] = EQUITY_FOP_DIRECTOR
        df.loc[_eq_mask, "DIRECTOR"] = EQUITY_FOP_DIRECTOR

        # Backfill real area/region coach info (see load_equity_area_region_map
        # docstring) -- FIVESTAR_SQL's FAREADESC/FREGIONDESC are 'N/A' for this
        # franchisee; AREADESC/REGIONDESC (not in this view) have the real values.
        _eq_area_region = load_equity_area_region_map()
        if _eq_area_region:
            _eq_sid_key = df.loc[_eq_mask, "CHAINED_STORE_ID"]
            _area_map = {k: v[0] for k, v in _eq_area_region.items() if v[0]}
            _region_map = {k: v[1] for k, v in _eq_area_region.items() if v[1]}
            _area_hit = _eq_sid_key.map(_area_map)
            _region_hit = _eq_sid_key.map(_region_map)
            for _col in ("FAREADESC", "AREA"):
                if _col in df.columns:
                    df.loc[_area_hit.index[_area_hit.notna()], _col] = _area_hit.dropna()
            for _col in ("FREGIONDESC", "REGION"):
                if _col in df.columns:
                    df.loc[_region_hit.index[_region_hit.notna()], _col] = _region_hit.dropna()

    return df


# OA name normalization (fixes typos in source CSVs, plus OA_DISPLAY_ALIAS --
# Workshops.csv's own OA_NAME column is a separate source from the main df's
# OPX_OA, so it needs the same "resigned OA -> OPEN" treatment independently).
_OA_NAME_FIXES = {"Hellen Lobacarro": "Hellen Lobaccaro", **OA_DISPLAY_ALIAS}


def load_workshops(df, run_date=None):
    """Load Workshops.csv, parse dates, compute baseline month, and join to main df for scores.
    Returns a dict of workshop data grouped by OA_NAME.

    run_date: the simulated/actual run date (default: today) -- used as "now"
    for each workshop's past/current/future classification below, so a
    --run-date-backdated regen classifies workshops the same way a real run
    on that date would have, instead of always using the real wall-clock
    date the script happens to execute on (fixed 2026-10: a historical
    --run-date rerun could mark a workshop "past" using today's real date
    even though, as of the date being simulated, it hadn't happened yet)."""
    if not WORKSHOPS_CSV.exists():
        print("  Workshops.csv not found, skipping workshop data")
        return {}

    w = pd.read_csv(WORKSHOPS_CSV, dtype={"STORE_NUMBER": str})
    if w.empty:
        return {}

    w["STORE_NUMBER"] = w["STORE_NUMBER"].str.strip()
    w["OA_NAME"] = w["OA_NAME"].str.strip().replace(_OA_NAME_FIXES)
    w["WORKSHOP_DATE"] = pd.to_datetime(w["WORKSHOP_DATE"], errors="coerce")

    # Deduplicate: remove exact row dupes, then collapse to one entry per store per date
    before = len(w)
    w = w.drop_duplicates(subset=["STORE_NUMBER", "WORKSHOP_DATE", "OA_NAME", "WORKSHOP_TYPE"])
    if before - len(w) > 0:
        print(f"  Removed {before - len(w)} duplicate workshop rows ({len(w)} unique)")

    w["workshop_month"] = w["WORKSHOP_DATE"].dt.month.astype(int)
    w["workshop_day"] = w["WORKSHOP_DATE"].dt.day.astype(int)

    last_data_month = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 6
    today = pd.Timestamp(run_date).normalize() if run_date is not None else pd.Timestamp.now().normalize()

    # Build store->franchisee, store->area, and store->dma lookups from main df.
    # Sort by month and take .last(), not .first() -- a store that changed
    # franchisee mid-year (confirmed 2026-10: 043469/043470 sold Ryan
    # Wasinger -> Thomas Jorgensen) otherwise gets stuck on whichever row
    # happens to come first (often January, the stale pre-sale owner), while
    # its siblings in the same Area show the current owner -- exactly the
    # "two franchisees in one Area" bug reported for Finley Klement's
    # "Brundage, Christina" Boot Camp area.
    _df_sorted = df.sort_values("MONTHNUM")
    _fran_cache = {}
    _area_cache = {}
    _dma_cache = {}
    if "CURR_FRAN_OWNER_NM" in df.columns:
        _fran_map = _df_sorted.groupby("CHAINED_STORE_ID")["CURR_FRAN_OWNER_NM"].last().to_dict()
        _fran_cache = {k: str(v) for k, v in _fran_map.items() if pd.notna(v)}
    if "FAREADESC" in df.columns:
        _area_map = _df_sorted.groupby("CHAINED_STORE_ID")["FAREADESC"].last().to_dict()
        _area_cache = {k: str(v) for k, v in _area_map.items() if pd.notna(v)}
    if "NIELSENDMADESC" in df.columns:
        _dma_map = _df_sorted.groupby("CHAINED_STORE_ID")["NIELSENDMADESC"].last().to_dict()
        _dma_cache = {k: str(v) for k, v in _dma_map.items() if pd.notna(v)}

    # Build a fast (store, month) -> score lookup, plus a parallel (store,
    # month) -> (sssg, sstg) growth lookup -- same winsorizing as
    # compute_zone_workshop_effectiveness's per-store comps (GROWTH_RATIO_BAND)
    # so a workshop entry's growth figures agree with the Boot Camp
    # Effectiveness summary tables, even though this is a separate code path
    # (per-workshop-entry baseline/30/60/90, not the Overall/by-tier groups).
    _score_lookup = {}
    _growth_lookup = {}
    _grow_lo, _grow_hi = GROWTH_RATIO_BAND
    _has_sssg_col = "SSSG" in df.columns
    _has_sstg_col = "SSTG" in df.columns
    for _, r in df.iterrows():
        _key = (r["CHAINED_STORE_ID"], int(r["MONTHNUM"]))
        _score_lookup[_key] = (
            float(r["OVERALL_FIVESTAR"]) if pd.notna(r["OVERALL_FIVESTAR"]) else None,
            int(r["_tier"]) if pd.notna(r["_tier"]) else None,
            str(r["_binding"]) if pd.notna(r["_binding"]) else None,
        )
        _sssg_r = pd.to_numeric(r.get("SSSG"), errors="coerce") if _has_sssg_col else None
        _sstg_r = pd.to_numeric(r.get("SSTG"), errors="coerce") if _has_sstg_col else None
        _growth_lookup[_key] = (
            float(max(_grow_lo - 1.0, min(_grow_hi - 1.0, _sssg_r))) if _sssg_r is not None and pd.notna(_sssg_r) else None,
            float(max(_grow_lo - 1.0, min(_grow_hi - 1.0, _sstg_r))) if _sstg_r is not None and pd.notna(_sstg_r) else None,
        )

    def _growth_avg(sid, months):
        """Mean (sssg, sstg) over whatever of the given months have data --
        mirrors the score baseline/period averaging just below (uses whatever
        subset exists, never requires every month)."""
        sssg_vals, sstg_vals = [], []
        for m in months:
            g = _growth_lookup.get((sid, m))
            if not g:
                continue
            if g[0] is not None:
                sssg_vals.append(g[0])
            if g[1] is not None:
                sstg_vals.append(g[1])
        sssg = round(sum(sssg_vals) / len(sssg_vals), 4) if sssg_vals else None
        sstg = round(sum(sstg_vals) / len(sstg_vals), 4) if sstg_vals else None
        return sssg, sstg

    def _rolling3(sid, cmonth, offset_start):
        """Rolling 3-month average centered at cmonth+offset_start .. cmonth+offset_start+2.
        Returns (avg, tier, binding) if all 3 months have valid scores, else (None, None, None)."""
        scores, tiers, bindings = [], [], []
        for i in range(3):
            m = cmonth + offset_start + i
            key = (sid, m)
            if key not in _score_lookup:
                return None, None, None
            s, t, b = _score_lookup[key]
            if s is None:
                return None, None, None
            scores.append(s)
            tiers.append(t)
            bindings.append(b)
        return round(sum(scores) / 3, 2), tiers[-1], bindings[-1]

    results = {}
    for _, row in w.iterrows():
        sid = row["STORE_NUMBER"]
        oa = row["OA_NAME"]
        ws_month = int(row["workshop_month"])
        ws_day = int(row["workshop_day"]) if pd.notna(row.get("workshop_day")) else 1
        ws_type = str(row["WORKSHOP_TYPE"]).strip()
        ws_id = str(row.get("WORKSHOP_ID", "")).strip() if "WORKSHOP_ID" in row.index else ""
        host_raw = row.get("HOST_STORE", "")
        if pd.notna(host_raw) and str(host_raw).strip().upper() not in ("NA", "NAN", "NONE", ""):
            # Zero-pad to the standard 6-digit store number -- HOST_STORE can
            # come back as a bare int (missing the leading zero) or a float
            # (trailing ".0") depending on whether the column had any blanks,
            # same normalization _sid() uses in load_alignment_data().
            _hv = str(int(host_raw)) if isinstance(host_raw, float) else str(host_raw).strip()
            host_store = _hv.zfill(6) if _hv.isdigit() and len(_hv) < 6 else _hv
        else:
            host_store = ""
        date_str = str(row["WORKSHOP_DATE"].strftime("%Y-%m-%d")) if pd.notna(row["WORKSHOP_DATE"]) else ""
        is_bootcamp = "rising" not in ws_type.lower()

        # Classify: past if workshop date is behind us (relative to `today`,
        # computed once above from run_date), even if data hasn't landed yet
        ws_date = row["WORKSHOP_DATE"]
        if pd.notna(ws_date) and ws_date.date() < today.date():
            status = "past"
        elif ws_month > last_data_month:
            status = "future"
        elif ws_month == last_data_month:
            status = "current"
        else:
            status = "past"

        # Determine baseline anchor from date:
        # If workshop is on/after the 15th, prior month's 5-star is available → anchor = ws_month - 1
        # If workshop is before the 15th, need to go back one more → anchor = ws_month - 2
        if ws_day >= 15:
            anchor = ws_month - 1
        else:
            anchor = ws_month - 2
        bench_score = None
        bench_tier = None
        bench_binding = None
        bench_sssg = None
        bench_sstg = None
        pre_score = None
        pre_month = None
        post_scores = []
        bl_months = [anchor - 2, anchor - 1, anchor]
        has_anchor = any(m in PERIOD_MONTHS for m in bl_months)
        if has_anchor:
            # Baseline = average of available months ending at anchor
            # Use whatever data we have (1, 2, or 3 months) — don't require all 3
            bl_scores = []
            for bm in bl_months:
                key = (sid, bm)
                if key in _score_lookup:
                    s, t, b = _score_lookup[key]
                    if s is not None:
                        bl_scores.append((s, t, b))
            if bl_scores:
                bench_score = round(sum(x[0] for x in bl_scores) / len(bl_scores), 2)
                bench_tier = bl_scores[-1][1]   # tier from last available month
                bench_binding = bl_scores[-1][2] # binding from last available month
            bench_sssg, bench_sstg = _growth_avg(sid, bl_months)
            # Pre-score: 3 months before baseline start (for pre-workshop trajectory)
            pre_key = (sid, anchor - 5)
            if pre_key in _score_lookup:
                ps, _, _ = _score_lookup[pre_key]
                if ps is not None:
                    pre_score = ps
                    pre_month = anchor - 5
        # Follow-up scores: only show when ALL months in the period have data
        if status in ("past", "current") and has_anchor:
            followup_start = ws_month + 1  # first month after the workshop
            for period_days, n_months in [(30, 1), (60, 2), (90, 3)]:
                period_months = list(range(followup_start, followup_start + n_months))
                period_scores = []
                for pm in period_months:
                    key = (sid, pm)
                    if key in _score_lookup:
                        s, _, _ = _score_lookup[key]
                        if s is not None:
                            period_scores.append(s)
                if len(period_scores) == n_months:
                    avg_score = round(sum(period_scores) / len(period_scores), 2)
                    p_sssg, p_sstg = _growth_avg(sid, period_months)
                    post_scores.append({
                        "period": period_days,
                        "label": f"{period_days}-day",
                        "score": avg_score,
                        "months": period_months,
                        "sssg": p_sssg,
                        "sstg": p_sstg,
                    })

        entry = {
            "store": sid,
            "date": date_str,
            "type": ws_type,
            "workshop_id": ws_id,
            "workshop_month": ws_month,
            "host_store": host_store,
            "baseline_month": anchor,
            "baseline_score": bench_score,
            "baseline_tier": bench_tier,
            "baseline_binding": bench_binding,
            "baseline_sssg": bench_sssg,
            "baseline_sstg": bench_sstg,
            "pre_score": pre_score,
            "pre_month": pre_month,
            "post_scores": post_scores,
            "status": status,
            "franchisee": _fran_cache.get(sid, ""),
            "area": _area_cache.get(sid, ""),
            "dma": _dma_cache.get(sid, ""),
        }

        if "rising" in ws_type.lower():
            type_key = "rising_star"
        else:
            type_key = "boot_camp"
        results.setdefault(oa, {}).setdefault(type_key, []).append(entry)

    # Add summary counts per OA for both types (count unique workshops, not store entries)
    for oa in results:
        for tk in ("boot_camp", "rising_star"):
            lst = results[oa].get(tk, [])
            results[oa][f"n_{tk}_past"] = len({e.get("workshop_id") for e in lst if e["status"] == "past" and e.get("workshop_id")})
            results[oa][f"n_{tk}_future"] = len({e.get("workshop_id") for e in lst if e["status"] == "future" and e.get("workshop_id")})

    # Count unique workshops across all OAs for the print statement
    all_bc_ids = set()
    all_rs_ids = set()
    for v in results.values():
        for e in v.get("boot_camp", []):
            wid = e.get("workshop_id", "")
            if wid:
                all_bc_ids.add(wid)
        for e in v.get("rising_star", []):
            wid = e.get("workshop_id", "")
            if wid:
                all_rs_ids.add(wid)
    print(f"  Loaded {len(w)} store entries ({len(all_bc_ids)} boot camp workshops, {len(all_rs_ids)} rising star workshops), {len(results)} OAs represented")
    return results


def compute_workshop_effectiveness(df, workshops_by_oa):
    """Compute trajectory lift for workshop stores: each store serves as its own control.
    Compares the pre-workshop trend to the post-workshop change.
    Shows how workshops change store trajectories vs tier-matched control stores."""
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 6
    last_label = MONTH_LABELS[-1] if MONTH_LABELS else str(last_m)

    def _earliest_before(df_lookup, sid, month, max_back=5):
        """Find the earliest available month going back from `month`, up to max_back months."""
        for back in range(max_back, 0, -1):
            key = (sid, month - back)
            if key in df_lookup:
                s, _, _ = df_lookup[key]
                if s is not None:
                    return s, month - back
        return None, None

    def _control_baseline(df_lookup, sid, anchor):
        """Compute control baseline using available months (1-3) ending at anchor, same logic as workshop."""
        bl_months = [anchor - 2, anchor - 1, anchor]
        scores = []
        for bm in bl_months:
            key = (sid, bm)
            if key in df_lookup:
                s, _, _ = df_lookup[key]
                if s is not None:
                    scores.append(s)
        if scores:
            return round(sum(scores) / len(scores), 2), len(scores)
        return None, 0

    def _effectiveness(entries, ws_type_label, control_tier):
        """Compute trajectory lift for stores that attended workshops."""
        # Build lookup for workshop stores
        ws_store_set = set(e["store"] for e in entries if e["status"] == "past")

        # Build score lookup from df
        df_lookup = {}
        for _, row in df.iterrows():
            sid = str(row["CHAINED_STORE_ID"])
            mn = int(row["MONTHNUM"])
            s = float(row["OVERALL_FIVESTAR"]) if pd.notna(row["OVERALL_FIVESTAR"]) else None
            t = int(row["_tier"]) if pd.notna(row.get("_tier")) else None
            b = str(row["_binding"]) if pd.notna(row.get("_binding")) else None
            if s is not None:
                df_lookup[(sid, mn)] = (s, t, b)

        # ── Variable group: all workshopped stores ──
        var_baselines = []
        var_latests = []
        var_deltas = []
        var_pre_scores = []
        var_pre_months_list = []
        var_post_months_list = []
        var_pre_monthlies = []
        var_post_monthlies = []
        var_lifts = []

        for e in entries:
            if e["status"] != "past":
                continue
            if e["baseline_score"] is None or not e["post_scores"]:
                continue
            bm = e["baseline_month"]
            bm_score = e["baseline_score"]
            # Use latest available follow-up period (90 > 60 > 30)
            latest_post = max(e["post_scores"], key=lambda x: x["period"])
            lt_score = latest_post["score"]
            lt_period_months = len(latest_post.get("months", []))

            delta = lt_score - bm_score
            var_baselines.append(bm_score)
            var_latests.append(lt_score)
            var_deltas.append(delta)

            # Pre-score: earliest available month before baseline window
            pre_score, pre_month = _earliest_before(df_lookup, e["store"], bm - 2, max_back=5)
            if pre_score is not None and pre_month is not None:
                pre_change = bm_score - pre_score
                pre_months = bm - pre_month
                post_change = lt_score - bm_score
                post_months = lt_period_months
                var_pre_scores.append(pre_score)
                var_pre_months_list.append(pre_months)
                var_post_months_list.append(post_months)
                if pre_months > 0:
                    var_pre_monthlies.append(pre_change / pre_months)
                if post_months > 0:
                    var_post_monthlies.append(post_change / post_months)
                    var_lifts.append((post_change / post_months) - (pre_change / pre_months if pre_months > 0 else 0))

        n_var = len(var_baselines)
        if n_var == 0:
            return None

        n_improved = sum(1 for d in var_deltas if d >= 0)
        n_not_improved = n_var - n_improved

        # ── Control group: tier-matched stores without workshops ──
        # Use the median baseline month from workshop stores for comparability
        ctrl_anchors = [e["baseline_month"] for e in entries if e["status"] == "past" and e.get("baseline_month")]
        ctrl_bm_month = int(sorted(ctrl_anchors)[len(ctrl_anchors) // 2]) if ctrl_anchors else last_m - 1

        ctrl_baselines = []
        ctrl_latests = []
        ctrl_deltas = []
        ctrl_pre_scores_list = []
        ctrl_pre_monthlies = []
        ctrl_post_monthlies = []
        ctrl_lifts = []

        for sid in df["CHAINED_STORE_ID"].unique():
            if sid in ws_store_set:
                continue
            # Control baseline: available months ending at same anchor as workshops
            ctrl_bm_s, n_months = _control_baseline(df_lookup, sid, ctrl_bm_month)
            if ctrl_bm_s is None:
                continue
            # Control pre: earliest available month before baseline window
            ctrl_pre_s, ctrl_pre_month = _earliest_before(df_lookup, sid, ctrl_bm_month - 2, max_back=5)
            if ctrl_pre_s is None:
                continue
            # Control latest: same month as workshop latest
            lt_r = df_lookup.get((sid, last_m))
            if lt_r is None:
                continue
            lt_s = lt_r[0]
            # Filter to correct tier (use tier at baseline month)
            tier_val = lt_r[1]  # tier from latest month
            if tier_val is None or tier_val != control_tier:
                continue
            ctrl_delta = lt_s - ctrl_bm_s
            ctrl_baselines.append(ctrl_bm_s)
            ctrl_latests.append(lt_s)
            ctrl_deltas.append(ctrl_delta)
            ctrl_pre_scores_list.append(ctrl_pre_s)
            pre_change = ctrl_bm_s - ctrl_pre_s
            pre_months = ctrl_bm_month - ctrl_pre_month
            post_change = lt_s - ctrl_bm_s
            post_months = last_m - ctrl_bm_month
            if pre_months > 0:
                ctrl_pre_monthlies.append(pre_change / pre_months)
            if post_months > 0:
                ctrl_post_monthlies.append(post_change / post_months)
                ctrl_lifts.append((post_change / post_months) - (pre_change / pre_months if pre_months > 0 else 0))

        ctrl_n = len(ctrl_baselines)
        ctrl_data = None
        if ctrl_n > 0:
            ctrl_n_improved = sum(1 for d in ctrl_deltas if d >= 0)
            ctrl_data = {
                "n": ctrl_n,
                "n_improved": ctrl_n_improved,
                "n_not_improved": ctrl_n - ctrl_n_improved,
                "avg_baseline": round(sum(ctrl_baselines) / ctrl_n, 2),
                "avg_latest": round(sum(ctrl_latests) / ctrl_n, 2),
                "avg_delta": round(sum(ctrl_deltas) / ctrl_n, 3),
                "avg_pre_monthly": round(sum(ctrl_pre_monthlies) / len(ctrl_pre_monthlies), 3) if ctrl_pre_monthlies else None,
                "avg_post_monthly": round(sum(ctrl_post_monthlies) / len(ctrl_post_monthlies), 3) if ctrl_post_monthlies else None,
                "avg_lift": round(sum(ctrl_lifts) / len(ctrl_lifts), 3) if ctrl_lifts else None,
            }

        n_workshops = len({e.get("workshop_id") for e in entries if e.get("workshop_id")}) or len(entries)
        past_entries = [e for e in entries if e["status"] == "past"]
        future_entries = [e for e in entries if e["status"] == "future"]
        n_past = len(past_entries)
        n_future = len(future_entries)
        avg_pre_mo = round(sum(var_pre_monthlies) / len(var_pre_monthlies), 3) if var_pre_monthlies else None
        avg_post_mo = round(sum(var_post_monthlies) / len(var_post_monthlies), 3) if var_post_monthlies else None
        avg_lift = round(sum(var_lifts) / len(var_lifts), 3) if var_lifts else None

        return {
            "n_workshops": n_workshops,
            "n_stores": n_var,
            "n_improved": n_improved,
            "n_not_improved": n_not_improved,
            "total_workshopped": n_past,
            "n_future": n_future,
            "baseline_period": f"M{ctrl_bm_month}",
            "latest_period": last_label,
            "trajectory": {
                "n": n_var,
                "avg_baseline": round(sum(var_baselines) / n_var, 2),
                "avg_latest": round(sum(var_latests) / n_var, 2),
                "avg_delta": round(sum(var_deltas) / n_var, 3),
                "avg_pre_monthly": avg_pre_mo,
                "avg_post_monthly": avg_post_mo,
                "avg_lift_monthly": avg_lift,
            },
            "control": ctrl_data,
        }

    all_boot = []
    all_rising = []
    for oa, odata in workshops_by_oa.items():
        all_boot.extend(odata.get("boot_camp", []))
        all_rising.extend(odata.get("rising_star", []))

    result = {}
    bc = _effectiveness(all_boot, "Boot Camp", 1)
    if bc:
        result["boot_camp"] = bc
    rs = _effectiveness(all_rising, "Rising Star", 2)
    if rs:
        result["rising_star"] = rs

    return result


def compute_zone_workshop_effectiveness(zone_df, zone_workshops, workshop_key="boot_camp", target_tier=1):
    """Compute workshop effectiveness (Boot Camp or Rising Star) for a single
    zone or national roll-up. Compares workshop attendees vs. non-attending
    control stores, including a per-component (5-Star pillars + XM360/Taste)
    baseline-vs-latest breakdown for the attended and control groups -- both
    overall and broken out by tier -- so a drill-down can show which specific
    component is driving (or not) the gap between the two groups.

    The top-level "Overall" row is NOT tier-matched: Variable = every store
    that attended this workshop type (any tier -- workshops aren't exclusive
    to one tier), Control = every store in the zone that did NOT attend this
    workshop type (any tier). The tier-matched comparison (this workshop's
    nominal target tier vs. its own tier's control) lives in the by-tier
    breakout instead, at by_tier[str(target_tier)] (fixed 2026-10; Overall
    control used to be filtered to target_tier only, understating the
    comparison population).

    workshop_key: which workshop list to read off zone_workshops ("boot_camp"
    or "rising_star").
    target_tier: the tier this workshop type is nominally aimed at (Boot Camp
    -> 1, Rising Star -> 2) -- documents intent only; the by-tier breakout
    covers all three tiers regardless of attendee mix or this value.
    """
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 6
    last_label = MONTH_LABELS[-1] if MONTH_LABELS else str(last_m)

    bc_entries = zone_workshops.get(workshop_key, [])
    past_bc = [e for e in bc_entries if e["status"] == "past"]

    if not past_bc:
        return None

    # Build score + component lookup for this zone only
    df_lookup = {}
    for _, row in zone_df.iterrows():
        sid = str(row["CHAINED_STORE_ID"])
        mn = int(row["MONTHNUM"])
        s = float(row["OVERALL_FIVESTAR"]) if pd.notna(row["OVERALL_FIVESTAR"]) else None
        t = int(row["_tier"]) if pd.notna(row.get("_tier")) else None
        comps = {}
        for src_col, key, _label, _kind in WORKSHOP_COMPONENT_SPEC:
            v = pd.to_numeric(row.get(src_col), errors="coerce") if src_col in zone_df.columns else None
            comps[key] = float(v) if v is not None and pd.notna(v) else None
        # Same-store sales growth (SSSG) -- Overall-only (not part of the by-tier
        # component breakdown): a noisier, sales-side complement to the 5-Star/
        # XM360 quality signal above, and only available for stores with 12+
        # months of tenure (needs a year-ago comparable), so coverage is lower.
        sssg_v = pd.to_numeric(row.get("SSSG"), errors="coerce") if "SSSG" in zone_df.columns else None
        if sssg_v is not None and pd.notna(sssg_v):
            _lo, _hi = GROWTH_RATIO_BAND
            comps["SSSG"] = float(max(_lo - 1.0, min(_hi - 1.0, sssg_v)))
        else:
            comps["SSSG"] = None
        # SSTG (Same Store Transactions Growth) -- same noisy-sales-side-complement
        # treatment as SSSG above, kept as a separate key so both can be shown
        # side by side (SSSG = are sales growing, SSTG = is traffic growing).
        sstg_v = pd.to_numeric(row.get("SSTG"), errors="coerce") if "SSTG" in zone_df.columns else None
        if sstg_v is not None and pd.notna(sstg_v):
            _lo, _hi = GROWTH_RATIO_BAND
            comps["SSTG"] = float(max(_lo - 1.0, min(_hi - 1.0, sstg_v)))
        else:
            comps["SSTG"] = None
        if s is not None:
            df_lookup[(sid, mn)] = (s, t, comps)

    def _avg_components(sid, months):
        sums, counts = {}, {}
        for m in months:
            rec = df_lookup.get((sid, m))
            if not rec:
                continue
            for k, v in rec[2].items():
                if v is not None:
                    sums[k] = sums.get(k, 0.0) + v
                    counts[k] = counts.get(k, 0) + 1
        return {k: sums[k] / counts[k] for k in sums}

    def _component_group_avg(dicts):
        """Returns (averages, counts) -- counts is the number of restaurants
        with non-null data for each component key, which can differ component
        to component (e.g. XM360 fields are missing more often than 5-Star
        pillars) and is surfaced in the UI as a per-cell tooltip."""
        sums, counts = {}, {}
        for d in dicts:
            for k, v in d.items():
                if v is not None:
                    sums[k] = sums.get(k, 0.0) + v
                    counts[k] = counts.get(k, 0) + 1
        avgs = {k: round(sums[k] / counts[k], 4) for k in sums}
        return avgs, counts

    def _component_rows(bl_dicts, period_dicts):
        """period_dicts: {30: [...], 60: [...], 90: [...]} of per-store component
        dicts for that follow-up window (var groups: each store's own 30/60/90-day
        checkpoint; control groups: the same single current-snapshot list repeated
        for all three, since controls have no workshop date to anchor a window to)."""
        bl_avg, bl_n = _component_group_avg(bl_dicts)
        period_avgs, period_n = {}, {}
        for p in (30, 60, 90):
            period_avgs[p], period_n[p] = _component_group_avg(period_dicts[p])
        rows = {}
        for _src, key, label, kind in WORKSHOP_COMPONENT_SPEC:
            b = bl_avg.get(key)
            row = {
                "label": label,
                "kind": kind,
                "baseline": round(b, 4) if b is not None else None,
                "n_baseline": bl_n.get(key, 0),
            }
            for p in (30, 60, 90):
                v = period_avgs[p].get(key)
                row[f"p{p}"] = round(v, 4) if v is not None else None
                row[f"d{p}"] = round(v - b, 4) if (v is not None and b is not None) else None
                row[f"n{p}"] = period_n[p].get(key, 0)
            rows[key] = row
        return rows

    def _ctrl_periods(lt_dicts):
        return {30: lt_dicts, 60: lt_dicts, 90: lt_dicts}

    def _growth_pair(key, bl_dicts, lt_dicts):
        """Baseline-vs-latest growth metric (SSSG or SSTG), mirroring
        avg_baseline/avg_latest's own definition (each store's own baseline
        window vs. its own latest checkpoint for var; the fixed current
        window for control). Shown for both the Overall group and each
        by-tier breakout row -- not just Overall (fixed 2026-10)."""
        bl_avg = _component_group_avg(bl_dicts)[0].get(key)
        lt_avg = _component_group_avg(lt_dicts)[0].get(key)
        n_bl = sum(1 for d in bl_dicts if d.get(key) is not None)
        n_lt = sum(1 for d in lt_dicts if d.get(key) is not None)
        if n_bl == 0 and n_lt == 0:
            return None
        return {
            "baseline": bl_avg,
            "latest": lt_avg,
            "delta": round(lt_avg - bl_avg, 4) if (bl_avg is not None and lt_avg is not None) else None,
            "n_baseline": n_bl,
            "n_latest": n_lt,
        }

    # Variable group: workshop stores with baseline + follow-up.
    # Workshops aren't exclusively aimed at one tier -- other tiers attend too --
    # so track each attendee's baseline tier for the by-tier breakout below.
    ws_store_set = set(e["store"] for e in past_bc)
    var_baselines, var_latests, var_deltas, var_tiers = [], [], [], []
    var_bl_comps, var_lt_comps = [], []
    var_period_comps = {30: [], 60: [], 90: []}

    for e in past_bc:
        if e["baseline_score"] is None or not e["post_scores"]:
            continue
        bm = e["baseline_score"]
        latest_post = max(e["post_scores"], key=lambda x: x["period"])
        lt = latest_post["score"]
        var_baselines.append(bm)
        var_latests.append(lt)
        var_deltas.append(lt - bm)
        var_tiers.append(e.get("baseline_tier"))
        sid_e = e.get("store")
        bl_months_e = [e["baseline_month"] - 2, e["baseline_month"] - 1, e["baseline_month"]]
        var_bl_comps.append(_avg_components(sid_e, bl_months_e))
        var_lt_comps.append(_avg_components(sid_e, latest_post.get("months") or []))
        posts_by_period = {x["period"]: x for x in e["post_scores"]}
        for p in (30, 60, 90):
            pe = posts_by_period.get(p)
            var_period_comps[p].append(_avg_components(sid_e, pe["months"]) if pe else {})

    n_var = len(var_baselines)

    # Total attended, regardless of whether they've reached a measurable
    # (30-day+) follow-up yet -- separate from n_var above, which only counts
    # the subset old enough to have a closed-out checkpoint. Lets each row
    # report "ever had a workshop" and "reached 30+ days" (measurable)
    # separately instead of silently dropping the too-recent ones. One row
    # per store (its most recent workshop of this type, if it had more than one).
    _latest_past_by_store = {}
    for e in past_bc:
        sid = e.get("store")
        if sid is None:
            continue
        prev = _latest_past_by_store.get(sid)
        if prev is None or (e.get("date") or "") >= (prev.get("date") or ""):
            _latest_past_by_store[sid] = e
    total_attended = len(_latest_past_by_store)
    total_attended_tiers = [e.get("baseline_tier") for e in _latest_past_by_store.values()]

    if n_var == 0 and total_attended == 0:
        return None

    n_improved = sum(1 for d in var_deltas if d >= 0)
    n_not_improved = n_var - n_improved

    # Control group: stores in zone that did NOT attend this workshop type, at any tier.
    ctrl_baselines, ctrl_latests, ctrl_deltas, ctrl_tiers = [], [], [], []
    ctrl_bl_comps, ctrl_lt_comps = [], []

    for sid in zone_df["CHAINED_STORE_ID"].unique():
        if sid in ws_store_set:
            continue
        # Control baseline: available months
        bl_scores = []
        for bm in range(last_m - 2, last_m + 1):
            key = (sid, bm)
            if key in df_lookup:
                s, t, _c = df_lookup[key]
                if s is not None:
                    bl_scores.append((s, t))
        if not bl_scores:
            continue
        ctrl_bm = round(sum(x[0] for x in bl_scores) / len(bl_scores), 2)
        # Tier from the 3-month trailing average itself (not the single latest
        # month) -- matches the Tier 1 Opportunity section's definition so a
        # store's tier bucket never disagrees between the two features.
        ctrl_tier = classify_tier(ctrl_bm)
        # Control latest
        lt_key = (sid, last_m)
        if lt_key not in df_lookup:
            continue
        lt_s, _t2, _c2 = df_lookup[lt_key]
        if lt_s is None:
            continue
        ctrl_baselines.append(ctrl_bm)
        ctrl_latests.append(lt_s)
        ctrl_deltas.append(lt_s - ctrl_bm)
        ctrl_tiers.append(ctrl_tier)
        ctrl_bl_comps.append(_avg_components(sid, list(range(last_m - 2, last_m + 1))))
        ctrl_lt_comps.append(_avg_components(sid, [last_m]))

    def _group_stats(baselines, latests, deltas, bl_comps, period_comps):
        n = len(baselines)
        if n == 0:
            return None
        n_imp = sum(1 for d in deltas if d >= 0)
        return {
            "n": n,
            "n_improved": n_imp,
            "n_not_improved": n - n_imp,
            "avg_baseline": round(sum(baselines) / n, 2),
            "avg_latest": round(sum(latests) / n, 2),
            "avg_delta": round(sum(deltas) / n, 3),
            "components": _component_rows(bl_comps, period_comps),
        }

    def _filter_by_tier(items, tiers, tier):
        return [x for x, t in zip(items, tiers) if t == tier]

    # Overall control: every non-attending store in the zone, regardless of
    # tier -- paired against Variable = every attendee of this workshop type
    # (also all tiers, since workshops aren't tier-exclusive; see above). The
    # target-tier-only comparison still lives below in by_tier[target_tier].
    ctrl_data = _group_stats(
        ctrl_baselines, ctrl_latests, ctrl_deltas, ctrl_bl_comps,
        _ctrl_periods(ctrl_lt_comps),
    )
    if ctrl_data:
        ctrl_data["sssg"] = _growth_pair("SSSG", ctrl_bl_comps, ctrl_lt_comps)
        ctrl_data["sstg"] = _growth_pair("SSTG", ctrl_bl_comps, ctrl_lt_comps)

    # By-tier breakout: attendees vs. non-attending control, within each tier.
    # A tier can have attendees who haven't reached a measurable checkpoint yet
    # (total_attended > 0, t_var is None) -- still shown, just with the
    # measurable stats blank, rather than silently dropping the row.
    by_tier = {}
    for t in (1, 2, 3):
        t_total_attended = sum(1 for tt in total_attended_tiers if tt == t)
        t_var = _group_stats(
            _filter_by_tier(var_baselines, var_tiers, t),
            _filter_by_tier(var_latests, var_tiers, t),
            _filter_by_tier(var_deltas, var_tiers, t),
            _filter_by_tier(var_bl_comps, var_tiers, t),
            {p: _filter_by_tier(var_period_comps[p], var_tiers, t) for p in (30, 60, 90)},
        )
        t_ctrl = _group_stats(
            _filter_by_tier(ctrl_baselines, ctrl_tiers, t),
            _filter_by_tier(ctrl_latests, ctrl_tiers, t),
            _filter_by_tier(ctrl_deltas, ctrl_tiers, t),
            _filter_by_tier(ctrl_bl_comps, ctrl_tiers, t),
            _ctrl_periods(_filter_by_tier(ctrl_lt_comps, ctrl_tiers, t)),
        )
        if t_var is None and t_ctrl is None and t_total_attended == 0:
            continue
        t_lift = None
        if t_var is not None and t_ctrl is not None:
            t_lift = round(t_var["avg_delta"] - t_ctrl["avg_delta"], 3)
        if t_var is not None:
            _t_var_bl = _filter_by_tier(var_bl_comps, var_tiers, t)
            _t_var_lt = _filter_by_tier(var_lt_comps, var_tiers, t)
            t_var["sssg"] = _growth_pair("SSSG", _t_var_bl, _t_var_lt)
            t_var["sstg"] = _growth_pair("SSTG", _t_var_bl, _t_var_lt)
        if t_ctrl is not None:
            _t_ctrl_bl = _filter_by_tier(ctrl_bl_comps, ctrl_tiers, t)
            _t_ctrl_lt = _filter_by_tier(ctrl_lt_comps, ctrl_tiers, t)
            t_ctrl["sssg"] = _growth_pair("SSSG", _t_ctrl_bl, _t_ctrl_lt)
            t_ctrl["sstg"] = _growth_pair("SSTG", _t_ctrl_bl, _t_ctrl_lt)
        by_tier[str(t)] = {"var": t_var, "control": t_ctrl, "lift": t_lift, "total_attended": t_total_attended}

    # Unique workshop count
    n_workshops = len({e.get("workshop_id") for e in past_bc if e.get("workshop_id")}) or len(past_bc)
    future_bc = [e for e in bc_entries if e["status"] == "future"]
    n_future = len({e.get("workshop_id") for e in future_bc if e.get("workshop_id")}) or len(future_bc)

    avg_delta = round(sum(var_deltas) / n_var, 3) if n_var else None
    lift = None
    if ctrl_data and ctrl_data["n"] > 0 and avg_delta is not None:
        lift = round(avg_delta - ctrl_data["avg_delta"], 3)

    trajectory = {
        "n": n_var,
        "n_improved": n_improved,
        "n_not_improved": n_not_improved,
        "avg_baseline": round(sum(var_baselines) / n_var, 2) if n_var else None,
        "avg_latest": round(sum(var_latests) / n_var, 2) if n_var else None,
        "avg_delta": avg_delta,
        "total_attended": total_attended,
    }
    if n_var:
        trajectory["components"] = _component_rows(var_bl_comps, var_period_comps)
        trajectory["sssg"] = _growth_pair("SSSG", var_bl_comps, var_lt_comps)
        trajectory["sstg"] = _growth_pair("SSTG", var_bl_comps, var_lt_comps)

    return {
        "n_workshops": n_workshops,
        "n_stores": n_var,
        "n_improved": n_improved,
        "n_not_improved": n_not_improved,
        "total_workshopped": len(past_bc),
        "total_attended": total_attended,
        "n_future": n_future,
        "trajectory": trajectory,
        "control": ctrl_data,
        "lift": lift,
        "by_tier": by_tier,
        "baseline_period": f"M{last_m - 1}",
        "latest_period": last_label,
    }


def filter_analysis_data(df):
    """Filter to active stores Jan-Dec 2026 with valid 5-Star scores.
    Detects available months and sets global PERIODS, MONTH_LABELS, PERIOD_MONTHS, REPORT_YEAR."""
    global PERIODS, MONTH_LABELS, PERIOD_MONTHS, REPORT_YEAR, CLOSED_SINCE_JAN

    df = df.copy()
    df["_year"] = df["YEARNO"].astype(str).str.extract(r"(\d{4})").astype(float)

    # Capture real closures BEFORE the STATUSDESC=='Open' mask below drops them.
    # STATUSDESC reflects each store's CURRENT status (same value repeated on every
    # historical row), so a store that has since closed would otherwise vanish from
    # `filtered` entirely -- including its January baseline row -- making it
    # impossible to detect as "closed" from the filtered data alone.
    jan_mask = (df["_year"] == 2026) & (df["MONTHNUM"] == 1) & (df["OVERALL_FIVESTAR"].notna())
    jan_df_raw = df[jan_mask]
    closed_raw = jan_df_raw[jan_df_raw["STATUSDESC"] != "Open"]
    # The source view often leaves OPX_FOP/OPX_DIRECTOR/FAREADESC blank for
    # closed stores (org-hierarchy fields appear to be derived from a
    # current-roster join upstream). Every franchisee maps to exactly one
    # FOP/Director among still-Open stores, so backfill from that instead of
    # leaving these stores unattributable in the FOP/Director drill-downs.
    _open_df = df[df["STATUSDESC"] == "Open"]
    _fran_fop = _open_df.groupby("CURR_FRAN_OWNER_NM")["FOP"].first()
    _fran_dir = _open_df.groupby("CURR_FRAN_OWNER_NM")["DIRECTOR"].first()
    _fran_area = _open_df.groupby("CURR_FRAN_OWNER_NM")["FAREADESC"].first()
    CLOSED_SINCE_JAN.clear()
    for sid, grp in closed_raw.groupby("CHAINED_STORE_ID"):
        last = grp.iloc[-1]
        fran = str(last.get("CURR_FRAN_OWNER_NM", "")) if pd.notna(last.get("CURR_FRAN_OWNER_NM")) else ""
        fop = str(last.get("FOP", "")) if pd.notna(last.get("FOP")) else ""
        dir_ = str(last.get("DIRECTOR", "")) if pd.notna(last.get("DIRECTOR")) else ""
        area = str(last.get("FAREADESC", "")) if pd.notna(last.get("FAREADESC")) else ""
        if not fop and fran in _fran_fop.index and pd.notna(_fran_fop[fran]):
            fop = str(_fran_fop[fran])
        if not dir_ and fran in _fran_dir.index and pd.notna(_fran_dir[fran]):
            dir_ = str(_fran_dir[fran])
        if (not area or area == "N/A") and fran in _fran_area.index and pd.notna(_fran_area[fran]):
            area = str(_fran_area[fran])
        CLOSED_SINCE_JAN.append({
            "s": str(sid),
            "status": str(last.get("STATUSDESC", "")) if pd.notna(last.get("STATUSDESC")) else "",
            "f": fran,
            "oa": str(last.get("OPX_OA", "")) if pd.notna(last.get("OPX_OA")) else "",
            "fop": fop,
            "dir": dir_,
            "a": area,
        })

    mask = (
        (df["STATUSDESC"] == "Open")
        & (df["_year"] == 2026)
        & (df["OVERALL_FIVESTAR"].notna())
    )
    filtered = df[mask].copy()

    # Detect available months from actual data
    available = sorted(filtered["MONTHNUM"].dropna().unique().astype(int))
    # Cap to the reporting window (ignore incomplete future months such as Aug/Sep)
    available = [m for m in available if m <= MAX_INCLUDE_MONTH]
    # Filter to only those months
    filtered = filtered[filtered["MONTHNUM"].isin(available)]

    PERIOD_MONTHS.clear()
    PERIODS.clear()
    MONTH_LABELS.clear()
    MONTH_NAMES = {1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",
                   7:"Jul",8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"}
    for m in available:
        PERIOD_MONTHS.append(m)
        period = 202600 + m
        PERIODS.append(period)
        MONTH_LABELS.append(MONTH_NAMES.get(m, f"M{m}"))
    REPORT_YEAR = 2026

    first = MONTH_NAMES.get(available[0], f"M{available[0]}")
    last = MONTH_NAMES.get(available[-1], f"M{available[-1]}")
    print(f"  Filtered to {first}-{last} 2026 active with scores: {len(filtered):,} rows")
    print(f"  Months detected: {available}")

    # Sort chronologically per store so any downstream ".iloc[-1]" (e.g. the
    # "latest month" lookup in compute_next_star) reliably means the latest
    # MONTH, not just the last row in file order (rows are not month-ordered
    # in the source CSV — this caused next-star % to show a stale mid-year
    # value instead of the true latest month's actual).
    filtered = filtered.sort_values(["CHAINED_STORE_ID", "MONTHNUM"]).reset_index(drop=True)
    return filtered


# ─── Tier Flows ────────────────────────────────────────────────────────────

def compute_tier_flows(monthly_by_store):
    """From store-month data, compute tier transitions from first to last month."""
    first_m = PERIOD_MONTHS[0] if PERIOD_MONTHS else 1
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    first_df = monthly_by_store[monthly_by_store["MONTHNUM"] == first_m].copy()
    last_df = monthly_by_store[monthly_by_store["MONTHNUM"] == last_m].copy()

    first_df.rename(columns={"OVERALL_FIVESTAR": "score_first", "_tier": "tier_first"}, inplace=True)
    last_df.rename(columns={"OVERALL_FIVESTAR": "score_last", "_tier": "tier_last"}, inplace=True)

    merged = first_df[["CHAINED_STORE_ID", "score_first", "tier_first"]].merge(
        last_df[["CHAINED_STORE_ID", "score_last", "tier_last"]],
        on="CHAINED_STORE_ID",
        how="inner"
    )

    start_counts = {1: 0, 2: 0, 3: 0}
    end_counts = {1: 0, 2: 0, 3: 0}
    flows = {f"{f}_{t}": 0 for f in [1, 2, 3] for t in [1, 2, 3]}
    moved_up = 0
    moved_down = 0

    for _, r in merged.iterrows():
        sj, sm = int(r["tier_first"]), int(r["tier_last"])
        start_counts[sj] = start_counts.get(sj, 0) + 1
        end_counts[sm] = end_counts.get(sm, 0) + 1
        flows[f"{sj}_{sm}"] = flows.get(f"{sj}_{sm}", 0) + 1
        if sm > sj:
            moved_up += 1
        elif sm < sj:
            moved_down += 1

    tier_story = []
    for t in [1, 2, 3]:
        sub = merged[merged["tier_first"] == t]
        if len(sub) == 0:
            tier_story.append({"t": t, "n": 0, "avgStart": 0, "avgEnd": 0,
                               "stayed": 0, "up": 0, "down": 0})
            continue
        stayed = int((sub["tier_last"] == t).sum())
        up = int((sub["tier_last"] > t).sum()) if t < 3 else 0
        down = int((sub["tier_last"] < t).sum()) if t > 1 else 0
        # avgEnd = average of stores CURRENTLY in this tier at end (not the Jan cohort)
        end_sub = merged[merged["tier_last"] == t]
        avg_end = round(float(end_sub["score_last"].mean()), 2) if len(end_sub) > 0 else 0
        tier_story.append({
            "t": t,
            "n": len(sub),
            "avgStart": round(float(sub["score_first"].mean()), 2),
            "avgEnd": avg_end,
            "stayed": stayed,
            "up": up,
            "down": down,
        })

    flows_list = []
    for f in [1, 2, 3]:
        for t in [1, 2, 3]:
            v = flows.get(f"{f}_{t}", 0)
            if v > 0:
                flows_list.append({"from": f, "to": t, "v": v})

    return {
        "startCounts": start_counts,
        "endCounts": end_counts,
        "flows": flows_list,
        "moved_up": moved_up,
        "moved_down": moved_down,
        "tier_story": tier_story,
        "merged": merged,
    }


# ─── Leadership Summary ────────────────────────────────────────────────────

def _monthly_pct(sub, col):
    """Monthly mean + non-null count for a fraction score column (0-1)."""
    if col not in sub.columns:
        return None, 0
    vals = pd.to_numeric(sub[col], errors="coerce")
    if not vals.notna().any():
        return None, 0
    return round(float(vals.mean()), 4), int(vals.notna().sum())


def compute_leadership(df):
    """Compute national-level leadership summary data."""
    print("Computing leadership summary...")

    # Monthly national averages
    monthly = []
    for p in PERIODS:
        m = p % 100
        sub = df[df["MONTHNUM"] == m]
        if len(sub) == 0:
            continue
        t1c = int((sub["_tier"] == 1).sum())
        t2c = int((sub["_tier"] == 2).sum())
        t3c = int((sub["_tier"] == 3).sum())
        monthly.append({
            "period": p,
            "avg": round(float(sub["OVERALL_FIVESTAR"].mean()), 3),
            "n": len(sub),
            "t1": t1c,
            "t2": t2c,
            "t3": t3c,
            "win": round(float(sub["WIN_SCORE_STAR"].mean()), 3) if sub["WIN_SCORE_STAR"].notna().any() else 0,
            "speed": round(float(sub["SPEED_STAR"].mean()), 3) if sub["SPEED_STAR"].notna().any() else 0,
            "fscc": round(float(sub["FSCC_STAR"].mean()), 3) if sub["FSCC_STAR"].notna().any() else 0,
            "brand": round(float(sub["BRAND_STAR"].mean()), 3) if sub["BRAND_STAR"].notna().any() else 0,
            "hb": round(float(sub["HB_ONTIME_STAR"].mean()), 3) if sub["HB_ONTIME_STAR"].notna().any() else 0,
            # Actual (0-100) metric values -- used on the National Trend chart in place of the
            # star-mapped score for Win Score / Speed / Hutbot On-Time, so the line shows the
            # real underlying % rather than the 1-5 star bucket it rounds to.
            "win_actual": round(float(sub["WIN_SCORE_ACTUAL"].mean()), 1) if "WIN_SCORE_ACTUAL" in sub.columns and sub["WIN_SCORE_ACTUAL"].notna().any() else None,
            "speed_actual": round(float(sub["SPEED_ACTUAL"].mean()), 1) if "SPEED_ACTUAL" in sub.columns and sub["SPEED_ACTUAL"].notna().any() else None,
            "hb_actual": round(float(sub["HB_ONTIME_ACTUAL"].mean()), 1) if "HB_ONTIME_ACTUAL" in sub.columns and sub["HB_ONTIME_ACTUAL"].notna().any() else None,
            "taste": _monthly_pct(sub, "TASTE_SCORE")[0],
            "taste_n": _monthly_pct(sub, "TASTE_SCORE")[1],
            "accuracy": _monthly_pct(sub, "ACCURACY_SCORE")[0],
            "accuracy_n": _monthly_pct(sub, "ACCURACY_SCORE")[1],
            "speed360": _monthly_pct(sub, "SPEED_SCORE")[0],
            "speed360_n": _monthly_pct(sub, "SPEED_SCORE")[1],
            "osat": _monthly_pct(sub, "OSAT_SCORE")[0],
            "osat_n": _monthly_pct(sub, "OSAT_SCORE")[1],
        })

    latest_n = monthly[-1]["n"] if monthly else 0

    # Tier flows (national)
    flows = compute_tier_flows(df)

    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    first_m = PERIOD_MONTHS[0] if PERIOD_MONTHS else 1
    may_df = df[df["MONTHNUM"] == last_m]
    jan_df = df[df["MONTHNUM"] == first_m]

    # Zone rankings (zone_rank / zone_rank_15) are NOT built here -- they're
    # derived in main() from compute_zone_display_views(), which groups
    # stores by the authoritative per-store zone assignment files
    # (zone_assignments_24_option2.csv / Alignments - 15 zones.csv) rather
    # than live OPX_OA, since Snowflake's OPX_ALIGNMENT doesn't yet reflect
    # the real 24-zone split (confirmed 2026-10). See _zone_rank_row_from_full.

    # Binding table (national, by tier, May 2026)
    binding_tbl = {}
    for t in [1, 2, 3]:
        sub = may_df[may_df["_tier"] == t]
        binding_tbl[str(t)] = {}
        for col in STAR_COLS:
            cnt = (sub["_binding"] == col).sum()
            pct = round(cnt / len(sub) * 100, 1) if len(sub) > 0 else 0
            binding_tbl[str(t)][col] = pct

    # Correlation: 5-Star vs SSSG/SSTG (all months pooled, Jan-May 2026)
    corr_df = df[["OVERALL_FIVESTAR", "SSSG", "SSTG"]].dropna()
    # Clip extreme outliers (top/bottom 0.5%)
    for col in ["SSSG", "SSTG"]:
        lo, hi = corr_df[col].quantile([0.005, 0.995])
        corr_df[col] = corr_df[col].clip(lo, hi)
    corr_sssg = 0.0
    corr_sstg = 0.0
    if len(corr_df) > 5:
        try:
            corr_sssg = round(pearsonr(corr_df["OVERALL_FIVESTAR"], corr_df["SSSG"])[0], 2)
        except Exception:
            corr_sssg = 0.0
        try:
            corr_sstg = round(pearsonr(corr_df["OVERALL_FIVESTAR"], corr_df["SSTG"])[0], 2)
        except Exception:
            corr_sstg = 0.0

    nat = {
        "n_stores_latest": latest_n,
        "monthly": monthly,
        "startCounts": flows["startCounts"],
        "endCounts": flows["endCounts"],
        "flows": flows["flows"],
        "moved_up": flows["moved_up"],
        "moved_down": flows["moved_down"],
        "tier_story": flows["tier_story"],
        "zone_rank": [],
        "zone_rank_15": [],
        "binding_tbl": binding_tbl,
        "corr_fivestar_sssg": corr_sssg,
        "corr_fivestar_sstg": corr_sstg,
    }

    # Growth quintiles (SSSG/SSTG by 5-Star band) for YTD + recent windows,
    # same method as the Franchisee Dashboard so all views agree.
    _q_assign = {}
    for _wk, _mm in (("lm", [last_m]), ("lq", list(PERIOD_MONTHS[-3:])), ("ytd", list(PERIOD_MONTHS))):
        _metric_rows = compute_store_metrics(df, _mm)
        _q, _ass = compute_quintiles_for(_metric_rows, with_assign=True)
        nat[f"quintiles_{_wk}"] = _q
        if _wk in ("lm", "ytd"):
            # Flat per-store score array (not the 5-row quintile summary
            # above) -- feeds the Growth Quintiles Callout's Bell Curve view
            # on leadership_summary.html, same histogram technique
            # fz_dashboard.html's Restaurant Performance Quintiles already uses.
            nat[f"quintile_scores_{_wk}"] = [r["overall"] for r in _metric_rows if r.get("overall") is not None]
        if _wk == "ytd":
            _q_assign = _ass

    # Monthly SSSG/SSTG by YTD quintile (drives the growth trend charts).
    # Stores keep their YTD band so trend lines line up with the band table.
    _dfq = df.assign(_q=df["CHAINED_STORE_ID"].astype(str).map(_q_assign))
    _dfq = _dfq.dropna(subset=["_q"])
    _dfq["_q"] = _dfq["_q"].astype(int)
    _cy_s = pd.to_numeric(_dfq["CY_SS_SALES_TNS"], errors="coerce")
    _ly_s = pd.to_numeric(_dfq["LY_SS_SALES_TNS"], errors="coerce")
    _cy_t = pd.to_numeric(_dfq["CY_SS_TRANS"], errors="coerce")
    _ly_t = pd.to_numeric(_dfq["LY_SS_TRANS"], errors="coerce")
    _dfq["_sssg"] = (_cy_s / _ly_s).clip(0.5, 2.0) - 1.0
    _dfq.loc[~(_ly_s > 0), "_sssg"] = None
    _dfq["_sstg"] = (_cy_t / _ly_t).clip(0.5, 2.0) - 1.0
    _dfq.loc[~(_ly_t > 0), "_sstg"] = None
    _g_s = _dfq.groupby(["_q", "MONTHNUM"])["_sssg"].mean()
    _g_t = _dfq.groupby(["_q", "MONTHNUM"])["_sstg"].mean()
    _mt = {"labels": list(MONTH_LABELS),
           "sssg": {q: [] for q in range(1, 6)},
           "sstg": {q: [] for q in range(1, 6)}}
    for _q in range(1, 6):
        for _mm in PERIOD_MONTHS:
            for _key, _g in (("sssg", _g_s), ("sstg", _g_t)):
                try:
                    _v = _g.loc[(_q, _mm)]
                    _mt[_key][_q].append(round(float(_v), 4) if _v == _v else None)
                except KeyError:
                    _mt[_key][_q].append(None)
    nat["quintile_trends"] = _mt

    return nat


# ─── Zone Scorecards ───────────────────────────────────────────────────────

def compute_zone_scorecards(df, workshops_by_oa=None):
    """Compute per-OA zone scorecard data (current org structure, live
    OPX_OA) -- feeds the FOP dashboard rollup, workshop-by-OA matching, and
    national watch-list/default aggregates. NOT the same data as the 15/24
    zone-toggle display on zone_scorecards.html -- see
    compute_zone_display_views(), which uses the authoritative per-store
    zone assignment files instead, since OPX_ALIGNMENT doesn't yet reflect
    the real 24-zone split (confirmed 2026-10)."""
    print("Computing zone scorecards...")

    if workshops_by_oa is None:
        workshops_by_oa = {}

    zones_24 = {}
    for oa in sorted(df["OPX_OA"].dropna().unique()):
        oa_df = df[df["OPX_OA"] == oa]
        z = compute_single_zone(oa_df, workshops_by_oa.get(oa, {}), zone_key=zone_name_for(oa), member_oas=[oa])
        if z:
            zones_24[oa] = z

    return zones_24


def _fmt_component_delta(delta, kind):
    sign = "+" if delta >= 0 else ""
    if kind == "star":
        return f"{sign}{delta:.2f} stars"
    if kind == "pct100":
        return f"{sign}{delta:.1f} pts"
    if kind == "pct":
        return f"{sign}{delta * 100:.1f} pts"
    return f"{sign}{delta:.2f}"


def build_bootcamp_insight(t1, eff):
    """Deterministic, positively-framed narrative for the Boot Camps tab's
    'Where to Focus' section: explains the Overview-vs-Boot-Camp Tier 1
    definitions, whether Boot Camp attendees are actually improving vs. a
    tier-matched control, how much coverage gap remains, and which component
    is moving the needle most -- all from numbers already computed above, no
    LLM call (cheaper, instant, and consistent tone every run)."""
    if not t1 or not t1.get("now"):
        return None

    now = t1["now"]
    had = t1.get("had_bootcamp", 0)
    upcoming = t1.get("upcoming", 0)
    gap = t1.get("no_bootcamp", 0)
    covered = had + upcoming
    coverage_pct = round(covered / now * 100) if now else 0

    lines = []

    # Coverage standing -- always framed forward, never as a failure.
    if gap == 0:
        lines.append(f"Every current Tier 1 store ({now}) has had or has a Boot Camp scheduled — full coverage.")
    else:
        s_store = "s" if gap != 1 else ""
        s_need = "s" if gap == 1 else ""
        lines.append(
            f"{coverage_pct}% of the {now} stores currently in Tier 1 have had or have a Boot Camp scheduled "
            f"({had} completed, {upcoming} upcoming) — {gap} store{s_store} still need{s_need} one scheduled "
            f"to close the gap."
        )

    # Is it working? -- lift vs. a tier-matched control group.
    traj = (eff or {}).get("trajectory") or {}
    lift = (eff or {}).get("lift")
    n_var = traj.get("n") or 0
    if lift is not None and n_var:
        s_attendee = "" if n_var == 1 else "s"
        if lift > 0.01:
            lines.append(
                f"It's working: the {n_var} store{s_attendee} measurable so far moved {lift:+.2f} stars more "
                f"than a tier-matched control group that didn't attend — Boot Camp is making a real difference here."
            )
        elif lift < -0.01:
            lines.append(
                f"Room to grow: the {n_var} measurable attendee{s_attendee} moved {-lift:.2f} stars less than the "
                f"tier-matched control group so far — worth a closer look at what's covered in these sessions."
            )
        else:
            lines.append(
                f"Early read: the {n_var} measurable attendee{s_attendee} are tracking about even with the "
                f"tier-matched control group so far — give it another checkpoint before reading in."
            )
    elif gap > 0:
        lines.append("None of this tier's attendees have reached a measurable checkpoint yet — check back after 30+ days.")

    # Driver -- which component moved most (prefers the longest available
    # checkpoint: 90d, then 60d, then 30d) among this tier's attendees.
    comps = traj.get("components") or {}
    best_label, best_delta, best_kind = None, None, None
    for row in comps.values():
        d = row.get("d90")
        if d is None:
            d = row.get("d60")
        if d is None:
            d = row.get("d30")
        if d is None:
            continue
        if best_delta is None or d > best_delta:
            best_label, best_delta, best_kind = row.get("label"), d, row.get("kind")
    if best_label is not None:
        dstr = _fmt_component_delta(best_delta, best_kind)
        if best_delta > 0:
            lines.append(f"{best_label} is the standout driver so far, up {dstr} since baseline — worth spotlighting in the next Boot Camp.")
        else:
            lines.append(f"{best_label} moved the least ({dstr}) of the components tracked — a good focus area for the next session.")

    return {"coverage_pct": coverage_pct, "lift": lift, "lines": lines}


def compute_single_zone(zone_df, workshops=None, zone_key=None, member_oas=None):
    """Compute data for a single zone. Normally one OA's stores (24-zone view);
    `zone_key`/`member_oas` let a caller instead pass a 15-zone group spanning
    several OAs' stores -- every aggregate below is Σ/Σ over whatever rows are
    in `zone_df`, so a multi-OA frame re-aggregates correctly with no other
    changes needed."""
    if workshops is None:
        workshops = {}
    oa = zone_df["OPX_OA"].iloc[0]
    if member_oas is None:
        member_oas = [oa]
    oa_label = ", ".join(sorted(member_oas))
    if zone_key is None:
        zone_key = zone_name_for(oa)

    # 3-month baseline tier for Bootcamp targeting.
    # A store's baseline tier uses the MEAN of its OVERALL_FIVESTAR over the last 3
    # available months (not just the latest month). Tier 1 = 3-month avg < threshold.
    base_months = PERIOD_MONTHS[-3:] if len(PERIOD_MONTHS) >= 3 else PERIOD_MONTHS
    zone_df = zone_df.copy()
    _bl_avg = zone_df[zone_df["MONTHNUM"].isin(base_months)].groupby("CHAINED_STORE_ID")["OVERALL_FIVESTAR"].mean()
    zone_df["_tier_base"] = zone_df["CHAINED_STORE_ID"].map(
        lambda sid: classify_tier(_bl_avg.get(sid))
    )

    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    may_df = zone_df[zone_df["MONTHNUM"] == last_m]
    jan_df = zone_df[zone_df["MONTHNUM"] == 1]

    if len(may_df) == 0:
        return None

    n_stores = len(may_df)
    n_fran = int(may_df["CURR_FRAN_OWNER_NM"].nunique())
    headline_avg = float(may_df["OVERALL_FIVESTAR"].mean())
    base_avg = float(jan_df["OVERALL_FIVESTAR"].mean()) if len(jan_df) > 0 else headline_avg

    # Monthly averages
    monthly = []
    for p in PERIODS:
        m = p % 100
        sub = zone_df[zone_df["MONTHNUM"] == m]
        if len(sub) == 0:
            continue
        monthly.append({
            "period": p,
            "avg": round(float(sub["OVERALL_FIVESTAR"].mean()), 3),
            "n": len(sub),
            "t1": int((sub["_tier"] == 1).sum()),
            "t2": int((sub["_tier"] == 2).sum()),
            "t3": int((sub["_tier"] == 3).sum()),
            "win": round(float(sub["WIN_SCORE_STAR"].mean()), 3) if sub["WIN_SCORE_STAR"].notna().any() else 0,
            "speed": round(float(sub["SPEED_STAR"].mean()), 3) if sub["SPEED_STAR"].notna().any() else 0,
            "fscc": round(float(sub["FSCC_STAR"].mean()), 3) if sub["FSCC_STAR"].notna().any() else 0,
            "brand": round(float(sub["BRAND_STAR"].mean()), 3) if sub["BRAND_STAR"].notna().any() else 0,
            "hb": round(float(sub["HB_ONTIME_STAR"].mean()), 3) if sub["HB_ONTIME_STAR"].notna().any() else 0,
            # Actual (0-100) metric values -- see matching comment in compute_leadership().
            "win_actual": round(float(sub["WIN_SCORE_ACTUAL"].mean()), 1) if "WIN_SCORE_ACTUAL" in sub.columns and sub["WIN_SCORE_ACTUAL"].notna().any() else None,
            "speed_actual": round(float(sub["SPEED_ACTUAL"].mean()), 1) if "SPEED_ACTUAL" in sub.columns and sub["SPEED_ACTUAL"].notna().any() else None,
            "hb_actual": round(float(sub["HB_ONTIME_ACTUAL"].mean()), 1) if "HB_ONTIME_ACTUAL" in sub.columns and sub["HB_ONTIME_ACTUAL"].notna().any() else None,
        })

    # Tier flows
    flows = compute_tier_flows(zone_df)

    t1_start = flows["startCounts"].get(1, 0)
    t1_end = flows["endCounts"].get(1, 0)
    t3_start = flows["startCounts"].get(3, 0)
    t3_end = flows["endCounts"].get(3, 0)

    t1_reduction_pct = round((t1_start - t1_end) / t1_start * 100, 1) if t1_start > 0 else 0
    t3_growth_pct = round((t3_end - t3_start) / t3_start * 100, 1) if t3_start > 0 else 0

    # Binding table by tier (latest month)
    binding_tbl = {}
    for t in [1, 2, 3]:
        sub = may_df[may_df["_tier"] == t]
        binding_tbl[str(t)] = {}
        for col in STAR_COLS:
            cnt = (sub["_binding"] == col).sum()
            pct = round(cnt / len(sub) * 100, 1) if len(sub) > 0 else 0
            binding_tbl[str(t)][col] = pct

    # Avg by tier (latest month)
    avg_by_tier = []
    for t in [1, 2, 3]:
        sub = may_df[may_df["_tier"] == t]
        if len(sub) > 0:
            avg_by_tier.append({
                "tier": t,
                "avg": round(float(sub["OVERALL_FIVESTAR"].mean()), 2),
                "n": len(sub),
            })

    # Bootcamp areas (Tier 1 areas for targeting - all Area Coaches in zone with Tier 1 stores).
    # Targeting is at the AREA level (one row per Area Coach). DMAs and franchisees are kept
    # for reference (where the OA goes / which organization). Counts are coach-wide so that
    # attendance (also coach-wide) aligns with Bootcamp/Total.
    bootcamp_data = []
    if len(may_df) > 0:
        area_groups = may_df.groupby("FAREADESC")
        for area, grp in area_groups:
            n_t1 = int((grp["_tier_base"] == 1).sum())
            if n_t1 == 0:
                continue
            total = len(grp)
            rate = round(n_t1 / total * 100, 0) if total > 0 else 0
            # Binding breakdown across this Area Coach's Tier 1 stores (all DMAs/franchisees)
            t1_sub = grp[grp["_tier_base"] == 1]
            n_t1_total = len(t1_sub)
            win_pct = round((t1_sub["_binding"] == "WIN_SCORE_STAR").sum() / n_t1_total * 100) if n_t1_total > 0 else 0
            speed_pct = round((t1_sub["_binding"] == "SPEED_STAR").sum() / n_t1_total * 100) if n_t1_total > 0 else 0
            hb_pct = round((t1_sub["_binding"] == "HB_ONTIME_STAR").sum() / n_t1_total * 100) if n_t1_total > 0 else 0
            brand_pct = round((t1_sub["_binding"] == "BRAND_STAR").sum() / n_t1_total * 100) if n_t1_total > 0 else 0
            fscc_pct = round((t1_sub["_binding"] == "FSCC_STAR").sum() / n_t1_total * 100) if n_t1_total > 0 else 0

            dmas = sorted({d for d in grp["NIELSENDMADESC"].dropna().unique()})
            frans = sorted({f for f in grp["CURR_FRAN_OWNER_NM"].dropna().unique()})

            bootcamp_data.append({
                "FAREADESC": area if pd.notna(area) else "Unknown",
                "dma": ", ".join(dmas) if dmas else "Unknown",
                "fran": ", ".join(frans) if frans else "Unknown",
                "n_t1": n_t1,
                "total": total,
                "rate": int(rate),
                "win_pct": win_pct,
                "speed_pct": speed_pct,
                "hb_pct": hb_pct,
                "brand_pct": brand_pct,
                "fscc_pct": fscc_pct,
            })
    bootcamp_data.sort(key=lambda x: x["n_t1"], reverse=True)

    # Tier 1 Opportunity tracking (Boot Camp Opportunities section).
    # "Start" uses the single January score (_tier, same definition as the
    # Overview tab's Tier 1 Reduction card) so the two tabs' starting counts
    # always agree -- confirmed 2026-10 after a reported mismatch (Overview
    # showed 126/93 for Sarah Heitz/Sergio Villasenor, Boot Camp tab showed
    # 112/80) traced to this section instead using a Jan-Mar 3-month average.
    # "Now" and the had/upcoming/no-bootcamp split deliberately still use the
    # 3-month trailing average (_tier_base, computed above) -- the SAME
    # definition Bootcamp targeting itself uses -- so a store only counts as
    # Tier 1 "now" if its latest-3-months average is actually below threshold,
    # not just its single latest month. This means "now" can differ from the
    # Overview tab's single-latest-month count; the Boot Camp tab explains why.
    t1_begin_ids = set(jan_df.loc[jan_df["_tier"] == 1, "CHAINED_STORE_ID"])

    t1_now_ids = set(may_df.loc[may_df["_tier_base"] == 1, "CHAINED_STORE_ID"])

    bc_entries = (workshops or {}).get("boot_camp", [])
    bc_past_stores = {e["store"] for e in bc_entries if e.get("status") in ("past", "current")}
    bc_future_stores = {e["store"] for e in bc_entries if e.get("status") == "future"}

    t1_had_bootcamp = t1_now_ids & bc_past_stores
    t1_upcoming_bootcamp = (t1_now_ids - t1_had_bootcamp) & bc_future_stores
    t1_no_bootcamp = t1_now_ids - t1_had_bootcamp - t1_upcoming_bootcamp

    no_bc_rows = may_df[may_df["CHAINED_STORE_ID"].isin(t1_no_bootcamp)]
    no_bc_list = []
    for _, r in no_bc_rows.iterrows():
        sid_b = str(r["CHAINED_STORE_ID"])
        bl_avg = _bl_avg.get(r["CHAINED_STORE_ID"])
        no_bc_list.append({
            "s": sid_b.zfill(5) if sid_b.isdigit() else sid_b,
            "a": str(r.get("FAREADESC", "")) if pd.notna(r.get("FAREADESC")) else "",
            "f": str(r.get("CURR_FRAN_OWNER_NM", "")) if pd.notna(r.get("CURR_FRAN_OWNER_NM")) else "",
            "d": str(r.get("NIELSENDMADESC", "")) if pd.notna(r.get("NIELSENDMADESC")) else "",
            "score": round(float(bl_avg), 2) if bl_avg is not None and pd.notna(bl_avg) else None,
        })
    no_bc_list.sort(key=lambda x: (x["a"], x["score"] if x["score"] is not None else 99))

    t1_opportunity = {
        "start": len(t1_begin_ids),
        "now": len(t1_now_ids),
        "had_bootcamp": len(t1_had_bootcamp),
        "upcoming": len(t1_upcoming_bootcamp),
        "no_bootcamp": len(t1_no_bootcamp),
        "no_bootcamp_stores": no_bc_list,
    }

    # Area spotlight (lowest and highest scoring areas with 5+ stores)
    area_avgs = may_df.groupby("FAREADESC").agg(
        n=("CHAINED_STORE_ID", "count"),
        avg=("OVERALL_FIVESTAR", "mean")
    ).reset_index()
    area_avgs = area_avgs[area_avgs["n"] >= 5].sort_values("avg", ascending=True)
    low_areas = area_avgs.head(10).to_dict("records")
    high_areas = area_avgs.tail(10).sort_values("avg", ascending=False).head(10).to_dict("records")

    for lst in [low_areas, high_areas]:
        for r in lst:
            r["n"] = int(r["n"])
            r["avg"] = round(float(r["avg"]), 2)

    # Franchisee spotlight
    fran_avgs = may_df.groupby("CURR_FRAN_OWNER_NM").agg(
        n=("CHAINED_STORE_ID", "count"),
        avg=("OVERALL_FIVESTAR", "mean")
    ).reset_index()
    fran_avgs = fran_avgs[fran_avgs["n"] >= 3].sort_values("avg", ascending=True)
    low_fran = fran_avgs.head(3).to_dict("records") if len(fran_avgs) > 0 else []
    high_fran = fran_avgs.tail(3).sort_values("avg", ascending=False).head(3).to_dict("records") if len(fran_avgs) > 0 else []
    for lst in [low_fran, high_fran]:
        for r in lst:
            r["n"] = int(r["n"])
            r["avg"] = round(float(r["avg"]), 2)

    # Per-store Boot Camp attended/control fact (for Boot Camp Effectiveness
    # tables elsewhere -- Zone Scorecards, Leadership Summary, FZ Dashboard --
    # all read off this same per-store fact so the numbers never disagree).
    # Attended: baseline/latest/tier come from that store's most recent Boot
    # Camp. Control (never attended): baseline = 3-month trailing average
    # ending at the latest period, tier from that average, latest = latest month.
    _bc_by_store = {}
    _bc_future_stores = set()
    for _e in (workshops or {}).get("boot_camp", []):
        _sid_e = _e.get("store")
        if _sid_e is None:
            continue
        if _e.get("status") == "future":
            _bc_future_stores.add(_sid_e)
            continue
        if _e.get("status") != "past":
            continue
        _prev = _bc_by_store.get(_sid_e)
        if _prev is None or (_e.get("date") or "") >= (_prev.get("date") or ""):
            _bc_by_store[_sid_e] = _e

    def _bc_fact(sid, store_months):
        _bc_entry = _bc_by_store.get(sid)
        if _bc_entry is not None:
            if _bc_entry.get("baseline_score") is not None and _bc_entry.get("post_scores"):
                _latest_post = max(_bc_entry["post_scores"], key=lambda x: x["period"])
                return {
                    "att": True,
                    "measurable": True,
                    "bl": _bc_entry["baseline_score"],
                    "lt": _latest_post["score"],
                    "tier": _bc_entry.get("baseline_tier"),
                }
            # Attended, but no usable baseline/follow-up yet (too recent to have
            # a closed-out 30-day checkpoint). Still counts toward "attended" --
            # just not toward the measurable improved/not-improved/avg stats
            # (bl/lt stay null so averages can't accidentally include it) -- and
            # never as a "no workshop" control either.
            return {
                "att": True,
                "measurable": False,
                "bl": None,
                "lt": None,
                "tier": _bc_entry.get("baseline_tier"),
            }
        _ctrl_scores = []
        for _bm in range(last_m - 2, last_m + 1):
            _sub = store_months[store_months["MONTHNUM"] == _bm]
            if len(_sub) > 0 and pd.notna(_sub["OVERALL_FIVESTAR"].iloc[0]):
                _ctrl_scores.append(float(_sub["OVERALL_FIVESTAR"].iloc[0]))
        _ctrl_bl = round(sum(_ctrl_scores) / len(_ctrl_scores), 2) if _ctrl_scores else None
        _ctrl_tier = classify_tier(_ctrl_bl) if _ctrl_bl is not None else None
        _lt_sub = store_months[store_months["MONTHNUM"] == last_m]
        _ctrl_lt = float(_lt_sub["OVERALL_FIVESTAR"].iloc[0]) if len(_lt_sub) > 0 and pd.notna(_lt_sub["OVERALL_FIVESTAR"].iloc[0]) else None
        return {"att": False, "measurable": True, "bl": _ctrl_bl, "lt": _ctrl_lt, "tier": _ctrl_tier}

    # Per-store detail for the "Portfolio" tab
    store_ids = may_df["CHAINED_STORE_ID"].unique()

    # Stores that had real January activity but are no longer Open as of the
    # current data pull (permanently/temporarily closed, etc.) -- needed so the
    # "Stores Moved Up" card can separate genuine tier movement from stores that
    # closed. Sourced from CLOSED_SINCE_JAN (captured in filter_analysis_data()
    # before the STATUSDESC=='Open' mask drops them from zone_df entirely), not
    # from a "present in Jan / absent in latest month" diff against zone_df --
    # that diff can never catch these, since a closed store's January row never
    # makes it into zone_df in the first place.
    closed_stores = [c for c in CLOSED_SINCE_JAN if c["oa"] in member_oas]

    stores_data = []
    for sid in store_ids:
        store_months = zone_df[zone_df["CHAINED_STORE_ID"] == sid]
        if len(store_months) == 0:
            continue
        latest = store_months.iloc[-1]

        scores = {}
        for m in PERIOD_MONTHS:
            sub = store_months[store_months["MONTHNUM"] == m]
            if len(sub) > 0 and pd.notna(sub["OVERALL_FIVESTAR"].iloc[0]):
                scores[m] = round(float(sub["OVERALL_FIVESTAR"].iloc[0]), 2)

        if len(scores) == 0:
            continue

        q1_vals = [scores[m] for m in [1, 2, 3] if m in scores]
        q2_vals = [scores[m] for m in [4, 5, 6] if m in scores]
        q1_avg = round(sum(q1_vals) / len(q1_vals), 2) if q1_vals else None
        q2_avg = round(sum(q2_vals) / len(q2_vals), 2) if q2_vals else None
        all_vals = list(scores.values())
        ytd_avg = round(sum(all_vals) / len(all_vals), 2)

        # Trend slope (linear regression)
        if len(all_vals) >= 3:
            xs = list(range(len(all_vals)))
            n = len(xs)
            sx = sum(xs)
            sy = sum(all_vals)
            sxx = sum(x * x for x in xs)
            sxy = sum(xs[i] * all_vals[i] for i in range(n))
            denom = n * sxx - sx * sx
            slope = (n * sxy - sx * sy) / denom if denom != 0 else 0
        else:
            slope = 0

        area = latest.get("FAREADESC", "")
        if pd.isna(area):
            area = ""
        fran = latest.get("CURR_FRAN_OWNER_NM", "")
        if pd.isna(fran):
            fran = ""
        lat = latest.get("LATITUDE")
        lon = latest.get("LONGITUDE")
        lat = round(float(lat), 3) if pd.notna(lat) else None
        lon = round(float(lon), 3) if pd.notna(lon) else None
        dma = latest.get("NIELSENDMADESC", "")
        if pd.isna(dma):
            dma = ""
        fop = latest.get("FOP", "")
        if pd.isna(fop):
            fop = "Unknown"
        # The real per-store OA (Operations Assistant / Zone Manager) --
        # OPX_OA survives untouched in df all the way here (only OPX_FOP and
        # OPX_DIRECTOR get renamed in load_data()). Confirmed 2026-10: every
        # per-store dict in this function used to store the FOP value under
        # a key literally named "o" (and some downstream code re-exposed it
        # as "oa"), genuinely mislabeling FOP data as OA. Fixed by keeping
        # FOP under its own "fop" key and adding this real "oa" alongside it.
        store_oa = latest.get("OPX_OA", "")
        if pd.isna(store_oa):
            store_oa = ""
        director = latest.get("DIRECTOR", "")
        if pd.isna(director):
            director = "Unknown"
        region = latest.get("FREGIONDESC", "")
        if pd.isna(region):
            region = ""

        # Component scores per month
        comps = {}
        for comp in STAR_COLS:
            vals = []
            for m in PERIOD_MONTHS:
                sub = store_months[store_months["MONTHNUM"] == m]
                if len(sub) > 0 and pd.notna(sub[comp].iloc[0]):
                    vals.append(round(float(sub[comp].iloc[0]), 2))
                else:
                    vals.append(None)
            comps[comp] = vals

        # Component actuals per month (raw metrics, not star scores)
        actuals = {}
        for key, col in ACTUAL_COLS.items():
            vals = []
            if col not in store_months.columns:
                actuals[key] = [None] * len(PERIOD_MONTHS)
                continue
            for m in PERIOD_MONTHS:
                sub = store_months[store_months["MONTHNUM"] == m]
                cell = sub[col].iloc[0] if len(sub) > 0 else None
                if cell is not None and pd.notna(cell) and str(cell).strip() not in ("", "NA", "NAN", "NONE"):
                    if col in NUMERIC_ACTUALS:
                        try:
                            vals.append(round(float(cell), 2))
                        except (ValueError, TypeError):
                            vals.append(None)
                    else:
                        vals.append(str(cell).strip())
                else:
                    vals.append(None)
            actuals[key] = vals

        # Customer-sentiment metrics per month (fraction 0-1), null where
        # missing: Taste + XM360 (Accuracy / Speed / OSAT B2B).
        _pct_cols = (("TASTE_SCORE", "ct"), ("ACCURACY_SCORE", "accuracy"),
                     ("SPEED_SCORE", "speed360"), ("OSAT_SCORE", "osat"))
        pct_arrays = {}
        pct_ok = {}
        pct_latest = {}
        for _col, _key in _pct_cols:
            arr = []
            if _col in store_months.columns:
                for m in PERIOD_MONTHS:
                    sub = store_months[store_months["MONTHNUM"] == m]
                    if len(sub) > 0 and pd.notna(pd.to_numeric(sub[_col].iloc[0], errors="coerce")):
                        arr.append(float(pd.to_numeric(sub[_col].iloc[0], errors="coerce")))
                    else:
                        arr.append(None)
            else:
                arr = [None] * len(PERIOD_MONTHS)
            oks = [v for v in arr if v is not None]
            pct_arrays[_key] = arr
            pct_ok[_key] = oks
            pct_latest[_key] = arr[-1] if arr and arr[-1] is not None else None

        # Lever model — "what to pull first" for this store
        lev = compute_store_levers(store_months)

        # Next-star boost — where the actual scoring rewards a small boost
        ns = compute_next_star(store_months)

        # Growth metrics per month (SSSG / SSTG)
        growth_sssg = []
        growth_sstg = []
        for m in PERIOD_MONTHS:
            sub = store_months[store_months["MONTHNUM"] == m]
            if len(sub) > 0:
                cy_s = pd.to_numeric(sub["CY_SS_SALES_TNS"].iloc[0], errors="coerce")
                ly_s = pd.to_numeric(sub["LY_SS_SALES_TNS"].iloc[0], errors="coerce")
                cy_t = pd.to_numeric(sub["CY_SS_TRANS"].iloc[0], errors="coerce")
                ly_t = pd.to_numeric(sub["LY_SS_TRANS"].iloc[0], errors="coerce")
                s_val = (cy_s / ly_s - 1.0) if ly_s and pd.notna(cy_s) and pd.notna(ly_s) and ly_s != 0 else None
                t_val = (cy_t / ly_t - 1.0) if ly_t and pd.notna(cy_t) and pd.notna(ly_t) and ly_t != 0 else None
                growth_sssg.append(round(float(s_val), 4) if s_val is not None else None)
                growth_sstg.append(round(float(t_val), 4) if t_val is not None else None)
            else:
                growth_sssg.append(None)
                growth_sstg.append(None)

        # Format store ID: pad to 5 digits
        sid_str = str(int(sid)) if isinstance(sid, float) else str(sid)
        if len(sid_str) < 5 and sid_str.isdigit():
            sid_str = sid_str.zfill(5)

        # — Status flags (defaulting / at-risk / T1 watch) —
        reversed_months = sorted(scores.keys(), reverse=True)
        cons_under = 0
        for m in reversed_months:
            v = scores.get(m)
            if v is not None and v < DEFAULT_THRESHOLD:
                cons_under += 1
            else:
                break

        total_under = sum(1 for m in scores if scores[m] is not None and scores[m] < DEFAULT_THRESHOLD)

        dl = cons_under >= 3 or total_under >= 4
        ar = cons_under == 2 and not dl
        latest_month = max(scores.keys()) if scores else 0
        latest_score = scores.get(latest_month)
        tw = not dl and not ar and latest_score is not None and DEFAULT_THRESHOLD <= latest_score < TIER_THRESHOLD

        if dl:
            st = "dl"
        elif ar:
            st = "ar"
        elif tw:
            st = "tw"
        else:
            st = "ok"

        # FSCC failure count (proxy: component score < 2.0)
        fscc_fails = sum(1 for v in comps.get("FSCC_STAR", []) if v is not None and v < DEFAULT_THRESHOLD)
        brand_fails = sum(1 for v in comps.get("BRAND_STAR", []) if v is not None and v < DEFAULT_THRESHOLD)

        entry = {
            "s": sid_str,
            "a": str(area),
            "f": str(fran),
            "d": str(dma),
            "fop": str(fop),
            "oa": str(store_oa),
            "r": str(director),
            "g": str(region),
            "lat": lat,
            "lon": lon,
            "q1": q1_avg,
            "q2": q2_avg,
            "y": ytd_avg,
            "t": round(slope, 3),
            "cw": comps["WIN_SCORE_STAR"],
            "cs": comps["SPEED_STAR"],
            "cb": comps["BRAND_STAR"],
            "ch": comps["HB_ONTIME_STAR"],
            "cf": comps["FSCC_STAR"],
            "aw": actuals["WIN"],
            "as": actuals["SPEED"],
            "ab": actuals["BRAND"],
            "ah": actuals["HB"],
            "af": actuals["FSCC"],
            "ct": pct_arrays["ct"],
            "taste_avg": round(sum(pct_ok["ct"]) / len(pct_ok["ct"]), 4) if pct_ok["ct"] else None,
            "taste_latest": pct_latest["ct"],
            "accuracy": pct_arrays["accuracy"],
            "accuracy_avg": round(sum(pct_ok["accuracy"]) / len(pct_ok["accuracy"]), 4) if pct_ok["accuracy"] else None,
            "accuracy_latest": pct_latest["accuracy"],
            "speed360": pct_arrays["speed360"],
            "speed360_avg": round(sum(pct_ok["speed360"]) / len(pct_ok["speed360"]), 4) if pct_ok["speed360"] else None,
            "speed360_latest": pct_latest["speed360"],
            "osat": pct_arrays["osat"],
            "osat_avg": round(sum(pct_ok["osat"]) / len(pct_ok["osat"]), 4) if pct_ok["osat"] else None,
            "osat_latest": pct_latest["osat"],
            "lv": lev["lv"],
            "top": lev["top"],
            "lg": lev["lg"],
            "ns": ns,
            "p": _store_parts(store_months),
            "sssg": growth_sssg,
            "sstg": growth_sstg,
            "st": st,
            "cu": cons_under,
            "fscc": fscc_fails,
            "brand": brand_fails,
            "bc": _bc_fact(sid, store_months),
            "bch": sid in _bc_by_store,
            "bcs": sid in _bc_future_stores,
        }
        # Add monthly scores as m1..mN
        for m in PERIOD_MONTHS:
            entry[f"m{m}"] = scores.get(m)
        stores_data.append(entry)

    # — Default Watch list —
    # Collect: all defaulting → all at-risk → all T1 watch, sorted by severity
    status_rank = {"dl": 0, "ar": 1, "tw": 2, "ok": 3}
    watch_stores = sorted(stores_data, key=lambda s: (status_rank.get(s["st"], 9), s["y"] if s["y"] is not None else 99))
    default_watch = []
    for s in watch_stores[:25]:
        binding = get_binding_for_store(sid=s["s"], zone_df=zone_df)
        latest_month_key = f"m{PERIOD_MONTHS[-1]}" if PERIOD_MONTHS else "m5"
        default_watch.append({
            "s": s["s"],
            "a": s["a"],
            "f": s["f"],
            "fop": s["fop"],
            "oa": s["oa"],
            "sc": s["y"] if s["y"] is not None else s.get(latest_month_key),
            "st": s["st"],
            "cu": s["cu"],
            "fscc": s["fscc"],
            "brand": s["brand"],
            "binding": binding,
        })

    # OA-level aggregations
    n_defaulting = sum(1 for s in stores_data if s["st"] == "dl")
    n_at_risk = sum(1 for s in stores_data if s["st"] == "ar")
    n_t1_watch = sum(1 for s in stores_data if s["st"] == "tw")

    # Best improvers (first -> last month delta)
    first_m = PERIOD_MONTHS[0] if PERIOD_MONTHS else 1
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    first_df = zone_df[zone_df["MONTHNUM"] == first_m]
    last_df = zone_df[zone_df["MONTHNUM"] == last_m]
    if len(first_df) > 0 and len(last_df) > 0:
        jan_may = first_df[["CHAINED_STORE_ID", "OVERALL_FIVESTAR"]].merge(
            last_df[["CHAINED_STORE_ID", "OVERALL_FIVESTAR"]],
            on="CHAINED_STORE_ID",
            suffixes=("_first", "_last")
        )
        jan_may["delta"] = jan_may["OVERALL_FIVESTAR_last"] - jan_may["OVERALL_FIVESTAR_first"]
        best_improvers = jan_may.nlargest(10, "delta")[
            ["CHAINED_STORE_ID", "OVERALL_FIVESTAR_first", "OVERALL_FIVESTAR_last", "delta"]
        ].to_dict("records")
    else:
        best_improvers = []
    for r in best_improvers:
        r["s"] = round(float(r.pop("OVERALL_FIVESTAR_first")), 2)
        r["e"] = round(float(r.pop("OVERALL_FIVESTAR_last")), 2)
        sid_b = str(r["CHAINED_STORE_ID"])
        if sid_b.endswith(".0") and sid_b[:-2].isdigit():
            sid_b = sid_b[:-2]
        if sid_b.isdigit() and len(sid_b) < 6:
            sid_b = sid_b.zfill(6)
        r["CHAINED_STORE_ID"] = sid_b
        r["delta"] = round(float(r["delta"]), 2)

    _bc_eff = compute_zone_workshop_effectiveness(zone_df, workshops)

    return {
        "oa": oa_label,
        "zone": zone_key,
        "n_stores": n_stores,
        "n_fran": n_fran,
        "headline_avg": round(headline_avg, 2),
        "base_avg": round(base_avg, 2),
        "monthly": monthly,
        "startCounts": flows["startCounts"],
        "endCounts": flows["endCounts"],
        "flows": flows["flows"],
        "moved_up": flows["moved_up"],
        "moved_down": flows["moved_down"],
        "t1_reduction_pct": t1_reduction_pct,
        "t3_growth_pct": t3_growth_pct,
        "tier_story": flows["tier_story"],
        "binding_tbl": binding_tbl,
        "avg_by_tier": avg_by_tier,
        "bootcamp_areas": bootcamp_data,
        "closed_stores": closed_stores,
        "n_closed": len(closed_stores),
        "t1_opportunity": t1_opportunity,
        "low_areas": low_areas,
        "high_areas": high_areas,
        "low_fran": low_fran,
        "high_fran": high_fran,
        "default_watch": default_watch,
        "best_improvers": best_improvers,
        "stores": stores_data,
        "n_defaulting": n_defaulting,
        "n_at_risk": n_at_risk,
        "n_t1_watch": n_t1_watch,
        "workshops": workshops,
        "workshop_effectiveness": _bc_eff,
        "bootcamp_insight": build_bootcamp_insight(t1_opportunity, _bc_eff),
    }


# ─── Rising Star Targeting ──────────────────────────────────────────────────

def compute_rising_star_data(df, workshops_by_oa, zone24_map=None, zone15_map=None):
    """Compute Rising Star targeting data: DMA×Franchisee groups, map points, workshops.

    dmaFranData is built twice -- once per the authoritative 24-zone and
    15-zone per-store assignment files (same source zone_scorecards.html
    uses, not the live OPX_OA column, which Snowflake hasn't caught up to
    for the 24-zone split -- see load_store_zone_assignments()) -- so the
    "filter by OA" dropdown can show a real 24-or-15-zone OA's actual
    DMA×Franchisee targets, at whichever granularity the viewer picked.
    """
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else None
    if last_m is None:
        return {"n_t2": 0, "dmaFranData": [], "dmaFranData24": [], "dmaFranData15": [], "points": [], "workshops": []}

    # Tier 2 stores in the latest month
    t2 = df[(df["MONTHNUM"] == last_m) & (df["_tier"] == 2)].copy()
    n_t2 = len(t2)

    # Build binding letter map
    bind_map = {"WIN_SCORE_STAR": "W", "SPEED_STAR": "S", "HB_ONTIME_STAR": "H", "BRAND_STAR": "B", "FSCC_STAR": "F"}

    # Map points (all Tier 2 stores with lat/lon)
    points = []
    for _, row in t2.iterrows():
        lat = row.get("LATITUDE")
        lon = row.get("LONGITUDE")
        if pd.isna(lat) or pd.isna(lon):
            continue
        sid = str(int(row["CHAINED_STORE_ID"])) if isinstance(row["CHAINED_STORE_ID"], float) else str(row["CHAINED_STORE_ID"])
        if len(sid) < 5 and sid.isdigit():
            sid = sid.zfill(5)
        binding = bind_map.get(str(row["_binding"]), "W")
        points.append({
            "lat": round(float(lat), 3),
            "lon": round(float(lon), 3),
            "dma": str(row.get("NIELSENDMADESC", "")),
            "fran": str(row.get("CURR_FRAN_OWNER_NM", "")),
            "oa": str(row.get("OPX_OA", "")),
            "binding": binding,
            "score": round(float(row["OVERALL_FIVESTAR"]), 2),
            "store": sid,
        })

    # DMA × Franchisee group by -- built once per OA-naming source (legacy
    # live OPX_OA, and the two authoritative zone-assignment files), since
    # the "oa" field on each row differs by source and the Targets table
    # filter needs the real 15-or-24-zone answer, not the stale live one.
    t2["_sid"] = t2["CHAINED_STORE_ID"].map(_normalize_sid)

    def _build_dma_fran_data(oa_col):
        groups = t2.groupby(["NIELSENDMADESC", "CURR_FRAN_OWNER_NM"])
        out = []
        for (dma, fran), grp in groups:
            if pd.isna(dma) or pd.isna(fran) or dma == "" or fran == "":
                continue
            n_t2_grp = len(grp)
            oas = grp[oa_col].dropna().unique()
            oas = [o for o in oas if o]
            n_oa = len(oas)
            oa_str = ", ".join(sorted(oas))

            # Binding percentages among T2 stores in this group
            win_pct = round((grp["_binding"] == "WIN_SCORE_STAR").sum() / n_t2_grp * 100)
            speed_pct = round((grp["_binding"] == "SPEED_STAR").sum() / n_t2_grp * 100)
            hb_pct = round((grp["_binding"] == "HB_ONTIME_STAR").sum() / n_t2_grp * 100)
            brand_pct = round((grp["_binding"] == "BRAND_STAR").sum() / n_t2_grp * 100)
            fscc_pct = round((grp["_binding"] == "FSCC_STAR").sum() / n_t2_grp * 100)

            # Total stores for this franchisee in this DMA (all tiers)
            total = len(df[(df["MONTHNUM"] == last_m) & (df["NIELSENDMADESC"] == dma) & (df["CURR_FRAN_OWNER_NM"] == fran)])
            rate = round(n_t2_grp / total * 100) if total > 0 else 0

            # Average customer-sentiment scores (fraction 0-1 -> shown as percent)
            # for this group's T2 stores: Taste + XM360 (Accuracy / Speed / OSAT).
            pct_avgs = {}
            for _col, _key in (("TASTE_SCORE", "taste_avg"), ("ACCURACY_SCORE", "accuracy_avg"),
                               ("SPEED_SCORE", "speed360_avg"), ("OSAT_SCORE", "osat_avg")):
                if _col in df.columns:
                    _vals = pd.to_numeric(grp[_col], errors="coerce").dropna()
                    pct_avgs[_key] = round(float(_vals.mean()), 4) if len(_vals) > 0 else None
                else:
                    pct_avgs[_key] = None

            out.append({
                "NIELSENDMADESC": str(dma),
                "CURR_FRAN_OWNER_NM": str(fran),
                "n_t2": n_t2_grp,
                "oa": oa_str,
                "oa_list": sorted(oas),
                "n_oa": int(n_oa),
                "win_pct": win_pct,
                "speed_pct": speed_pct,
                "hb_pct": hb_pct,
                "brand_pct": brand_pct,
                "fscc_pct": fscc_pct,
                "total": int(total),
                "rate": int(rate),
                "taste_avg": pct_avgs["taste_avg"],
                "accuracy_avg": pct_avgs["accuracy_avg"],
                "speed360_avg": pct_avgs["speed360_avg"],
                "osat_avg": pct_avgs["osat_avg"],
            })
        out.sort(key=lambda x: -x["n_t2"])
        return out

    dma_fran_data = _build_dma_fran_data("OPX_OA")

    zone24_map = zone24_map or {}
    zone15_map = zone15_map or {}
    t2["_oa24"] = t2["_sid"].map(lambda s: zone24_map.get(s, (None, None))[1])
    t2["_oa15"] = t2["_sid"].map(lambda s: zone15_map.get(s, (None, None))[1])
    dma_fran_data_24 = _build_dma_fran_data("_oa24")
    dma_fran_data_15 = _build_dma_fran_data("_oa15")

    # Rising Star workshops
    rs_entries = []
    for oa, odata in workshops_by_oa.items():
        for e in odata.get("rising_star", []):
            e_copy = dict(e)
            e_copy["oa"] = oa
            rs_entries.append(e_copy)

    print(f"  Rising Star: {n_t2} T2 stores, {len(points)} map points, {len(dma_fran_data)} DMA×Fran groups, {len(rs_entries)} workshops")
    return {
        "n_t2": n_t2,
        "dmaFranData": dma_fran_data,
        "dmaFranData24": dma_fran_data_24,
        "dmaFranData15": dma_fran_data_15,
        "points": points,
        "workshops": rs_entries,
    }


def generate_rising_star_html(rising_data, template_path, output_path):
    """Generate rising_star.html from template."""
    print(f"Generating {output_path.name}...")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    html = replace_data_block(html, "DATA", rising_data)

    # Refresh the month label arrays (MONTHS / mLbl) and any hardcoded
    # month references so the header reflects the latest period.
    html = replace_data_block(html, "MONTHS", MONTH_LABELS)
    html = _replace_month_refs(html)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Written to {output_path}")


# ─── Franchisee Dashboard ──────────────────────────────────────────────────

GROWTH_RATIO_BAND = (0.5, 2.0)  # plausible SSSG/SSTG band (-50%..+100%); outside = bad/entry data


def _clip_growth(v):
    """Winsorize implausible sales-growth ratios (e.g. 1536 from a bad LY baseline)."""
    f = _num(v)
    if f is None:
        return None
    lo, hi = GROWTH_RATIO_BAND
    return max(lo, min(hi, f))


def _avg_round(values):
    vals = [v for v in values if v is not None and not (isinstance(v, float) and pd.isna(v))]
    if not vals:
        return 0
    import statistics
    return round(sum(vals) / len(vals), 2)

def _avg_prec(values, nd=4):
    vals = [v for v in values if v is not None and not (isinstance(v, float) and pd.isna(v))]
    if not vals:
        return 0
    import statistics
    return round(sum(vals) / len(vals), nd)


def compute_quintiles_for(rows, with_assign=False):
    """Split a list of store metric dicts into 5 performance quintiles.

    Stores are ranked by OVERALL_FIVESTAR (windowed average), descending.
    Quintile 1 = top / strongest, Quintile 5 = bottom / weakest. If fewer
    than 5 stores, only existing groups are emitted. SSSG/SSTG are already
    aggregate growth deltas per store; quintile values are simple means.
    When with_assign is True, also returns a {store_id: quintile} map
    (used for per-store system quintile assignments).
    """
    if not rows:
        return ([], {}) if with_assign else []
    rows = [r for r in rows if r.get("overall") is not None]
    if not rows:
        return ([], {}) if with_assign else []
    rows = sorted(rows, key=lambda r: r.get("overall", 0), reverse=True)
    n = len(rows)
    buckets = [[] for _ in range(5)]
    for i, r in enumerate(rows):
        idx = min(4, int(i * 5 / n))
        buckets[idx].append(r)
    out = []
    assign = {}
    for qi, group in enumerate(buckets, start=1):
        if not group:
            continue
        for r in group:
            assign[r.get("sid")] = qi
        out.append({
            "q": qi,
            "n": len(group),
            "overall": _avg_round([r.get("overall") for r in group]),
            "win": _avg_round([r.get("win") for r in group]),
            "speed": _avg_round([r.get("speed") for r in group]),
            "brand": _avg_round([r.get("brand") for r in group]),
            "hutbot": _avg_round([r.get("hutbot") for r in group]),
            "fscc": _avg_round([r.get("fscc") for r in group]),
            "aw": _avg_round([r.get("aw") for r in group]),
            "as": _avg_round([r.get("as") for r in group]),
            "ah": _avg_round([r.get("ah") for r in group]),
            "sssg": _avg_prec([r.get("sssg") for r in group]),
            "sstg": _avg_prec([r.get("sstg") for r in group]),
        })
    if with_assign:
        return out, assign
    return out


def compute_store_metrics(df, months):
    """Return per-store rows with metrics averaged over the given months.

    Each store row carries overall / win / speed / hutbot (5-star component)
    plus SSSG / SSTG, each averaged across the requested month window, along
    with its director / FOP mapping (from the store-list join columns).
    """
    sub = df[df["MONTHNUM"].isin(months)]
    rows = []
    for sid, store_g in sub.groupby("CHAINED_STORE_ID"):
        latest = store_g.iloc[-1]
        cy_sales = pd.to_numeric(store_g["CY_SS_SALES_TNS"], errors="coerce").sum()
        ly_sales = pd.to_numeric(store_g["LY_SS_SALES_TNS"], errors="coerce").sum()
        cy_trans = pd.to_numeric(store_g["CY_SS_TRANS"], errors="coerce").sum()
        ly_trans = pd.to_numeric(store_g["LY_SS_TRANS"], errors="coerce").sum()
        sssg = _clip_growth(cy_sales / ly_sales if ly_sales else 0.0) - 1.0
        sstg = _clip_growth(cy_trans / ly_trans if ly_trans else 0.0) - 1.0
        rows.append({
            "sid": str(sid),
            "overall": _avg_round(store_g["OVERALL_FIVESTAR"].tolist()),
            "win": _avg_round(store_g["WIN_SCORE_STAR"].tolist()),
            "speed": _avg_round(store_g["SPEED_STAR"].tolist()),
            "brand": _avg_round(store_g["BRAND_STAR"].tolist()),
            "hutbot": _avg_round(store_g["HB_ONTIME_STAR"].tolist()),
            "fscc": _avg_round(store_g["FSCC_STAR"].tolist()),
            # %Actual counterparts for Win/Speed/Hutbot (0-100 scale, same
            # columns the per-store Components card/table toggle reads via
            # CK_TO_PCT) -- Brand/FSCC are audit-based with no actual %, so
            # they stay star-only everywhere, same as that existing toggle.
            "aw": _avg_round(store_g["WIN_SCORE_ACTUAL"].tolist()) if "WIN_SCORE_ACTUAL" in store_g.columns else None,
            "as": _avg_round(store_g["SPEED_ACTUAL"].tolist()) if "SPEED_ACTUAL" in store_g.columns else None,
            "ah": _avg_round(store_g["HB_ONTIME_ACTUAL"].tolist()) if "HB_ONTIME_ACTUAL" in store_g.columns else None,
            "sssg": sssg,
            "sstg": sstg,
            "director": str(latest.get("DIRECTOR", "Unknown")) if pd.notna(latest.get("DIRECTOR")) else "Unknown",
            "fop": str(latest.get("FOP", "Unknown")) if pd.notna(latest.get("FOP")) else "Unknown",
        })
    return rows


def _num(v):
    try:
        f = float(v)
        if pd.isna(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle distance in miles -- used only to rank zone centroids by
    proximity for auto-assigning an unmapped store's zone, not for precise
    routing, so the spherical-earth approximation is plenty."""
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _auto_assign_zones(assigned, unmapped):
    """Resolve each unmapped store's zone AND oa, cheapest signal first:
      1. Area match -- if this store's Area Coach (FAREADESC/"area") already
         has other assigned stores, use their majority (zone, oa) pair.
      2. Geographic fallback -- nearest zone centroid by haversine distance
         to the average lat/long of each zone's already-assigned stores,
         paired with that zone's own majority oa.
    Mutates each resolved row's "zone"/"oa" in place (not just a returned
    copy) -- `unmapped` entries are the SAME dict objects as in the caller's
    `rows` list, so every downstream consumer (the Alignment tab, Tier 1 Boot
    Camp coverage's alignOaFor() lookup, etc.) sees the resolved value
    immediately instead of "Unassigned" sitting there until someone runs the
    generated MANUAL_ZONE_OVERRIDES_insert.sql against Snowflake (2026-10:
    auto-resolving only into side files left the dashboard itself still
    showing "Unassigned" for every store this already answered).

    Returns (auto_assigned, still_unmapped) -- `assigned`/`unmapped` rows are
    the per-store dicts load_alignment_data() builds (keys: s, f, oa, zone,
    area, lat, lon, ...). Pulled out of load_alignment_data() as its own
    function so this decision logic can be unit-tested without Snowflake."""
    auto_assigned, still_unmapped = [], []
    if not unmapped:
        return auto_assigned, still_unmapped

    area_pair_counts = {}
    zone_latlons = {}
    zone_oa_counts = {}
    for r in assigned:
        if r["area"] and r["area"] != "Unassigned":
            area_pair_counts.setdefault(r["area"], Counter())[(r["zone"], r["oa"])] += 1
        if r["lat"] is not None and r["lon"] is not None:
            zone_latlons.setdefault(r["zone"], []).append((r["lat"], r["lon"]))
        zone_oa_counts.setdefault(r["zone"], Counter())[r["oa"]] += 1
    zone_centroids = {
        z: (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        for z, pts in zone_latlons.items() if pts
    }
    zone_majority_oa = {z: c.most_common(1)[0][0] for z, c in zone_oa_counts.items()}

    for r in unmapped:
        area = r.get("area")
        if area and area != "Unassigned" and area in area_pair_counts:
            counts = area_pair_counts[area]
            (zone, oa), n = counts.most_common(1)[0]
            total = sum(counts.values())
            r["zone"], r["oa"] = zone, oa
            auto_assigned.append({
                **r, "proposed_zone": zone, "proposed_oa": oa, "method": "area_match",
                "detail": f"{n}/{total} assigned stores under Area Coach '{area}' are in zone '{zone}' (OA {oa})",
            })
            continue
        if r["lat"] is not None and r["lon"] is not None and zone_centroids:
            best_zone, best_dist = None, None
            for z, (clat, clon) in zone_centroids.items():
                d = _haversine_miles(r["lat"], r["lon"], clat, clon)
                if best_dist is None or d < best_dist:
                    best_zone, best_dist = z, d
            oa = zone_majority_oa.get(best_zone, "")
            r["zone"], r["oa"] = best_zone, oa
            auto_assigned.append({
                **r, "proposed_zone": best_zone, "proposed_oa": oa, "method": "geo_match",
                "detail": f"nearest zone centroid is '{best_zone}' ({best_dist:.0f} mi away, OA {oa})",
            })
            continue
        still_unmapped.append(r)

    return auto_assigned, still_unmapped


def load_alignment_data():
    """Load the store alignment/org-hierarchy table (Alignment.csv, optional).

    One row per open franchised store: franchisee, OA/Zone/FOP/Director
    assignment, DMA/Region/Area, mailing address, lat/long, and the rolling
    3-month 5-Star average + tier. Powers the Alignment tab in
    fz_dashboard.html. Missing org-hierarchy fields (stores not yet mapped in
    OPX_ALIGNMENT) are surfaced as "Unassigned" rather than blank -- and this
    function tries to auto-resolve them (Area Coach majority vote, then
    nearest-zone geography) before falling back to a manual-review list; see
    the "Every open store should have a Zone/OA" comment below for the full
    auto-assignment writeup (2026-10).
    """
    df = load_alignment_from_snowflake()
    if df is not None:
        print("  (source: Snowflake)")
    else:
        if not ALIGNMENT_CSV.exists():
            return []
        df = pd.read_csv(ALIGNMENT_CSV)
    df = df[df["CHAINED_STORE_ID"].notna()]

    # Same franchisee-name normalization applied to the main 5-Star pipeline
    # (see the "Franchisee normalization (2026-09)" comment near the top of
    # this file, and the OA-remap alias list a few hundred lines below) — this
    # franchisee shows up under three different spellings across sources
    # (5-Star.csv: GARRETT MCGINN; this Alignment SQL pull: DONALD RIZZIE) and
    # the dashboard has standardized on DON RIZZIE everywhere else.
    _fran_mask = df["FRANCHISEE"].astype(str).str.strip().str.upper().isin(("GARRETT MCGINN", "DONALD RIZZIE"))
    if _fran_mask.any():
        df.loc[_fran_mask, "FRANCHISEE"] = "DON RIZZIE"
        df.loc[_fran_mask, "FOP_NAME"] = "Kelly Sharpe"

    # Equity restaurants (2026-12) -- same normalization as load_data()'s main
    # 5-Star pipeline (see EQUITY_* constants); OPX_ALIGNMENT's OA/Zone for
    # this store set stays "Unassigned" (handled below, excluded from the
    # legacy zone auto-assign/MANUAL_ZONE_OVERRIDES flow -- they use the real
    # 24-zone file instead, not the OPX zone system).
    _eq_mask = df["FRANCHISEE"].astype(str).str.strip().str.upper() == EQUITY_OWNER_RAW.upper()
    if _eq_mask.any():
        df.loc[_eq_mask, "FRANCHISEE"] = EQUITY_FRANCHISEE
        df.loc[_eq_mask, "FOP_NAME"] = EQUITY_FOP_DIRECTOR
        df.loc[_eq_mask, "DIRECTOR_NAME"] = EQUITY_FOP_DIRECTOR

    def _sid(v):
        s = str(int(v)) if isinstance(v, float) else str(v).strip()
        return s.zfill(6) if s.isdigit() and len(s) < 6 else s

    def _txt(v, default="Unassigned"):
        if pd.isna(v):
            return default
        s = str(v).strip()
        return s if s else default

    rows = []
    for _, r in df.iterrows():
        rows.append({
            "s": _sid(r["CHAINED_STORE_ID"]),
            "f": _txt(r.get("FRANCHISEE"), ""),
            "oa": _txt(r.get("OA")),
            "zone": _txt(r.get("ZONE")),
            "fop": _txt(r.get("FOP_NAME")),
            "dir": _txt(r.get("DIRECTOR_NAME")),
            "dma": _txt(r.get("DMA"), ""),
            "region": _txt(r.get("REGION"), ""),
            "area": _txt(r.get("AREA"), ""),
            "addr": _txt(r.get("RESTMAILADDR1"), ""),
            "city": _txt(r.get("CITY"), ""),
            "state": _txt(r.get("STATE"), ""),
            "lat": _num(r.get("LATITUDE")),
            "lon": _num(r.get("LONGITUDE")),
            "fs": _num(r.get("FIVESTAR_AVG_3MO")),
            "tier": _txt(r.get("TIER"), "Unrated"),
        })
    print(f"  Loaded {len(rows)} stores for Alignment")

    # Every open store should have a Zone/OA (the SQL already resolves Zone
    # from AXC1195.MANUAL_ZONE_OVERRIDES ∪ STORE_ZONE_MAP and derives OA from
    # Zone via ZONE_OA_MAP, so this should normally be empty). Rather than
    # just dumping the gap, auto-resolve what we reasonably can (2026-10):
    #   1. Area match -- if this store's Area Coach (FAREADESC/"area") already
    #      has other assigned stores, use their majority zone/OA.
    #   2. Geographic fallback -- nearest zone centroid by haversine distance
    #      to the average lat/long of each zone's already-assigned stores.
    # _auto_assign_zones mutates each resolved row's zone/oa in place, so this
    # run's reports already reflect the resolved value -- Snowflake itself
    # isn't touched, so the fix doesn't carry forward to the next run until
    # MANUAL_ZONE_OVERRIDES_insert.sql is reviewed and run there. Only what
    # neither signal can resolve (no area signal, no lat/long) is left in
    # Unmapped_Zone_Stores.csv for manual assignment.
    # Equity stores are never part of the OPX zone system (no real OA/legacy
    # zone -- see EQUITY_* normalization above), so they're left out of this
    # auto-assign/Unmapped_Zone_Stores.csv flow entirely rather than being
    # treated as a legacy-zone gap to resolve or escalate -- they're meant to
    # show "Unassigned" here and get their real zone from the 24-zone file.
    unmapped = [r for r in rows if (r["oa"] == "Unassigned" or r["zone"] == "Unassigned") and r["f"] != EQUITY_FRANCHISEE]
    assigned = [r for r in rows if r["oa"] != "Unassigned" and r["zone"] != "Unassigned"]
    auto_assigned, still_unmapped = _auto_assign_zones(assigned, unmapped)

    auto_path = BASE_DIR / "Zone_Auto_Assignments.csv"
    sql_path = BASE_DIR / "MANUAL_ZONE_OVERRIDES_insert.sql"
    unmapped_path = BASE_DIR / "Unmapped_Zone_Stores.csv"

    if auto_assigned:
        with open(auto_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["CHAINED_STORE_ID", "FRANCHISEE", "DMA", "CITY", "STATE", "PROPOSED_ZONE", "PROPOSED_OA", "METHOD", "DETAIL"])
            for r in sorted(auto_assigned, key=lambda r: (r["f"], r["s"])):
                w.writerow([r["s"], r["f"], r["dma"], r["city"], r["state"], r["proposed_zone"], r["proposed_oa"], r["method"], r["detail"]])

        with open(sql_path, "w", encoding="utf-8") as f:
            f.write(f"-- Auto-generated by generate_reports.py -- review before running.\n")
            f.write(f"-- Resolves {len(auto_assigned)} previously-unmapped stores via Area Coach\n")
            f.write(f"-- majority vote or nearest-zone-centroid geography; see {auto_path.name}\n")
            f.write(f"-- for how each one was decided.\n")
            f.write("INSERT INTO AXC1195.MANUAL_ZONE_OVERRIDES (CHAINED_STORE_ID, ZONE, UPDATED_TS)\nVALUES\n")
            vals = []
            for r in sorted(auto_assigned, key=lambda r: (r["f"], r["s"])):
                sid = r["s"].replace("'", "''")
                zone = r["proposed_zone"].replace("'", "''")
                vals.append(f"    ('{sid}', '{zone}', CURRENT_TIMESTAMP())")
            f.write(",\n".join(vals))
            f.write(";\n")

        n_area = sum(1 for r in auto_assigned if r["method"] == "area_match")
        n_geo = sum(1 for r in auto_assigned if r["method"] == "geo_match")
        print(f"  {len(auto_assigned)} previously-unmapped stores auto-resolved "
              f"({n_area} by Area Coach match, {n_geo} by nearest-zone geography) "
              f"and already showing their resolved OA/Zone in this run's reports "
              f"-- review {auto_path.name} / {sql_path.name} to sync Snowflake's "
              f"MANUAL_ZONE_OVERRIDES so future runs don't need to re-resolve them")
    elif sql_path.exists():
        sql_path.unlink()
    if not auto_assigned and auto_path.exists():
        auto_path.unlink()

    if still_unmapped:
        with open(unmapped_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["CHAINED_STORE_ID", "FRANCHISEE", "DMA", "CITY", "STATE", "LATITUDE", "LONGITUDE"])
            for r in sorted(still_unmapped, key=lambda r: (r["f"], r["s"])):
                w.writerow([r["s"], r["f"], r["dma"], r["city"], r["state"], r["lat"], r["lon"]])
        print(f"  {len(still_unmapped)} stores still need manual zone assignment "
              f"(no Area Coach or geographic signal) — see {unmapped_path.name}")
    elif unmapped_path.exists():
        # Clean up a stale file from a prior run so it doesn't look like
        # there's still a manual backlog when everything auto-resolved.
        unmapped_path.unlink()

    return rows


# Per-store fields only read by drill-down rendering (metricPanel, the
# component/sentiment history cards, per-store lever/next-star detail, and
# the PNG export cards) — never by the Portfolio Overview / Director / FOP
# aggregate views or the franchisee store-list table. These account for
# ~15 of FOP_DATA's ~16.6 MB (confirmed by measuring serialized size per
# field, 2026-09-30), so they're written to a separate companion file
# (fz_dashboard_detail.js) and lazy-loaded the first time a user drills into
# a franchisee, instead of being embedded in fz_dashboard.html up front.
DETAIL_STORE_FIELDS = [
    "cw", "cs", "cb", "ch", "cf", "ct", "accuracy", "speed360", "osat",
    "lv", "top", "lg", "ns", "p", "aw", "as", "ah", "sssg", "sstg",
]
_DETAIL_FIELD_DEFAULT = {
    "cw": [], "cs": [], "cb": [], "ch": [], "cf": [], "ct": [],
    "accuracy": [], "speed360": [], "osat": [], "lv": [],
    "top": "", "lg": {}, "ns": {}, "p": {}, "aw": [], "as": [], "ah": [],
    "sssg": [], "sstg": [],
}


def _build_fop_store_list(stores, store_detail):
    """Build the lightweight per-store list for FOP_DATA (summary fields
    only), collecting DETAIL_STORE_FIELDS into `store_detail` (mutated in
    place, keyed by store id) for the companion detail file instead.

    "sssg"/"sstg" (per-month growth arrays) belong in DETAIL_STORE_FIELDS,
    not here: fz_dashboard.html's per-store Components card grid and
    component-history table (showStoreDetail) read `s.sssg`/`s.sstg`
    directly as per-month arrays, the same way they read `s.cw`/`s.ct`/etc.
    for the 5-Star components -- i.e. they're drill-down-only data, exactly
    the category DETAIL_STORE_FIELDS exists for. A prior version of this
    function dropped them outright instead of routing them through the
    companion file, which left every store's SSSG/SSTG cards and table rows
    showing "—" with no error (confirmed 2026-10). The store-list table and
    quintile findings separately read growth through `store_growth`/the
    quintile-bucket structures, which is still correct and unaffected by
    this fix -- these are two different, legitimate consumers of the same
    underlying growth data.
    """
    out = []
    for s in stores:
        sid = s["s"]
        out.append({
            "s": sid,
            **{f"m{m}": s.get(f"m{m}") for m in PERIOD_MONTHS},
            "y": s.get("y"),
            "t": s.get("t", 0),
            "st": s.get("st", "ok"),
            "cu": s.get("cu", 0),
            "fscc": s.get("fscc", 0),
            "brand": s.get("brand", 0),
            "d": s.get("d", ""),
            "a": s.get("a", ""),
            "g": s.get("g", ""),
            "oa": s.get("oa", ""),
            "taste_avg": s.get("taste_avg"),
            "taste_latest": s.get("taste_latest"),
            "accuracy_avg": s.get("accuracy_avg"),
            "accuracy_latest": s.get("accuracy_latest"),
            "speed360_avg": s.get("speed360_avg"),
            "speed360_latest": s.get("speed360_latest"),
            "osat_avg": s.get("osat_avg"),
            "osat_latest": s.get("osat_latest"),
            "bc": s.get("bc"),
            "bch": s.get("bch", False),
            "bcs": s.get("bcs", False),
        })
        if sid not in store_detail:
            store_detail[sid] = {k: s.get(k, _DETAIL_FIELD_DEFAULT[k]) for k in DETAIL_STORE_FIELDS}
    return out


def compute_fop_data(df, zones_data):
    """Compute FOP-level data aggregated from zones_data stores.

    Groups stores by FOP → Franchisee, computing summary counts and
    per-store detail for the Franchisee Dashboard. The returned dict's
    "store_detail" key holds the bulky drill-down-only fields (see
    DETAIL_STORE_FIELDS) keyed by store id — the caller is expected to pop
    it off and write it to the companion detail file rather than embed it
    in FOP_DATA.
    """
    print("Computing FOP dashboard data...")
    store_detail = {}

    # Collect all stores with FOP from all zones
    all_stores = []
    closed_stores = []
    for oa, z in zones_data.items():
        for s in z.get("stores", []):
            all_stores.append(s)
        closed_stores.extend(z.get("closed_stores", []))

    if not all_stores:
        print("  No stores found for FOP data")
        return {}

    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    lq_months = PERIOD_MONTHS[-3:] if len(PERIOD_MONTHS) >= 3 else PERIOD_MONTHS

    # Group by Director → FOP → Franchisee
    director_fops = {}  # director -> set of fops
    fop_groups = {}
    fop_director = {}  # fop -> director
    for s in all_stores:
        fop = s.get("fop", "Unknown")
        fran = s.get("f", "Unknown")
        # ---- FOP remap (2026-09): GARRETT MCGINN is Don Rizzie; regardless of the
        # ---- legacy CSV/store-list label, his stores bind to FOP Kelly Sharpe ----
        if str(fran).strip().upper() in ("GARRETT MCGINN", "DONALD RIZZIE"):
            fop = "Kelly Sharpe"
            fran = "DON RIZZIE"
        director = s.get("r", "Unknown")
        fop_director[fop] = director
        if director not in director_fops:
            director_fops[director] = set()
        director_fops[director].add(fop)
        if fop not in fop_groups:
            fop_groups[fop] = {}
        if fran not in fop_groups[fop]:
            fop_groups[fop][fran] = []
        fop_groups[fop][fran].append(s)

    # Director-level aggregations
    director_data = {}
    for director, fops in director_fops.items():
        dir_stores = [s for s in all_stores if s.get("r", "Unknown") == director]
        dir_n_dl = sum(1 for s in dir_stores if s.get("st") == "dl")
        dir_n_ar = sum(1 for s in dir_stores if s.get("st") == "ar")
        dir_n_tw = sum(1 for s in dir_stores if s.get("st") == "tw")
        dir_n_fran = len(set(s.get("f", "Unknown") for s in dir_stores))
        _dir_avgs = [s.get("y") or s.get(f"m{last_m}") for s in dir_stores if s.get("y") is not None or s.get(f"m{last_m}") is not None]
        dir_headline = round(sum(_dir_avgs) / len(_dir_avgs), 2) if _dir_avgs else 0
        director_data[director] = {
            "director": director,
            "n_stores": len(dir_stores),
            "n_fran": dir_n_fran,
            "n_defaulting": dir_n_dl,
            "n_at_risk": dir_n_ar,
            "n_t1_watch": dir_n_tw,
            "headline_avg": dir_headline,
            "fops": sorted(fops),
        }

    fop_data = {}
    for fop in sorted(fop_groups.keys()):
        fran_list = []
        n_stores_total = 0
        n_defaulting = 0
        n_at_risk = 0
        n_t1_watch = 0
        sum_avg = 0.0
        count_avg = 0

        for fran in sorted(fop_groups[fop].keys()):
            stores = fop_groups[fop][fran]

            # Leverage profile for this franchisee (share of stores binding each lever)
            _shares = {_l: 0.0 for _l in LEVER_PRIORITY}
            for _s in stores:
                for _l in LEVER_PRIORITY:
                    if _l in (_s.get("lv") or []):
                        _shares[_l] += 1.0
            if len(stores) > 0:
                _shares = {k: round(v / len(stores), 3) for k, v in _shares.items()}
            _top_fran = ""
            _best = -1.0
            for _l in LEVER_PRIORITY:
                if _shares.get(_l, 0.0) > _best:
                    _best = _shares.get(_l, 0.0)
                    _top_fran = _l

            # Stores within ~2 pts of the next star on a %-band component
            _close = {"WIN": 0, "SPEED": 0, "HB": 0}
            for _s in stores:
                _ns = _s.get("ns") or {}
                for _k in ("WIN", "SPEED", "HB"):
                    _e = _ns.get(_k) or {}
                    if _e.get("star") in (None, 5):
                        continue
                    if _e.get("need") is not None and _e["need"] <= 2.0:
                        _close[_k] += 1

            fran_avg = sum(s.get("y") or s.get(f"m{last_m}") or 0 for s in stores) / len(stores)
            # Latest month avg
            _lm_scores = [s.get(f"m{last_m}") for s in stores if s.get(f"m{last_m}") is not None]
            fran_lm = round(sum(_lm_scores) / len(_lm_scores), 2) if _lm_scores else 0
            # Latest quarter avg
            _lq_vals = []
            for s in stores:
                _q = [s.get(f"m{m}") for m in lq_months if s.get(f"m{m}") is not None]
                if _q:
                    _lq_vals.append(sum(_q) / len(_q))
            fran_lq = round(sum(_lq_vals) / len(_lq_vals), 2) if _lq_vals else 0
            fran_dl = sum(1 for s in stores if s.get("st") == "dl")
            fran_ar = sum(1 for s in stores if s.get("st") == "ar")
            fran_tw = sum(1 for s in stores if s.get("st") == "tw")

            n_stores_total += len(stores)
            n_defaulting += fran_dl
            n_at_risk += fran_ar
            n_t1_watch += fran_tw
            sum_avg += fran_avg
            count_avg += 1

            fran_list.append({
                "fran": fran,
                "n": len(stores),
                "avg": round(fran_avg, 2),
                f"m{last_m}": fran_lm,
                "lq": fran_lq,
                "n_defaulting": fran_dl,
                "n_at_risk": fran_ar,
                "n_t1_watch": fran_tw,
                "lvt": _top_fran,
                "lvs": _shares,
                "close": _close,
                "stores": _build_fop_store_list(stores, store_detail),
            })

        # Sort franchisees by defaulting count (desc), then at-risk, then watch
        fran_list.sort(key=lambda x: (-x["n_defaulting"], -x["n_at_risk"], -x["n_t1_watch"]))

        overall_avg = round(sum_avg / count_avg, 2) if count_avg > 0 else 0

        fop_data[fop] = {
            "fop": fop,
            "director": fop_director.get(fop, "Unknown"),
            "n_stores": n_stores_total,
            "n_fran": len(fran_list),
            "n_defaulting": n_defaulting,
            "n_at_risk": n_at_risk,
            "n_t1_watch": n_t1_watch,
            "headline_avg": overall_avg,
            "franchisees": fran_list,
        }

    # Overall portfolio summary — all franchisees across all FOPs
    all_franchisees = []
    for fop_name, fop in fop_data.items():
        for fran in fop["franchisees"]:
            all_franchisees.append({
                "fran": fran["fran"],
                "fop": fop_name,
                "director": fop["director"],
                "n": fran["n"],
                "avg": fran["avg"],
                f"m{last_m}": fran[f"m{last_m}"],
                "lq": fran["lq"],
                "n_defaulting": fran["n_defaulting"],
                "n_at_risk": fran["n_at_risk"],
                "n_t1_watch": fran["n_t1_watch"],
            })
    all_franchisees.sort(key=lambda x: (-x["n_defaulting"], -x["n_at_risk"], -x["n_t1_watch"]))
    total_stores = sum(v["n_stores"] for v in fop_data.values())
    total_dl = sum(v["n_defaulting"] for v in fop_data.values())
    total_ar = sum(v["n_at_risk"] for v in fop_data.values())
    total_tw = sum(v["n_t1_watch"] for v in fop_data.values())
    overall_avg = round(
        sum(v["headline_avg"] for v in fop_data.values()) / len(fop_data), 2
    ) if fop_data else 0
    overview_data = {
        "n_stores": total_stores,
        "n_fran": len(all_franchisees),
        "n_defaulting": total_dl,
        "n_at_risk": total_ar,
        "n_t1_watch": total_tw,
        "headline_avg": overall_avg,
        "franchisees": all_franchisees,
    }

    # ── Restaurant Performance Quintiles (ranked by 5-Star, per time window) ──
    windows = {
        "lm": {"label": "Last Month", "months": [last_m]},
        "lq": {"label": "Last 3 Months", "months": PERIOD_MONTHS[-3:]},
        "ytd": {"label": "Year To Date", "months": list(PERIOD_MONTHS)},
    }

    def _window_quintiles(months):
        metric_rows = compute_store_metrics(df, months)
        all_buckets, assign = compute_quintiles_for(metric_rows, with_assign=True)
        growth = {r["sid"]: {"sssg": r["sssg"], "sstg": r["sstg"]} for r in metric_rows}
        q = {"all": all_buckets, "directors": {}, "fops": {}}
        for d in sorted(director_data.keys()):
            q["directors"][d] = compute_quintiles_for(
                [r for r in metric_rows if r["director"] == d]
            )
        for fop_name in sorted(fop_data.keys()):
            q["fops"][fop_name] = compute_quintiles_for(
                [r for r in metric_rows if r["fop"] == fop_name]
            )
        return q, assign, growth

    quintiles = {}
    store_quintiles = {}
    store_growth = {}
    for key, w in windows.items():
        q, assign, growth = _window_quintiles(w["months"])
        quintiles[key] = q
        store_quintiles[key] = assign
        store_growth[key] = growth
    quintiles["_meta"] = {key: {"label": w["label"], "months": w["months"]} for key, w in windows.items()}

    print(f"  {len(fop_data)} FOPs across {len(director_data)} directors, "
          f"{len(all_franchisees)} franchisees")
    return {"fops": fop_data, "directors": sorted(director_data.keys()),
            "directorData": director_data, "overviewData": overview_data,
            "quintiles": quintiles, "store_quintiles": store_quintiles,
            "store_growth": store_growth, "store_detail": store_detail,
            "closed_stores": closed_stores}


# ─── LLM Summaries ─────────────────────────────────────────────────────────

# Set once call_claude() hits a non-retryable auth/permission failure, so the
# remaining ~20 summary calls in a run short-circuit instead of each retrying
# and failing individually against the same missing credential.
_LLM_UNAVAILABLE = False


def _llm_available():
    return _claude_client is not None and not _LLM_UNAVAILABLE


def generate_fallback_summary(nat_data):
    """Generate a deterministic national leadership summary without LLM."""

    def _pct(v): return f"{v:.0f}%" if v is not None else "N/A"
    def _delta(v): return f"+{v:.2f}" if v and v >= 0 else f"{v:.2f}" if v else "N/A"

    months = nat_data.get("monthly", [])
    first = months[0] if months else {}
    last = months[-1] if months else {}
    period_label = f"{MONTH_LABELS[0] if MONTH_LABELS else 'Jan'} \u2192 {MONTH_LABELS[-1] if MONTH_LABELS else 'Jun'}"

    # Trend
    avg_start = first.get("avg", 0)
    avg_end = last.get("avg", 0)
    avg_delta = avg_end - avg_start
    win_delta = (last.get("win", 0) - first.get("win", 0))
    speed_delta = (last.get("speed", 0) - first.get("speed", 0))

    # Tier movement
    moved_up = nat_data.get("moved_up", 0)
    moved_down = nat_data.get("moved_down", 0)
    net = moved_up - moved_down
    start_t1 = sum(nat_data.get("startCounts", {}).get(str(k), 0) for k in [1])
    end_t1 = sum(nat_data.get("endCounts", {}).get(str(k), 0) for k in [1])
    start_t3 = sum(nat_data.get("startCounts", {}).get(str(k), 0) for k in [3])
    end_t3 = sum(nat_data.get("endCounts", {}).get(str(k), 0) for k in [3])
    t1_change = end_t1 - start_t1
    t3_change = end_t3 - start_t3

    # Zone ranking — best/worst
    zr = nat_data.get("zone_rank", [])
    best_zone = zr[0] if zr else None
    worst_zone = zr[-1] if zr else None

    # Risk
    ndl = nat_data.get("n_defaulting", 0)
    nar = nat_data.get("n_at_risk", 0)

    # Binding
    bt = nat_data.get("binding_tbl", {})
    top_bindings = {}
    for t_key in ["1", "2", "3"]:
        t_data = bt.get(t_key, {})
        if t_data:
            top = max(t_data, key=t_data.get)
            top_bindings[t_key] = (top, t_data[top])

    # Build paragraphs
    para1_parts = [
        f"Over {period_label}, the national 5-Star average moved from {avg_start:.2f} to {avg_end:.2f} ({_delta(avg_delta)}).",
        f"Win Score changed {_delta(win_delta)} and Speed changed {_delta(speed_delta)} over the same period, with other components (Brand, Hutbot, FSCC) remaining relatively stable.",
    ]
    if net > 0:
        para1_parts.append(f"Tier movement was positive: {moved_up} stores moved up while {moved_down} fell back, a net gain of {net}.")
    else:
        para1_parts.append(f"Tier movement was mixed: {moved_up} stores moved up and {moved_down} fell back, a net change of {net}.")
    if best_zone:
        para1_parts.append(f"The strongest zone was {zone_name_for(best_zone.get('oa', 'N/A'))} (avg {best_zone.get('avg_latest', 0):.2f}, {_delta(best_zone.get('delta', 0))}),")
    if worst_zone:
        para1_parts.append(f"while the zone needing the most attention was {zone_name_for(worst_zone.get('oa', 'N/A'))} (avg {worst_zone.get('avg_latest', 0):.2f}, {_delta(worst_zone.get('delta', 0))}).")

    para2_parts = [
        f"As of the latest month, the national portfolio averages {avg_end:.2f} stars across approximately {nat_data.get('n_stores_latest', 0):,} open stores.",
        f"Tier 1 (Bootcamp) went from {start_t1} to {end_t1} stores ({'+' if t1_change >= 0 else ''}{t1_change}), and Tier 3 (Top Tier) went from {start_t3} to {end_t3} stores ({'+' if t3_change >= 0 else ''}{t3_change}).",
    ]
    for tk in ["1", "2", "3"]:
        if tk in top_bindings:
            comp, pct = top_bindings[tk]
            label = {"WIN_SCORE_STAR": "Win Score", "SPEED_STAR": "Speed", "BRAND_STAR": "Brand", "HB_ONTIME_STAR": "Hutbot", "FSCC_STAR": "FSCC"}.get(comp, comp)
            tier_name = {"1": "Bootcamp", "2": "Rising Star", "3": "Top Tier"}.get(tk, tk)
            para2_parts.append(f"The dominant binding constraint for {tier_name} is {label} ({_pct(pct)}).")
    if ndl > 0 or nar > 0:
        para2_parts.append(f"Nationally, {ndl} stores are currently defaulting and {nar} are at risk, requiring immediate intervention.")

    para3_parts = [
        "The top national priority is reducing the Tier 1 store count by addressing Win Score and Speed, which are the most common binding constraints across the portfolio.",
    ]
    if best_zone and worst_zone:
        para3_parts.append(f"Focus should be on supporting the bottom-ranked zones ({zone_name_for(worst_zone.get('oa', 'N/A'))}) while studying and replicating the practices of top performers ({zone_name_for(best_zone.get('oa', 'N/A'))}).")

    # Franchisee rankings
    _franks = nat_data.get("franchisee_rankings", {})
    _top_lst = _franks.get("top", [])
    _bot_lst = _franks.get("bottom", [])
    if _top_lst:
        _top_str = ", ".join([f"{x['name']} ({x['fop']}, avg {x['avg']:.2f})" for x in _top_lst])
        para3_parts.append(f"Top 5 franchisees: {_top_str}.")
    if _bot_lst:
        _bot_str = ", ".join([f"{x['name']} ({x['fop']}, avg {x['avg']:.2f})" for x in _bot_lst])
        para3_parts.append(f"Bottom 5 franchisees: {_bot_str}.")

    para3_parts.append("Continued investment in Boot Camp and Rising Star workshops should be paired with a focus on component-level coaching — particularly on the specific metrics driving each store's binding constraint.")

    summary = " ".join(para1_parts) + "\n\n" + " ".join(para2_parts) + "\n\n" + " ".join(para3_parts)
    return summary


def _extract_first_json(text):
    """Return the first complete JSON object found in text, or None.

    Handles responses that wrap JSON in prose or code fences, and responses
    that contain multiple JSON objects (only the first is used).
    """
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            parsed, _ = decoder.raw_decode(text, m.start())
            return parsed
        except (json.JSONDecodeError, ValueError):
            continue
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except (json.JSONDecodeError, ValueError):
            return None
    return None


def _normalize_summary(value):
    """Convert a summary to a single string.

    The LLM may return a flat string or a nested object with PAST/PRESENT/FUTURE
    (or past/present/future) paragraph keys; flatten dicts into paragraphs.
    Also strips stray markdown so narratives render as clean plain text.
    """
    if isinstance(value, dict):
        parts = []
        for key in ("PAST", "PRESENT", "FUTURE"):
            if key in value and isinstance(value[key], str) and value[key].strip():
                parts.append(f"{key}: {value[key].strip()}")
        if not parts:
            low = {k.lower(): v for k, v in value.items()}
            for key in ("past", "present", "future"):
                if key in low and isinstance(low[key], str) and low[key].strip():
                    parts.append(f"{key.upper()}: {low[key].strip()}")
        if parts:
            value = "\n\n".join(parts)
        else:
            value = json.dumps(value)
    if not isinstance(value, str):
        value = str(value)
    # Strip markdown artifacts the LLM sometimes adds despite instructions.
    value = re.sub(r"\*\*(.+?)\*\*", r"\1", value, flags=re.S)
    value = re.sub(r"^\s*---+\s*$", "", value, flags=re.M)
    value = re.sub(r"^\s*(-+)\s*$", "", value, flags=re.M)
    lines = [ln.strip() for ln in value.strip().splitlines()]
    lines = [ln for ln in lines if ln]
    # Drop a leading meta-preamble line like "Here is the executive highlight:"
    if lines and re.match(r"^(Here is|Here's|Below is|Belows|The following|Executive highlight|Summary)[^.!?]*:$", lines[0], re.I):
        lines.pop(0)
    value = "\n".join(lines)
    return value


def _normalize_oa_role(value):
    """Normalize recognition role text to use 'OA' instead of 'Area Coach'."""
    if not isinstance(value, str):
        return value
    return re.sub(r"Area Coach", "OA", value, flags=re.IGNORECASE)


def call_claude(prompt_parts, system_prompt=None, max_tokens=4000, allow_plain_text=False, attempts=3, effort="low"):
    """Send a prompt to Claude and return the text response.

    Returns the parsed first JSON object when present. If allow_plain_text is
    True and the response contains no parseable JSON, returns the raw text
    instead (used for prompts that ask for a plain narrative, e.g. leadership).
    Transient failures (rate limits, server errors, network) are retried;
    auth/permission failures are not — they mark the LLM unavailable for the
    rest of this run instead of retrying the same failure repeatedly.

    `effort` defaults to "low" — these are templated executive-summary writes
    from structured data, not open-ended reasoning, so a low thinking budget
    keeps most of `max_tokens` available for the visible response instead of
    hidden thinking tokens.
    """
    global _LLM_UNAVAILABLE

    if not _llm_available():
        if SUMMARIES_REQUESTED:
            print("  WARNING: Claude API credentials not available (run snowflake\\store_anthropic_key.ps1), skipping LLM summaries")
        return None

    full_prompt = "\n".join(prompt_parts)
    kwargs = {"output_config": {"effort": effort}}
    if system_prompt:
        kwargs["system"] = system_prompt

    for attempt in range(attempts):
        if attempt:
            print(f"    Retrying LLM call (attempt {attempt + 1}/{attempts})...")

        try:
            response = _claude_client.messages.create(
                model=LLM_MODEL,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": full_prompt}],
                **kwargs,
            )
        except (_anthropic.AuthenticationError, _anthropic.PermissionDeniedError) as e:
            print(f"    Claude API auth failed, disabling LLM summaries for this run: {e}")
            _LLM_UNAVAILABLE = True
            return None
        except Exception as e:
            if attempt == attempts - 1:
                print(f"    LLM request failed: {e}")
            continue

        raw_text = next((b.text for b in response.content if b.type == "text" and b.text), None)
        if raw_text:
            parsed = _extract_first_json(raw_text)
            if parsed is not None:
                return parsed
            if allow_plain_text:
                return raw_text
        if attempt == attempts - 1:
            print(f"    LLM response had no usable content (stop_reason={response.stop_reason}, "
                  f"output_tokens={response.usage.output_tokens}) — consider raising max_tokens")
        # No usable content this attempt — fall through to retry.
    return None


def _summary_version():
    """Return a version string that changes when the month range changes."""
    m_str = "-".join(str(m) for m in PERIOD_MONTHS) if PERIOD_MONTHS else "1-5"
    return f"months_{len(PERIOD_MONTHS)}_{m_str}"


def generate_fallback_zone_summary(z):
    """Deterministic 3-paragraph zone summary from data without LLM."""

    def _pct(v): return f"{v:.0f}%" if v is not None else "N/A"
    def _delta(v): return f"+{v:.2f}" if v and v >= 0 else f"{v:.2f}" if v else "N/A"

    mu = z.get("moved_up", 0)
    md = z.get("moved_down", 0)
    net = mu - md
    n = z.get("n_stores", 0)
    avg = z.get("headline_avg")
    avg_str = f"{avg:.2f}" if avg else "N/A"
    start_t1 = sum(z.get("startCounts", {}).get(str(k), 0) for k in [1])
    end_t1 = sum(z.get("endCounts", {}).get(str(k), 0) for k in [1])
    start_t3 = sum(z.get("startCounts", {}).get(str(k), 0) for k in [3])
    end_t3 = sum(z.get("endCounts", {}).get(str(k), 0) for k in [3])
    ndl = z.get("n_defaulting", 0)
    nar = z.get("n_at_risk", 0)
    ntw = z.get("n_t1_watch", 0)
    t1_fix = z.get("t1_reduction_pct", 0)
    t3_growth = z.get("t3_growth_pct", 0)
    bind_t1 = z.get("binding_tbl", {}).get("1", {})
    top_t1 = sorted(bind_t1.items(), key=lambda x: -x[1])[:1]
    bind1_str = f"{top_t1[0][0]} ({_pct(top_t1[0][1])})" if top_t1 else "N/A"

    p1 = f"Over the period, this zone's {n} stores saw {mu} move up and {md} move down ({'+' if net >= 0 else ''}{net} net). Tier 1 (Bootcamp) went from {start_t1} to {end_t1} stores ({'+' if end_t1 - start_t1 >= 0 else ''}{end_t1 - start_t1}), while Tier 3 (Top Tier) went from {start_t3} to {end_t3} stores ({'+' if end_t3 - start_t3 >= 0 else ''}{end_t3 - start_t3}). The primary binding constraint for Tier 1 stores was {bind1_str}. T1 reduction was {_pct(t1_fix)} and T3 growth was {_pct(t3_growth)}."
    p2 = f"The current portfolio average is {avg_str}. There are {ndl} defaulting stores, {nar} at risk, and {ntw} on Tier 1 Watch, requiring focused intervention."
    hs = z.get("bootcamp_areas", [])
    if hs:
        tops = hs[:3]
        p2 += f" The areas with the most Tier 1 concentration are {', '.join(a['FAREADESC'] for a in tops)}."
    p3 = f"The top priority is reducing Tier 1 headcount by addressing {bind1_str}. "
    imp = z.get("best_improvers", [])
    if imp:
        p3 += f"Study what stores like {imp[0]['CHAINED_STORE_ID']} (improved {_delta(imp[0]['delta'])}) did right and replicate those practices."
    else:
        p3 += "Focus coaching efforts on the worst-performing stores to drive early improvement."

    return f"{p1}\n\n{p2}\n\n{p3}"


def generate_fallback_fop_summary(fop_compact):
    """Deterministic 3-paragraph FOP summary from data without LLM."""

    def _delta(v): return f"{v:.2f}" if v else "N/A"

    n = fop_compact.get("n_stores", 0)
    nf = fop_compact.get("n_fran", 0)
    avg = fop_compact.get("headline_avg", 0)
    ndl = fop_compact.get("n_defaulting", 0)
    nar = fop_compact.get("n_at_risk", 0)
    ntw = fop_compact.get("n_t1_watch", 0)
    frans = fop_compact.get("franchisees", [])

    best = max(frans, key=lambda f: f.get("avg", 0)) if frans else None
    worst = min(frans, key=lambda f: f.get("avg", 0)) if frans else None

    p1 = f"Over the period, this FOP's {n} stores across {nf} franchisees have an average of {avg:.2f}. There are {ndl} defaulting, {nar} at risk, and {ntw} on Tier 1 Watch."
    p2 = f"The current portfolio average is {avg:.2f}. "
    if best and worst:
        p2 += f"The top franchisee is {best.get('name', 'N/A')} (avg {best.get('avg', 0):.2f}, {best.get('n_stores', 0)} stores), and the one needing most support is {worst.get('name', 'N/A')} (avg {worst.get('avg', 0):.2f}, {worst.get('n_stores', 0)} stores)."
    p3 = f"Focus should be on the franchisees with the most risk counts: "
    risky = sorted(frans, key=lambda f: -(f.get("n_defaulting", 0) + f.get("n_at_risk", 0)))[:3]
    if risky:
        p3 += ", ".join(f"{r['name']} ({r['n_defaulting']} defaulting, {r['n_at_risk']} at risk)" for r in risky)
    else:
        p3 += "None — maintain current trajectory."

    return f"{p1}\n\n{p2}\n\n{p3}"


def summarize_zones(zones_data, no_cache=False):
    """Generate LLM summaries for each OA zone using Claude."""
    oa_names = sorted(zones_data.keys())
    version = _summary_version()

    # Check cache
    cache = {}
    if SUMMARIES_CACHE.exists():
        try:
            with open(SUMMARIES_CACHE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (json.JSONDecodeError, IOError):
            cache = {}

    # Normalize cached summaries (older LLM responses may be nested dicts)
    for oa in oa_names:
        if isinstance(cache.get(oa), dict):
            cache[oa] = _normalize_summary(cache[oa])

    # Helper to apply cached summaries
    def _apply_cached():
        for oa in oa_names:
            if oa in cache:
                zones_data[oa]["summary"] = _normalize_summary(cache[oa])

    # Check if all OAs have cached summaries AND version matches
    if not no_cache and cache.get("_version") == version and all(oa in cache for oa in oa_names):
        print("  Using cached LLM summaries")
        _apply_cached()
        return

    # Check if we have any cached summaries at all (even stale)
    has_any_cache = any(oa in cache for oa in oa_names)

    # If no password configured, skip LLM and use whatever cache exists
    if not _llm_available():
        if has_any_cache:
            print("  Using cached LLM summaries (no server configured)")
            _apply_cached()
            return
        print("  No LLM server configured, using fallback zone summaries")
        for oa in oa_names:
            zones_data[oa]["summary"] = generate_fallback_zone_summary(zones_data[oa])
        return

    print("  Generating LLM summaries...")

    # Build compact OA data for the prompt
    oa_data = {}
    for oa in oa_names:
        z = zones_data[oa]
        bind_t1 = z.get("binding_tbl", {}).get("1", {})
        bind_t2 = z.get("binding_tbl", {}).get("2", {})
        top_bind_t1 = sorted(bind_t1.items(), key=lambda x: -x[1])[:2]
        top_bind_t2 = sorted(bind_t2.items(), key=lambda x: -x[1])[:2]
        bootcamp = z.get("bootcamp_areas", [])
        low_areas = z.get("low_areas", [])
        high_areas = z.get("high_areas", [])
        improvers = z.get("best_improvers", [])

        # Compact trend: monthly average scores only
        monthly_avgs = [
            {"period": m.get("period", ""), "avg": round(m.get("avg", 0), 2)}
            for m in (z.get("monthly") or [])
        ]
        oa_data[oa] = {
            "zone_name": zone_name_for(oa),
            "stores": z["n_stores"],
            "fran": z["n_fran"],
            "avg_by_tier": z["avg_by_tier"],
            "monthly_avgs": monthly_avgs,
            "tier_start": z["startCounts"],
            "tier_end": z["endCounts"],
            "moved_up": z["moved_up"],
            "moved_down": z["moved_down"],
            "t3_growth_pct": z["t3_growth_pct"],
            "t1_reduction_pct": z["t1_reduction_pct"],
            "tier_story": z.get("tier_story", ""),
            "bind_t1": {k: v for k, v in top_bind_t1},
            "bind_t2": {k: v for k, v in top_bind_t2},
            "t1_hotspots": [
                {"area": a["FAREADESC"], "t1_stores": a["n_t1"], "rate": a["rate"]}
                for a in bootcamp[:3]
            ],
            "low_areas": [
                {"area": a["FAREADESC"], "avg_score": a["avg"]} for a in low_areas[:3]
            ],
            "high_areas": [
                {"area": a["FAREADESC"], "avg_score": a["avg"]} for a in high_areas[:3]
            ],
            "top_improvers": [
                {"store": i["CHAINED_STORE_ID"], "delta": i["delta"]}
                for i in improvers[:3]
            ],
            "at_risk_stores": z["n_at_risk"],
            "defaulting_stores": z["n_defaulting"],
            "t1_watch_stores": z["n_t1_watch"],
        }

    system_prompt = (
        "You are a senior 5-Star operations analyst at a leading quick-service restaurant chain. "
        "Draft a professional 3-paragraph executive summary for each zone. "
        "In the prose, refer to each zone by its 'zone_name' field (e.g. 'the Pacific Northwest zone') — "
        "never by the OA's personal name; the OA's name is only the JSON key for mapping the summary back. "
        "Paragraph 1 — PAST PERFORMANCE: Summarize the period's results including tier movement volumes, "
        "binding constraint drivers, and key numerical trends. "
        "Paragraph 2 — CURRENT STATE: Assess the zone's portfolio health — overall average, tier composition, "
        "high-risk areas (Tier 1 concentration), risk metrics (defaulting, at-risk, T1 watch), "
        "and the primary binding constraint limiting performance. "
        "Paragraph 3 — RECOMMENDED ACTION: Identify the single highest-impact action for the zone and "
        "specific areas or franchisees requiring attention. "
        "Support all observations with specific figures. "
        "Metric reference: WIN_SCORE_STAR = Win Score, SPEED_STAR = Speed, BRAND_STAR = Brand, "
        "HB_ONTIME_STAR = Hutbot Ontime, FSCC_STAR = FSCC. " + DISPATCH_PHRASING_RULE
    )

    period_label = get_period_label()

    # Split into batches to keep each LLM response within output/token limits
    BATCH = 4
    oa_batches = [oa_names[i:i + BATCH] for i in range(0, len(oa_names), BATCH)]
    for batch in oa_batches:
        batch_data = {oa: oa_data[oa] for oa in batch}
        user_prompt = (
            f"Here is the {period_label} 5-Star data for these OAs:\n\n"
            + json.dumps(batch_data, indent=2)
            + "\n\nReturn a JSON object with a 'summaries' key mapping each OA name "
            "to a 3-paragraph summary (PAST | PRESENT | FUTURE)."
        )
        result = call_claude([user_prompt], system_prompt=system_prompt, max_tokens=8000)
        summaries = {}
        if isinstance(result, dict):
            sval = result.get("summaries")
            if isinstance(sval, dict):
                summaries = sval
            else:
                summaries = result
        if not summaries:
            print(f"  LLM call failed for batch: {', '.join(batch)}")
        norm = {k.strip().lower(): (k, v) for k, v in summaries.items()}
        for oa in batch:
            summary = summaries.get(oa, "")
            if not summary:
                match = norm.get(oa.strip().lower())
                if match:
                    summary = match[1]
            if summary:
                summary = _normalize_summary(summary)
                zones_data[oa]["summary"] = summary
                cache[oa] = summary
            elif oa in cache:
                zones_data[oa]["summary"] = _normalize_summary(cache[oa])
            else:
                zones_data[oa]["summary"] = generate_fallback_zone_summary(zones_data[oa])

    # Write cache
    cache["_version"] = version
    try:
        with open(SUMMARIES_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
        print(f"  Cached {len([k for k in cache if k in oa_names])} zone summaries to {SUMMARIES_CACHE.name}")
    except IOError as e:
        print(f"  Could not write cache: {e}")


def summarize_leadership(nat_data, no_cache=False):
    """Generate a national leadership LLM summary using Claude."""
    version = _summary_version()
    cache = {}
    if SUMMARIES_CACHE.exists():
        try:
            with open(SUMMARIES_CACHE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (json.JSONDecodeError, IOError):
            cache = {}

    # Cache keys
    VER_KEY = "_leadership_version"
    SUM_KEY = "_leadership_summary"

    if not no_cache and cache.get(VER_KEY) == version and SUM_KEY in cache:
        print("  Using cached leadership summary")
        nat_data["summary"] = cache[SUM_KEY]
        return

    if not _llm_available():
        if SUM_KEY in cache:
            print("  Using cached leadership summary (no server)")
            nat_data["summary"] = cache[SUM_KEY]
            return
        print("  No LLM server configured, using fallback summary")
        nat_data["summary"] = generate_fallback_summary(nat_data)
        return

    print("  Generating leadership summary...")

    m_avgs = [{"period": m.get("period", ""), "avg": round(m.get("avg", 0), 2),
               "t1": m.get("t1", 0), "t2": m.get("t2", 0), "t3": m.get("t3", 0),
               "win": round(m.get("win", 0), 2), "speed": round(m.get("speed", 0), 2),
               "fscc": round(m.get("fscc", 0), 2), "brand": round(m.get("brand", 0), 2),
               "hb": round(m.get("hb", 0), 2)}
              for m in (nat_data.get("monthly") or [])]

    zone_rank_compact = [
        {"oa": z["oa"], "zone": z.get("zone", z["oa"]), "stores": z["n"], "avg": z["avg_latest"],
         "delta": round(z["delta"], 2), "t1": z["t1_latest"], "t3": z["t3_latest"],
         "t1_chg_pct": z["t1_pct_chg"], "t3_chg_pct": z["t3_pct_chg"]}
        for z in (nat_data.get("zone_rank") or [])
    ]

    leadership_data = {
        "n_stores": nat_data.get("n_stores_latest", 0),
        "monthly_trend": m_avgs,
        "startCounts": nat_data.get("startCounts", {}),
        "endCounts": nat_data.get("endCounts", {}),
        "moved_up": nat_data.get("moved_up", 0),
        "moved_down": nat_data.get("moved_down", 0),
        "tier_story": nat_data.get("tier_story", []),
        "zone_rank": zone_rank_compact,
        "binding_tbl": nat_data.get("binding_tbl", {}),
        "corr_fivestar_sssg": nat_data.get("corr_fivestar_sssg"),
        "corr_fivestar_sstg": nat_data.get("corr_fivestar_sstg"),
        "n_defaulting": nat_data.get("n_defaulting", 0),
        "n_at_risk": nat_data.get("n_at_risk", 0),
        "n_t1_watch": nat_data.get("n_t1_watch", 0),
        "franchisee_rankings": nat_data.get("franchisee_rankings", {}),
    }

    system_prompt = (
        "You are a senior 5-Star operations analyst at a leading quick-service restaurant chain. "
        "Write a concise national narrative summary for senior leadership. 'Less is more': don't "
        "recite figures — the readers have the numbers in front of them. Lead every point with the "
        "insight: what the data is telling us, why it matters, and what to do next. Use numbers only "
        "to land a point, rounded roughly ('a third of stores', 'down a quarter from January'). "
        "No headings or section labels — a flowing 3-4 paragraph executive memo covering: "
        "the national story (overall trend and how it actually happened — tier migration, "
        "component-led movement, notable zone leaders/warnings), current portfolio health "
        "(distribution, binding constraints by tier, zones requiring attention, risk exposure), "
        "and the primary national priority with the single most important operational focus. "
        "End action-oriented. Metric reference: WIN_SCORE_STAR = Win Score, SPEED_STAR = Speed, "
        "BRAND_STAR = Brand, HB_ONTIME_STAR = Hutbot Ontime, FSCC_STAR = FSCC. " + DISPATCH_PHRASING_RULE
    )

    period_label = get_period_label()
    user_prompt = (
        f"Here is the {period_label} national 5-Star data:\n\n"
        + json.dumps(leadership_data, indent=2)
        + "\n\nWrite the national leadership narrative summary directly as flowing text. "
        "No JSON wrapper, no headings, no section labels."
    )

    result = call_claude([user_prompt], system_prompt=system_prompt, allow_plain_text=True)
    if result is None:
        if SUM_KEY in cache:
            print("  LLM call failed, falling back to cached leadership summary")
            nat_data["summary"] = cache[SUM_KEY]
            return
        print("  LLM call failed, no cached leadership summary")
        return

    if isinstance(result, str):
        summary = result.strip()
    else:
        summary = result.get("summary", "")
    if summary:
        nat_data["summary"] = summary
        cache[SUM_KEY] = summary
        cache[VER_KEY] = version
        try:
            with open(SUMMARIES_CACHE, "w", encoding="utf-8") as f:
                json.dump(cache, f, indent=2)
            print(f"  Cached leadership summary")
        except IOError as e:
            print(f"  Could not write cache: {e}")
    else:
        print("  Empty leadership summary returned")


def summarize_fops(fop_data, no_cache=False):
    """Generate LLM summaries for each FOP using Claude."""
    fop_names = sorted(fop_data.get("fops", {}).keys())
    version = _summary_version()

    cache = {}
    if SUMMARIES_CACHE.exists():
        try:
            with open(SUMMARIES_CACHE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (json.JSONDecodeError, IOError):
            cache = {}

    def _apply_cached():
        for name in fop_names:
            d = fop_data.get("fops", {}).get(name)
            if d and name in cache:
                d["summary"] = cache[name]

    fp_key = f"_fop_version_{version}"
    if not no_cache and cache.get(fp_key) == version and all(name in cache for name in fop_names):
        print("  Using cached FOP summaries")
        _apply_cached()
        return

    # Build per-FOP compact data (needed for both fallback and LLM)
    fop_data_compact = {}
    for name in fop_names:
        fop = fop_data.get("fops", {}).get(name, {})
        fran_compact = []
        for fr in (fop.get("franchisees") or []):
            fran_compact.append({
                "name": fr.get("fran", ""),
                "n_stores": fr.get("n", 0),
                "avg": round(fr.get("avg", 0), 2),
                "n_defaulting": fr.get("n_defaulting", 0),
                "n_at_risk": fr.get("n_at_risk", 0),
                "n_t1_watch": fr.get("n_t1_watch", 0),
            })
        fop_data_compact[name] = {
            "fop": name,
            "director": fop.get("director", ""),
            "n_stores": fop.get("n_stores", 0),
            "n_fran": fop.get("n_fran", 0),
            "headline_avg": round(fop.get("headline_avg", 0), 2),
            "n_defaulting": fop.get("n_defaulting", 0),
            "n_at_risk": fop.get("n_at_risk", 0),
            "n_t1_watch": fop.get("n_t1_watch", 0),
            "franchisees": fran_compact,
        }

    has_any_cache = any(name in cache for name in fop_names)

    if not _llm_available():
        if has_any_cache:
            print("  Using cached FOP summaries (no server)")
            _apply_cached()
            return
        print("  No LLM server configured, using fallback FOP summaries")
        for name in fop_names:
            d = fop_data.get("fops", {}).get(name)
            if d:
                d["summary"] = generate_fallback_fop_summary(fop_data_compact[name])
        return

    print("  Generating FOP summaries...")

    system_prompt = (
        "You are a senior 5-Star operations analyst at a leading quick-service restaurant chain. "
        "Draft a professional 3-paragraph executive summary for each FOP (Franchise Operator Partner). "
        "Paragraph 1 — PAST PERFORMANCE: Summarize the period's portfolio shifts, including which franchisees "
        "improved or declined and changes in risk exposure, supported by specific figures. "
        "Paragraph 2 — CURRENT STATE: Assess the FOP's portfolio — overall average, franchisee distribution, "
        "risk metrics (defaulting, at-risk, T1 watch), and the most pressing operational challenges. "
        "Paragraph 3 — RECOMMENDED ACTION: Identify the single highest-impact action for this FOP and "
        "specific franchisees requiring the most support. "
        "Metric reference: WIN_SCORE_STAR = Win Score, SPEED_STAR = Speed, BRAND_STAR = Brand, "
        "HB_ONTIME_STAR = Hutbot Ontime, FSCC_STAR = FSCC. " + DISPATCH_PHRASING_RULE
    )

    period_label = get_period_label()
    user_prompt = (
        f"Here is the {period_label} 5-Star data for all FOPs:\n\n"
        + json.dumps(fop_data_compact, indent=2)
        + "\n\nReturn a JSON object with a 'summaries' key mapping each FOP name "
        "to a 3-paragraph summary (PAST | PRESENT | FUTURE)."
    )

    result = call_claude([user_prompt], system_prompt=system_prompt, max_tokens=8000)
    if result is None:
        if has_any_cache:
            print("  LLM call failed, falling back to cached FOP summaries (stale)")
            _apply_cached()
            return
        print("  LLM call failed, no cached FOP summaries")
        return

    summaries = result.get("summaries", {})
    for name in fop_names:
        d = fop_data.get("fops", {}).get(name)
        summary = summaries.get(name, "")
        if summary and d:
            d["summary"] = summary
            cache[name] = summary

    cache[fp_key] = version
    try:
        with open(SUMMARIES_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
        print(f"  Cached {len(summaries)} FOP summaries")
    except IOError as e:
        print(f"  Could not write cache: {e}")


# ─── Snowflake Integration ──────────────────────────────────────────────────

def _snowflake_connect():
    """Open a Snowflake connection, preferring whatever is already set up on
    this machine so routine runs need zero new credential handling:
      1. A named connection from ~/.snowflake/connections.toml (SNOWFLAKE_CONNECTION_NAME,
         or the connector's own default-connection resolution if that's blank).
      2. Explicit SNOWFLAKE_ACCOUNT/USER/PASSWORD env vars (.env or shell).
    Returns None (never raises) if neither path works, so callers can fall
    back to a manual CSV without the whole run failing.
    """
    if not HAS_SNOWFLAKE:
        print("  snowflake-connector-python not installed; run: pip install snowflake-connector-python")
        return None
    # login_timeout bounds this to a fast failure instead of hanging the whole
    # run -- a connections.toml default profile using browser/SSO auth would
    # otherwise block forever waiting for an interactive login that can never
    # happen in an unattended/scheduled run.
    if SNOWFLAKE_CONNECTION_NAME:
        try:
            # client_store_temporary_credential caches the externalbrowser SSO
            # session (Windows Credential Manager) so only the FIRST connection
            # after it expires pops a browser login -- every run in between
            # reuses the cached token silently. Needs a longer login_timeout
            # than the password path since that first browser round-trip isn't
            # instant.
            return snowflake.connector.connect(
                connection_name=SNOWFLAKE_CONNECTION_NAME,
                database=SNOWFLAKE_DATABASE or None,
                schema=SNOWFLAKE_SCHEMA or None,
                warehouse=SNOWFLAKE_WAREHOUSE or None,
                client_store_temporary_credential=True,
                login_timeout=60,
            )
        except Exception as e:
            print(f"  Snowflake connections.toml profile '{SNOWFLAKE_CONNECTION_NAME}' failed: {e}")
    if SNOWFLAKE_ENABLED:
        try:
            return snowflake.connector.connect(
                account=SNOWFLAKE_ACCOUNT,
                user=SNOWFLAKE_USER,
                password=SNOWFLAKE_PASSWORD,
                warehouse=SNOWFLAKE_WAREHOUSE or None,
                database=SNOWFLAKE_DATABASE or None,
                schema=SNOWFLAKE_SCHEMA or None,
                login_timeout=15,
            )
        except Exception as e:
            print(f"  Snowflake env-var connection failed: {e}")
    return None


def query_snowflake(sql, params=None):
    """Execute a query against Snowflake and return results as a list of dicts.
    Returns None if Snowflake is not configured/reachable or the connector is missing.
    """
    conn = _snowflake_connect()
    if conn is None:
        return None
    try:
        cur = conn.cursor()
        cur.execute(sql, params or [])
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description]
        result = [dict(zip(cols, row)) for row in rows]
        cur.close()
        conn.close()
        return result
    except Exception as e:
        print(f"  Snowflake query failed: {e}")
        return None


# The exact store-month extract this reporting suite is built around. Kept
# here (not a .sql file) so the query and the columns generate_reports.py
# expects can never silently drift apart -- change this, not a separate file.
FIVESTAR_SQL = """
SELECT
    CHAINED_STORE_ID
    ,YEARNO
    ,MONTHNUM
    ,STATUSDESC
    ,NIELSENDMADESC
    ,CURR_FRAN_OWNER_NM
    ,FREGIONDESC
    ,FAREADESC
    ,CONCEPTDESC
    ,LATITUDE
    ,LONGITUDE
    ,POLL_COUNT
    ,OPX_OA
    ,OPX_FOP
    ,OPX_DIRECTOR
    ,FAREADESC AS AREA
    ,FREGIONDESC AS REGION
    ,CY_SS_SALES_TNS
    ,LY_SS_SALES_TNS
    ,CY_SS_TRANS
    ,LY_SS_TRANS
    ,CY_TOTAL_NET_SALES
    ,DAAS_DELIVERIES
    ,INTERNAL_DELIVERIES
    ,DIGITAL_ORDERSOURCE
    ,NON_DIGITAL_ORDERSOURCE
    ,PROD_TIME
    ,DEL_TIME
    ,MAKE_TIME
    ,DEL_RACK_TIME
    ,PROD_TIME_CNT
    ,DEL_TIME_CNT
    ,DEL_RACK_TIME_CNT
    ,TOT_DEL_CNT
    ,DEL_LESS_30
    ,DEL_GRT_45
    ,PROMISE_TIME_WITHIN_10
    ,MAKE_LESS_4
    ,ORD_MARKED_DEL_ON_RETURN
    ,PROD_LESS_15
    ,NON_DEL_RACK_TIME_CNT
    ,NON_DEL_RACK_TIME
    ,NON_DEL_PROD_LESS_15
    ,NON_DEL_PROD_TIME
    ,NON_DEL_MAKE_TIME
    ,TOT_NON_DEL_CNT
    ,SUM_OUT_THE_DOOR_TIME
    ,TOT_DEL_OUT_THE_DOOR_TIME_CNT
    ,OUT_THE_DOOR_TIME_LT_18_CNT
    ,NON_DEL_MAKE_TIME_LT_4_CNT
    ,DRIVE_TIME
    ,TOT_DEL_DRIVE_TIME_CNT
    ,TOT_NON_DEL_PROD_TIME_CNT
    ,TOT_DEL_BTN_5_120_CNT
    ,AVAIL_CO_HOURS
    ,AVAIL_DEL_HOURS
    ,WEB_DEACTIVATIONS
    ,PRODUCT_OUTAGES
    ,CANCELS_MADE_AMT
    ,CANCELS_NOTMADE_AMT
    ,OVERALL_FIVESTAR
    ,SPEED_ACTUAL
    ,SPEED_STAR
    ,WIN_SCORE_ACTUAL
    ,WIN_SCORE_STAR
    ,BRAND_ACTUAL
    ,BRAND_STAR
    ,HB_ONTIME_ACTUAL
    ,HB_ONTIME_STAR
    ,FSCC_ACTUAL
    ,FSCC_STAR
    ,TASTE_SCORE
    ,ACCURACY_SCORE
    ,SPEED_SCORE
    ,OSAT_SCORE
    ,RGM_FLG
FROM AXC1195.FXT_DASHBOARD_BASE_MONTHLY
WHERE YEARNO = %(report_year)s
"""
# Equity restaurants (2026-12): no longer excluded here -- they're now a
# supported part of the suite (normalized to franchisee "Pizza Hut Equity",
# FOP/Director force-set to Katelin David in load_data()). See EQUITY_*
# constants near OA_DISPLAY_ALIAS for the full writeup. This intentionally
# re-includes two unrelated single-store corporate entities ("PIZZA HUT
# LTD.", "PIZZA HUT, INC.") that a broader LIKE 'PIZZA HUT%' filter would
# have also caught -- confirmed 2026-12 they were never excluded here to
# begin with (only this exact Equity LLC name was), so this is no new scope.


_SNOWFLAKE_PAT_CACHE = {}  # memoized per run -- decrypt once, not once per query


def _get_snowflake_pat():
    """Decrypt the DPAPI-protected Programmatic Access Token at
    SNOWFLAKE_PAT_FILE via a short PowerShell call (mirrors snow.ps1's own
    decrypt logic exactly). Returns the plaintext token, or None if the file
    doesn't exist or decryption fails for any reason (wrong machine/user,
    PowerShell unavailable, etc.) -- callers fall back to other auth."""
    if "pat" in _SNOWFLAKE_PAT_CACHE:
        return _SNOWFLAKE_PAT_CACHE["pat"]
    token = None
    if SNOWFLAKE_PAT_FILE.exists():
        try:
            # Decrypt via raw DPAPI (System.Security.Cryptography.ProtectedData) instead of
            # ConvertTo-SecureString -- on this machine, a powershell.exe spawned as a Python
            # subprocess hits a PSModulePath conflict between the Windows PowerShell 5.1 and
            # PowerShell 7 copies of Microsoft.PowerShell.Security ("the member ... is already
            # present" / CouldNotAutoloadMatchingModule) that silently breaks ConvertTo-SecureString
            # in a *child* process even though it works fine interactively. ProtectedData lives in
            # the base .NET assembly and needs no module autoload, so it sidesteps the conflict.
            # The export format Get-Content reads here (produced by ConvertFrom-SecureString with
            # no -Key) is exactly hex(DPAPI-protect(UTF-16LE bytes, no entropy, CurrentUser scope)).
            ps_cmd = (
                "Add-Type -AssemblyName System.Security; "
                "$hex = Get-Content -LiteralPath '" + str(SNOWFLAKE_PAT_FILE) + "'; "
                "$bytes = New-Object byte[] ($hex.Length/2); "
                "for($i=0;$i -lt $bytes.Length;$i++){ $bytes[$i] = [Convert]::ToByte($hex.Substring($i*2,2),16) }; "
                "$plainBytes = [System.Security.Cryptography.ProtectedData]::Unprotect($bytes, $null, [System.Security.Cryptography.DataProtectionScope]::CurrentUser); "
                "[System.Text.Encoding]::Unicode.GetString($plainBytes)"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True, text=True, timeout=15,
            )
            token = result.stdout.strip() or None
            if token is None and result.stderr:
                print(f"  Could not decrypt stored Snowflake PAT: {result.stderr.strip()}")
        except Exception as e:
            print(f"  Could not decrypt stored Snowflake PAT: {e}")
    _SNOWFLAKE_PAT_CACHE["pat"] = token
    return token


def _snowflake_pat_query_df(sql, params=None):
    """Run a query via Snowflake's SQL REST API using the stored PAT -- no
    browser/connector involved at all. Returns a DataFrame, or None if no PAT
    is available or the request fails (caller tries the next auth path)."""
    pat = _get_snowflake_pat()
    if not pat:
        return None
    if params:
        # Targeted replace, not sql % params -- the connector's own pyformat
        # placeholders (%(name)s) are the only thing we're substituting here,
        # and a blind % would choke on any literal "%" elsewhere in the SQL
        # (e.g. a LIKE 'FOO%' wildcard, as ALIGNMENT_SQL has).
        for k, v in params.items():
            sql = sql.replace(f"%({k})s", f"'{v}'")
    headers = {
        "Authorization": f"Bearer {pat}",
        "X-Snowflake-Authorization-Token-Type": "PROGRAMMATIC_ACCESS_TOKEN",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "generate_reports/1.0",
    }
    account = SNOWFLAKE_ACCOUNT or "lj10919.us-east-1"
    base_url = f"https://{account}.snowflakecomputing.com/api/v2/statements"
    body = {
        "statement": sql,
        "timeout": 600,
        "warehouse": SNOWFLAKE_WAREHOUSE or "PROD_ANALYTIC_WH",
        "role": SNOWFLAKE_ROLE,
        "database": SNOWFLAKE_DATABASE or "DATASCIENCE",
        "schema": SNOWFLAKE_SCHEMA or "AXC1195",
    }
    try:
        resp = requests.post(
            base_url, headers=headers, json=body,
            params={"requestId": str(uuid.uuid4()), "async": "false"}, timeout=55,
        )
        if resp.status_code == 202:
            handle = resp.json()["statementHandle"]
            poll_url = f"{base_url}/{handle}"
            deadline = time.time() + 600
            while True:
                resp = requests.get(poll_url, headers=headers, timeout=30)
                if resp.status_code == 202:
                    if time.time() > deadline:
                        raise TimeoutError(f"statement {handle} still running after 600s")
                    time.sleep(1)
                    continue
                break
        if not resp.ok:
            raise RuntimeError(f"{resp.status_code} {resp.reason}: {resp.text}")
        data = resp.json()
        meta = data["resultSetMetaData"]
        cols = [c["name"] for c in meta["rowType"]]
        rows = list(data.get("data", []))
        handle = data.get("statementHandle")
        partitions = meta.get("partitionInfo", [])
        if handle and len(partitions) > 1:
            for i in range(1, len(partitions)):
                part_resp = requests.get(f"{base_url}/{handle}", headers=headers, params={"partition": i}, timeout=600)
                if not part_resp.ok:
                    raise RuntimeError(f"{part_resp.status_code} {part_resp.reason}: {part_resp.text}")
                rows.extend(part_resp.json().get("data", []))
        return pd.DataFrame(rows, columns=cols)
    except Exception as e:
        print(f"  Snowflake PAT query failed: {e}")
        return None


def _snowflake_query_df(sql, params=None, label=""):
    """Run a query and return a DataFrame (string CHAINED_STORE_ID, if that
    column is present, so a NUMBER-typed column can't silently drop leading
    zeros). Tries the PAT/REST path first (no browser ever), then falls back
    to the connections.toml/env-var connector path. Returns None if nothing
    works or the query returns no rows -- callers fall back to a manual CSV
    in that case, not fail the run."""
    if label:
        print(f"  Pulling {label} from Snowflake...")
    df = _snowflake_pat_query_df(sql, params)
    if df is None:
        conn = _snowflake_connect()
        if conn is None:
            return None
        try:
            cur = conn.cursor()
            cur.execute(sql, params or {})
            try:
                df = cur.fetch_pandas_all()
            except Exception:
                rows = cur.fetchall()
                cols = [d[0] for d in cur.description]
                df = pd.DataFrame(rows, columns=cols)
            cur.close()
            conn.close()
        except Exception as e:
            print(f"  Snowflake query failed: {e}; falling back to CSV")
            try:
                conn.close()
            except Exception:
                pass
            return None
    if df.empty:
        print("  Snowflake returned 0 rows; falling back to CSV")
        return None
    df.columns = [str(c).upper() for c in df.columns]
    if "CHAINED_STORE_ID" in df.columns:
        df["CHAINED_STORE_ID"] = df["CHAINED_STORE_ID"].apply(
            lambda v: None if pd.isna(v) else (str(int(v)) if isinstance(v, float) else str(v).strip())
        )
    print(f"  {len(df):,} rows pulled from Snowflake")
    return df


def load_5star_from_snowflake():
    """Pull the store-month extract straight from Snowflake (FIVESTAR_SQL),
    replacing the manual "run the query, save as 5-Star full.csv" step.
    Returns a DataFrame, or None if Snowflake isn't reachable -- callers
    should fall back to the manual CSV in that case, not fail the run."""
    return _snowflake_query_df(
        FIVESTAR_SQL, {"report_year": FIVESTAR_SQL_YEAR},
        "5-Star data (AXC1195.FXT_DASHBOARD_BASE_MONTHLY)",
    )


# Alignment pull: rolling 3-month 5-Star average/tier (computed from each
# store's own latest filled month, not today's calendar month -- a gap month
# just isn't in the window, so the average divides by however many of the
# last 3 months actually exist) joined to org-hierarchy (OPX_ALIGNMENT) and
# the store directory (DSC.ALIGN_DIM_V1).
#
# DSC.ALIGN_DIM_V1 is NOT one row per CHAINED_STORE_ID -- confirmed 2026-10:
# 6,272 CHAINED_STORE_IDs carry multiple rows, one per RESTID "era," chained
# together by PREV_STORE_ID/NEXT_STORE_ID (the old row's NEXT_STORE_ID equals
# the new row's own RESTID). A store that changed franchisees shows an old,
# Permanently Closed row under the former owner alongside a new, Open row
# under the current one -- e.g. 035913/035962/035970 all still carried a
# stale "KENT COLVIN" row. NEXT_STORE_ID = 'N/A' marks the terminal (current)
# row in the chain -- confirmed no CHAINED_STORE_ID has more than one such
# row, so this filter alone resolves the ambiguity. STATUSDESC = 'Open'
# answers a different question (is it currently trading) and is kept too;
# neither filter is a substitute for the other.
ALIGNMENT_SQL = """
WITH MONTH_LOOKUP AS (
    SELECT * FROM VALUES
        ('JANUARY',1),('FEBRUARY',2),('MARCH',3),('APRIL',4),
        ('MAY',5),('JUNE',6),('JULY',7),('AUGUST',8),
        ('SEPTEMBER',9),('OCTOBER',10),('NOVEMBER',11),('DECEMBER',12)
    AS T(MONTHNAME, MONTHNO)
),

FIVESTAR_MONTHLY AS (
    SELECT DISTINCT
         V.CHAINED_STORE_ID
        ,V.YEARNO
        ,V.MONTHNAME
        ,V.OVERALL_FIVESTAR
        ,CAST(REPLACE(V.YEARNO, 'Y', '') AS INT) * 12 + ML.MONTHNO AS MONTH_SEQ
    FROM AXC1195.VW_FIVESTAR_SUMMARY V
    JOIN MONTH_LOOKUP ML
        ON V.MONTHNAME = ML.MONTHNAME
),

LATEST_SEQ AS (
    -- each store's own latest FILLED month, not today's calendar month
    SELECT
         CHAINED_STORE_ID
        ,MAX(MONTH_SEQ) AS LATEST_MONTH_SEQ
    FROM FIVESTAR_MONTHLY
    WHERE OVERALL_FIVESTAR IS NOT NULL
    GROUP BY ALL
),

FIVESTAR_3MO AS (
    -- only rows that actually exist within [latest-2, latest] survive --
    -- a gap month just isn't there, so AVG naturally divides by
    -- however many real months fall in that window (1, 2, or 3)
    SELECT
         F.CHAINED_STORE_ID
        ,ROUND(AVG(F.OVERALL_FIVESTAR), 2) AS FIVESTAR_AVG_3MO
    FROM FIVESTAR_MONTHLY F
    JOIN LATEST_SEQ L
        ON F.CHAINED_STORE_ID = L.CHAINED_STORE_ID
       AND F.MONTH_SEQ BETWEEN L.LATEST_MONTH_SEQ - 2 AND L.LATEST_MONTH_SEQ
    WHERE F.OVERALL_FIVESTAR IS NOT NULL
    GROUP BY ALL
)

SELECT
     A.CHAINED_STORE_ID
    ,A.CURR_FRAN_OWNER_NM AS FRANCHISEE
    ,OA.OA
    ,OA.ZONE
    ,OA.FOP_NAME
    ,OA.DIRECTOR_NAME
    ,A.NIELSENDMADESC AS DMA
    -- Equity stores (2026-12) carry their real region/area coach info under
    -- REGIONDESC/AREADESC, not FREGIONDESC/FAREADESC (those are 'N/A' for
    -- this franchisee, confirmed 2026-12) -- scoped to this one owner so
    -- every other franchisee's REGION/AREA is untouched.
    ,CASE WHEN A.CURR_FRAN_OWNER_NM = 'PIZZA HUT OF AMERICA, LLC. (PHI01-060010)'
          THEN NULLIF(A.REGIONDESC, 'N/A') ELSE A.FREGIONDESC END AS REGION
    ,CASE WHEN A.CURR_FRAN_OWNER_NM = 'PIZZA HUT OF AMERICA, LLC. (PHI01-060010)'
          THEN NULLIF(A.AREADESC, 'N/A') ELSE A.FAREADESC END AS AREA
    ,A.RESTMAILADDR1
    ,A.RESTMAILCITYNM AS CITY
    ,A.RESTMAILSTATEID AS STATE
    ,A.LATITUDE
    ,A.LONGITUDE
    ,FS.FIVESTAR_AVG_3MO
    ,CASE
        WHEN FS.FIVESTAR_AVG_3MO >= 4   THEN 'Tier 3'
        WHEN FS.FIVESTAR_AVG_3MO >= 2.5 THEN 'Tier 2'
        WHEN FS.FIVESTAR_AVG_3MO IS NOT NULL THEN 'Tier 1'
        ELSE NULL
     END AS TIER

FROM DSC.ALIGN_DIM_V1 A

LEFT JOIN FIVESTAR_3MO FS
    ON A.CHAINED_STORE_ID = FS.CHAINED_STORE_ID

LEFT JOIN DATASCIENCE.AXC1195.OPX_ALIGNMENT OA
    ON A.CHAINED_STORE_ID = OA.CHAINED_STORE_ID

WHERE A.OWNERID <> 'L'
  AND A.STATUSDESC = 'Open'
  AND A.NEXT_STORE_ID = 'N/A'
"""
# Equity restaurants (2026-12): no longer excluded here -- see the identical
# note above FIVESTAR_SQL. This also re-includes "PIZZA HUT LTD." / "PIZZA
# HUT, INC." (1 store each, confirmed 2026-12), which the old broad
# `NOT LIKE 'PIZZA HUT%'` filter caught but FIVESTAR_SQL's narrower exact-name
# filter never did -- now symmetric with FIVESTAR_SQL's existing scope.


def load_alignment_from_snowflake():
    """Pull the store alignment/org-hierarchy table straight from Snowflake
    (ALIGNMENT_SQL), replacing the manual "run the query, save as
    Alignment.csv" step. Returns a DataFrame, or None if Snowflake isn't
    reachable -- callers should fall back to the manual CSV in that case."""
    return _snowflake_query_df(ALIGNMENT_SQL, None, "Alignment data (DSC.ALIGN_DIM_V1)")


# DSC.ALIGN_DIM_V1 is the source of truth for current ownership, but it is
# NOT one row per store -- see the ALIGNMENT_SQL comment above for the full
# RESTID-chain explanation (PREV_STORE_ID/NEXT_STORE_ID, 6,272 affected
# CHAINED_STORE_IDs). NEXT_STORE_ID = 'N/A' is the only reliable way to pick
# the current row; without it this query can silently return a stale,
# superseded owner (confirmed 2026-10: 035913/035962/035970 resolved to
# "KENT COLVIN," a closed-era owner, instead of their real current owner).
# AXC1195.FXT_DASHBOARD_BASE_MONTHLY (FIVESTAR_SQL's source) has the same
# per-era duplication problem from the other direction -- a CURR_FRAN_OWNER_NM
# per store-month that can disagree with itself during a sale (confirmed
# 2026-10 twice: Harold Kreeger -> Greg Shelton, Ryan Wasinger -> Thomas
# Jorgensen). Reports only care about current status, so every row for a
# store gets overwritten to this single current value, not just the latest
# month's.
CURRENT_FRANCHISEE_SQL = """
SELECT CHAINED_STORE_ID, CURR_FRAN_OWNER_NM
FROM DSC.ALIGN_DIM_V1
WHERE NEXT_STORE_ID = 'N/A'
"""


def load_current_franchisee_map():
    """Pull {CHAINED_STORE_ID: current CURR_FRAN_OWNER_NM} straight from
    DSC.ALIGN_DIM_V1. Returns {} if Snowflake isn't reachable -- callers
    should then just keep whatever FIVESTAR_SQL already supplied rather than
    fail the run."""
    df = _snowflake_query_df(CURRENT_FRANCHISEE_SQL, None, "current franchisee (DSC.ALIGN_DIM_V1)")
    if df is None:
        return {}
    return dict(zip(df["CHAINED_STORE_ID"], df["CURR_FRAN_OWNER_NM"]))


# Equity restaurants (2026-12): FIVESTAR_SQL's source view
# (AXC1195.FXT_DASHBOARD_BASE_MONTHLY) only carries FAREADESC/FREGIONDESC,
# which are 'N/A' for this franchisee -- their real area/region coach info is
# in DSC.ALIGN_DIM_V1's AREADESC/REGIONDESC instead (confirmed 2026-12;
# ALIGNMENT_SQL already coalesces this at the SQL level since ALIGN_DIM_V1
# has both columns -- FIVESTAR_SQL's view doesn't, so it's backfilled here).
EQUITY_AREA_REGION_SQL = f"""
SELECT CHAINED_STORE_ID, AREADESC, REGIONDESC
FROM DSC.ALIGN_DIM_V1
WHERE CURR_FRAN_OWNER_NM = '{EQUITY_OWNER_RAW}' AND NEXT_STORE_ID = 'N/A'
"""


def load_equity_area_region_map():
    """Pull {CHAINED_STORE_ID: (area, region)} for Equity stores only, from
    DSC.ALIGN_DIM_V1's AREADESC/REGIONDESC. Returns {} if Snowflake isn't
    reachable -- callers then just leave FIVESTAR_SQL's blank AREA/REGION
    in place for these rows rather than failing the run."""
    df = _snowflake_query_df(EQUITY_AREA_REGION_SQL, None, "Equity area/region (DSC.ALIGN_DIM_V1)")
    if df is None:
        return {}
    out = {}
    for _, r in df.iterrows():
        area = r.get("AREADESC")
        region = r.get("REGIONDESC")
        out[r["CHAINED_STORE_ID"]] = (
            area if pd.notna(area) and area != "N/A" else None,
            region if pd.notna(region) and region != "N/A" else None,
        )
    return out


def enrich_with_snowflake(df):
    """Enrich store-month data with actual FSCC visit results from Snowflake.
    Falls back gracefully if Snowflake is unavailable.
    """
    if not SNOWFLAKE_ENABLED:
        return df

    print("  Enriching with Snowflake data...")

    # TODO: Replace with actual SQL when provided by the user.
    # Expected shape: store_id, visit_date, component ('FSCC' or 'BRAND'), result (pass/fail/underperforming)
    # For now this is a placeholder that returns the data unchanged.
    sql = """
    SELECT
        CHAINED_STORE_ID AS store_id,
        VISIT_DATE AS visit_date,
        COMPONENT AS component,
        RESULT AS result
    FROM FIVESTAR_VISITS
    WHERE VISIT_DATE >= '2026-01-01' AND VISIT_DATE < '2026-06-01'
      AND COMPONENT IN ('FSCC', 'BRAND')
    ORDER BY VISIT_DATE
    """
    visit_data = query_snowflake(sql)
    if visit_data is None:
        print("  (proceeding without Snowflake enrichment)")
        return df

    # Convert visit data to a lookup: store_id -> [(date, component, result), ...]
    visit_lookup = {}
    for row in visit_data:
        sid = str(row.get("store_id", "")).strip()
        if not sid:
            continue
        visit_lookup.setdefault(sid, []).append({
            "date": row.get("visit_date"),
            "component": row.get("component"),
            "result": row.get("result"),
        })

    # For each store-month row, look up the most recent visit result for each component
    # and add it as extra columns (_fscc_visit, _brand_visit)
    df["_fscc_visit"] = None
    df["_brand_visit"] = None

    for idx, row in df.iterrows():
        sid = str(row["CHAINED_STORE_ID"]).strip()
        monthnum = int(row["MONTHNUM"])
        # Approximate month-end date for matching
        month_end = f"2026-{monthnum:02d}-01"

        visits = visit_lookup.get(sid, [])
        for v in visits:
            if str(v["date"])[:7] >= month_end[:7]:
                continue  # visit after this month, skip
            if v["component"] == "FSCC":
                df.at[idx, "_fscc_visit"] = v["result"]
            elif v["component"] == "BRAND":
                df.at[idx, "_brand_visit"] = v["result"]

    print(f"  Enriched {len(visit_data)} visits across {len(visit_lookup)} stores")
    return df


# ─── HTML Rendering ────────────────────────────────────────────────────────

def get_month_labels_js():
    """Build a JavaScript array of month labels from PERIOD_MONTHS."""
    labels = json.dumps(MONTH_LABELS)
    return f"const MONTHS = {labels};"

def get_period_label():
    """Build a human-readable period label like 'Jan – Jun 2026'."""
    if len(MONTH_LABELS) >= 2:
        return f"{MONTH_LABELS[0]} – {MONTH_LABELS[-1]} 2026"
    elif MONTH_LABELS:
        return f"{MONTH_LABELS[0]} 2026"
    return "Jan – May 2026"


def replace_data_block(html, var_name, json_data, indent=0):
    """Replace a data block with fresh JSON data.

    Emits `const NAME = JSON.parse("...");` (a string literal fed to
    JSON.parse) instead of `const NAME = {...};` (a raw JS object literal).
    For multi-MB payloads (e.g. fz_dashboard.html's ~16MB FOP_DATA) this is
    roughly 2x faster to load — confirmed by an A/B wall-clock test
    (2026-09-30) — because V8's specialized JSON parser is far cheaper than
    building a full JS-grammar AST for equivalent nested object/array
    literals, even though both approaches must scan the same character
    volume during the browser's one-time parse of the enclosing <script>
    block.

    This must stay a single statement (not a separate <script> tag) because
    these templates keep one shared <script> block holding every data const
    *and* all the page's JS logic together — splitting that block with
    literal <script> tags corrupts the surrounding code instead of just
    swapping the data's value syntax.

    Escaping, in order: `</` -> `<\\/` (a valid JSON string escape,
    round-trips to `/`) so a data value containing literal "</script" text
    can never prematurely end the HTML <script> block; then the whole JSON
    text is itself JSON-encoded again to produce a valid, fully-escaped JS
    string literal to pass to JSON.parse (double-encoding a string is always
    safe to embed as a JS/JSON string literal, since JSON string escaping is
    a strict subset of JS string escaping).

    Idempotent: matches both this new `JSON.parse("...")` form and the
    old-style raw object-literal form from a prior run (brace/bracket depth
    scan for the latter), replacing whichever is present.
    """
    json_str = json.dumps(json_data, default=safe_json, separators=(",", ":"))
    safe_json_str = json_str.replace("</", "<\\/")
    js_string_literal = json.dumps(safe_json_str)
    new_value = f"JSON.parse({js_string_literal})"

    marker = f"const {var_name} = "
    start = html.find(marker)
    if start < 0:
        print(f"  WARNING: Could not find '{var_name}' in template")
        return html

    # New-style `JSON.parse("...")` already present from a prior run? Scan
    # the string literal honoring backslash escapes (a naive `");"` search
    # could false-match an escaped quote inside the data).
    value_start = start + len(marker)
    if html[value_start:value_start + len("JSON.parse(")] == "JSON.parse(":
        str_start = value_start + len("JSON.parse(")
        p = str_start + 1 if html[str_start:str_start + 1] == '"' else -1
        escape = False
        while p >= 0 and p < len(html):
            ch = html[p]
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                break
            p += 1
        if p >= 0 and html[p:p + 1] == '"' and html[p + 1:p + 2] == ')':
            end = p + 2
            if html[end:end + 1] == ";":  # tolerate a missing `;` from a
                end += 1                  # prior run relying on ASI — we
            return html[:value_start] + new_value + ";" + html[end:]  # always emit an explicit one
        print(f"  WARNING: Found 'JSON.parse(' for '{var_name}' but couldn't locate its closing '\")' in template")
        return html

    # Old-style `const NAME = {...};` — locate by brace/bracket depth scan
    # (to avoid regex issues with nested JSON).
    pos = start + len(marker)
    depth_obj = 0
    depth_arr = 0
    in_str = False
    escape = False
    while pos < len(html):
        ch = html[pos]
        if escape:
            escape = False
        elif ch == "\\" and in_str:
            escape = True
        elif ch == '"' and not escape:
            in_str = not in_str
        elif not in_str:
            if ch == "{":
                depth_obj += 1
            elif ch == "}":
                depth_obj -= 1
            elif ch == "[":
                depth_arr += 1
            elif ch == "]":
                depth_arr -= 1
            elif ch == ";" and depth_obj == 0 and depth_arr == 0:
                break
        pos += 1

    if pos >= len(html):
        print(f"  WARNING: Could not find end of '{var_name}' assignment in template")
        return html

    return html[:start] + marker + new_value + ";" + html[pos + 1:]


_MONTH_NAME = (r'(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|'
               r'Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|'
               r'Nov(?:ember)?|Dec(?:ember)?)')
# Matches both a real arrow/dash AND the literal "\u2192" escape sequence used
# inside JS template literals (e.g. `Jan \u2192 May`).
_ARROW_SEP = r'(?:[–—\-→>\u2192]+|\\u2192)'
_MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul",
               "Aug", "Sep", "Oct", "Nov", "Dec"]


def _canon_month(tok):
    """Reduce any month token (Jan, January, JAN, ...) to its 3-letter label."""
    t = tok.lower()
    for abbr in _MONTH_ABBR:
        if t.startswith(abbr.lower()):
            return abbr
    return None


def _case(lbl, upper):
    return lbl.upper() if upper else lbl


def _replace_month_refs(html):
    """Replace all hardcoded month references with dynamic labels (idempotent).

    Works whether the template still says "May" (pristine), already carries
    labels from a previous run ("Jun", "Jul", ...), or uses the literal
    "\\u2192" escape inside JS template literals.
    """
    if not MONTH_LABELS:
        return html
    first_lbl = MONTH_LABELS[0]
    last_lbl = MONTH_LABELS[-1]

    # 1) Date ranges: "Jan → May 2026", "Jan 2026 → Jun 2026",
    #    "JAN '26 → MAY '26", "Jan-May 2026", JS "Jan \u2192 May".
    def _range_repl(m):
        up = m.group(1).isupper()
        return (f"{_case(first_lbl, up)}{m.group(2) or ''}"
                f"{m.group(3)}"
                f"{_case(last_lbl, up)}{m.group(5) or ''}")

    html = re.sub(
        rf'({_MONTH_NAME})(\s*(?:2026|\'26))?(\s*{_ARROW_SEP}\s*)({_MONTH_NAME})(\s*(?:2026|\'26))?',
        _range_repl, html, flags=re.IGNORECASE)

    # 2) Standalone "May 2026" / "May '26" (or an already-advanced label)
    #    → latest-period label. First-period references stay as-is.
    def _suffix_repl(m):
        up = m.group(1).isupper()
        name = _canon_month(m.group(1))
        lbl = first_lbl if name == first_lbl else last_lbl
        return f"{_case(lbl, up)}{m.group(2)}"

    html = re.sub(
        rf'({_MONTH_NAME})(\s*(?:2026|\'26))(?![a-zA-Z0-9])',
        _suffix_repl, html, flags=re.IGNORECASE)

    # 3) "(May)" → "(Jul)" (e.g. the "Avg (May)" column header)
    html = re.sub(
        rf'\(({_MONTH_NAME})\)',
        lambda m: f"({_case(last_lbl, m.group(1).isupper())})",
        html, flags=re.IGNORECASE)

    # 4) "by May" → "by Jul" (tier-card verdict strings)
    html = re.sub(
        rf'\bby\s+({_MONTH_NAME})\b',
        lambda m: f"by {_case(last_lbl, m.group(1).isupper())}",
        html, flags=re.IGNORECASE)

    # 5) "stores in January" → "stores in Jan" (first period), and static
    #    month column headers like <th>Jan</th><th>May</th>.
    html = re.sub(r'\bJanuary\b', first_lbl, html, flags=re.IGNORECASE)

    def _th_repl(m):
        if _canon_month(m.group(1)) == first_lbl:
            return f"<th>{first_lbl}</th>"
        return f"<th>{last_lbl}</th>"

    html = re.sub(rf'<th>({_MONTH_NAME})</th>', _th_repl, html, flags=re.IGNORECASE)

    # 6) Rebuild month-label lookup objects used by the JS charts
    month_entries = ", ".join(
        f"2026{m:02d}:'{MONTH_LABELS[i]}'"
        for i, m in enumerate(PERIOD_MONTHS)
    )
    html = re.sub(
        r'const monthLbl = \{.*?\};',
        f'const monthLbl = {{{month_entries}}};',
        html
    )
    html = re.sub(
        r'const mLbl = \{.*?\};',
        f'const mLbl = {{{month_entries}}};',
        html
    )
    return html


def generate_leadership_html(nat_data, template_path, output_path):
    """Generate leadership_summary.html from template."""
    print(f"Generating {output_path.name}...")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    # Replace the NAT data block
    html = replace_data_block(html, "NAT", nat_data)

    # The leadership template has no MONTHS data block (labels derive from NAT via monthLbl);
    # only refresh any hardcoded month references in the narrative header.
    html = _replace_month_refs(html)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Written to {output_path}")


def generate_zones_html(zones_data, zones_data_15, alignment_data, template_path, output_path):
    """Generate zone_scorecards.html from template. zones_data is the 24-zone
    view (compute_zone_display_views, grouped from the authoritative
    per-store assignment file -- not the OPX_OA-keyed dict of the same name
    used elsewhere in main()); zones_data_15 is the 15-zone view, same
    source. 15-zone is the page's default, toggled in the browser via
    setZoneMode() -- see zone_scorecards.html."""
    print(f"Generating {output_path.name}...")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    html = replace_data_block(html, "ZONES", zones_data)
    html = replace_data_block(html, "ZONES_15", zones_data_15)
    html = replace_data_block(html, "ALIGNMENT_DATA", alignment_data)

    # Inject dynamic month labels and period label
    html = replace_data_block(html, "MONTHS", MONTH_LABELS)
    html = re.sub(r'const REPORT_YEAR = \d+;', f'const REPORT_YEAR = {REPORT_YEAR};', html, count=1)
    html = _replace_month_refs(html)

    # Build 24-zone dropdown options from each entry's own resolved zone/oa
    # fields -- "OPEN" isn't a unique OA name (it covers 3 different vacant
    # zones), so per-entry fields are the only correct source, never a
    # name->zone lookup. Standard label format everywhere a zone needs
    # pairing with its OA: "Zone (OA)". The 15-zone option set is built
    # client-side from ZONES_15 when toggled.
    oa_keys = [k for k in zones_data if not k.startswith("_")]
    oa_keys.sort(key=lambda k: zones_data[k]["zone"])
    options = "\n".join(
        f'<option value="{name}">{zones_data[name]["zone"]} ({zones_data[name]["oa"]})</option>' for name in oa_keys
    )
    html = re.sub(
        r'<select id="oaSelect".*?</select>',
        f'<select id="oaSelect" onchange="renderZone(this.value)">\n{options}\n        </select>',
        html,
        count=1,
        flags=re.DOTALL
    )

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Written to {output_path}")


def write_store_detail_js(store_detail, output_path):
    """Write the drill-down-only per-store fields (DETAIL_STORE_FIELDS) to a
    companion .js file, lazy-loaded by fz_dashboard.html the first time a
    user drills into a franchisee — keeps the ~15 MB of detail data out of
    the main file's up-front load (2026-09-30 load-speed fix)."""
    json_str = json.dumps(store_detail, default=safe_json, separators=(",", ":"))
    safe_json_str = json_str.replace("</", "<\\/")
    js_string_literal = json.dumps(safe_json_str)
    content = f"const STORE_DETAIL = JSON.parse({js_string_literal});\n"
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)
    print(f"  Written store detail data ({len(json_str) / 1024 / 1024:.1f} MB, "
          f"{len(store_detail)} stores) to {output_path.name}")


def generate_fop_html(fop_data, alignment_data, template_path, output_path):
    """Generate Franchisee Dashboard HTML from template."""
    print(f"  Franchisee Dashboard -> {output_path.name}")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    store_detail = fop_data.pop("store_detail", {})
    write_store_detail_js(store_detail, output_path.parent / "fz_dashboard_detail.js")

    html = replace_data_block(html, "FOP_DATA", fop_data)
    html = replace_data_block(html, "ALIGNMENT_DATA", alignment_data)

    # Inject dynamic month labels
    html = replace_data_block(html, "MONTHS", MONTH_LABELS)
    html = re.sub(r'const REPORT_YEAR = \d+;', f'const REPORT_YEAR = {REPORT_YEAR};', html, count=1)
    html = _replace_month_refs(html)

    # Update FOP dropdown options
    fop_names = sorted(fop_data.get("fops", {}).keys())
    options = '<option value="">All FOPs</option>\n' + "\n".join(f'<option value="{name}">{name}</option>' for name in fop_names)
    html = re.sub(
        r'<select id="fopSelect".*?</select>',
        f'<select id="fopSelect" onchange="renderFOP(this.value)">\n{options}\n        </select>',
        html,
        count=1,
        flags=re.DOTALL
    )

    # Update Director dropdown options
    director_names = sorted(fop_data.get("directors", []))
    dir_options = '<option value="">All Directors</option>\n' + "\n".join(
        f'<option value="{name}">{name}</option>' for name in director_names
    )
    html = re.sub(
        r'<select id="directorSelect".*?</select>',
        f'<select id="directorSelect" onchange="renderDirector(this.value)">\n{dir_options}\n        </select>',
        html,
        count=1,
        flags=re.DOTALL
    )

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Written to {output_path}")


def _e_month(e):
    """Return the (year, month) of a workshop entry, best-effort."""
    d = str(e.get("date") or "")
    if len(d) >= 7 and d[:4].isdigit() and d[5:7].isdigit():
        return int(d[:4]), int(d[5:7])
    return int(e.get("year", 2026) or 2026), int(e.get("workshop_month") or 1)


def _e_day(e):
    d = str(e.get("date") or "")
    if len(d) >= 10 and d[8:10].isdigit():
        return int(d[8:10])
    return int(e.get("workshop_day") or 1)


def compute_brief_data(nat_data, zones_data, fop_data, workshops_by_oa, run_date=None):
    """Assemble the Leadership Brief data object (private page).
    Combines national, per-OA, boot camp, and franchisee signals into the
    structures consumed by leadership_brief.html.

    Temporal model driven by a monthly mid-month run:
      - run_date  : the simulated/actual run date (default: today).
      - prior month => the month BEFORE the run month (who hustled).
      - YTD        => months first_data..prior_month.
      - upcoming   => remainder of the run month (day >= run day) + the
                      following calendar month.
    """
    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 6
    first_m = PERIOD_MONTHS[0] if PERIOD_MONTHS else 1
    last_label = MONTH_LABELS[-1] if MONTH_LABELS else str(last_m)

    period = get_period_label()

    # ── National headline ──
    monthly = nat_data.get("monthly", [])

    # Run date (simulation override or today)
    if run_date is None:
        run_date = pd.Timestamp.now().normalize()
    else:
        run_date = pd.Timestamp(run_date).normalize()
    run_year = run_date.year
    run_month = run_date.month
    run_day = run_date.day

    def _mk(ym):
        return ym[0] * 100 + ym[1]

    # Prior month: the month before the run month
    prior_ym = (run_year, run_month - 1) if run_month > 1 else (run_year - 1, 12)
    # Next month
    next_ym = (run_year, run_month + 1) if run_month < 12 else (run_year + 1, 1)
    upcoming_months = [_mk((run_year, run_month)), _mk(next_ym)]
    prior_key = _mk(prior_ym)

    # Month-name labels (run month, prior month, next month)
    MONTH_NAMES = {1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",7:"Jul",
                   8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"}
    run_label = MONTH_NAMES.get(run_month, str(run_month))
    prior_label = MONTH_NAMES.get(prior_ym[1], str(prior_ym[1]))
    next_label = MONTH_NAMES.get(next_ym[1], str(next_ym[1]))

    # Collect all workshop entries (boot camp + rising star) with OA + stable year
    def _harvest(type_key):
        out = []
        for oa, odata in workshops_by_oa.items():
            for entry in odata.get(type_key, []) or []:
                e = dict(entry)
                e["oa"] = oa
                if "year" not in e:
                    y, _ = _e_month(e)
                    e["year"] = y
                out.append(e)
        return out

    bc_all = _harvest("boot_camp")
    rs_all = _harvest("rising_star")

    def _held(source, month_key):
        return [e for e in source if _mk(_e_month(e)) == month_key]

    def _future_list(source):
        out = []
        for e in source:
            y, m = _e_month(e)
            k = _mk((y, m))
            if k == upcoming_months[0]:
                # remainder of run month: only day >= run_day
                if _e_day(e) >= run_day:
                    out.append(e)
            elif k == upcoming_months[1]:
                out.append(e)
        return out

    def _counts(entries):
        ws = len({e.get("workshop_id") for e in entries if e.get("workshop_id")}) or len(entries)
        stores = len({e.get("store") for e in entries})
        return ws, stores

    prior_entries = _held(bc_all, prior_key)
    # YTD = months from first_data month to prior month (all workshops already held)
    # YTD = months through the prior month PLUS any workshops already held in
    # the run month before run_day (so Sep 1-14 count as 'held' on a mid-Sep run).
    def _ytd_held(source):
        return [e for e in source
                if _mk(_e_month(e)) <= prior_key
                or (_mk(_e_month(e)) == _mk((run_year, run_month)) and _e_day(e) < run_day)]

    ytd_entries = _ytd_held(bc_all)
    future_entries = _future_list(bc_all)

    prior_entries_rs = _held(rs_all, prior_key)
    ytd_entries_rs = _ytd_held(rs_all)
    future_entries_rs = _future_list(rs_all)

    n_held_last, n_stores_last = _counts(prior_entries)
    n_held_ytd, n_stores_ytd = _counts(ytd_entries)
    n_future, n_future_stores = _counts(future_entries)

    n_rs_held_last, n_rs_stores_last = _counts(prior_entries_rs)
    n_rs_held_ytd, n_rs_stores_ytd = _counts(ytd_entries_rs)
    n_rs_future, n_rs_future_stores = _counts(future_entries_rs)

    # Who hustled the prior month (stores coached, then workshops)
    def _who(source):
        who = {}
        for e in source:
            rec = who.setdefault(e["oa"], {"oa": e["oa"], "ws_held": set(), "stores_coached": set()})
            if e.get("workshop_id"):
                rec["ws_held"].add(e["workshop_id"])
            if e.get("store"):
                rec["stores_coached"].add(e["store"])
        out = [{"oa": k, "ws_held": len(v["ws_held"]), "stores_coached": len(v["stores_coached"])}
               for k, v in who.items()]
        out.sort(key=lambda x: (-x["stores_coached"], -x["ws_held"]))
        return out

    who_list = _who(prior_entries)
    who_list_rs = _who(prior_entries_rs)

    # YTD who-did (for the overall view)
    who_did_ytd = {}
    for e in ytd_entries:
        rec = who_did_ytd.setdefault(e["oa"], {"oa": e["oa"], "ws_held": set(), "stores_coached": set()})
        if e.get("workshop_id"):
            rec["ws_held"].add(e["workshop_id"])
        if e.get("store"):
            rec["stores_coached"].add(e["store"])
    who_list_ytd = [{"oa": k, "ws_held": len(v["ws_held"]), "stores_coached": len(v["stores_coached"])}
                    for k, v in who_did_ytd.items()]
    who_list_ytd.sort(key=lambda x: (-x["stores_coached"], -x["ws_held"]))

    # Upcoming breakdown by month (rest of run month vs next month)
    future_breakdown = []
    for mk, lbl in [(upcoming_months[0], f"Rest of {run_label}"), (upcoming_months[1], next_label)]:
        entries = [e for e in future_entries if _mk(_e_month(e)) == mk]
        nws, nst = _counts(entries)
        if nws > 0:
            future_breakdown.append({"label": lbl, "workshops": nws, "stores": nst})

    # ── OA front: merge zone_rank with per-zone workshop counts ──
    oa_front = []
    zone_rank = {z["oa"]: z for z in nat_data.get("zone_rank", [])}
    for oa, z in zones_data.items():
        if str(oa).startswith("_"):
            continue
        rank = zone_rank.get(oa, {})
        ws = z.get("workshops", {}) or {}
        zbc = ws.get("boot_camp", []) or []
        # Reuse the same temporal windows per OA
        oa_prior = [e for e in zbc if _mk(_e_month(e)) == prior_key and e.get("oa") in (oa, None)]
        # NOTE: zone data entries historically keyed by OA; recompute windows from bc_all for accuracy
        oa_prior = [e for e in prior_entries if e["oa"] == oa]
        oa_ytd = [e for e in ytd_entries if e["oa"] == oa]
        oa_future = [e for e in future_entries if e["oa"] == oa]
        ws_last, ws_stores_last = _counts(oa_prior)
        ws_ytd, ws_stores_ytd = _counts(oa_ytd)
        ws_future, ws_future_stores = _counts(oa_future)
        eff = z.get("workshop_effectiveness")
        oa_front.append({
            "oa": oa,
            "n": rank.get("n", z.get("n_stores", 0)),
            "avg_base": rank.get("avg_base"),
            "avg_latest": rank.get("avg_latest"),
            "delta": rank.get("delta"),
            "t1_base": rank.get("t1_base", 0),
            "t1_latest": rank.get("t1_latest", 0),
            "t3_base": rank.get("t3_base", 0),
            "t3_latest": rank.get("t3_latest", 0),
            # Workshops
            "ws_last": ws_last,
            "ws_stores_last": ws_stores_last,
            "ws_ytd": ws_ytd,
            "ws_stores_ytd": ws_stores_ytd,
            "ws_future": ws_future,
            "ws_future_stores": ws_future_stores,
            # Effectiveness summary used for LLM recognition / boot camp narrative
            "bc_eff": (eff or {}).get("trajectory") or {},
            "bc_lift": (eff or {}).get("lift"),
            "bc_n_improved": (eff or {}).get("n_improved", 0),
            "bc_n_stores": (eff or {}).get("n_stores", 0),
            "bc_stores_coached": len({e.get("store") for e in zbc if e.get("status") == "past"}),
        })
    oa_front.sort(key=lambda x: (x["delta"] is None, -(x["delta"] or -9)))

    # ── Boot camp deep-dive ──
    nat_bc = (nat_data.get("workshop_effectiveness") or {}).get("boot_camp") or {}
    bootcamp = {
        "run_label": run_label,
        "prior_label": prior_label,
        "next_label": next_label,
        "run_day": run_day,
        "latest_month": last_label,
        # Prior month (who hustled)
        "n_held_last": n_held_last,
        "n_stores_last": n_stores_last,
        "who_did": who_list,
        # YTD
        "n_held_ytd": n_held_ytd,
        "n_stores_ytd": n_stores_ytd,
        "who_did_ytd": who_list_ytd,
        # Upcoming (rest of run month + next month)
        "n_future": n_future,
        "n_future_stores": n_future_stores,
        "future_breakdown": future_breakdown,
        # Effectiveness (national, from the past batch that has follow-up data)
        "n_improved": nat_bc.get("n_improved", 0),
        "n_not_improved": nat_bc.get("n_not_improved", 0),
        "n_stores": nat_bc.get("n_stores", 0),
        "avg_baseline": (nat_bc.get("trajectory") or {}).get("avg_baseline"),
        "avg_latest": (nat_bc.get("trajectory") or {}).get("avg_latest"),
        "avg_delta": (nat_bc.get("trajectory") or {}).get("avg_delta"),
        "lift": None,
    }
    ctrl = nat_bc.get("control") or {}
    if ctrl and ctrl.get("avg_delta") is not None and bootcamp["avg_delta"] is not None:
        bootcamp["lift"] = round(bootcamp["avg_delta"] - ctrl["avg_delta"], 3)

    # ── Rising Star deep-dive (mirrors Boot Camp) ──
    nat_rs = (nat_data.get("workshop_effectiveness") or {}).get("rising_star") or {}
    rising = {
        "run_label": run_label,
        "prior_label": prior_label,
        "next_label": next_label,
        "latest_month": last_label,
        # Prior month (who hustled)
        "n_held_last": n_rs_held_last,
        "n_stores_last": n_rs_stores_last,
        "who_did": who_list_rs,
        # YTD
        "n_held_ytd": n_rs_held_ytd,
        "n_stores_ytd": n_rs_stores_ytd,
        # Upcoming (rest of run month + next month)
        "n_future": n_rs_future,
        "n_future_stores": n_rs_future_stores,
        "future_breakdown": [
            {"label": b["label"], "workshops": b["workshops"], "stores": b["stores"]}
            for b in future_breakdown
        ],
        # Effectiveness (national, from the past batch that has follow-up data)
        "n_improved": nat_rs.get("n_improved", 0),
        "n_not_improved": nat_rs.get("n_not_improved", 0),
        "n_stores": nat_rs.get("n_stores", 0),
        "avg_baseline": (nat_rs.get("trajectory") or {}).get("avg_baseline"),
        "avg_latest": (nat_rs.get("trajectory") or {}).get("avg_latest"),
        "avg_delta": (nat_rs.get("trajectory") or {}).get("avg_delta"),
        "lift": None,
    }
    ctrl_rs = nat_rs.get("control") or {}
    if ctrl_rs and ctrl_rs.get("avg_delta") is not None and rising["avg_delta"] is not None:
        rising["lift"] = round(rising["avg_delta"] - ctrl_rs["avg_delta"], 3)

    # ── Per-zone effectiveness table (for BC table) ──
    bc_effectiveness = []
    for oa, z in zones_data.items():
        if str(oa).startswith("_"):
            continue
        eff = z.get("workshop_effectiveness")
        if not eff or not eff.get("trajectory"):
            continue
        t = eff["trajectory"]
        bc_effectiveness.append({
            "oa": oa,
            "n_workshops": eff.get("n_workshops", 0),
            "n_stores": eff.get("n_stores", 0),
            "n_improved": eff.get("n_improved", 0),
            "n_not_improved": eff.get("n_not_improved", 0),
            "avg_baseline": t.get("avg_baseline"),
            "avg_latest": t.get("avg_latest"),
            "avg_delta": t.get("avg_delta"),
            "lift": eff.get("lift"),
        })
    bc_effectiveness.sort(key=lambda x: (x["lift"] is None, -(x["lift"] or -9)))

    # ── Franchisee level ──
    all_frans = []
    for fop_name, fop in (fop_data.get("fops") or {}).items():
        for fran in fop.get("franchisees", []) or []:
            all_frans.append({
                "fran": fran["fran"],
                "fop": fop_name,
                "n": fran["n"],
                "avg": fran["avg"],
                "lq": fran.get("lq"),
                "n_defaulting": fran.get("n_defaulting", 0),
                "n_at_risk": fran.get("n_at_risk", 0),
                "n_t1_watch": fran.get("n_t1_watch", 0),
            })
    # Franchisees on the rise: highest LQ->latest improvement with size
    for f in all_frans:
        if f["lq"] is not None:
            f["rise"] = round(f["avg"] - f["lq"], 2)
    rise = sorted([f for f in all_frans if f.get("rise") is not None and f["n"] >= 3],
                  key=lambda x: -x["rise"])
    watch = sorted(all_frans, key=lambda x: (-x["n_defaulting"], -x["n_at_risk"], -x["n_t1_watch"]))

    brief = {
        "period": period,
        "run_date": run_date.strftime("%Y-%m-%d"),
        "run_label": run_label,
        "prior_label": prior_label,
        "next_label": next_label,
        "prior_month": prior_key,
        "monthly": monthly,
        "oa_front": oa_front,
        "bootcamp": bootcamp,
        "rising": rising,
        "bc_effectiveness": bc_effectiveness,
        "franchisees": {"rise": rise, "watch": watch},
        "fop_names": sorted((fop_data.get("fops") or {}).keys()),
        "growth": {
            "lm": nat_data.get("quintiles_lm"),
            "lq": nat_data.get("quintiles_lq"),
            "ytd": nat_data.get("quintiles_ytd"),
            "corr_sssg": nat_data.get("corr_fivestar_sssg"),
            "corr_sstg": nat_data.get("corr_fivestar_sstg"),
        },
    }
    return brief


def summarize_brief(brief_data, nat_data, zones_data, fop_data, no_cache=False):
    """Generate the LLM narrative for the Leadership Brief (private page).
    Produces national high-level summary, recognition spotlight (1-2 named OAs),
    and a boot camp narrative. Cached on the report's month range only — same as
    the other three summary functions — so it only regenerates (and calls the
    LLM) when a new month's data lands, not every time the script is run with a
    different --run-date/today's date. `run_date` itself is still recorded on
    brief_data as a freshness stamp; it's just no longer part of the cache key.
    """
    version = _summary_version()
    cache = {}
    if SUMMARIES_CACHE.exists():
        try:
            with open(SUMMARIES_CACHE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except (json.JSONDecodeError, IOError):
            cache = {}

    VER_KEY = "_brief_version"

    # Only consider the cache valid if it has a real (non-empty) narrative summary.
    cached = cache.get("_brief")
    _cache_ok = bool(
        cached
        and not no_cache
        and cache.get(VER_KEY) == version
        and (cached.get("summary") or cached.get("bootcamp", {}).get("narrative"))
    )

    if _cache_ok:
        print("  Using cached leadership brief")
        # Only reuse the LLM narrative fields from cache; structural data (monthly,
        # oa_front, bootcamp metrics, rising, etc.) is always recomputed fresh.
        for _k in ("summary", "summarySub", "recognition", "teams_message"):
            if _k in cached:
                brief_data[_k] = cached[_k]
        if isinstance(brief_data.get("recognition"), list):
            for _p in brief_data["recognition"]:
                if isinstance(_p, dict):
                    _p["role"] = _normalize_oa_role(_p.get("role"))
        if "bootcamp" in cached and isinstance(cached["bootcamp"], dict) and cached["bootcamp"].get("narrative"):
            brief_data.setdefault("bootcamp", {})["narrative"] = cached["bootcamp"]["narrative"]
        return

    print("  Generating leadership brief...")

    period_label = get_period_label()
    last_label = MONTH_LABELS[-1] if MONTH_LABELS else "latest"

    # Compact OA data for recognition + boot camp narrative
    oa_compact = []
    for o in brief_data["oa_front"]:
        eff = o["bc_eff"] or {}
        oa_compact.append({
            "oa": o["oa"],
            "stores": o["n"],
            "avg_from": o.get("avg_base"),
            "avg_to": o.get("avg_latest"),
            "delta_avg": o.get("delta"),
            "t1_from": o.get("t1_base"),
            "t1_to": o.get("t1_latest"),
            "t3_from": o.get("t3_base"),
            "t3_to": o.get("t3_latest"),
            "ws_last": o.get("ws_last", 0),
            "ws_stores_last": o.get("ws_stores_last", 0),
            "ws_ytd": o.get("ws_ytd", 0),
            "ws_stores_ytd": o.get("ws_stores_ytd", 0),
            "ws_future": o.get("ws_future", 0),
            "ws_future_stores": o.get("ws_future_stores", 0),
            "bc_improved": o.get("bc_n_improved"),
            "bc_followup": o.get("bc_n_stores"),
            "bc_lift": o.get("bc_lift"),
        })

    nat_monthly = [{"period": m.get("period"), "avg": m.get("avg"),
                    "t1": m.get("t1"), "t2": m.get("t2"), "t3": m.get("t3")}
                   for m in (brief_data["monthly"] or [])]
    nat_bc = brief_data["bootcamp"]

    # Compact franchisee data
    fran_compact = {
        "rise": brief_data["franchisees"]["rise"][:12],
        "watch": brief_data["franchisees"]["watch"][:12],
    }

    # ── 1) National summary ──
    sys_lead = (
        "You are a senior 5-Star operations analyst at a leading quick-service restaurant chain. "
        "You write crisp, leadership-ready highlights. Be specific with numbers where they matter, "
        "name names when the story is earned, and separate 'what's working' from 'where the "
        "opportunities are'. Tone: confident, direct, recognition-forward. The narrative voice "
        "throughout is: our OAs and FOPs are making a difference out in the field, and here is "
        "the proof. Answer three questions framing: are the bootcamps working, are sales improving, "
        "and how are the franchisees doing? " + DISPATCH_PHRASING_RULE
    )
    nat_growth = brief_data.get("growth") or {}
    _growth_compact = {
        "seg": None,
        "ytd_quintiles": nat_growth.get("ytd"),
        "last_month_quintiles": nat_growth.get("lm"),
        "corr_sssg": nat_growth.get("corr_sssg"),
        "corr_sstg": nat_growth.get("corr_sstg"),
    }
    lead_prompt = (
        f"Here is the {period_label} national 5-Star picture.\n\n"
        f"National monthly averages (avg overall, T1/T2/T3 counts):\n{json.dumps(nat_monthly)}\n\n"
        f"National Boot Camp pulse:\n{json.dumps(nat_bc)}\n\n"
        f"Sales & transaction growth by 5-Star quintile (SSSG = same-store sales growth, SSTG = same-store "
        f"transaction growth; last month vs YTD, plus how 5-Star correlates with growth):\n{json.dumps(_growth_compact)}\n\n"
        f"Per-OA detail:\n{json.dumps(oa_compact, indent=2)}\n\n"
        "Write a concise executive highlight (~150 words) answering, in order:\n"
        "1) ARE THE BOOTCAMPS WORKING? — the cleanest proof the coaching is landing (workshops run, stores "
        "coached, % improved, lift vs control) and what the best zones are doing right.\n"
        "2) ARE SALES IMPROVING? — read the quintile story: whether last month's same-store growth is better "
        "than the YTD trend, who is leading (top 5-Star stores) and who is bleeding (bottom quintile), and the "
        "operational driver (transactions vs ticket) behind it.\n"
        "3) HOW ARE THE FRANCHISEES DOING? — the franchisees on the rise and the handful worth watching.\n"
        "Close on one line of team impact: what our OAs and FOPs did this period that moved the business.\n"
        "Three short paragraphs, the third rounded out by the impact line. 'Less is more': open each paragraph "
        "with the insight — what the data is telling leadership — and use numbers only to anchor the point, "
        "rounded and sparing. Do NOT single out the lowest-average zone by name; if you need a second highlight, "
        "pick a different positive or constructive example instead. Return plain text only — no markdown, no bold, "
        "no arrows or bullet characters, no 'Here is' preamble, no separators; just three short paragraphs."
    )
    lead_narr = call_claude([lead_prompt], system_prompt=sys_lead, max_tokens=3000, allow_plain_text=True)
    brief_data["summary"] = _normalize_summary(lead_narr) if lead_narr else (cached or {}).get("summary", "")

    # ── 2) Recognition spotlight ──
    rec_prompt = (
        "Based on the national and per-OA data below, identify the ONE or TWO OA peers "
        "whose impact this period 'swung hard' and deserves public recognition. "
        "Prioritize whoever owns the most significant, data-backed improvement — whether that "
        "is average score movement, Tier 1 reduction / stores moved up, or Boot Camp impact "
        "(most workshops run / most stores coached + strong effectiveness). The standout can "
        "change each month; pick whoever has the strongest story.\n\n"
        f"{json.dumps(oa_compact, indent=2)}\n\n"
        "Return a JSON object with key 'recognition' = array of 1-2 objects, each with keys: "
        "'name' (full OA name), 'role' (e.g. 'OA — <region>'; always call these leaders 'OAs', never 'Area Coach'), and 'why' "
        "(2-3 sentences naming the specific numbers that make this person's impact stand out — lead with the "
        "operational result, e.g. Tier 1 cuts, score movement, stores coached, so the reader feels the team "
        "impact before the metric). "
        "Only include people with a genuinely notable result."
    )
    rec_result = call_claude([rec_prompt], system_prompt=sys_lead, max_tokens=3000)
    rec = []
    if isinstance(rec_result, dict):
        r = rec_result.get("recognition")
        if isinstance(r, list):
            rec = r
        elif isinstance(r, dict):
            rec = [r]
    if not rec:
        rec = (cached or {}).get("recognition") or []
    for _p in rec:
        if isinstance(_p, dict):
            _p["role"] = _normalize_oa_role(_p.get("role"))
    brief_data["recognition"] = rec

    # ── 3) Boot camp narrative ──
    prior_lbl = nat_bc.get("prior_label") or last_label
    run_lbl = nat_bc.get("run_label") or last_label
    nxt_lbl = nat_bc.get("next_label") or ""
    who_top = nat_bc.get("who_did") or []
    who_str = ", ".join(f"{w['oa']} ({w['ws_held']} ws / {w['stores_coached']} stores)"
                        for w in who_top[:3]) or "none"
    bc_prompt = (
        f"Boot Camp leadership narrative for the run of {run_lbl} {run_lbl and ''} (data through {last_label}). "
        "Cover (~120 words):\n"
        f"- Who hustled {prior_lbl}: best OA performers by workshops run and stores coached. "
        f"Top: {who_str}.\n"
        f"- YTD volume: {nat_bc.get('n_held_ytd',0)} workshops held across "
        f"{nat_bc.get('n_stores_ytd',0)} stores this year.\n"
        f"- Upcoming ({nxt_lbl} focus): {nat_bc.get('n_future_stores',0)} stores scheduled across "
        f"{nat_bc.get('n_future',0)} workshops ({nat_bc.get('future_breakdown')}).\n"
        f"- Effectiveness so far: improvement rate ({nat_bc.get('n_improved',0)} improved of "
        f"{nat_bc.get('n_stores',0)} with follow-up) and lift vs control "
        f"({nat_bc.get('lift')}).\n\n"
        f"Data:\n{json.dumps({'bootcamp': nat_bc, 'oa_level': oa_compact}, indent=2)}\n\n"
        "Return plain text."
    )
    bc_narr = call_claude([bc_prompt], system_prompt=sys_lead, max_tokens=2500, allow_plain_text=True)
    brief_data["bootcamp"]["narrative"] = _normalize_summary(bc_narr) if bc_narr else ((cached or {}).get("bootcamp") or {}).get("narrative", "")

    # ── 4) Teams message: informal Boot Camp update addressed directly to the OA team ──
    sys_teams = (
        "You write a short, informal Microsoft Teams update addressed directly to the OA team "
        "(Area Coaches). Tone: warm, direct, like a teammate giving a quick update to the group, not "
        "a formal leadership memo. Speak to the OAs as the audience ('you', 'our team'), never refer "
        "to them in the third person the way a leadership brief would. " + DISPATCH_PHRASING_RULE
    )
    teams_prompt = (
        f"Write a Boot Camp update as a Teams message for the OA team, covering the {run_lbl} run "
        f"(data through {last_label}).\n\n"
        "Structure, in order, as flowing short paragraphs (no headers):\n"
        f"1) What's working: who hustled in {prior_lbl} (workshops run, stores coached) -- name the top "
        f"2-3 OAs with their numbers. Top: {who_str}. Then the YTD total "
        f"({nat_bc.get('n_held_ytd',0)} workshops across {nat_bc.get('n_stores_ytd',0)} stores) and the "
        "YTD leader by name.\n"
        "2) Are the boot camps working: improvement rate and lift vs control; name 2-3 standout OAs on "
        "lift.\n"
        "3) Opportunities: anywhere average scores are flat or lift is uneven/negative despite heavy "
        "volume; name who that applies to and frame it as coaching on follow-through, not volume, never "
        "as a callout.\n"
        f"4) Next up: what's scheduled ({nat_bc.get('n_future_stores',0)} stores across "
        f"{nat_bc.get('n_future',0)} workshops), broken out by {nat_bc.get('future_breakdown')}.\n\n"
        f"Data:\n{json.dumps({'bootcamp': nat_bc, 'oa_level': oa_compact}, indent=2)}\n\n"
        "~150 words total. Plain text only, no markdown, no bullet characters, no bold, no 'Here is' "
        "preamble, no section labels or numbering in the output itself -- just the four beats as natural "
        "paragraphs, ready to paste into Teams."
    )
    teams_narr = call_claude([teams_prompt], system_prompt=sys_teams, max_tokens=2500, allow_plain_text=True)
    brief_data["teams_message"] = _normalize_summary(teams_narr) if teams_narr else (cached or {}).get("teams_message", "")

    # Cache (only persist when we actually produced a narrative; otherwise the
    # refresh already fell back to prior cache and there's nothing new to save)
    if brief_data.get("summary") or brief_data.get("bootcamp", {}).get("narrative") or brief_data.get("teams_message"):
        cache["_brief"] = brief_data
        cache[VER_KEY] = version
        try:
            with open(SUMMARIES_CACHE, "w", encoding="utf-8") as f:
                json.dump(cache, f, indent=2)
            print(f"  Cached leadership brief to {SUMMARIES_CACHE.name}")
        except IOError as e:
            print(f"  Could not write brief cache: {e}")


def generate_brief_html(brief_data, template_path, output_path):
    """Generate leadership_brief.html (private page) from template."""
    print(f"Generating {output_path.name}...")
    with open(template_path, "r", encoding="utf-8") as f:
        html = f.read()

    html = replace_data_block(html, "BRIEF", brief_data)
    html = replace_data_block(html, "MONTHS", MONTH_LABELS)
    html = _replace_month_refs(html)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"  Written to {output_path}")


# ─── Main ──────────────────────────────────────────────────────────────────

MONTH_NAMES = {1:"Jan",2:"Feb",3:"Mar",4:"Apr",5:"May",6:"Jun",7:"Jul",8:"Aug",9:"Sep",10:"Oct",11:"Nov",12:"Dec"}

def main(no_cache=False, run_date=None):
    print("=" * 60)
    print("5-Star Report Generator")
    if SUMMARIES_REQUESTED:
        print("  (--summaries: generating fresh LLM summaries via the Claude API)")
    else:
        print("  (LLM summaries off: reusing cached summaries; pass --summaries to regenerate)")
    if run_date:
        print(f"  (--run-date {run_date}: simulating Leadership Brief run)")
    print("=" * 60)

    if run_date is None:
        run_date = pd.Timestamp.now().normalize()
    else:
        run_date = pd.Timestamp(run_date).normalize()

    # Load data
    raw_df = load_data()

    # Filter to analysis period
    df = filter_analysis_data(raw_df)

    # Enrich with Snowflake visit data (FSCC / Brand actual results)
    df = enrich_with_snowflake(df)

    # Assign tiers and binding
    df["_tier"] = df["OVERALL_FIVESTAR"].apply(classify_tier)
    df["_binding"] = df.apply(get_binding, axis=1)

    last_m = PERIOD_MONTHS[-1] if PERIOD_MONTHS else 5
    last_m_label = MONTH_LABELS[-1] if MONTH_LABELS else "May"
    print(f"  Tier distribution ({last_m_label} 2026):")
    may = df[df["MONTHNUM"] == last_m]
    for t in [1, 2, 3]:
        cnt = int((may["_tier"] == t).sum())
        print(f"    {TIER_NAMES[t]}: {cnt}")

    # Load and process workshop data
    workshops_by_oa = load_workshops(df, run_date=run_date)

    # Compute data products
    nat_data = compute_leadership(df)
    _rd = MONTH_NAMES.get(run_date.month, str(run_date.month)) + " " + str(run_date.day) + ", " + str(run_date.year)
    _rlp = PERIOD_MONTHS[-1]
    _rl = "data through " + MONTH_NAMES.get(_rlp % 100, str(_rlp % 100)) + " " + str(_rlp // 100)
    nat_data["run_date"] = _rd
    nat_data["run_label"] = _rl

    zones_data = compute_zone_scorecards(df, workshops_by_oa)

    # 15/24 zone-toggle display data (zone_scorecards.html, leadership
    # Zone Ranking) -- built from the authoritative per-store assignment
    # files, NOT the live OPX_OA grouping zones_data above uses. See the
    # module comment above compute_zone_display_views().
    zone24_map, zone15_map = load_store_zone_assignments()
    zones_24_display, zones_15_display = compute_zone_display_views(df, workshops_by_oa, zone24_map, zone15_map)
    nat_data["zone_rank"] = sorted(
        (_zone_rank_row_from_full(z) for z in zones_24_display.values()),
        key=lambda x: (x["avg_latest"] is None, -(x["avg_latest"] or 0))
    )
    nat_data["zone_rank_15"] = sorted(
        (_zone_rank_row_from_full(z) for z in zones_15_display.values()),
        key=lambda x: (x["avg_latest"] is None, -(x["avg_latest"] or 0))
    )

    # Enrich workshop entries with per-store actual 5-Star component arrays
    # (WIN_SCORE/SPEED/BRAND/HUTBOT/FSCC) so the national leadership and Rising
    # Star drill-downs can break each workshop out by component across
    # baseline and 30/60/90-day windows.
    _ws_store_maps = {
        _oa: {str(_s["s"]): _s for _s in _z.get("stores", [])}
        for _oa, _z in zones_data.items()
    }
    for _oa, _odata in workshops_by_oa.items():
        _smap = _ws_store_maps.get(_oa, {})
        for _tk in ("boot_camp", "rising_star"):
            for _entry in _odata.get(_tk, []):
                _zs = _smap.get(str(_entry.get("store", "")).strip())
                if _zs:
                    for _kk in ("aw", "as", "ab", "ah", "af", "cb", "cf", "ct",
                                "accuracy", "speed360", "osat"):
                        _entry[_kk] = _zs.get(_kk, [])

    # Aggregate national default/at-risk/T1-watch counts from zones_data
    nat_defaulting = sum(z.get("n_defaulting", 0) for z in zones_data.values())
    nat_at_risk = sum(z.get("n_at_risk", 0) for z in zones_data.values())
    nat_t1_watch = sum(z.get("n_t1_watch", 0) for z in zones_data.values())
    nat_data["n_defaulting"] = nat_defaulting
    nat_data["n_at_risk"] = nat_at_risk
    nat_data["n_t1_watch"] = nat_t1_watch

    # Build national watch store list (all DL/AR/TW stores across all zones)
    status_rank = {"dl": 0, "ar": 1, "tw": 2}
    watch_stores = []
    for oa, z in zones_data.items():
        for s in z.get("stores", []):
            if s["st"] in ("dl", "ar", "tw"):
                watch_stores.append({
                    "s": s["s"],
                    "oa": oa,
                    "a": s["a"],
                    "d": s["d"],
                    "f": s["f"],
                    "fop": s.get("fop", "Unknown"),
                    "st": s["st"],
                    "cu": s["cu"],
                    "sc": s["y"] if s["y"] is not None else s.get(f"m{PERIOD_MONTHS[-1]}" if PERIOD_MONTHS else "m5"),
                    "fscc": s["fscc"],
                    "brand": s["brand"],
                })
    watch_stores.sort(key=lambda x: (status_rank.get(x["st"], 9), x["sc"] if x["sc"] is not None else 99))

    # Enrich watch stores with workshop completion/scheduled flags
    _ws_map = {}
    for _oa, _odata in workshops_by_oa.items():
        for _tk in ("boot_camp", "rising_star"):
            for _entry in _odata.get(_tk, []):
                _sid = str(_entry["store"]).strip()
                if _sid.isdigit() and len(_sid) < 5:
                    _sid = _sid.zfill(5)
                if _sid not in _ws_map:
                    _ws_map[_sid] = "scheduled"
                if _entry["status"] == "past":
                    _ws_map[_sid] = "completed"
    for _s in watch_stores:
        _s["ws"] = _ws_map.get(_s["s"])

    nat_data["watch_stores"] = watch_stores

    # Compute workshop effectiveness and attach to nat_data
    nat_data["workshop_effectiveness"] = compute_workshop_effectiveness(df, workshops_by_oa)

    # National Boot Camp effectiveness, broken out by tier -- reuses the same
    # simple baseline/latest/by_tier model as the Zone Scorecards table (not
    # the monthly-lift trajectory model above), applied across all OAs combined,
    # so leadership sees the same tier-level read as the zone drill-down.
    _all_boot_national = []
    for _oa, _odata in workshops_by_oa.items():
        _all_boot_national.extend(_odata.get("boot_camp", []))
    _nat_boot_eff = compute_zone_workshop_effectiveness(df, {"boot_camp": _all_boot_national}, workshop_key="boot_camp", target_tier=1)
    if _nat_boot_eff:
        nat_data["workshop_effectiveness"]["boot_camp"] = _nat_boot_eff

    # Same tier-level model for Rising Star (Rising Star's nominal target is
    # Tier 2, not Tier 1 -- see tierNames in leadership_summary.html).
    _all_rising_national = []
    for _oa, _odata in workshops_by_oa.items():
        _all_rising_national.extend(_odata.get("rising_star", []))
    _nat_rising_eff = compute_zone_workshop_effectiveness(df, {"rising_star": _all_rising_national}, workshop_key="rising_star", target_tier=2)
    if _nat_rising_eff:
        nat_data["workshop_effectiveness"]["rising_star"] = _nat_rising_eff

    # Compute Rising Star targeting data
    rising_data = compute_rising_star_data(df, workshops_by_oa, zone24_map, zone15_map)
    # Reuse the national Rising Star effectiveness already computed above for
    # the Leadership Summary workshops tab -- same attended-vs-control +
    # per-component breakdown, surfaced here too (Workshops tab, Rising Star
    # page) since this page has no other home for that comparison.
    rising_data["workshop_effectiveness"] = _nat_rising_eff

    # Compute FOP dashboard data (needed for summaries and rankings)
    fop_data = compute_fop_data(df, zones_data)
    summarize_fops(fop_data, no_cache=no_cache)

    # Store alignment table (optional; powers the Alignment tab)
    alignment_data = load_alignment_data()

    # Attach mailing address to every zone-scorecards store (Portfolio map
    # tooltip) -- same normalized-sid join as the Default Watch address
    # attach below, just applied to every store instead of a handful of rows.
    _addr_by_sid_zones = {str(r["s"]).lstrip("0") or "0": r for r in alignment_data}
    for _zones_view in (zones_24_display, zones_15_display):
        for _z in _zones_view.values():
            for _s in _z.get("stores", []):
                _ar = _addr_by_sid_zones.get(str(_s["s"]).lstrip("0") or "0")
                if _ar:
                    _s["addr"] = _ar.get("addr", "")
                    _s["city"] = _ar.get("city", "")
                    _s["state"] = _ar.get("state", "")

    # Attach address to the national Default Watch list (leadership_summary.html)
    # -- joined here in Python, by normalized store id, rather than shipping the
    # whole ~4.6K-row ALIGNMENT_DATA to that page just for this handful of rows.
    _addr_by_sid = {str(r["s"]).lstrip("0") or "0": r for r in alignment_data}
    for _s in nat_data.get("watch_stores", []):
        _ar = _addr_by_sid.get(str(_s["s"]).lstrip("0") or "0")
        if _ar:
            _s["addr"] = _ar.get("addr", "")
            _s["city"] = _ar.get("city", "")
            _s["state"] = _ar.get("state", "")

    # Attach per-FOP summaries to nat_data for leadership page
    fop_summaries = {}
    for fop_name, fop_info in fop_data.get("fops", {}).items():
        if fop_info.get("summary"):
            n_fran = len(fop_info.get("franchisees", []))
            fop_summaries[fop_name] = {
                "summary": fop_info["summary"],
                "stores": fop_info.get("n_stores", 0),
                "avg": fop_info.get("headline_avg", None),
                "franchisees": n_fran,
                "director": fop_info.get("director", ""),
            }
    nat_data["fop_summaries"] = fop_summaries

    # Build franchisee rankings (top/bottom 5 by avg score)
    _all_frans = []
    for _fop_name, _fop in fop_data.get("fops", {}).items():
        for _fran in _fop.get("franchisees", []):
            _all_frans.append({
                "name": _fran["fran"],
                "fop": _fop_name,
                "director": _fop["director"],
                "n": _fran["n"],
                "avg": _fran["avg"],
            })
    _all_frans.sort(key=lambda x: x["avg"])
    _b5 = _all_frans[:5]
    _t5 = list(reversed(_all_frans[-5:])) if len(_all_frans) >= 5 else list(reversed(_all_frans))
    nat_data["franchisee_rankings"] = {"top": _t5, "bottom": _b5}

    # Convert to JSON-safe types
    nat_data = convert_for_json(nat_data)
    zones_data = convert_for_json(zones_data)
    zones_24_display = convert_for_json(zones_24_display)
    zones_15_display = convert_for_json(zones_15_display)
    rising_data = convert_for_json(rising_data)

    # Generate LLM summaries (now with enriched nat_data)
    summarize_zones(zones_data, no_cache=no_cache)
    summarize_leadership(nat_data, no_cache=no_cache)

    # The 15/24 zone-toggle display (zones_24_display/zones_15_display) is a
    # separate grouping from zones_data (FOP/workshop plumbing above) --
    # give both a deterministic summary rather than doubling the LLM call
    # count for what's still a secondary view on this page.
    for _z in list(zones_24_display.values()) + list(zones_15_display.values()):
        _z["summary"] = generate_fallback_zone_summary(_z)

    # Build + summarize the private Leadership Brief page
    brief_data = compute_brief_data(nat_data, zones_data, fop_data, workshops_by_oa, run_date=run_date)
    summarize_brief(brief_data, nat_data, zones_data, fop_data, no_cache=no_cache)
    brief_data = convert_for_json(brief_data)

    # Attach all workshops (national aggregate) for the Workshops tab
    all_workshops = []
    for oa, odata in workshops_by_oa.items():
        for tk in ("boot_camp", "rising_star"):
            for entry in odata.get(tk, []):
                entry["oa"] = oa
                entry["type_label"] = tk
                all_workshops.append(entry)
    nat_data["all_workshops"] = all_workshops

    # Strip the enriched actual arrays from zone-level workshop embeddings:
    # zone scorecards read components from their own store entries, so keeping
    # them here would only duplicate data. (national/rising copies remain.)
    for _z in zones_data.values():
        for _entry in (_z.get("workshops", {}).get("boot_camp", []) + _z.get("workshops", {}).get("rising_star", [])):
            for _kk in ("aw", "as", "ab", "ah", "af", "cb", "cf", "ct",
                        "accuracy", "speed360", "osat"):
                _entry.pop(_kk, None)

    # Attach national monthly averages for top-right display on all dashboards
    _nat_monthly = nat_data.get("monthly", [])
    zones_data["_national_monthly"] = _nat_monthly
    fop_data["monthly"] = _nat_monthly
    rising_data["monthly"] = _nat_monthly

    # Generate HTML files
    template_dir = BASE_DIR

    generate_leadership_html(
        nat_data,
        template_dir / "leadership_summary.html",
        OUTPUT_DIR / "leadership_summary.html"
    )

    generate_zones_html(
        zones_24_display,
        zones_15_display,
        alignment_data,
        template_dir / "zone_scorecards.html",
        OUTPUT_DIR / "zone_scorecards.html"
    )

    generate_fop_html(
        fop_data,
        alignment_data,
        template_dir / "fz_dashboard.html",
        OUTPUT_DIR / "fz_dashboard.html"
    )

    generate_rising_star_html(
        rising_data,
        template_dir / "rising_star.html",
        OUTPUT_DIR / "rising_star.html"
    )

    generate_brief_html(
        brief_data,
        template_dir / "leadership_brief.html",
        OUTPUT_DIR / "leadership_brief.html"
    )

    print("\nAll 5 reports generated successfully!")


if __name__ == "__main__":
    _argv = sys.argv
    _run_date = None
    if "--run-date" in _argv:
        _i = _argv.index("--run-date")
        if _i + 1 < len(_argv):
            try:
                _run_date = pd.Timestamp(_argv[_i + 1]).normalize()
            except Exception:
                _run_date = _argv[_i + 1]
    main(no_cache=SUMMARIES_REQUESTED, run_date=_run_date)
