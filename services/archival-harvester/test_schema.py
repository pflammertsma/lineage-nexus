# -*- coding: utf-8 -*-
from schema import (transform, canonical_role, age_to_years, person_from,
                    role_prefixes, ROLES, filterable_attributes)

def row(**kw):
    base = {"SOURCE_RECORD_GUID": "{abc-def}", "EVENT_YEAR": "1930",
            "EVENT_MONTH": "5", "EVENT_DAY": "2", "EVENT_PLACE": "Leeuwarden",
            "EVENT_TYPE": "Huwelijk", "SOURCEREFERENCE_INSTITUTIONNAME": "AlleFriezen"}
    base.update(kw); return base

fails = []
def check(label, got, want):
    if got != want:
        fails.append("%s: got %r want %r" % (label, got, want))
    else:
        print("  OK   %s" % label)

# --- age parsing: death registers mix units -------------------------------
check("age '23 jaar'", age_to_years("23 jaar"), 23)
check("age '3 maanden' -> 0 (infant)", age_to_years("3 maanden"), 0)
check("age '11 dagen' -> 0", age_to_years("11 dagen"), 0)
check("age bare '45'", age_to_years("45"), 45)
check("age empty", age_to_years(""), None)

# --- role resolution -------------------------------------------------------
check("GROOM_FTHR by position", canonical_role("GROOM_FTHR", "", "bsh"), "groom_father")
check("PR in a birth register", canonical_role("PR", "", "bsg"), "child")
check("PR in a death register", canonical_role("PR", "", "bso"), "deceased")
check("PR in a population register", canonical_role("PR", "", "bev"), "registered")
check("tall file, role from RELATIONTYPE", canonical_role("PR", "other:Verkoper", "not"), "seller")
check("WITNESS_3", canonical_role("WITNESS_3", "", "bsh"), "witness")
check("unknown relation falls through", canonical_role("PR", "other:Schuldeiser", "not"), "other")

# --- a realistic marriage row ---------------------------------------------
r = row(
  GROOM_NAME_GN="Sietse", GROOM_NAME_SPRE="de", GROOM_NAME_SURN="Vries",
  GROOM_AGE="23 jaar", GROOM_BIR_PLACE="Stiens",
  BRIDE_NAME_GN="Antje", BRIDE_NAME_SURN="Bakker", BRIDE_AGE="21 jaar",
  GROOM_FTHR_NAME_GN="Jan", GROOM_FTHR_NAME_SPRE="de", GROOM_FTHR_NAME_SURN="Vries",
  BRIDE_FTHR_NAME_GN="Klaas", BRIDE_FTHR_NAME_SURN="Bakker",
)
prefixes = ["GROOM_FTHR", "BRIDE_FTHR", "GROOM", "BRIDE"]
doc = transform(r, "frl", "bsh", prefixes)

check("four people found", len(doc["persons"]), 4)
check("groom surname phonetic", doc.get("s_groom"), ["fris"])
check("groom given phonetic", doc.get("g_groom"), ["sits"])
check("groom's father given phonetic", doc.get("g_groom_father"), ["jan"])
check("bride given phonetic", doc.get("g_bride"), ["anti"])
check("bride's father is a separate role", doc.get("g_bride_father"), ["klas"])
check("groom birth year = 1930 - 23", doc.get("by_groom"), 1907)
check("bride birth year", doc.get("by_bride"), 1909)
check("roles present", doc["roles"], ["bride", "bride_father", "groom", "groom_father"])
check("display names kept", doc["names"], "Jan de Vries Klaas Bakker Sietse de Vries Antje Bakker")

# The binding that matters: Jan is the father, NOT the groom.
check("Jan is not indexed as the groom's given name", "jan" in (doc.get("g_groom") or []), False)

# --- spelling variant must produce the same keys ---------------------------
r2 = row(
  GROOM_NAME_GN="Sytse", GROOM_NAME_SPRE="De", GROOM_NAME_SURN="Vries", GROOM_AGE="23 jaar",
  BRIDE_NAME_GN="Antie", BRIDE_NAME_SURN="Bakker", BRIDE_AGE="21 jaar",
  GROOM_FTHR_NAME_GN="Jan", GROOM_FTHR_NAME_SURN="Vries",
)
doc2 = transform(r2, "frl", "bsh", ["GROOM_FTHR", "GROOM", "BRIDE"])
check("Sytse keys same as Sietse", doc2.get("g_groom"), doc.get("g_groom"))
check("Antie keys same as Antje", doc2.get("g_bride"), doc.get("g_bride"))
check("De Vries keys same as de Vries", doc2.get("s_groom"), doc.get("s_groom"))

