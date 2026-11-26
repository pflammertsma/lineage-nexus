# -*- coding: utf-8 -*-
"""
Turns one Open Archieven export row into a search document.

The shape is driven by what genealogical search actually asks, measured against
the corpus rather than assumed:

  * **Roles get their own fields.** "A de Vries whose father was Jan" only works
    if the surname and the father's given name are bound to different people.
    An array of persons cannot express that — filtering it matches any element
    independently, so a record where Jan de Vries is the *groom* satisfies both
    halves. Tested: the array form returned 3 false positives on exactly that
    query, the per-role form returned none.

  * **Filter values are phonetic keys, not raw names.** An exact search for
    "Antje" reaches 56% of that name's pre-1811 records; "Trijntje" 37%. See
    phonetics.py for the measurements behind the rules.

  * **Birth years are derived from age.** `GROOM_BIR_YEAR` is filled 0.1% of the
    time; `GROOM_AGE` 98.5%, uniformly "N jaar". `EVENT_YEAR - AGE` is therefore
    the only usable source, accurate to a year either way.

The exports come in two structural shapes. Wide files (bsg, bsh, bso, dtb_*)
carry fixed named column slots and one row per record, so the role is given by
position. Tall files (bev, not) carry 44 columns and one person per row, many
rows to a record, so the role is given by RELATIONTYPE. Both are handled here.
"""
import re

from phonetics import phonetic, phonetic_all

# Column prefix -> canonical role. Position is more reliable than RELATIONTYPE
# in the wide files, where it is often blank.
PREFIX_ROLES = {
    "GROOM": "groom",
    "GROOM_FTHR": "groom_father",
    "GROOM_MTHR": "groom_mother",
    "BRIDE": "bride",
    "BRIDE_FTHR": "bride_father",
    "BRIDE_MTHR": "bride_mother",
    "PR_FTHR": "father",
    "PR_MTHR": "mother",
    "SPOUSE": "partner",
    "PREV_HUSB": "partner",
    "PREV_WIFE": "partner",
    "OTHER": "other",
}

# What the principal slot (PR) means depends on the register it came from.
PR_ROLE_BY_KIND = {
    "bsg": "child",
    "dtb_d": "child",
    "bso": "deceased",
    "dtb_b": "deceased",
    "bev": "registered",
}

# RELATIONTYPE -> canonical role, for the tall files where every person sits in
# the PR slot and only this column distinguishes them. Values measured in the
# corpus; anything unlisted falls through to "other" but keeps its raw label.
RELATION_ROLES = {
    "kind": "child", "dopeling": "child",
    "vader": "father", "moeder": "mother",
    "bruidegom": "groom", "bruid": "bride",
    "vader van de bruid": "bride_father", "moeder van de bruid": "bride_mother",
    "vader van de bruidegom": "groom_father", "moeder van de bruidegom": "groom_mother",
    "getuige": "witness",
    "overledene": "deceased",
    "geregistreerde": "registered",
    "relatie": "partner", "partner": "partner",
    "verkoper": "seller", "koper": "buyer",
}

# Every role that gets its own given-name and surname filter fields: the ones
# the search API filters on (routes/search.py). Witness, seller, buyer,
# registered and other used to have them too, and nothing filtered on them;
# dropping them was most of a measured 15% off the index. Those people's names
# stay fully searchable through `names` / `names_p`, and their role through
# `roles`. Adding a role back here means a full reindex.
ROLES = [
    "child", "father", "mother",
    "groom", "bride",
    "groom_father", "groom_mother", "bride_father", "bride_mother",
    "deceased", "partner",
]

# Roles whose age is recorded, and so whose birth year can be derived.
DATED_ROLES = ("groom", "bride", "child", "deceased", "registered")

_BRACES = re.compile(r"[{}]")
_AGE = re.compile(r"(\d+)\s*(jaar|jaren|maand|maanden|week|weken|dag|dagen)?", re.I)


def _clean(value):
    return (value or "").strip()


def role_prefixes(fieldnames):
    """Every column prefix in this file that names a person, longest first."""
    suffixes = ("_NAME_GN", "_NAME_SURN", "_NAME_PATR", "_NAME_SPRE", "_NAME")
    found = set()
    for column in fieldnames or []:
        for suffix in suffixes:
            if column.endswith(suffix):
                prefix = column[: -len(suffix)]
                if prefix:
                    found.add(prefix)
                break
    return sorted(found, key=lambda p: (-len(p), p))


