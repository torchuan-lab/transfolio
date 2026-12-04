# Python sorting techniques

Python sorts lists in place with the list method, and produces a new list with the built-in sorting function. Key functions can extract the field used for comparison.
For a stable multi-field sort, order by the secondary field first and by the primary field second. Equal values in the second pass keep the order established by the first pass.
Use item getters for tuple positions and attribute getters for records. Decorate-sort-undecorate is useful when the key needs a tie breaker, such as the original input position.
Sort keys need compatible comparison behavior. Handle None and NaN before sorting. Locale-aware text collation calls for an explicit locale transformation.

```python
measurements = [('west', 7), ('east', 5), ('west', 3)]
measurements.sort(key=lambda row: row[1])
measurements.sort(key=lambda row: row[0])
assert measurements == [('east', 5), ('west', 3), ('west', 7)]
```
