# -*- coding: utf-8 -*-
"""
Applies schema.py's index settings, including changes that rebuild the index.

Every gateway, harvester and ingest start applies the settings, except the
ones that make Meilisearch reindex every document: those wait for this. A
rebuild of the full corpus takes a day or more and grows the database while it
runs, so run it only while nothing is harvesting and the disk has room.

  python apply_index_settings.py             what would change (changes nothing)
  python apply_index_settings.py --reindex   apply, rebuilding the index

On the host:
  sudo docker exec gateway python apply_index_settings.py
"""
import json
import sys

import schema
from config import INDEX_NAME, meili_client


def main(argv):
    index = meili_client.index(INDEX_NAME)
    diff = schema.settings_diff(index.get_settings(), schema.index_settings())
    if not diff:
        print("The index already matches schema.py.")
        return 0
    for key, (have, want) in sorted(diff.items()):
        rebuild = " (rebuilds the index)" if key in schema.REINDEXING_SETTINGS else ""
        print("%s%s\n  live:   %s\n  schema: %s" % (key, rebuild, json.dumps(have), json.dumps(want)))
    if "--reindex" not in argv:
        print("\nNothing changed. Run with --reindex to apply.")
        return 0
    result = schema.apply_index_settings(index, allow_reindex=True)
    print("\n%s. Follow the rebuild in the admin panel's indexing section." % result.capitalize())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
