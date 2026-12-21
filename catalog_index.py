"""One in-memory view of a committed SQLite catalog and its search facets."""

from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

from catalog_text import duplicate_key, fold_text


CATALOG_QUERY = """
    SELECT b.id, b.title, b.author, b.primary_category, b.sub_category, b.tier,
           b.formats, b.size_mb, b.nodes, b.tags, b.rel_path,
           COALESCE(a.starred, 0) as starred, COALESCE(a.reading_status, '') as reading_status,
           COALESCE(a.custom_tags, '') as custom_tags, COALESCE(a.excluded_tags, '') as excluded_tags,
           COALESCE(a.notes, '') as notes
    FROM books b
    LEFT JOIN book_annotations a ON a.rel_path = COALESCE(
        (SELECT scoped.rel_path FROM book_annotations scoped
         WHERE scoped.rel_path = b.nodes || '::' || b.rel_path AND b.nodes != 'HDD'),
        b.rel_path
    )
"""
_EMPTY = frozenset()


def _tags(value: str) -> list[str]:
    return [tag.strip() for tag in (value or "").split(",") if tag.strip()]


class CatalogIndex:
    def __init__(self, rows):
        self.books = []
        self.haystacks = []
        self.title_keys = []
        self.by_edition = defaultdict(list)
        self.facets = defaultdict(set)
        self.tag_counts = Counter()
        self.node_counts = Counter()
        self.status_counts = Counter()
        self.format_counts = Counter()
        self.total_mb = 0.0
        self.tier1_count = 0
        self._md_matches = None
        categories = {}

        for i, row in enumerate(rows):
            item = {
                "id": row["id"],
                "title": row["title"] or "",
                "primary_category": row["primary_category"] or "",
                "sub_category": row["sub_category"] or "",
                "tier": row["tier"] or 2,
                "format": (row["formats"] or "").lower(),
                "size_mb": float(row["size_mb"] or 0.0),
                "node": row["nodes"] or "HDD",
                "tags": _tags(row["tags"]),
                "rel_path": row["rel_path"] or "",
                "starred": bool(row["starred"]),
                "reading_status": row["reading_status"] or "",
                "custom_tags": _tags(row["custom_tags"]),
                "excluded_tags": _tags(row["excluded_tags"]),
                "notes": row["notes"] or "",
            }
            self.books.append(item)
            # Include the structured author as well as the original title/path and annotations.
            self.haystacks.append(" ".join(fold_text(text) for text in (
                item["title"], row["author"] or "", item["rel_path"], row["tags"] or "", item["notes"],
            )))
            fingerprint = duplicate_key(item["title"], row["author"] or "")
            self.title_keys.append(fingerprint[0])
            if fingerprint[0]:
                self.by_edition[fingerprint].append(i)
            category = item["primary_category"] or "未分类"
            sub_category = item["sub_category"]
            fmt = item["format"] or "其他"
            reading_status = item["reading_status"]
            for key, value in (("node", item["node"]), ("category", category),
                               ("sub_category", sub_category), ("format", fmt),
                               ("reading_status", reading_status), ("starred", item["starred"]),
                               ("untagged", not item["tags"])):
                self.facets[key, value].add(i)
            for tag in item["tags"]:
                self.facets["tag", fold_text(tag)].add(i)
            self.tag_counts.update(item["tags"])
            self.node_counts[item["node"]] += 1
            self.format_counts[fmt] += 1
            self.total_mb += item["size_mb"]
            self.tier1_count += item["tier"] == 1
            if reading_status:
                self.status_counts[reading_status] += 1
                if reading_status in {"want", "reading"}:
                    self.facets["reading_status", "active"].add(i)

            info = categories.setdefault(category, {"count": 0, "size_mb": 0.0, "subs": Counter()})
            info["count"] += 1
            info["size_mb"] += item["size_mb"]
            if sub_category:
                info["subs"][sub_category] += 1

        self.categories = [{
            "name": category,
            "count": info["count"],
            "size_gb": round(info["size_mb"] / 1024.0, 2),
            "subs": [{"name": sub, "count": count} for sub, count in sorted(info["subs"].items())],
        } for category, info in sorted(categories.items(), key=lambda entry: -entry[1]["count"])]
        self.formats = [{"name": name, "count": count} for name, count in self.format_counts.most_common(15)]
        self.orders = {
            "title_asc": self._order(lambda item: item["title"]),
            "size_asc": self._order(lambda item: (item["size_mb"], item["title"])),
            "size_desc": self._order(lambda item: (-item["size_mb"], item["title"])),
            "id_desc": self._order(lambda item: -item["id"]),
            "category_asc": self._order(lambda item: (item["primary_category"], item["sub_category"], item["title"])),
        }
        self.find = lru_cache(maxsize=64)(self._find)

    def _order(self, key):
        return tuple(sorted(range(len(self.books)), key=lambda i: key(self.books[i])))

    def md_matches(self, md_map):
        cached = self._md_matches
        if cached is not None and cached[0] is md_map:
            return cached[1], cached[2]
        paths = {i: md_map[key] for i, key in enumerate(self.title_keys) if key in md_map}
        indices = frozenset(paths)
        self._md_matches = md_map, paths, indices
        return paths, indices

    def _find(self, sort_by, facets, include_tags, exclude_tags, tag_mode, positive, negative, md_indices):
        order = self.orders.get(sort_by, self.orders["title_asc"])
        required = [self.facets.get(facet, _EMPTY) for facet in facets]
        if md_indices is not None:
            required.append(md_indices)
        includes = [self.facets.get(("tag", tag), _EMPTY) for tag in include_tags]
        if includes:
            required.extend([set().union(*includes)] if tag_mode == "or" else includes)
        excluded = set().union(*(self.facets.get(("tag", tag), _EMPTY) for tag in exclude_tags))
        if not required and not excluded and not positive and not negative:
            return order, self.total_mb
        candidates = None
        if required:
            required.sort(key=len)
            candidates = required[0].intersection(*required[1:])
            if not candidates:
                return (), 0.0
        matches = []
        total_mb = 0.0
        for i in order:
            if (candidates is not None and i not in candidates) or i in excluded:
                continue
            haystack = self.haystacks[i]
            if positive and any(token not in haystack for token in positive):
                continue
            if negative and any(token in haystack for token in negative):
                continue
            matches.append(i)
            total_mb += self.books[i]["size_mb"]
        return tuple(matches), total_mb

    def edition_items(self, title, author=""):
        """Bibliographic matches are candidates for review, independent of file format."""
        return [self.books[i] for i in self.by_edition.get(duplicate_key(title, author), ())]
