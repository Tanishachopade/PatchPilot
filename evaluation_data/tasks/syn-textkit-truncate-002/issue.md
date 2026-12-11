# truncate() result is longer than `width`

`textkit.trunc.truncate("abcdefghij", 8)` returns `"abcdefgh..."` (11 characters).
The docstring says the result is at most `width` characters, so I expected `"abcde..."`.