# --- a tall notarial row ---------------------------------------------------
r3 = row(EVENT_TYPE="Notarieel", PR_NAME_GN="Douwe", PR_NAME_SURN="Hoekstra",
         PR_RELATIONTYPE="other:Verkoper")
doc3 = transform(r3, "arg", "not", ["PR"])
check("notarial seller role", doc3["roles"], ["seller"])
check("a seller gets no filter fields of their own", [k for k in doc3 if k.endswith("_seller")], [])
check("but is still found by name", "hukstra" in doc3["names_p"], True)
check("raw role preserved for display", doc3["persons"][0]["r"], "other:Verkoper")

# --- degenerate input ------------------------------------------------------
check("row with no guid", transform(row(SOURCE_RECORD_GUID=""), "x", "bsg", ["PR"]), None)
check("row with no names", transform(row(), "x", "bsg", ["PR"]), None)

check("no duplicate filterable fields", len(filterable_attributes()), len(set(filterable_attributes())))
print("\n  filterable fields: %d" % len(filterable_attributes()))

# --- regression guards ----------------------------------------------------
# Both of these were dropped once already and nothing failed, because the tests
# did not cover them. The age fallback matters because GROOM_BIR_YEAR is filled
# 0.1% of the time and GROOM_AGE 98.5%.
r_age = row(GROOM_NAME_GN="Klaas", GROOM_NAME_SURN="Postma", GROOM_AGE="30 jaar",
            BRIDE_NAME_GN="Aaltje", BRIDE_NAME_SURN="Bos", BRIDE_AGE="28 jaar")
d_age = transform(r_age, "frl", "bsh", ["GROOM", "BRIDE"])
check("birth year derived from age alone", d_age.get("by_groom"), 1900)
check("recorded birth year still wins", transform(
    row(PR_NAME_GN="Jan", PR_NAME_SURN="Bos", PR_BIR_YEAR="1884", PR_AGE="10 jaar"),
    "frl", "bsg", ["PR"]).get("by_child"), 1884)
check("infant in months does not shift the year", transform(
    row(PR_NAME_GN="Jan", PR_NAME_SURN="Bos", PR_AGE="3 maanden"),
    "frl", "bso", ["PR"]).get("by_deceased"), 1930)

# Pre-1811 people are identified by patronymic, not surname.
d_patr = transform(row(PR_NAME_GN="Sietse", PR_NAME_PATR="Douwes", PR_NAME_SURN=""),
                   "frl", "dtb_d", ["PR"])
check("patronymic keyed with the given name",
      sorted(d_patr.get("g_child") or []), sorted(["sits", "doufes"]))

# --- index settings: one definition, and it matches the documents ------------
from schema import index_settings, searchable_attributes, filterable_attributes

settings = index_settings()

# Every searchable and filterable attribute must be a field the transform can
# actually emit. Four of six searchable attributes once referred to fields that
# appeared in zero of 15.4M documents, which made names unsearchable entirely.
emitted = set(doc) | {"g_" + r for r in __import__("schema").ROLES}                    | {"s_" + r for r in __import__("schema").ROLES}                    | {"by_" + r for r in __import__("schema").DATED_ROLES}
for attr in settings["searchableAttributes"]:
    check("searchable %-14s is a real field" % attr, attr in emitted, True)
unknown = [a for a in settings["filterableAttributes"] if a not in emitted]
check("no filterable attribute is a phantom field", unknown, [])

# The trim measured at -26% must stay trimmed.
check("duplicate name fields not searchable",
      [a for a in settings["searchableAttributes"] if a.startswith("person_")], [])
check("given_p/surnames_p not filterable",
      [a for a in settings["filterableAttributes"] if a in ("given_p", "surnames_p")], [])
check("proximityPrecision is byAttribute", settings["proximityPrecision"], "byAttribute")
check("facet search off", settings["facetSearch"], False)
check("prefix search off", settings["prefixSearch"], "disabled")

