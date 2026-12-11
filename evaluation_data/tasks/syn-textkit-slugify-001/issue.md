# slugify produces double and trailing hyphens

`textkit.slug.slugify("Hello,  World!")` returns `"hello---world-"`, but the docstring
says runs of other characters become a single separator and that leading and trailing
separators are removed. I expected `"hello-world"`.

The same happens with a custom separator: `slugify("a -- b", "_")` gives `"a____b"`
instead of `"a_b"`.