def canonical_role(prefix, relationtype, kind):
    """The role slug for one person, from column position then RELATIONTYPE."""
    rel = _clean(relationtype).lower()
    rel = rel.split("other:")[-1].strip()

    if prefix.startswith("WITNESS"):
        return "witness"
    if prefix in PREFIX_ROLES:
        return PREFIX_ROLES[prefix]
    if prefix == "PR":
        # Tall files put everyone in PR, so the relation column decides.
        if rel in RELATION_ROLES:
            return RELATION_ROLES[rel]
        return PR_ROLE_BY_KIND.get(kind, "other")
    if rel in RELATION_ROLES:
        return RELATION_ROLES[rel]
    return "other"


def age_to_years(value):
    """
    Age in whole years, or 0 for an infant recorded in months, weeks or days.

    Death registers use mixed units — 15,674 "N jaar" against 1,732 "N maanden",
    617 "N weken" and 565 "N dagen" per 20,000 rows. Treating "3 maanden" as
    three years would put a birth year three years before the child existed.
    """
    text = _clean(value)
    if not text:
        return None
    match = _AGE.search(text)
    if not match:
        return None
    number = int(match.group(1))
    unit = (match.group(2) or "jaar").lower()
    if unit.startswith("jaar") or unit.startswith("jaren"):
        return number
    return 0


def person_from(row, prefix):
    """Name parts for one person slot, or None if the slot is empty."""
    given = _clean(row.get(prefix + "_NAME_GN"))
    patronym = _clean(row.get(prefix + "_NAME_PATR"))
    infix = _clean(row.get(prefix + "_NAME_SPRE"))
    surname = _clean(row.get(prefix + "_NAME_SURN"))

    display = " ".join(p for p in (given, patronym, infix, surname) if p)
    if not display:
        display = _clean(row.get(prefix + "_NAME"))
        if not display:
            return None
        # Only a combined field: treat the last token as the surname.
        parts = display.split()
        given = given or " ".join(parts[:-1])
        surname = surname or parts[-1]

    return {
        "n": display,
        "g": given,
        "s": surname,
        "p": patronym,
    }


def transform(row, archive, kind, prefixes, institution_default=""):
    """One row to one document, or None when it names nobody."""
    guid = _BRACES.sub("", _clean(row.get("SOURCE_RECORD_GUID")))
    if not guid:
        return None

    persons = []
    for prefix in prefixes:
        parts = person_from(row, prefix)
        if not parts:
            continue
        role = canonical_role(prefix, row.get(prefix + "_RELATIONTYPE"), kind)
        raw_role = _clean(row.get(prefix + "_RELATIONTYPE")) or role
        age = age_to_years(row.get(prefix + "_AGE"))
        birth_year = _clean(row.get(prefix + "_BIR_YEAR"))
        persons.append({
            "n": parts["n"], "g": parts["g"], "s": parts["s"], "p": parts["p"],
            "r": raw_role, "role": role,
            "age": age,
            "bir_year": int(birth_year) if birth_year.isdigit() else None,
            "bir_place": _clean(row.get(prefix + "_BIR_PLACE")),
        })

    if not persons:
        return None

    year_raw = _clean(row.get("EVENT_YEAR")) or _clean(row.get("SOURCE_DATE_YEAR"))
    event_year = int(year_raw) if year_raw.isdigit() else 0
    month_raw = _clean(row.get("EVENT_MONTH"))
    day_raw = _clean(row.get("EVENT_DAY"))
    date_min_num, date_max_num = parse_date_bounds(year_raw, month_raw, day_raw)

    doc = {
        "id": ("%s_%s" % (archive, guid)).replace("-", "_"),
        "archive": archive,
        "kind": kind,
        "guid": guid,
        "url": "https://www.openarchieven.nl/%s:%s" % (archive, guid),
        "institution": _clean(row.get("SOURCEREFERENCE_INSTITUTIONNAME")) or institution_default,
        "last_changed": _clean(row.get("SOURCE_LASTCHANGEDATE")),
        "event_type": _clean(row.get("EVENT_TYPE")) or _clean(row.get("SOURCE_TYPE")),
        "event_year": event_year,
        "event_date": "-".join(p for p in (year_raw, month_raw, day_raw) if p),
        "date_min_num": date_min_num,
        "date_max_num": date_max_num,
        "event_place": _clean(row.get("EVENT_PLACE")) or _clean(row.get("SOURCE_PLACE")),
        "persons": persons,
    }
    rebuild_search_fields(doc)
    return doc


MONTH_DAYS = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def is_leap_year(year: int) -> bool:
    return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)