# Every filter field costs index size whether or not anything filters on it;
# 16 of 46 once did nothing. Each must appear in the search API's filters, or
# be reserved here with a reason.
RESERVED_FILTERS = {
    # Birth year, derived from age: designed and verified ("de Vries born
    # after 1899"), not yet exposed. Re-adding it later costs a full reindex.
    "by_" + r for r in __import__("schema").DATED_ROLES
}
import re as _re
search_src = open("routes/search.py", encoding="utf-8").read()
unused = [f for f in settings["filterableAttributes"]
          if f not in RESERVED_FILTERS and not _re.search(r"\b%s\b" % _re.escape(f), search_src)]
check("every filter field is used by search or reserved", unused, [])
check("Dutch stop words present", len(settings["stopWords"]), 13)
check("documents no longer carry the dropped fields",
      [k for k in doc if k in ("person_names", "person_phonetics", "given_p", "surnames_p")], [])

# config.py and ingest.py must not carry their own copies again.
import re as _re
for path in ("config.py", "ingest.py"):
    body = open(path, encoding="utf-8").read()
    inline = _re.search(r'update_settings\(\s*\{', body)
    check("%s has no inline settings dict" % path, inline, None)

# --- settings that rebuild the index wait for an explicit command ----------
import copy as _copy
import schema as _schema

class FakeIndex:
    def __init__(self, live, docs):
        self.live, self.docs, self.updates = _copy.deepcopy(live), docs, []
    def get_settings(self):
        return _copy.deepcopy(self.live)
    def get_stats(self):
        return {"numberOfDocuments": self.docs}
    def update_settings(self, body):
        self.updates.append(body); self.live.update(_copy.deepcopy(body))

def as_meili_returns(desired):
    # Meilisearch reorders sets and fills in keys schema.py never sets.
    live = _copy.deepcopy(desired)
    live["filterableAttributes"] = sorted(live["filterableAttributes"], reverse=True)
    live["stopWords"] = sorted(live["stopWords"], reverse=True)
    live["typoTolerance"] = dict(live["typoTolerance"], disableOnWords=[], disableOnAttributes=[])
    live.setdefault("facetSearch", True)
    live.setdefault("prefixSearch", "indexingTime")
    live["displayedAttributes"] = ["*"]
    return live

matching = as_meili_returns(index_settings())
idx = FakeIndex(matching, 35_000_000)
check("a matching index is left alone", _schema.apply_index_settings(idx), "unchanged")
check("and receives no update", idx.updates, [])

changed = dict(matching, filterableAttributes=["archive"], pagination={"maxTotalHits": 50})
idx = FakeIndex(changed, 35_000_000)
check("a rebuilding change to a populated index is held", _schema.apply_index_settings(idx), "held")
check("but query-time settings still apply", idx.updates, [{"pagination": {"maxTotalHits": 1000}}])
check("the filterable change did not reach the index", idx.live["filterableAttributes"], ["archive"])

idx = FakeIndex(changed, 35_000_000)
check("--reindex applies it", _schema.apply_index_settings(idx, allow_reindex=True), "applied")
check("in full", idx.live["filterableAttributes"], index_settings()["filterableAttributes"])

check("prefix search is off", index_settings()["prefixSearch"], "disabled")
still_on = dict(matching, prefixSearch="indexingTime")
idx = FakeIndex(still_on, 35_000_000)
check("turning prefix search off on a populated index is held", _schema.apply_index_settings(idx), "held")
check("and nothing is sent", idx.updates, [])
idx = FakeIndex(still_on, 35_000_000)
check("--reindex turns it off", _schema.apply_index_settings(idx, allow_reindex=True), "applied")
check("on the index", idx.live["prefixSearch"], "disabled")
# A harvester still running the schema from before this setting existed must
# not turn it back on: it names no prefixSearch, so it has nothing to compare.
older = {k: v for k, v in index_settings().items() if k != "prefixSearch"}
check("an older schema sees no difference once it is off", _schema.settings_diff(matching, older), {})

idx = FakeIndex({"filterableAttributes": []}, 0)
check("an empty index gets everything at once", _schema.apply_index_settings(idx), "applied")

if fails:
    print("\nFAILURES:")
    for f in fails: print("  -", f)
    raise SystemExit(1)
print("\nALL SCHEMA TESTS PASSED")
