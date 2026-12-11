# merge() leaves touching intervals separate

The docstring of `intervals.merge` says overlapping **or touching** closed intervals are
merged, but `merge([(1, 2), (2, 3)])` returns `[(1, 2), (2, 3)]`. Expected `[(1, 3)]`.