def parse_date_bounds(year_str, month_str, day_str):
    """Derives integer YYYYMMDD min/max bounds for a record date interval."""
    if not year_str or not year_str.isdigit():
        return None, None
    y = int(year_str)
    if y <= 0:
        return None, None

    m = int(month_str) if month_str and month_str.isdigit() else 0
    d = int(day_str) if day_str and day_str.isdigit() else 0

    if 1 <= m <= 12:
        if 1 <= d <= 31:
            num = y * 10000 + m * 100 + d
            return num, num
        else:
            min_num = y * 10000 + m * 100 + 1
            max_day = 29 if (m == 2 and is_leap_year(y)) else MONTH_DAYS[m]
            max_num = y * 10000 + m * 100 + max_day
            return min_num, max_num
    else:
        min_num = y * 10000 + 101
        max_num = y * 10000 + 1231
        return min_num, max_num


def rebuild_search_fields(doc):
    """Derives everything searchable or filterable from doc['persons']."""
    names, phon, surnames_p, given_p, roles = [], [], [], [], []
    per_role_given, per_role_surname, per_role_birth = {}, {}, {}

    for p in doc["persons"]:
        role = p["role"]
        roles.append(role)
        names.append(p["n"])
        p_phon = phonetic_all(p["n"])
        phon.extend(p_phon)


        # The patronymic belongs with the given name: before 1811 most people
        # have no surname at all, and the patronymic is what identifies them.
        # 80,000 pre-1811 baptisms carry 133 distinct surnames; dropping the
        # patronymic here makes that era close to unsearchable.
        given_keys = phonetic_all(p["g"]) + phonetic_all(p.get("p") or "")
        if given_keys:
            given_p.extend(given_keys)
            per_role_given.setdefault(role, []).extend(given_keys)
        if p["s"]:
            surnames_p.extend(phonetic_all(p["s"]))
            per_role_surname.setdefault(role, []).extend(phonetic_all(p["s"]))

        # Birth year: the recorded one when present, otherwise event year minus
        # age. The recorded field is filled 0.1% of the time and age 98.5%, so
        # without this fallback `by_*` is absent from almost every record and
        # birth-year filtering silently does nothing.
        year = p.get("bir_year")
        if year is None and p.get("age") is not None and doc.get("event_year"):
            year = doc["event_year"] - p["age"]
        if year:
            per_role_birth.setdefault(role, []).append(year)

    # person_names / person_phonetics were added so a phrase could not span two
    # people. Tested on exactly that case — the phrase "Boekesteijn Pietertje",
    # which straddles two persons in one record — and they returned the same 4
    # hits as `names`. They cost 17% of the index and delivered nothing.
    #
    # given_p / surnames_p were the union of g_* / s_*, a further 9%. Nothing
    # queried them: role-agnostic *search* is served by names_p, and no caller
    # filtered role-agnostically. Reinstating either means a reindex, so do it
    # only when a query actually needs it.
    doc["names"] = " ".join(names)
    doc["names_p"] = sorted(set(phon))
    doc["roles"] = sorted(set(roles))

    for role in ROLES:
        if per_role_given.get(role):
            doc["g_" + role] = sorted(set(per_role_given[role]))
        if per_role_surname.get(role):
            doc["s_" + role] = sorted(set(per_role_surname[role]))
    for role in DATED_ROLES:
        years = per_role_birth.get(role)
        if years:
            doc["by_" + role] = min(years)


# Dutch tussenvoegsels. They are the highest-frequency tokens in the corpus
# (van 1,446, der 468, de 417 per 5,914 sampled names) and carry no
# distinguishing information. The phonetic keys already drop them; this keeps
# them out of the display field's inverted index too.
STOP_WORDS = ["aan", "de", "den", "der", "een", "het", "in", "op", "te", "ten",
              "ter", "uit", "van"]


def filterable_attributes():
    """Every field the API may filter on."""
    # event_date is not here: it is displayed, never filtered (dates filter on
    # date_min_num / date_max_num).
    fields = ["archive", "kind", "event_type", "event_year",
              "date_min_num", "date_max_num", "event_place", "roles"]
    fields += ["g_" + r for r in ROLES]
    fields += ["s_" + r for r in ROLES]
    fields += ["by_" + r for r in DATED_ROLES]
    return fields


def searchable_attributes():
    """Ordered: a name match must outrank a place match on the same term."""
    return ["names", "names_p", "event_place", "event_type"]


