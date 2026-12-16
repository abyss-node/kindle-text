# kindle-text

Pull plain text out of DRM-free Kindle ebooks: `.mobi`, `.azw`, `.azw3` (KF8) and `.prc`.

One file, standard library only, no Calibre. Useful when you want the words of
your own library for search, analysis or reading in another tool.

```
python kindle_text.py book.azw3                    # text to stdout
python kindle_text.py book.azw3 -o book.txt        # text to a file
python kindle_text.py ~/Books -o ~/Books-text      # every book in a folder
python kindle_text.py ~/Books -r -o ~/Books-text   # and in its subfolders
```

Or from Python:

```python
from kindle_text import extract_file
text = extract_file("book.azw3")
```

`extract_file` raises `kindle_text.UnsupportedBook` for any book it will not
read (DRM, KFX, no text, a damaged file), and `OSError` if the file cannot be
opened. `extract_text(data)` takes a book's bytes and raises `UnsupportedBook`
the same way.

## What it reads

- PalmDOC-compressed, HUFF/CDIC-compressed and uncompressed books.
- KF8 (AZW3) books: only the book's HTML, not the stylesheets and SVG stored with it.
- Combination files that hold both a MOBI and a KF8 section: it takes whichever
  section gives more text.
- UTF-8 and CP1252 books. HTML is reduced to one line per paragraph: as in a
  browser, a line break in the source is only a space, `<pre>` keeps its lines,
  and the `<head>` (title, styles) is dropped.
- Plain PalmDOC (`TEXtREAd`) files, as plain text.

## What it refuses

- **DRM-protected books.** It checks the encryption field and skips the book
  with a message. It does not remove DRM and never will.
- KFX books (a `.kfx` file, or KFX content under another name), a different format.
- Books with no text, such as scans made only of images.
- Files that are not MOBI books, and damaged or truncated ones.

## Command line

- Without `-o`, the text goes to stdout, one book after another.
- With one book file, `-o` names the output file, and missing folders on its
  path are created. If it is an existing folder, or ends in a slash, the text
  goes into that folder instead.
- With a folder or more than one input, `-o` is always a folder, created if
  missing. If it is an existing file, that is a usage error and nothing is
  converted.
- An input that does not exist is a usage error too, and nothing is converted.
- Each book becomes its name with `.txt` in place of the extension
  (`book.azw3` gives `book.txt`). When two books in one run would get the same
  name, the later one keeps its full file name (`book.azw3.txt`), with a number
  added if that is taken too, so no book overwrites another.
- In a folder it reads the `.mobi`, `.azw`, `.azw3` and `.prc` files, and
  reports `.kfx` files as skipped. It reads one level deep; add `-r`
  (`--recursive`) to include subfolders. Every text file still goes straight
  into the `-o` folder.
- A skipped book gets one line on stderr. A bad file never stops a folder run.
  A book whose text file cannot be written is skipped too.

Exit status: 0 if every book converted, 1 if any book was skipped, 2 for a usage
error or when no books are found. If the reader closes the pipe early, as `head`
does, it stops quietly, with status 0 unless a book was already skipped. If
stdout fails for another reason, such as a full disk, it stops with one line on
stderr and status 1.

## Tests

```
python test_kindle_text.py
```

The tests build small synthetic books in memory, so the repo contains no book text.

## License

MIT
