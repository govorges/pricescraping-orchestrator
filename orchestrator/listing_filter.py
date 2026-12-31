"""Which listings belong to a product: its include and exclude phrases and its price band.

A copy of ``pricescraping-worker/worker/query.py``, which applies the same rules to listings
read from a page. Listings the orchestrator asks an API for (:mod:`orchestrator.pull`) are
judged here, so a product keeps the same listings whichever way a vendor is searched. A
change to one copy belongs in the other; ``tests/test_listing_filter.py`` mirrors the
worker's ``tests/test_query.py``.
"""

from __future__ import annotations

from orchestrator.schemas import QueryObject


class QueryFilter:
    def __init__(self, query: QueryObject) -> None:
        self.content = query.Content

        inc = query.IncludeSettings
        self.include = list(query.Include)
        self.include_settings = {
            "require_content": inc.require_content,
            "case_sensitive": inc.case_sensitive,
            "operator": inc.operator,
        }
        if self.include_settings["require_content"]:
            self.include.append(self.content)
        if not self.include_settings["case_sensitive"]:
            self.include = [x.lower() for x in self.include]

        exc = query.ExcludeSettings
        self.exclude = list(query.Exclude)
        self.exclude_settings = {
            "case_sensitive": exc.case_sensitive,
            "operator": exc.operator,
        }
        if not self.exclude_settings["case_sensitive"]:
            self.exclude = [x.lower() for x in self.exclude]

        self.minimum_value = query.MinimumValue
        self.maximum_value = query.MaximumValue

    def is_valid_listing(self, check_strings: list[str], price: float) -> bool | str:
        """Return True if the listing passes, else a string explaining the rejection."""
        max_value = price + 1 if self.maximum_value is None else self.maximum_value
        if not (price > self.minimum_value):
            return f"Price {price} not greater than MinimumValue {self.minimum_value}"
        if price > max_value:
            return f"Price {price} greater than MaximumValue {self.maximum_value}"
        total = " ".join(check_strings)
        return self._is_string_valid(total)

    def _is_string_valid(self, check_string: str) -> bool | str:
        include_cs = check_string if self.include_settings["case_sensitive"] else check_string.lower()
        found: list[str] = []
        for phrase in self.include:
            if phrase in include_cs:
                found.append(phrase)
            elif (
                phrase.lower() == self.content.lower()
                and phrase.replace(" ", "") in include_cs.replace(" ", "")
            ):
                found.append(phrase)

        operator = self.include_settings["operator"].lower()
        if operator == "and":
            include_ok = len(found) == len(self.include)
        elif operator == "or":
            include_ok = len(found) > 0
        elif operator == "xor":
            include_ok = len(found) == 1
        else:
            raise ValueError(f"invalid Include operator: {operator}")
        if include_ok is False and len(self.include) != 0:
            return "phrases_not_found: " + str([x for x in self.include if x not in include_cs])

        exclude_cs = check_string if self.exclude_settings["case_sensitive"] else check_string.lower()
        found = [phrase for phrase in self.exclude if phrase in exclude_cs]
        operator = self.exclude_settings["operator"].lower()
        if operator == "and":
            exclude_hit = len(found) == len(self.exclude) and len(self.exclude) > 0
        elif operator == "or":
            exclude_hit = len(found) > 0
        elif operator == "xor":
            exclude_hit = len(found) == 1
        else:
            raise ValueError(f"invalid Exclude operator: {operator}")
        if exclude_hit:
            return "excluded_phrases_found: " + str(found)

        return True