def index_settings():
    """
    The one definition of how this index is configured.

    It lived in two places — `config.py` applied a set on every gateway start and
    `ingest.py` applied a different set on every harvest — so the last writer won
    and the loser announced success anyway. `config.py` logged "Configured
    proximityPrecision: 'byAttribute' successfully" while the live value read
    `byWord`, because the harvester had replaced the whole settings object.

    The sizes quoted below were measured over the same 150,000 documents indexed
    five times, changing one setting at a time.
    """
    return {
        "searchableAttributes": searchable_attributes(),
        "filterableAttributes": filterable_attributes(),
        "sortableAttributes": ["event_year"],
        "rankingRules": ["words", "typo", "proximity", "attribute", "sort",
                         "exactness"],
        # 9% of index size. Word-level proximity buys nothing here: names are
        # already partitioned into per-role fields, so proximity *within* an
        # attribute is the only kind that could matter, and this records it at
        # attribute granularity rather than per word.
        "proximityPrecision": "byAttribute",
        "stopWords": STOP_WORDS,
        # The phonetic keys fold the systematic spelling variation, so typo
        # tolerance only has to cover genuine slips.
        "typoTolerance": {
            "enabled": True,
            "minWordSizeForTypos": {"oneTypo": 5, "twoTypos": 9},
        },
        "pagination": {"maxTotalHits": 1000},
        # Nothing searches within facet values; the archive and record-type
        # breakdowns use plain facet counts, which this does not affect. -3%.
        "facetSearch": False,
        # The last word of a query no longer matches longer words it begins:
        # "Lammerts" stops finding "Lammertsma", "Ven" stops finding "Venema".
        # Those are different families and people, so it was mostly noise;
        # spelling variation is what the phonetic keys are for, and search is
        # submitted, not typed ahead. The reason to do it: building the prefix
        # databases was 80-88% of every indexing batch on the full index, for
        # 5% of its size (TODO.md A2j).
        "prefixSearch": "disabled",
    }


# Settings whose change makes Meilisearch rebuild the index from every stored
# document. On the full corpus that is a day or more of engine time, and the
# database grows while it runs, so it must never happen as a side effect of a
# deploy. The rest (ranking, typo rules, pagination) apply at query time.
REINDEXING_SETTINGS = ("searchableAttributes", "filterableAttributes", "sortableAttributes",
                       "stopWords", "proximityPrecision", "facetSearch", "prefixSearch")
_UNORDERED = ("filterableAttributes", "sortableAttributes", "stopWords")

# Meilisearch's values for settings left unset, so a setting schema.py does not
# name compares equal to an index that never had it.
_DEFAULTS = {"facetSearch": True, "prefixSearch": "indexingTime"}


def settings_diff(live, desired):
    """{setting: (live, desired)} for every setting in `desired` the index differs on."""
    diff = {}
    for key, want in desired.items():
        have = live.get(key, _DEFAULTS.get(key))
        if key in _UNORDERED:
            same = sorted(have or []) == sorted(want or [])
        elif isinstance(want, dict):
            # Compare only what schema.py sets; Meilisearch returns more keys.
            same = isinstance(have, dict) and all(have.get(k) == v for k, v in want.items())
        else:
            same = have == want
        if not same:
            diff[key] = (have, want)
    return diff


def apply_index_settings(index, allow_reindex=False, log=None):
    """
    Brings the index in line with index_settings(), except that a change which
    would rebuild a populated index waits for allow_reindex. Returns
    "unchanged", "applied" or "held", and logs which settings differ.

    Every process that touches the index calls this on start: the gateway, the
    harvester and each ingest. Before this guard, editing schema.py and then
    deploying anything at all started a full rebuild.
    """
    import logging
    log = log or logging.getLogger("schema")
    desired = index_settings()
    diff = settings_diff(index.get_settings(), desired)
    if not diff:
        return "unchanged"
    reindexing = sorted(k for k in diff if k in REINDEXING_SETTINGS)
    stats = index.get_stats()
    count = getattr(stats, "number_of_documents", None)
    if count is None and isinstance(stats, dict):
        count = stats.get("numberOfDocuments", 0)
    populated = (count or 0) > 0
    if reindexing and populated and not allow_reindex:
        log.warning(
            "Index settings differ from schema.py in %s, which would rebuild all "
            "documents; not applied. Apply deliberately, while nothing is harvesting "
            "and the disk has room: python apply_index_settings.py --reindex",
            ", ".join(reindexing))
        cheap = {k: desired[k] for k in diff if k not in REINDEXING_SETTINGS}
        if cheap:
            index.update_settings(cheap)
            log.info("Applied query-time settings: %s", ", ".join(sorted(cheap)))
        return "held"
    index.update_settings(desired)
    log.info("Applied index settings from schema.py: %s", ", ".join(sorted(diff)))
    return "applied"
