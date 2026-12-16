# kindle-text

Pull plain text out of DRM-free Kindle ebooks: `.mobi`, `.azw`, `.azw3` (KF8) and `.prc`.

One file, standard library only, no Calibre. Useful when you want the words of
your own library for search, analysis or reading in another tool.

```
python kindle_text.py book.azw3                 # text to stdout
python kindle_text.py book.azw3 -o book.txt     # text to a file
python kindle_text.py ~/Books -o ~/Books-text   # every book in a folder
```

Or from Python:

```python
from kindle_text import extract_file
text = extract_file("book.azw3")
```

## What it reads

- PalmDOC-compressed and uncompressed books.
- Combination files that hold both a MOBI and a KF8 section: it takes whichever
  section has more text.
- UTF-8 and CP1252 books. HTML is reduced to paragraphs.

## What it refuses

- **DRM-protected books.** It checks the encryption field and skips the book
  with a message. It does not remove DRM and never will.
- HUFF/CDIC-compressed books, an older Amazon compression this tool does not implement.
- KFX files, which are a different format altogether.

In a folder run, refused books are reported on stderr and the rest still convert.

## Tests

```
python test_kindle_text.py
```

The tests build small synthetic MOBI files in memory, so the repo contains no book text.

## License

MIT
