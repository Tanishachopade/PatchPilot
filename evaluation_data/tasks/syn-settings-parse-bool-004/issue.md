# parse_bool("True") raises ValueError

Setting `DEBUG=True` in my environment file fails:

```
ValueError: not a boolean: 'True'
```

The docstring of `settings.values.parse_bool` says any case is accepted and surrounding
whitespace is ignored, but `parse_bool("True")`, `parse_bool("NO")` and
`parse_bool(" on ")` all raise.
